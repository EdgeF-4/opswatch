import json
import os
import tempfile
import unittest
from unittest import mock

from opswatch import config


class ConfigFailureTest(unittest.TestCase):
    def test_missing_file_names_recovery(self):
        with self.assertRaisesRegex(ValueError, "Next:"):
            config.load("/tmp/opswatch-test-config-does-not-exist.json")

    def test_directory_is_rejected_with_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "Next:"):
                config.load(directory)

    def test_malformed_json_names_location_and_recovery(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as fh:
            fh.write('{"dashboard":')
            fh.flush()
            with self.assertRaisesRegex(ValueError, "line .*Next:"):
                config.load(fh.name)

    def test_non_object_root_is_rejected_with_recovery(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as fh:
            json.dump([], fh)
            fh.flush()
            with self.assertRaisesRegex(ValueError, "JSON object.*Next:"):
                config.load(fh.name)

    def test_invalid_port_names_recovery(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as fh:
            json.dump({}, fh)
            fh.flush()
            with mock.patch.dict(os.environ, {"OPSWATCH_DASHBOARD_PORT": "wide"}):
                with self.assertRaisesRegex(ValueError, "Next:"):
                    config.load(fh.name)

    def test_out_of_range_port_names_recovery(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as fh:
            json.dump({}, fh)
            fh.flush()
            with mock.patch.dict(os.environ, {"OPSWATCH_DASHBOARD_PORT": "70000"}):
                with self.assertRaisesRegex(ValueError, "Next:"):
                    config.load(fh.name)


if __name__ == "__main__":
    unittest.main()
