"""输出协议失败不得被转换成业务需求未解决，且修复请求必须携带原输出与字段错误。"""

from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.baseline import normalize_review_output, normalize_verify_output
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run
from ideaflow.roles import role_card


def _hybrid(transport):
    return LLMAgent(api_key="fixture", model="stub", transport=transport, retries=0)


class ReviewOutputRepairTest(unittest.TestCase):
    def test_invalid_reference_repair_carries_raw_and_field_error_without_recalling_other_roles(self):
        mock = MockAgent()
        bad = json.dumps({
            "role": "ba",
            "issues": [{
                "requirement_id": "R-01", "field": "rules", "kind": "defect",
                "category": "requirement_defect", "text": "输出规则缺失",
                "consequence": "验收不清", "suggestion": "补充规则",
                "target_refs": ["R-01.output_rules"], "requirement_refs": ["R-01"],
                "counterexample": "输入为空时没有输出规则", "severity": "major",
            }],
        }, ensure_ascii=False)
        calls: list[tuple[str, str, dict]] = []
        captured: dict = {}

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            calls.append((stage, role_id, context))
            if stage == "critique" and role_id == "ba" and context.get("requirement_draft") \
                    and not context.get("review_task"):
                ba_calls = [row for row in calls if row[0] == "critique" and row[1] == "ba"
                            and row[2].get("requirement_draft")
                            and not row[2].get("review_task")]
                if len(ba_calls) == 1:
                    return bad, {}
                if "previous_raw_output" in context:
                    captured["counts"] = Counter(row[1] for row in calls
                                                 if row[0] == "critique"
                                                 and row[2].get("requirement_draft")
                                                 and not row[2].get("review_task"))
                    captured["context"] = context
                return json.dumps({"role": "ba", "issues": []}, ensure_ascii=False), {}
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=_hybrid(transport), max_rounds=3)
        self.assertTrue(result.report.get("status") in {"published", "stopped"})
        context = captured.get("context") or {}
        self.assertEqual(context.get("previous_raw_output"), bad)
        self.assertIsInstance(context.get("previous_parse_result"), dict)
        detail = context.get("validation_error") or {}
        self.assertEqual(detail.get("code"), "UNKNOWN_TARGET_REF")
        self.assertEqual(detail.get("field_path"), "issues[0].target_refs[0]")
        self.assertEqual(context.get("error_field_path"), "issues[0].target_refs[0]")
        self.assertIn("allowed_references", context)
        counts = captured["counts"]
        self.assertEqual(counts["ba"], 2)
        for role_id in ("user", "tech", "innovation", "risk", "skeptic"):
            self.assertEqual(counts[role_id], 1, role_id)


class VerifyOutputProtocolTest(unittest.TestCase):
    def test_invalid_verify_output_keeps_pending_without_business_attempt(self):
        mock = MockAgent()
        verify_contexts: list[dict] = []
        bad = '{"role":"ba","checks":[{"issue_id":"ISS-999","verified":false,"note":"假"}]}'

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            if stage == "verify_fix":
                verify_contexts.append(context)
                return bad, {}
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=_hybrid(transport), max_rounds=3)
        baseline = result.board.baseline
        self.assertEqual(len(verify_contexts), 2)
        self.assertEqual(verify_contexts[1].get("previous_raw_output"), bad)
        self.assertEqual((verify_contexts[1].get("validation_error") or {}).get("code"),
                         "UNKNOWN_ISSUE")
        self.assertIsInstance(verify_contexts[1].get("previous_parse_result"), dict)
        pending = [row for row in baseline["issues"]
                   if row.get("status") == "pending_verification"]
        self.assertTrue(pending)
        self.assertTrue(all(int(row.get("fix_attempts") or 0) == 0 for row in pending))
        self.assertTrue(all(row.get("last_verification") is None for row in pending))
        self.assertEqual(baseline["version"], verify_contexts[0]["baseline_version"])
        self.assertEqual(baseline.get("stop_reason"), "verification_output_blocked")
        blocks = baseline["budget"].get("output_protocol_blocks") or []
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["stage"], "verify_fix")

    def test_valid_failed_verification_counts_business_attempt(self):
        mock = MockAgent()
        verify_contexts: list[dict] = []
        bad = '{"role":"ba","checks":[{"issue_id":"ISS-999","verified":false,"note":"假"}]}'

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            if stage == "verify_fix":
                verify_contexts.append(context)
                if len(verify_contexts) == 1:
                    return bad, {}
                ids = context.get("issue_ids") or []
                return json.dumps({
                    "role": role_id,
                    "baseline_version": context.get("baseline_version"),
                    "baseline_hash": context.get("baseline_hash"),
                    "checks": [{"issue_id": item, "verified": False,
                                "note": "修订未覆盖原反例"} for item in ids],
                }, ensure_ascii=False), {}
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=_hybrid(transport), max_rounds=3)
        baseline = result.board.baseline
        opened = [row for row in baseline["issues"]
                  if row.get("status") == "open" and int(row.get("fix_attempts") or 0) > 0]
        self.assertTrue(opened)
        self.assertTrue(all(int(row["fix_attempts"]) == 1 for row in opened))
        self.assertFalse(baseline["budget"].get("output_protocol_blocks"))


    def test_resume_only_retries_missing_verification_without_revising_requirements(self):
        from ideaflow.resume import resume_final_gate

        mock = MockAgent()
        bad = '{"role":"ba","checks":[{"issue_id":"ISS-999","verified":false,"note":"假"}]}'

        def transport_bad(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            if stage == "verify_fix":
                return bad, {}
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        with tempfile.TemporaryDirectory() as folder:
            failed = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=_hybrid(transport_bad), max_rounds=3)
            checkpoint = Path(failed.out_dir) / "checkpoint.json"
            version_before = failed.board.baseline["version"]
            calls: list[str] = []

            def transport_good(messages, temperature, json_mode):
                payload = json.loads(messages[-1]["content"])
                stage, role_id, context = payload["stage"], payload["role"], payload["context"]
                calls.append(stage)
                if stage == "verify_fix":
                    ids = context.get("issue_ids") or []
                    return json.dumps({
                        "role": role_id,
                        "checks": [{"issue_id": item, "verified": True,
                                    "note": "修订已覆盖原反例"} for item in ids],
                    }, ensure_ascii=False), {}
                return json.dumps(mock.respond(stage, role_card(role_id), context),
                                  ensure_ascii=False), {}

            resumed = resume_final_gate(checkpoint, agent=_hybrid(transport_good))
            baseline = resumed.board.baseline
            self.assertIn("verify_fix", calls)
            self.assertNotIn("revise_draft", calls)
            self.assertEqual(baseline["version"], version_before)
            self.assertFalse([row for row in baseline["issues"]
                              if row.get("status") == "pending_verification"])


class ReferenceProtocolTest(unittest.TestCase):
    def _draft(self):
        return {
            "product": {"goal": "demo", "platform": ["浏览器"]},
            "decision_table": {"output_rules": "明确输出", "error_handling": "明确报错"},
            "requirements": [{"id": "R-01", "text": "demand"}],
            "assumptions": [{"id": "ASM-001", "text": "assume", "verify_by": "check"}],
            "decisions": [{"id": "BDEC-001", "scope": "s", "choice": "c",
                           "reason": "r", "policy": "default"}],
            "issues": [{"id": "ISS-001", "status": "resolved"}],
            "revisions": [{"id": "REV-001"}],
        }

    def _issue(self, **overrides):
        row = {
            "requirement_id": "R-01", "field": "rules", "kind": "defect",
            "category": "requirement_defect", "text": "规则缺失",
            "consequence": "验收不清", "suggestion": "补充",
            "target_refs": ["output_rules"], "requirement_refs": ["R-01"],
            "counterexample": "反例", "severity": "major",
        }
        row.update(overrides)
        return {"role": "ba", "issues": [row]}

    def test_short_refs_are_canonicalized_only_when_unique(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": self._draft()}
        normalized = normalize_review_output(self._issue(), role_id="ba", context=context)
        issue = normalized["issues"][0]
        self.assertEqual(issue["target_refs"], ["decision_table.output_rules"])
        normalized = normalize_review_output(
            self._issue(target_refs=["platform"], requirement_refs=["R-01"]),
            role_id="ba", context=context)
        self.assertEqual(normalized["issues"][0]["target_refs"], ["product.platform"])

    def test_process_refs_allowed_as_evidence_but_not_targets_or_requirement_refs(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": self._draft()}
        normalized = normalize_review_output(
            self._issue(evidence_refs=["ISS-001", "REV-001", "ASM-001"]),
            role_id="ba", context=context)
        self.assertEqual(normalized["issues"][0]["evidence_refs"],
                         ["ISS-001", "REV-001", "ASM-001"])
        with self.assertRaises(ContractError):
            normalize_review_output(self._issue(target_refs=["ISS-001"]),
                                    role_id="ba", context=context)
        with self.assertRaises(ContractError):
            normalize_review_output(self._issue(requirement_refs=["ASM-001"]),
                                    role_id="ba", context=context)

    def test_unknown_ids_are_rejected_without_fallback_to_first_requirement(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": self._draft()}
        with self.assertRaises(ContractError) as ctx:
            normalize_review_output(self._issue(requirement_id="CLM-999"),
                                    role_id="ba", context=context)
        self.assertEqual(ctx.exception.code, "UNKNOWN_REQUIREMENT")

    def test_residual_issue_reuses_root_attempt_budget_across_new_id(self):
        from ideaflow.baseline import mock_baseline_output, normalize_baseline_output

        baseline = normalize_baseline_output(
            mock_baseline_output("做一个校园二手书交易小程序", []),
            idea="做一个校园二手书交易小程序", constraints=[])
        context = {"requirement_ids": ["R-01"], "requirement_draft": baseline.to_agent_json()}
        first = normalize_review_output(self._issue(
            text="价格舍入规则不清", counterexample="3.5 显示 3.5 还是 4"),
            role_id="ba", context=context)
        added = baseline.add_reviews("ba", first["issues"], round_no=1)
        root = added[0]
        root["status"] = "resolved"
        root["fix_attempts"] = 2
        root["failed_fixes"] = [{"attempt": 1}, {"attempt": 2}]
        baseline.version += 1
        second = normalize_review_output(self._issue(
            text="同一舍入规则仍有边界反例", counterexample="2.5 仍为 2.5",
            origin="residual"), role_id="ba", context=context)
        added = baseline.add_reviews("ba", second["issues"], round_no=2)
        residual = added[0]
        self.assertNotEqual(residual["id"], root["id"])
        self.assertEqual(residual.get("origin"), "residual")
        self.assertEqual(residual.get("root_issue_id"), root["id"])
        self.assertEqual(residual["fix_attempts"], 2)

    def test_verify_fix_only_accepts_assigned_issue_ids(self):
        context = {"issue_ids": ["ISS-001", "ISS-002"]}
        with self.assertRaises(ContractError) as ctx:
            normalize_verify_output(
                {"role": "ba", "checks": [{"issue_id": "ISS-999",
                                           "verified": False, "note": "x"}]},
                role_id="ba", context=context)
        self.assertEqual(ctx.exception.code, "UNKNOWN_ISSUE")
        with self.assertRaises(ContractError) as ctx:
            normalize_verify_output(
                {"role": "ba", "checks": [{"issue_id": "ISS-001", "verified": False}]},
                role_id="ba", context=context)
        self.assertEqual(ctx.exception.code, "INVALID_FIELD")


if __name__ == "__main__":
    unittest.main()

