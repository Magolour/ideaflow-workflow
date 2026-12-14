"""单问题生命周期：已知、未知、暂停、答复、幂等、重启、坏格式。"""

import tempfile
import unittest
from pathlib import Path

from ideaflow.decision_lifecycle import (DecisionError, DecisionField,
                                         DecisionLedger)


class DecisionLifecycleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "decisions.json"
        self.ledger = DecisionLedger.load(self.path)
        self.field = DecisionField("error.output.channel", "enum", ("stdout", "stderr"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_known_field_is_not_asked_again(self):
        request = self.ledger.ask("Q-001", "错误输出到哪里？", self.field)["request"]
        self.ledger.answer(request["id"], "stderr")
        second = self.ledger.ask("Q-002", "错误应该写到标准错误还是标准输出？", self.field)
        self.assertEqual("resolved", second["status"])
        self.assertEqual("stderr", second["decision"]["value"])
        self.assertEqual(1, len(self.ledger.data["decisions"]))

    def test_unknown_field_pauses_with_request_id(self):
        result = self.ledger.ask("Q-001", "错误输出到哪里？", self.field)
        self.assertEqual("pending", result["status"])
        self.assertEqual("REQ-0001", result["request"]["id"])
        self.assertEqual(1, self.ledger.state()["checkpoint"]["pending"])

    def test_duplicate_answer_is_idempotent_and_conflict_is_rejected(self):
        request = self.ledger.ask("Q-001", "错误输出到哪里？", self.field)["request"]
        first = self.ledger.answer(request["id"], "stderr")
        second = self.ledger.answer(request["id"], "stderr")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(1, len(self.ledger.data["decisions"]))
        with self.assertRaises(DecisionError) as failure:
            self.ledger.answer(request["id"], "stdout")
        self.assertEqual("CONFLICT", failure.exception.code)

    def test_restart_keeps_pending_and_resolved_answers(self):
        request = self.ledger.ask("Q-001", "错误输出到哪里？", self.field)["request"]
        reopened = DecisionLedger.load(self.path)
        self.assertEqual(["REQ-0001"], [item["id"] for item in reopened.pending()])
        reopened.answer(request["id"], "stderr")
        third = DecisionLedger.load(self.path)
        self.assertEqual([], third.pending())
        self.assertEqual("stderr", third.decision_for(self.field.key)["value"])

    def test_bad_format_only_fails_the_current_request(self):
        first = self.ledger.ask("Q-001", "错误输出到哪里？", self.field)["request"]
        other = DecisionField("error.text", "string")
        second = self.ledger.ask("Q-002", "错误文案是什么？", other)["request"]
        with self.assertRaises(DecisionError) as failure:
            self.ledger.answer(first["id"], "somewhere")
        self.assertEqual("INVALID_VALUE", failure.exception.code)
        self.assertEqual(["REQ-0001", "REQ-0002"],
                         [item["id"] for item in self.ledger.pending()])
        self.ledger.answer(first["id"], "stderr")
        self.ledger.answer(second["id"], "error: invalid expression")
        self.assertEqual([], self.ledger.pending())

    def test_fields_are_separated_by_key_not_text_equivalence(self):
        out = self.ledger.ask("Q-001", "输出到哪里？", DecisionField("output.stdout"))
        err = self.ledger.ask("Q-002", "错误输出到哪里？", DecisionField("output.stderr"))
        self.assertEqual("pending", out["status"])
        self.assertEqual("pending", err["status"])
        self.assertNotEqual(out["request"]["id"], err["request"]["id"])
        self.ledger.answer(out["request"]["id"], "stdout")
        self.assertIsNone(self.ledger.decision_for("output.stderr"))

    def test_bad_value_keeps_request_pending_and_recoverable(self):
        request = self.ledger.ask("Q-001", "错误输出到哪里？", self.field)["request"]
        with self.assertRaises(DecisionError):
            self.ledger.answer(request["id"], "stdout-and-stderr")
        self.assertEqual("pending", self.ledger.data["requests"][request["id"]]["status"])
        self.ledger.answer(request["id"], "stderr")
        self.assertEqual("resolved", self.ledger.data["requests"][request["id"]]["status"])


if __name__ == "__main__":
    unittest.main()
