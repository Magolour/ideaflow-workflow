"""初稿缺交付契约定向补全、范围判定与需求矛盾转交门禁。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.baseline import Baseline, normalize_revision_output
from ideaflow.pipeline import run
from ideaflow.roles import role_card

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _hybrid(transport):
    return LLMAgent(api_key="fixture", model="stub", transport=transport, retries=0)


class DeliveryContractPatchTest(unittest.TestCase):
    def setUp(self):
        fixture = json.loads((FIXTURES / "qwen_draft_missing_contract.json")
                             .read_text(encoding="utf-8"))
        self.raw_draft = fixture["raw_draft"]
        self.contract = fixture["delivery_contract"]

    def _transport(self, baseline_replies, calls, mock):
        replies = list(baseline_replies)

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            calls.append((stage, role_id, context))
            if stage == "baseline":
                reply = replies.pop(0) if len(replies) > 1 else replies[0]
                return reply(context), {}
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}
        return transport

    def test_missing_delivery_contract_is_patched_without_rewriting_draft(self):
        mock = MockAgent()
        calls = []
        patch_contexts = []

        def first(_context):
            return json.dumps(self.raw_draft, ensure_ascii=False)

        def patch(context):
            patch_contexts.append(json.loads(json.dumps(context, ensure_ascii=False)))
            return json.dumps({"patch": {"product.delivery_contract": self.contract}},
                              ensure_ascii=False)

        with tempfile.TemporaryDirectory() as folder:
            result = run("我想做一个web形式的四则运算器", out_dir=folder,
                         agent=_hybrid(self._transport([first, patch], calls, mock)),
                         max_rounds=2)
            attempts = json.loads((Path(result.out_dir) / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertTrue(patch_contexts)
        ctx = patch_contexts[0]
        self.assertEqual(ctx.get("repair_task"), "delivery_contract_patch")
        self.assertEqual(ctx.get("patch_targets"), ["product.delivery_contract"])
        self.assertNotIn("original_draft", ctx)
        self.assertNotIn("previous_parse_result", ctx)
        serialized = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn('"raw_output"', serialized)
        self.assertIn("file", (ctx.get("legal_values") or {}).get("launch", []))
        self.assertIn("http", (ctx.get("legal_values") or {}).get("launch", []))
        example = ctx.get("patch_example") or {}
        self.assertIn("product.delivery_contract", example.get("patch") or {})
        self.assertEqual(result.report["status"], "published")
        valid = next(row for row in attempts if row.get("status") == "valid")
        self.assertEqual(valid["patch_output"], {"patch": {
            "product.delivery_contract": self.contract}})
        parsed = valid["parsed_json"]
        self.assertEqual(parsed["product"]["delivery_contract"], self.contract)
        self.assertNotIn("actions", parsed)
        self.assertNotIn("baseline_id", parsed)
        self.assertIn("normalized_baseline", valid)
        self.assertTrue(valid["normalized_baseline"]["requirements"])
        baseline_calls = [row for row in calls if row[0] == "baseline"]
        self.assertEqual(len(baseline_calls), 2)

    def test_unauthorized_patch_keys_are_rejected_and_original_draft_preserved(self):
        mock = MockAgent()
        calls = []

        def first(_context):
            return json.dumps(self.raw_draft, ensure_ascii=False)

        def bad_patch(_context):
            return json.dumps({"patch": {
                "product.delivery_contract": self.contract,
                "requirements": [],
            }}, ensure_ascii=False)

        def good_patch(context):
            return json.dumps({"patch": {"product.delivery_contract": self.contract}},
                              ensure_ascii=False)

        with tempfile.TemporaryDirectory() as folder:
            result = run("我想做一个web形式的四则运算器", out_dir=folder,
                         agent=_hybrid(self._transport([first, bad_patch, good_patch],
                                                       calls, mock)),
                         max_rounds=2)
            attempts = json.loads((Path(result.out_dir) / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        rejected = attempts[1]
        self.assertIn(rejected.get("code"), {"UNAUTHORIZED_PATCH", "PATCH_ENVELOPE_INVALID"})
        self.assertEqual(rejected.get("status"), "patch_rejected")
        self.assertEqual(rejected.get("original_raw_output"), self.raw_draft)
        self.assertIsNone(rejected.get("merged_json"))
        self.assertEqual(result.report["status"], "published")

    def test_parent_type_error_is_reported_precisely_without_entering_review(self):
        mock = MockAgent()
        calls = []
        broken_parent = json.loads(json.dumps(self.raw_draft, ensure_ascii=False))
        broken_parent["product"] = ["not-an-object"]

        def first(_context):
            return json.dumps(broken_parent, ensure_ascii=False)

        def patch(_context):
            return json.dumps({"patch": {"product.delivery_contract": self.contract}},
                              ensure_ascii=False)

        with tempfile.TemporaryDirectory() as folder:
            result = run("我想做一个web形式的四则运算器", out_dir=folder,
                         agent=_hybrid(self._transport([first, patch], calls, mock)),
                         max_rounds=2)
            attempts = json.loads((Path(result.out_dir) / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(result.report["status"], "stopped")
        self.assertTrue(any(row.get("code") == "PATCH_PARENT_INVALID" for row in attempts))
        self.assertFalse(any(row[0] == "critique" for row in calls))

    def test_existing_invalid_delivery_contract_enters_field_repair_not_patch(self):
        mock = MockAgent()
        calls = []
        raw_bad = json.loads(json.dumps(self.raw_draft, ensure_ascii=False))
        bad_contract = json.loads(json.dumps(self.contract, ensure_ascii=False))
        bad_contract["delivery"] = "single_file"
        bad_contract["required_artifacts"] = ["index.html", "style.css"]
        raw_bad["product"]["delivery_contract"] = bad_contract
        raw_good = json.loads(json.dumps(self.raw_draft, ensure_ascii=False))
        good_contract = json.loads(json.dumps(self.contract, ensure_ascii=False))
        good_contract["delivery"] = "single_file"
        good_contract["required_artifacts"] = ["index.html"]
        raw_good["product"]["delivery_contract"] = good_contract
        repair_contexts = []

        def first(_context):
            return json.dumps(raw_bad, ensure_ascii=False)

        def repair(context):
            repair_contexts.append(json.loads(json.dumps(context, ensure_ascii=False)))
            return json.dumps(raw_good, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as folder:
            result = run("我想做一个web形式的四则运算器", out_dir=folder,
                         agent=_hybrid(self._transport([first, repair], calls, mock)),
                         max_rounds=2)
            attempts = json.loads((Path(result.out_dir) / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(attempts[0]["code"], "DELIVERY_CONFLICT")
        self.assertEqual(attempts[0]["mode"], "repair")
        self.assertTrue(repair_contexts)
        self.assertNotEqual(repair_contexts[0].get("repair_task"), "delivery_contract_patch")
        self.assertFalse(any(row.get("code") == "PATCH_TARGET_EXISTS" for row in attempts))

    def test_invalid_patched_contract_keeps_concrete_normalization_error(self):
        mock = MockAgent()
        calls = []

        def first(_context):
            return json.dumps(self.raw_draft, ensure_ascii=False)

        def bad_contract(_context):
            return json.dumps({"patch": {"product.delivery_contract": {
                "app_type": "web"}}}, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as folder:
            result = run("我想做一个web形式的四则运算器", out_dir=folder,
                         agent=_hybrid(self._transport([first, bad_contract], calls, mock)),
                         max_rounds=2)
            attempts = json.loads((Path(result.out_dir) / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(result.report["status"], "stopped")
        failure = next(row for row in attempts if row.get("code") == "MISSING_DELIVERY_FIELD")
        self.assertEqual(failure["status"], "invalid")
        self.assertEqual(failure["mode"], "delivery_patch")
        self.assertEqual(failure["field_path"], "product.delivery_contract.interaction")
        self.assertEqual(failure["original_raw_output"], self.raw_draft)
        self.assertIsNotNone(failure.get("patch_output"))
        self.assertIsNone(failure.get("normalized_baseline"))
        self.assertFalse(any(row.get("code") == "REPAIR_SCOPE_VIOLATION" for row in attempts))


class HandedOffConflictGateTest(unittest.TestCase):
    def _baseline(self):
        payload = json.loads((FIXTURES / "rerun2_contradiction_baseline.json")
                             .read_text(encoding="utf-8"))
        return Baseline.from_json(payload)

    def test_published_baseline_with_active_conflicting_assumption_fails_gate(self):
        baseline = self._baseline()
        gate = baseline.evaluate_gate()
        self.assertFalse(gate["passed"])
        failed = {row["key"]: row["detail"] for row in gate["checks"] if not row["passed"]}
        self.assertIn("contradictory_behaviors", failed)
        self.assertIn("ASM-024", failed["contradictory_behaviors"])
        self.assertIn("handoff_ready", failed)
        self.assertIn("ISS-005", failed["handoff_ready"])

    def test_superseding_assumption_removes_conflict_but_keeps_history(self):
        baseline = self._baseline()
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-02", field_name="general",
            kind="defect", text="旧假设 ASM-024 与 output_rules 冲突",
            consequence="产品口径矛盾", suggestion="标记 ASM-024 被 output_rules 取代",
            severity="blocking", blocking=True)[0]
        context = {"issue_ids": [issue["id"]],
                   "requirement_ids": [row["id"] for row in baseline.requirements],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json(),
                   "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-02",
            "assumption_updates": [{
                "action": "remove", "id": "ASM-024",
                "replaced_by": "decision_table.output_rules",
                "reason": "已被精确四舍五入口径取代"}],
            "reason": "替代旧假设", "policy": "default",
        }]}, context=context)["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        old = next(row for row in baseline.assumptions if row["id"] == "ASM-024")
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], "decision_table.output_rules")
        self.assertEqual(old["superseded_version"], baseline.version)
        self.assertTrue(old.get("text"))
        self.assertNotIn("ASM-024", [row["id"] for row in baseline.effective_assumptions()])
        snapshot = baseline.to_snapshot(baseline.idea)
        self.assertNotIn("ASM-024", [row["id"] for row in snapshot.product["assumptions"]])
        self.assertTrue(any(row.get("id") == "ASM-024" and row.get("outcome") == "superseded"
                            for row in snapshot.product.get("history_suggestions") or []))
        baseline.sync_behavior_candidates()
        gate = baseline.evaluate_gate()
        failed = {row["key"]: row["detail"] for row in gate["checks"] if not row["passed"]}
        self.assertNotIn("contradictory_behaviors", failed)
        # 旧转交任务仍缺当前规则的唯一预期依据时，handoff_ready 可以继续阻断；
        # 但不能再把已失效的 ASM-024 当作当前冲突理由。
        if "handoff_ready" in failed:
            self.assertNotIn("ASM-024", failed["handoff_ready"])


if __name__ == "__main__":
    unittest.main()
