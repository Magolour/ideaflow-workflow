from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from reqround.handoff import to_orchestrator_payload, to_orchestrator_request  # noqa: E402


class HandoffRequestTest(unittest.TestCase):
    def setUp(self) -> None:
        payload = json.loads(
            (ROOT / "examples" / "lab_booking" / "handoff.json").read_text(encoding="utf-8")
        )
        self.legacy = to_orchestrator_payload(payload)
        self.request = to_orchestrator_request(payload)

    def test_request_uses_task_list_entry(self) -> None:
        self.assertEqual(set(self.request), {"task_list_approved_v1.2"})
        wrapped = self.request["task_list_approved_v1.2"]
        self.assertEqual(set(wrapped), {"tasks", "spec_version", "list_version"})
        self.assertEqual(wrapped["spec_version"], "v1.0")
        self.assertEqual(len(wrapped["tasks"]), len(self.legacy["tasks"]))

    def test_request_tasks_stay_on_six_field_contract(self) -> None:
        required = {"task_id", "name", "deliverable", "acceptance_items",
                    "suggested_role", "priority"}
        for task in self.request["task_list_approved_v1.2"]["tasks"]:
            self.assertEqual(set(task), required)
            self.assertIsInstance(task["acceptance_items"], list)

    def test_legacy_payload_remains_available(self) -> None:
        self.assertTrue(self.legacy["spec_id"].startswith("SNP-"))
        self.assertEqual(len(self.legacy["tasks"]), 13)


if __name__ == "__main__":
    unittest.main()
