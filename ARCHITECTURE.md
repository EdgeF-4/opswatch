# OpsWatch architecture

OpsWatch is one Python process with a shared SQLite store. The scheduler,
monitor runner, dashboard, and notifier communicate through explicit data
objects and persisted state. There is no broker, external database, or package
runtime.

## Process map

```text
config.json and environment
            |
            v
      config.load()
       |    |    |
       |    |    +------------------+
       |    |                       |
       v    v                       v
 scheduler  monitor runner      dashboard
       |    |                       |
       +----+-----------------------+
                    |
                    v
               SQLite store
                    |
                    v
                 notifier
```

All long-running loops receive one shutdown event. The entrypoint sets that
event on an interrupt or termination signal and closes the shared store after
the loops stop.

## Repository map

```text
opswatch/
  __main__.py      process wiring and shutdown
  auth.py          optional dashboard authentication
  config.py        defaults, JSON loading, environment overrides
  dashboard.py     local HTTP API and self-contained page
  jobs.py          built-in job functions
  monitors.py      six monitor implementations and transition loop
  notify.py        console, file, HTTP, bot, and SMTP delivery
  reporting.py     uptime, incident, and recovery calculations
  scheduler.py     schedules, retries, and run recording
  store.py         schema, durable state, incidents, and retention

scripts/
  demo.sh          self-checking incident and recovery proof
  demo_target.py   throwaway local endpoint used by the proof

deploy/
  install.sh       reviewed host installation surface
  opswatch.service service-unit example
  Caddyfile.example TLS proxy example

tests/             unit and loopback integration tests
```

## Data ownership

The store owns five durable records:

- job runs, including attempt, exit status, timestamps, and output tail
- current job and monitor state
- monitor samples used for uptime calculations
- inbound heartbeat and webhook events
- alerts and incidents

State transitions are calculated in the store. A transition to `failing`
opens an incident. A transition away from `failing` closes it. Callers use the
same transition result to decide whether to notify, so a repeated failing check
does not create duplicate alerts or incidents.

## Runtime sequence

1. `config.load()` reads defaults, merges JSON, and applies environment
   overrides.
2. The entrypoint opens SQLite and constructs the notifier, scheduler, monitor
   runner, and dashboard.
3. The dashboard binds before background threads start. A bind failure returns
   a recovery instruction instead of leaving a partial process running.
4. The scheduler records each job attempt and transitions job state.
5. The monitor runner records each sample and transitions monitor state.
6. Real transitions are persisted and sent to configured notification
   channels.
7. The dashboard reads persisted state and reporting calculations.

## Failure contracts

Configuration failures stop startup before threads begin. The message names the
invalid value and a next action.

Dashboard API errors use a JSON object with `error` and `next` fields. Store
read and write failures become actionable `500` responses. Browser polling
failures remain visible in a persistent alert with a health command and log
action until a successful refresh clears it.

Notification delivery failures are isolated per channel. The alert is already
durable before delivery starts, remaining channels continue, and the log names
the endpoint, credentials, or route to verify.

## Security boundary

The default dashboard host is loopback. Basic authentication and token-gated
ingest are optional controls, not substitutes for TLS. Secrets are read from
environment variables named in the configuration. They are not stored in JSON.

Request bodies are capped, event status is validated, and response errors state
the corrective action. The application does not terminate TLS or implement
federated identity.

## Design decision and trade

OpsWatch deliberately keeps scheduler, monitor checks, dashboard, notification
fan-out, and SQLite in one process. Separate workers, a broker, and an external
database would provide independent failure domains and horizontal scaling.

The single-process design keeps installation, backup, inspection, and recovery
small enough for one server. The cost is shared fate. A blocking operation can
delay every loop, and one host or database failure can stop the whole system.
Move to a distributed platform before those constraints become unacceptable.

## Extension seams

A built-in job returns `(exit_code, output)` and is registered in
`opswatch/jobs.py`.

A monitor check returns `(ok, detail)` and is selected by
`MonitorRunner.run_check`.

A notification channel receives one alert object. Delivery exceptions must be
contained so one channel cannot suppress another.
