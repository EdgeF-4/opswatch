import os
import re
import subprocess
import tempfile
import unittest

from opswatch.monitors import (
    Monitor,
    MonitorRunner,
    check_heartbeat,
    check_http,
    check_job_freshness,
    check_log_pattern,
    check_resource,
    check_webhook,
)
from opswatch.store import Store


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Notifier:
    def notify(self, alert):
        pass


class ActionableMonitorFailureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "state.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def assert_actionable(self, result):
        ok, detail = result
        self.assertFalse(ok)
        self.assertIn("Next:", detail)
        self.assertGreater(len(detail.split("Next:", 1)[1].strip()), 20)

    def test_each_monitor_failure_family_names_a_next_action(self):
        self.assert_actionable(check_http({
            "url": "not-a-valid-url", "timeout": 0.1,
        }))
        self.assert_actionable(check_resource({"metric": "bogus"}))
        self.assert_actionable(check_heartbeat({
            "source": "missing", "max_age_seconds": 1,
        }, self.store, now=10))
        self.store.record_ingest("failed-source", "fail", "upstream 500", now=10)
        self.assert_actionable(check_webhook({
            "source": "failed-source",
        }, self.store, now=11))
        self.assert_actionable(check_job_freshness({
            "job": "missing", "max_age_seconds": 1,
        }, self.store, now=10))
        self.assert_actionable(check_log_pattern({
            "path": os.path.join(self.tmp.name, "missing.log"), "pattern": "ERROR",
        }, {}))

    def test_runner_fallback_keeps_unknown_monitor_actionable(self):
        runner = MonitorRunner([], self.store, _Notifier())
        self.assert_actionable(runner.run_check(
            Monitor(name="unknown", type="unsupported", params={})
        ))


class ActionableCommandFailureTest(unittest.TestCase):
    def test_cli_parse_failure_names_recovery_command(self):
        result = subprocess.run(
            ["python3", "-m", "opswatch", "--not-a-real-option"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Next:", result.stderr)
        self.assertIn("opswatch --help", result.stderr)

    def test_demo_rejects_colliding_ports_with_exact_recovery(self):
        env = os.environ.copy()
        env["OPSWATCH_DASHBOARD_PORT"] = "29131"
        env["OPSWATCH_DEMO_TARGET_PORT"] = "29131"
        result = subprocess.run(
            ["bash", "scripts/demo.sh"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("demo ports must be distinct", result.stderr)
        self.assertIn("Next:", result.stderr)
        self.assertIn("OPSWATCH_DASHBOARD_PORT", result.stderr)
        self.assertIn("rerun scripts/demo.sh", result.stderr)

    def test_demo_target_rejects_bad_port_with_exact_recovery(self):
        result = subprocess.run(
            ["python3", "scripts/demo_target.py", "not-a-port"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Next:", result.stderr)
        self.assertIn("unused port", result.stderr)

    def test_no_silent_dashboard_catch_or_bare_stderr_echo_remains(self):
        with open(os.path.join(ROOT, "opswatch", "dashboard.py"), encoding="utf-8") as fh:
            dashboard = fh.read()
        self.assertIsNone(re.search(
            r"catch\s*\([^)]*\)\s*\{\s*(?:/\*.*?\*/\s*)?\}",
            dashboard,
            re.DOTALL,
        ))

        for relative in ("scripts/demo.sh", "deploy/install.sh"):
            with open(os.path.join(ROOT, relative), encoding="utf-8") as fh:
                for number, line in enumerate(fh, 1):
                    if "echo " in line and ">&2" in line:
                        self.assertIn("Next:", line, f"{relative}:{number}")


if __name__ == "__main__":
    unittest.main()
