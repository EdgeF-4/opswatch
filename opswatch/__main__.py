"""Entrypoint: wire the pieces together and run until told to stop.

    python -m opswatch --config config.json

Starts the scheduler, the monitor runner and the dashboard, each on its own
thread, and shuts them all down cleanly on Ctrl-C or SIGTERM (so it behaves
under systemd).
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from . import __version__, auth as auth_mod, config as config_mod
from .dashboard import start_dashboard
from .monitors import Monitor, MonitorRunner
from .notify import Notifier
from .scheduler import Job, Scheduler
from .store import Store


class ActionableArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(
            2,
            f"{self.prog}: error: {message}. Next: run '{self.prog} --help', "
            "correct the command, and rerun it\n",
        )


def build_argparser() -> argparse.ArgumentParser:
    p = ActionableArgumentParser(
        prog="opswatch", description="Self-hosted ops stack"
    )
    p.add_argument("--config", default="config.json", help="path to config JSON")
    p.add_argument("--version", action="version", version=f"opswatch {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        cfg = config_mod.load(args.config)

        store = Store(cfg.store_path, retention_days=cfg.retention_days)
        notifier = Notifier.from_config(cfg, store)

        jobs = [Job.from_dict(j) for j in cfg.scheduler.get("jobs", [])]
        monitors = [Monitor.from_dict(m) for m in cfg.monitors.get("checks", [])]

        scheduler = Scheduler(jobs, store, notifier)
        monitor_runner = MonitorRunner(monitors, store, notifier)

        auth = auth_mod.from_config(cfg.dashboard, cfg.env)
        ingest_token = cfg.ingest_token

    except (KeyError, OSError, TypeError, ValueError) as exc:
        message = str(exc)
        if "Next:" not in message:
            message += (
                f". Next: compare '{args.config}' with config.quickstart.json, "
                "correct the named value, and rerun the same command"
            )
        logging.getLogger("opswatch").error("startup failed: %s", message)
        return 2

    stop = threading.Event()

    def shutdown(signum, frame):
        logging.getLogger("opswatch").info("shutting down")
        stop.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    try:
        start_dashboard(
            cfg.dashboard["host"], cfg.dashboard["port"], store,
            cfg.display_brand, cfg.theme, cfg.report_windows,
            auth, ingest_token, stop,
        )
    except OSError as exc:
        store.close()
        logging.getLogger("opswatch").error(
            "dashboard cannot listen on %s:%s: %s. Next: set "
            "OPSWATCH_DASHBOARD_PORT to an unused port and rerun",
            cfg.dashboard["host"], cfg.dashboard["port"], exc,
        )
        return 2
    threading.Thread(
        target=scheduler.run_forever,
        args=(stop, cfg.scheduler.get("tick_seconds", 2)), daemon=True,
    ).start()
    threading.Thread(
        target=monitor_runner.run_forever,
        args=(stop, cfg.monitors.get("tick_seconds", 5),
              cfg.monitors.get("warmup_seconds", 5)), daemon=True,
    ).start()
    logging.getLogger("opswatch").info(
        "%s is running (dashboard http://%s:%d, auth %s, ingest %s)",
        cfg.display_brand, cfg.dashboard["host"], cfg.dashboard["port"],
        "on" if auth else "off", "on" if ingest_token else "off",
    )
    stop.wait()
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
