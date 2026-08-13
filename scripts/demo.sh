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
set -Eeuo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN_DIR="$(mktemp -d)"

demo_error() {
  local status=$?
  echo "Demo stopped at line ${BASH_LINENO[0]} with exit ${status}. Next: inspect the first error and logs in ${RUN_DIR}, correct its cause, then rerun scripts/demo.sh." >&2
  exit "$status"
}
trap demo_error ERR

read -r AUTO_PORT AUTO_TARGET_PORT < <(python3 - <<'PY'
import socket

sockets = []
try:
    for _ in range(2):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sockets.append(sock)
    print(*(sock.getsockname()[1] for sock in sockets))
except OSError as exc:
    raise SystemExit(
        f"demo could not reserve two loopback ports: {exc}. Next: verify that "
        "loopback networking is available, then rerun scripts/demo.sh"
    ) from exc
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
try:
    dashboard_port = int(dashboard_port)
    target_port = int(target_port)
except ValueError as exc:
    raise SystemExit(
        f"demo ports must be integers: {exc}. Next: set OPSWATCH_DASHBOARD_PORT "
        "and OPSWATCH_DEMO_TARGET_PORT to two different unused ports from 1 to "
        "65535, then rerun scripts/demo.sh"
    ) from exc
if dashboard_port == target_port or not all(
        0 < port < 65536 for port in (dashboard_port, target_port)):
    raise SystemExit(
        "demo ports must be distinct integers from 1 to 65535. Next: set "
        "OPSWATCH_DASHBOARD_PORT and OPSWATCH_DEMO_TARGET_PORT to two different "
        "unused ports in that range, then rerun scripts/demo.sh"
    )

try:
    with open(source, encoding="utf-8") as handle:
        config = json.load(handle)
except (OSError, ValueError) as exc:
    raise SystemExit(
        f"demo configuration could not be read from {source}: {exc}. Next: "
        "restore config.demo.json from this review branch, then rerun scripts/demo.sh"
    ) from exc
config["dashboard"]["port"] = dashboard_port
for check in config["monitors"]["checks"]:
    if check.get("name") == "payments_api":
        check["url"] = f"http://127.0.0.1:{target_port}/health"
    if check.get("type") == "resource" and check.get("metric") == "cpu":
        check["max_used_pct"] = 100
try:
    with open(destination, "w", encoding="utf-8") as handle:
        json.dump(config, handle, indent=2)
except OSError as exc:
    raise SystemExit(
        f"demo configuration could not be written to {destination}: {exc}. "
        "Next: verify that the evidence directory is writable, then rerun "
        "scripts/demo.sh"
    ) from exc
PY

wait_ready() {
  local label="$1" pid="$2" endpoint="$3" expected="$4"
  local attempt
  for attempt in {1..75}; do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "${label} exited before it became ready. Logs: ${RUN_DIR}. Next: open the logs in ${RUN_DIR}, correct the first reported error, then rerun scripts/demo.sh." >&2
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
  echo "${label} did not become ready. Logs: ${RUN_DIR}. Next: open the logs in ${RUN_DIR}, verify the selected ports are unused, then rerun scripts/demo.sh." >&2
  return 1
}

# Push an event to the ingest endpoint: ping <source> <ok|fail> [detail]
ping() {
  python3 - "$URL" "$OPSWATCH_INGEST_TOKEN" "$1" "$2" "${3:-}" "$RUN_DIR" <<'PY'
import json, sys, urllib.request
url, token, source, status, detail, evidence = sys.argv[1:7]
body = json.dumps({"source": source, "status": status, "detail": detail}).encode()
req = urllib.request.Request(url + "/api/ingest", data=body, method="POST",
                            headers={"Content-Type": "application/json",
                                     "X-OpsWatch-Token": token})
try:
    with urllib.request.urlopen(req, timeout=5) as response:
        result = json.load(response)
except Exception as exc:
    raise SystemExit(
        f"ingest request for '{source}' failed: {exc}. Next: open "
        f"{evidence}/opswatch.out, verify {url}/healthz, then rerun scripts/demo.sh"
    ) from exc
if not result.get("ok") or result.get("source") != source:
    raise SystemExit(
        f"ingest event for '{source}' was not accepted. Next: open "
        f"{evidence}/opswatch.out, verify the ingest token and response, then "
        "rerun scripts/demo.sh"
    )
PY
}

snapshot() {
  python3 - "$URL" "$1" "$RUN_DIR" <<'PY'
import json, sys, urllib.request
url, phase, evidence = sys.argv[1:4]
try:
    with urllib.request.urlopen(url + "/api/status", timeout=5) as r:
        d = json.load(r)
except Exception as exc:
    raise SystemExit(
        f"dashboard snapshot failed during {phase}: {exc}. Next: open "
        f"{evidence}/opswatch.out, verify {url}/healthz, then rerun scripts/demo.sh"
    ) from exc
state = "ALL OK" if d["overall"] == "ok" else f"{d['failing_count']} FAILING"
mons = ", ".join(f"{m['name']}={m['status']}" for m in d["monitors"]) or "none yet"
print(f"  [{state}] open incidents: {d['open_incidents']}")
print(f"  monitors: {mons}")

actual = {m["name"]: m["status"] for m in d["monitors"]}
expected_status = "failing" if phase == "incident" else "ok"
required = ("payments_api", "etl_pipeline", "nightly_sync")
wrong = [name for name in required if actual.get(name) != expected_status]
if wrong:
    raise SystemExit(
        f"demo validation failed during {phase}: unexpected state for "
        + ", ".join(wrong)
        + f". Next: inspect {url}/api/status and {evidence}/opswatch.out, correct "
          "the first failing check, then rerun scripts/demo.sh")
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
python3 - "$URL" "$RUN_DIR" <<'PY'
import json, sys, urllib.request
base, evidence = sys.argv[1:3]
try:
    with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
        d = json.load(r)
except Exception as exc:
    raise SystemExit(
        f"final status receipt could not be read: {exc}. Next: open "
        f"{evidence}/opswatch.out, verify {base}/healthz, then rerun scripts/demo.sh"
    ) from exc
for a in reversed(d["alerts"]):
    print(f"  {a['severity'].upper():9} {a['title']}  ::  {a['detail']}")
try:
    with urllib.request.urlopen(base + "/api/incidents", timeout=5) as r:
        incs = json.load(r)["incidents"]
except Exception as exc:
    raise SystemExit(
        f"final incident receipt could not be read: {exc}. Next: open "
        f"{evidence}/opswatch.out, verify {base}/api/incidents, then rerun "
        "scripts/demo.sh"
    ) from exc
print()
print(f"  Incidents logged: {len(incs)}")
for i in incs[:6]:
    state = "ongoing" if i["ongoing"] else f"{i['duration_seconds']}s"
    print(f"    {i['kind']}:{i['name']:14} {state}")
recorded = {(i["kind"], i["name"]) for i in incs}
required = {("monitor", "payments_api"), ("monitor", "etl_pipeline"),
            ("monitor", "nightly_sync")}
if not required.issubset(recorded):
    missing = sorted(required - recorded)
    raise SystemExit(
        f"demo did not record every promised incident; missing {missing}. Next: "
        f"inspect {base}/api/incidents and {evidence}/opswatch.out, correct the "
        "missing monitor transition, then rerun scripts/demo.sh"
    )
duplicates = [key for key in required
              if sum((i["kind"], i["name"]) == key for i in incs) != 1]
if duplicates:
    raise SystemExit(
        f"demo recorded duplicate promised incidents for {duplicates}. Next: "
        f"inspect {base}/api/incidents and {evidence}/opswatch.out, correct the "
        "duplicate transition, then rerun scripts/demo.sh"
    )
PY

echo
echo "Demo complete. The stack verified all three promised incidents and recoveries."
echo "In production, the same transitions can notify console, file, chat, email,"
echo "or a webhook you configure."
