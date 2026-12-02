import json
import unittest
from copy import deepcopy

from test_api_gaps import ROOT
from spec_gate import SpecGateError, validate_spec_review


class SpecGateReasonTest(unittest.TestCase):
    """门禁失败要指明是哪一处绑定对不上，前端据此告诉用户改了什么。"""

    def setUp(self):
        self.spec = json.loads(
            (ROOT / "contracts" / "examples" / "spec.normal.json").read_text(encoding="utf-8"))

    def reason(self, spec):
        with self.assertRaises(SpecGateError) as raised:
            validate_spec_review(spec)
        return raised.exception.details.get("reason")

    def test_clean_spec_passes(self):
        validate_spec_review(self.spec)

    def test_edited_body_reports_hash_and_both_hashes(self):
        edited = deepcopy(self.spec)
        edited["modules"][0]["name"] = "修改后的模块"
        with self.assertRaises(SpecGateError) as raised:
            validate_spec_review(edited)
        details = raised.exception.details
        self.assertEqual(details["reason"], "body_hash")
        self.assertNotEqual(details["computed_hash"], details["expected"]["hash"])

    def test_snapshot_review_mismatch_names_the_snapshot(self):
        snapshot = deepcopy(self.spec)
        snapshot["review"]["snapshot_ref"]["hash"] = "b" * 64
        self.assertEqual(self.reason(snapshot), "review_snapshot_ref")

    def test_audit_hash_mismatch_is_separate_from_body(self):
        audit = deepcopy(self.spec)
        audit["review"]["audit"]["checks"] = {}
        self.assertEqual(self.reason(audit), "audit_hash")


if __name__ == "__main__":
    unittest.main()
