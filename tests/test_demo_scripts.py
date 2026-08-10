import importlib.util
from pathlib import Path
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "llm_demo.py"
SPEC = importlib.util.spec_from_file_location("opswatch_llm_demo", SCRIPT)
llm_demo = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(llm_demo)


class LLMDemoTest(unittest.TestCase):
    def test_delivery_failure_is_not_reported_as_success(self):
        with mock.patch.object(
                llm_demo.urllib.request, "urlopen",
                side_effect=OSError("test endpoint unavailable")):
            with self.assertRaises(OSError):
                llm_demo.post("http://127.0.0.1:1", "test-token", {"model": "m"})

    def test_seed_requires_all_40_records_to_be_posted(self):
        with mock.patch.object(llm_demo, "post") as post:
            count = llm_demo.seed("http://127.0.0.1:1", "test-token")
        self.assertEqual(count, 40)
        self.assertEqual(post.call_count, 40)


if __name__ == "__main__":
    unittest.main()
