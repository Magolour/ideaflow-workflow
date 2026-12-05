"""T2-05：可直接导入的规格样例。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path


class SpecInputSampleTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(__file__).resolve().parents[3]
        self.path = root / "contracts" / "examples" / "spec.input.sample.json"
        self.spec = json.loads(self.path.read_text(encoding="utf-8"))

    def test_approved_and_confirmed(self) -> None:
        self.assertEqual(self.spec["status"], "confirmed")
        self.assertEqual(self.spec["review"]["status"], "approved")
        self.assertTrue(self.spec["review"]["audit"]["passed"])

    def test_modules_have_dependencies_paths_and_command(self) -> None:
        modules = self.spec["modules"]
        self.assertGreaterEqual(len(modules), 2)
        self.assertTrue(any(row["depends_on"] for row in modules))
        command_modules = [row for row in modules
                           if any(item.startswith("cmd: ") for item in row["acceptance_items"])]
        self.assertTrue(command_modules)
        self.assertTrue(any(row["write_paths"] for row in command_modules))

    def test_spec_hash_matches_review(self) -> None:
        self.assertEqual(self.spec["hash"], self.spec["review"]["spec_ref"]["hash"])


if __name__ == "__main__":
    unittest.main()
