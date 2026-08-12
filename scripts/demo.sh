#!/usr/bin/env bash
# Self-contained demo. No keys and no external services.
#
# It starts the full stack plus a throwaway "payments API" on a clean database,
# then drives a realistic incident: the API goes down, a data pipeline reports a
# failure over the ingest endpoint, and a scheduled sync stops checking in. You
# watch all three get caught, then clear, and the dashboard records the
# incidents and the uptime hit. Open the dashboard URL it prints to follow live.
#
#   scripts/demo.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN_DIR="$(mktemp -d)"
read -r AUTO_PORT AUTO_TARGET_PORT < <(python3 - <<'PY'
import socket

sockets = []
try:
    for _ in range(2):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sockets.append(sock)
    print(*(sock.getsockname()[1] for sock in sockets))
finally:
    for sock in sockets:
        sock.close()
PY
)
PORT="${OPSWATCH_DASHBOARD_PORT:-$AUTO_PORT}"
TARGET_PORT="${OPSWATCH_DEMO_TARGET_PORT:-$AUTO_TARGET_PORT}"
URL="http://127.0.0.1:${PORT}"
TARGET_URL="http://127.0.0.1:${TARGET_PORT}/health"
DEMO_CONFIG="$RUN_DIR/config.demo.json"
export OPSWATCH_INGEST_TOKEN="demo-$(date +%s)"

cleanup() {
  for pid in "${OPS_PID:-}" "${TGT_PID:-}"; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT

# Build an isolated config around two unused local ports. This prevents a demo
# from silently attaching to another service that happens to own the defaults.
python3 - "$ROOT/config.demo.json" "$DEMO_CONFIG" "$PORT" "$TARGET_PORT" <<'PY'
import json
import sys

source, destination, dashboard_port, target_port = sys.argv[1:]
dashboard_port = int(dashboard_port)
target_port = int(target_port)
if dashboard_port == target_port or not all(
        0 < port < 65536 for port in (dashboard_port, target_port)):
    raise SystemExit("demo ports must be distinct integers from 1 to 65535")

with open(source, encoding="utf-8") as handle:
    config = json.load(handle)
config["dashboard"]["port"] = dashboard_port
for check in config["monitors"]["checks"]:
    if check.get("name") == "payments_api":
        check["url"] = f"http://127.0.0.1:{target_port}/health"
    if check.get("type") == "resource" and check.get("metric") == "cpu":
        check["max_used_pct"] = 100
with open(destination, "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2)
PY

wait_ready() {
  local label="$1" pid="$2" endpoint="$3" expected="$4"
  local attempt
  for attempt in {1..75}; do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "${label} exited before it became ready. Logs: ${RUN_DIR}" >&2
      return 1
    fi
    if python3 - "$endpoint" "$expected" <<'PY' >/dev/null 2>&1
import sys
import urllib.request

with urllib.request.urlopen(sys.argv[1], timeout=1) as response:
    body = response.read().decode("utf-8")
if body != sys.argv[2]:
    raise SystemExit(1)
PY
    then
      return 0
    fi
    sleep 0.2
  done
  echo "${label} did not become ready. Logs: ${RUN_DIR}" >&2
  return 1
}

# Push an event to the ingest endpoint: ping <source> <ok|fail> [detail]
ping() {
  python3 - "$URL" "$OPSWATCH_INGEST_TOKEN" "$1" "$2" "${3:-}" <<'PY'
import json, sys, urllib.request
url, token, source, status, detail = sys.argv[1:6]
body = json.dumps({"source": source, "status": status, "detail": detail}).encode()
req = urllib.request.Request(url + "/api/ingest", data=body, method="POST",
                            headers={"Content-Type": "application/json",
                                     "X-OpsWatch-Token": token})
with urllib.request.urlopen(req, timeout=5) as response:
    result = json.load(response)
if not result.get("ok") or result.get("source") != source:
    raise SystemExit("ingest event was not accepted")
PY
}

snapshot() {
  python3 - "$URL" "$1" <<'PY'
import json, sys, urllib.request
with urllib.request.urlopen(sys.argv[1] + "/api/status", timeout=5) as r:
    d = json.load(r)
state = "ALL OK" if d["overall"] == "ok" else f"{d['failing_count']} FAILING"
mons = ", ".join(f"{m['name']}={m['status']}" for m in d["monitors"]) or "none yet"
print(f"  [{state}] open incidents: {d['open_incidents']}")
print(f"  monitors: {mons}")

actual = {m["name"]: m["status"] for m in d["monitors"]}
expected_status = "failing" if sys.argv[2] == "incident" else "ok"
required = ("payments_api", "etl_pipeline", "nightly_sync")
wrong = [name for name in required if actual.get(name) != expected_status]
if wrong:
    raise SystemExit(
        f"demo validation failed during {sys.argv[2]}: unexpected state for "
        + ", ".join(wrong))
PY
}

cd "$RUN_DIR"
echo "Starting a throwaway payments API and the ops stack in ${RUN_DIR}"
python3 "$ROOT/scripts/demo_target.py" "$TARGET_PORT" >"$RUN_DIR/target.out" 2>&1 &
TGT_PID=$!
wait_ready "payments API" "$TGT_PID" "$TARGET_URL" "ok"
PYTHONPATH="$ROOT" OPSWATCH_STATE_DIR="$RUN_DIR" \
  OPSWATCH_STORE_PATH="$RUN_DIR/opswatch.db" OPSWATCH_DASHBOARD_PORT="$PORT" \
  python3 -m opswatch --config "$DEMO_CONFIG" >"$RUN_DIR/opswatch.out" 2>&1 &
OPS_PID=$!
wait_ready "OpsWatch" "$OPS_PID" "$URL/healthz" "ok"

echo "Dashboard:  ${URL}    (open it in a browser to watch live)"
echo "Evidence:   ${RUN_DIR}"
echo

echo "1) Warming up. Sending a healthy pipeline event and a sync check-in:"
ping etl ok "nightly load complete"
ping nightly-sync ok "checked in"
sleep 13
snapshot healthy

echo
echo "2) Incident: payments API down, the ETL pipeline reports a failure, and"
echo "   the nightly sync stops checking in..."
touch "$RUN_DIR/DOWN"
ping etl fail "exit 1: source database refused connection"
sleep 18
snapshot incident

echo
echo "3) Recovery: API restored, pipeline succeeds, sync checks in again..."
mv "$RUN_DIR/DOWN" "$RUN_DIR/DOWN.recovered"
ping etl ok "re-run succeeded"
ping nightly-sync ok "checked in"
sleep 8
snapshot recovered

echo
echo "What the stack recorded during the incident:"
python3 - "$URL" <<'PY'
import json, sys, urllib.request
base = sys.argv[1]
with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
    d = json.load(r)
for a in reversed(d["alerts"]):
    print(f"  {a['severity'].upper():9} {a['title']}  ::  {a['detail']}")
with urllib.request.urlopen(base + "/api/incidents", timeout=5) as r:
    incs = json.load(r)["incidents"]
print()
print(f"  Incidents logged: {len(incs)}")
for i in incs[:6]:
    state = "ongoing" if i["ongoing"] else f"{i['duration_seconds']}s"
    print(f"    {i['kind']}:{i['name']:14} {state}")
recorded = {(i["kind"], i["name"]) for i in incs}
required = {("monitor", "payments_api"), ("monitor", "etl_pipeline"),
            ("monitor", "nightly_sync")}
if not required.issubset(recorded):
    raise SystemExit("demo did not record every promised incident")
duplicates = [key for key in required
              if sum((i["kind"], i["name"]) == key for i in incs) != 1]
if duplicates:
    raise SystemExit("demo recorded a duplicate promised incident")
PY

echo
echo "Demo complete. The stack verified all three promised incidents and recoveries."
echo "In production, the same transitions can notify console, file, chat, email,"
echo "or a webhook you configure."
