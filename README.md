# OpsWatch

OpsWatch is a single-process operations verifier for people running a small set
of critical jobs and endpoints on one Linux server. It records failures,
recoveries, alerts, incidents, and uptime in a local SQLite database, so a small
team can get durable evidence without operating a distributed monitoring
platform.

It uses Python 3.10 or newer and has no third-party application packages.

## Run it in under five minutes

Open a shell in the repository root. You need Python 3.10 or newer. No account,
key, package install, or external service is required.

```bash
scripts/demo.sh
```

The script starts OpsWatch and a throwaway local endpoint on unused loopback
ports. It then proves three independent incident paths:

- an HTTP endpoint goes down and recovers
- an external pipeline reports failure and recovery
- a heartbeat stops and resumes

The script exits nonzero if a promised state transition or incident receipt is
missing. A successful run ends with output like this:

```text
[ALL OK] open incidents: 0
[3 FAILING] open incidents: 3
[ALL OK] open incidents: 0
Incidents logged: 3
Demo complete. The stack verified all three promised incidents and recoveries.
```

The dashboard URL and evidence directory are printed at startup. The complete
demo normally takes less than one minute.

## Prove every capability claimed here

All checks use synthetic local data.

```bash
# Incident detection, transition-only alerts, recovery, and incident receipts
scripts/demo.sh

# Scheduler behavior and retry failures
python3 -m unittest discover -s tests -p 'test_scheduler.py'

# HTTP, heartbeat, webhook, resource, log-pattern, and job-freshness monitors
python3 -m unittest discover -s tests -p 'test_monitors*.py'

# Durable state, incident transitions, retention, and restart persistence
python3 -m unittest discover -s tests -p 'test_store*.py'

# Alert fan-out, skipped-channel recovery, and delivery failures
python3 -m unittest discover -s tests -p 'test_notify*.py'

# Dashboard, authentication, ingest validation, incidents, and reports
python3 -m unittest discover -s tests -p 'test_dashboard.py'
python3 -m unittest discover -s tests -p 'test_auth.py'
python3 -m unittest discover -s tests -p 'test_reporting.py'

# Complete regression suite
python3 -m unittest discover -s tests
```

Optional container checks exercise a separate runtime boundary:

```bash
docker build --pull -t opswatch:2.0.0 .
docker run -d --name opswatch-proof -p 127.0.0.1:8876:8765 opswatch:2.0.0
curl -fsS http://127.0.0.1:8876/healthz
docker inspect opswatch-proof --format '{{.Config.User}} {{.State.Health.Status}}'
docker stop opswatch-proof
```

## What it does not do

OpsWatch is a small-box control and evidence tool. It is not a complete
observability platform.

- It does not collect distributed traces, scrape arbitrary metrics, or index
  full logs.
- It does not provide clustering, leader election, replication, or automatic
  failover. One process and one SQLite database are one failure domain.
- It does not terminate TLS or provide federated identity. Keep it on loopback
  or place a reviewed TLS proxy and access policy in front.
- It does not repair a failed job or endpoint.
- It does not inspect prediction quality, prompts, or usage cost.
- It does not prove delivery through real external notification accounts.
  Payload, transition, isolation, and local failure behavior are tested.
- It does not create a legal service-level agreement or an on-call function.

Do not use it when you need multi-region availability, regulated audit
controls, arbitrary log search, a telemetry warehouse, or a hosted service
operated by somebody else.

## Failure guide

Each startup and API error states what failed and what to do next. These drills
exercise common mistakes.

### Missing configuration

```bash
python3 -m opswatch --config does-not-exist.json
# configuration file ... does not exist. Next: copy ... or pass --config ...
```

### Malformed configuration

```bash
bad_config="$(mktemp)"
printf '{"dashboard":' > "$bad_config"
python3 -m opswatch --config "$bad_config"
# invalid JSON at line ... Next: fix that location and rerun ...
```

### Occupied dashboard port

```bash
python3 -m http.server 8765 --bind 127.0.0.1 >/tmp/opswatch-port-proof.log 2>&1 &
port_holder=$!
OPSWATCH_DASHBOARD_PORT=8765 python3 -m opswatch --config config.quickstart.json
kill "$port_holder"
# dashboard cannot listen ... Next: set OPSWATCH_DASHBOARD_PORT to an unused port
```

### Authentication enabled without a secret

```bash
python3 -m unittest tests.test_auth.FromConfigTest.test_enabled_without_secret_fails_closed
# the asserted error names the variable to set or the setting to disable
```

### Invalid ingest request and unknown route

```bash
python3 -m unittest \
  tests.test_dashboard.DashboardTest.test_ingest_rejects_unknown_status_with_recovery \
  tests.test_dashboard.DashboardTest.test_unknown_route_names_recovery
```

### Dashboard data refresh failure

If a dashboard API becomes unreachable, returns an error, or returns invalid
JSON, the page keeps the last good data and renders a red failure notice with
the failed route, cause, health command, and log action. It does not silently
wait for the next polling tick.

```bash
python3 -m unittest \
  tests.test_dashboard.DashboardTest.test_store_read_failure_returns_actionable_500 \
  tests.test_dashboard.DashboardTest.test_page_has_visible_actionable_refresh_failure
```

The first test forces the local evidence store to fail. The API returns an
actionable `500` response. The second verifies the page's persistent operator
notice and recovery command.

Notification failures are isolated. The alert remains in SQLite, other
channels continue, and the log tells the operator to verify the endpoint,
credentials, and network route before sending a test alert.

## Features

### Scheduled jobs

Jobs run on an interval or at a daily time. A job can retry after failure, and
each attempt is recorded with exit status, timestamps, and output tail.

### Six monitor types

- `http` checks status, body content, and latency
- `heartbeat` detects a silent external job
- `webhook` accepts an external success or failure event
- `resource` checks disk, memory, CPU, and load
- `log_pattern` detects matching lines in a local file
- `job_freshness` detects a scheduled job that stopped completing

### Transition-only alerts

Alerts are emitted when state changes from healthy to failing or back again.
Console and append-only file output are built in. Optional HTTP, bot, and SMTP
channels are configured through environment-variable references so secrets do
not live in JSON.

### Local evidence

SQLite stores runs, current state, monitor samples, ingest events, alerts, and
incidents. Reports calculate time-weighted uptime, incident count, and mean
time to recovery for configured windows.

### Local dashboard

One self-contained page presents overview, monitors, jobs, incidents, and
reports. It has no front-end build or external assets. Optional basic login and
token-gated ingest are available, but public exposure still requires TLS.

## Architecture

OpsWatch starts four cooperating parts:

```text
JSON config and environment
          |
          v
  configuration loader
     |       |       |
     v       v       v
scheduler  monitors  dashboard
     |       |       |
     +-------+-------+
             |
             v
          SQLite
             |
             v
          notifier
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for module ownership and data flow.

### Design decision: one process and SQLite

The scheduler, checks, dashboard, and notification fan-out share one process
and one SQLite store. The obvious alternative is separate workers, a broker,
and an external database.

The chosen design keeps install, backup, recovery, and failure inspection to
one process and one file on a small server. The trade is no horizontal scaling
or independent failure domain. A blocked process can delay every loop, and the
operator must migrate before one host or one database becomes an unacceptable
risk.

## Run directly

```bash
python3 -m opswatch --config config.quickstart.json
# dashboard on http://127.0.0.1:8765
```

If the port is occupied:

```bash
OPSWATCH_DASHBOARD_PORT=8876 python3 -m opswatch --config config.quickstart.json
```

The quickstart uses built-in jobs and local resource checks. For a real
installation, copy `config.example.json` to `config.json`, replace the example
jobs, monitors, and notification channels, then start with your file.

## Configuration

Configuration is one JSON object. The full reference is
[config.example.json](config.example.json).

```json
{
  "scheduler": {
    "jobs": [
      {
        "name": "nightly_backup",
        "kind": "command",
        "target": "/usr/local/bin/backup.sh",
        "daily_at": "02:30",
        "max_retries": 1
      }
    ]
  },
  "monitors": {
    "checks": [
      {
        "name": "api_up",
        "type": "http",
        "url": "https://example.com/health",
        "contains": "ok",
        "max_latency_ms": 2000
      },
      {
        "name": "disk",
        "type": "resource",
        "metric": "disk",
        "min_free_pct": 10
      },
      {
        "name": "nightly_etl",
        "type": "heartbeat",
        "source": "nightly-etl",
        "max_age_seconds": 90000
      }
    ]
  }
}
```

Job schedules use `interval_seconds` or `daily_at`. Job kinds are `command`
and `builtin`. Monitor types are listed above.

### Ingest heartbeats and failures

Enable `ingest` and set the referenced token variable. External jobs can then
post success or failure evidence. The local validation path is:

```bash
python3 -m unittest tests.test_dashboard.DashboardTest.test_ingest_records_event
```

### Dashboard login

Enable `dashboard.auth` and set the referenced password variable. The local
authentication path is:

```bash
python3 -m unittest tests.test_dashboard.DashboardAuthTest
```

## Install surfaces

The five-minute route does not modify the host. Optional deployment surfaces
are provided for operators who review them first.

```bash
bash -n deploy/install.sh
systemd-analyze verify deploy/opswatch.service
docker compose config --quiet
```

`deploy/install.sh` changes system users, `/opt`, `/etc`, and service state, so
it is not run by the local proof. The dashboard binds to loopback by default.

## Extending it

- Add a built-in job by returning `(exit_code, output)` and registering the
  function in `opswatch/jobs.py`.
- Add a monitor type with a `check_*` function that returns `(ok, detail)`, then
  wire it into `MonitorRunner.run_check` in `opswatch/monitors.py`.

## Dependencies

The application imports only the Python standard library. The supported floor
is Python 3.10. No package install command is required before the demo or test
suite.

The container runtime is pinned to an exact image digest and runs as numeric
UID and GID 65532 with a read-only application filesystem under Compose.

See [DEPENDENCIES.md](DEPENDENCIES.md) for the pin, update rule, scan command,
and deliberate update cadence.

## License

MIT. See [LICENSE](LICENSE).
