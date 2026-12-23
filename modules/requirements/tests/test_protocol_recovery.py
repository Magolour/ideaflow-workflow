"""协议聚合、引用派生、验收语义保护、计数与检查点恢复回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import STAGE_HINTS, LLMAgent
from ideaflow.baseline import (
    Baseline, acceptance_semantics, is_valid_acceptance,
    normalize_review_output, normalize_revision_output, target_catalog,
)
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.pipeline import role_repair_context, save_checkpoint
from ideaflow.resume import resume_final_gate


def _draft():
    return {
        "product": {"goal": "做一个网页小游戏", "platform": ["浏览器"]},
        "decision_table": {"output_rules": "按状态显示", "error_handling": "明确提示"},
        "requirements": [{"id": "R-01", "text": "方向键控制", "rules": ["按键不滚动"],
                          "acceptance": ["按方向键时页面不滚动"]}],
        "assumptions": [{"id": "ASM-001", "text": "只支持键盘", "verify_by": "检查"}],
        "decisions": [{"id": "BDEC-001", "scope": "s", "choice": "c",
                       "reason": "r", "policy": "default"}],
        "issues": [], "revisions": [],
    }


def _issue(**overrides):
    row = {
        "requirement_id": "R-01", "field": "rules", "kind": "defect",
        "category": "requirement_defect", "text": "规则缺失",
        "consequence": "页面滚动会打断操作", "suggestion": "补充规则",
        "target_refs": ["R-01.rules"], "requirement_refs": ["R-01"],
        "counterexample": "按方向键时页面滚动", "severity": "major",
    }
    row.update(overrides)
    return row


class ReferenceDerivationTest(unittest.TestCase):
    def test_target_paths_derive_requirement_and_record_normalization(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": _draft()}
        normalized = normalize_review_output(
            {"role": "ba", "issues": [_issue(
                requirement_id="product.goal",
                requirement_refs=["R-01.rules"],
                target_refs=["R-01.rules"],
            )]}, role_id="ba", context=context)
        issue = normalized["issues"][0]
        self.assertEqual(issue["requirement_id"], "product")
        self.assertEqual(issue["requirement_refs"], ["R-01"])
        self.assertEqual(issue["target_refs"], ["R-01.rules"])
        self.assertEqual(issue["ref_normalizations"][0]["field"], "requirement_id")
        self.assertTrue(any(row["from"] == "R-01.rules" and row["to"] == "R-01"
                            for row in issue["ref_normalizations"]))
        self.assertIn("R-01.rules", target_catalog(context))
        self.assertEqual(target_catalog(context)["product.goal"]["requirement_id"], "product")

    def test_unknown_or_ambiguous_reference_is_not_deleted_or_fallback(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": _draft()}
        for bad in ("CLM-999", "decision_table", "R-02.rules", "product.goal"):
            with self.subTest(bad=bad):
                kwargs = {"requirement_id": bad} if bad == "product.goal" else {"requirement_refs": [bad]}
                if bad == "product.goal":
                    # product.goal can be derived only from target path; valid as requirement_id.
                    normalized = normalize_review_output(
                        {"role": "ba", "issues": [_issue(requirement_id="product.goal")]},
                        role_id="ba", context=context)
                    self.assertEqual(normalized["issues"][0]["requirement_id"], "product")
                    continue
                with self.assertRaises(ContractError):
                    normalize_review_output({"role": "ba", "issues": [_issue(**kwargs)]},
                                            role_id="ba", context=context)

    def test_multiple_field_errors_are_aggregated_once(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": _draft()}
        raw = {"role": "ba", "issues": [
            _issue(requirement_refs=["R-99.rules"], consequence=""),
            _issue(requirement_id="product.unknown.field", counterexample="",
                   evidence_refs=[]),
        ]}
        with self.assertRaises(ContractError) as caught:
            normalize_review_output(raw, role_id="ba", context=context)
        errors = caught.exception.errors
        paths = {row.get("field_path") for row in errors}
        self.assertIn("issues[0].consequence", paths)
        self.assertIn("issues[0].requirement_refs[0]", paths)
        self.assertIn("issues[1].requirement_id", paths)
        repair, detail = role_repair_context(context, caught.exception,
                                             stage="critique", source_version=1)
        self.assertGreaterEqual(len(repair["validation_errors"]), 3)
        self.assertIn("issues[0].consequence", repair["authorized_paths"])
        self.assertIn("issues[1].requirement_id", repair["authorized_paths"])
        self.assertIn("allowed_references", repair)
        self.assertIn("目标目录", repair["repair_error"])
        self.assertEqual(detail.get("errors"), repair["validation_errors"])

    def test_empty_consequence_is_rejected_not_auto_filled(self):
        context = {"requirement_ids": ["R-01"], "requirement_draft": _draft()}
        with self.assertRaises(ContractError) as caught:
            normalize_review_output(
                {"role": "ba", "issues": [_issue(consequence="", impact="")]},
                role_id="ba", context=context)
        paths = [str(row.get("field_path")) for row in caught.exception.errors]
        self.assertTrue(any("consequence" in path for path in paths), caught.exception.errors)


class AcceptanceAndMappingTest(unittest.TestCase):
    def test_snake_direction_key_acceptance_is_not_keyword_failed(self):
        self.assertTrue(is_valid_acceptance("按方向键时页面不滚动"))
        semantics = acceptance_semantics("按方向键时页面不滚动")
        self.assertEqual(semantics["status"], "valid")
        self.assertEqual(semantics["action"], "按方向键")
        self.assertEqual(semantics["expected"], "页面不滚动")
        self.assertFalse(is_valid_acceptance("体验要尽快达到预期"))

    def _baseline(self, acceptance):
        from ideaflow.baseline import normalize_requirement
        requirement = normalize_requirement({
            "id": "R-03", "text": "方向键控制与边界", "name": "方向键",
            "priority": "must", "actors": ["玩家"], "trigger": "按方向键",
            "normal_flow": ["按方向键移动"], "exceptions": ["撞墙结束"],
            "rules": ["按键不滚动"], "acceptance": list(acceptance),
            "sources": ["idea"],
        }, req_id="R-03", index=0)
        baseline = Baseline(idea="做一个贪吃蛇", product={"goal": "小游戏"},
                            requirements=[requirement])
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-03",
            field_name="acceptance", kind="acceptance",
            text="补充验收说明", consequence="验收不明确",
            suggestion="补充判定说明", severity="blocking", blocking=True,
            extra={"target_refs": ["R-03.acceptance"],
                   "requirement_refs": ["R-03"]})[0]
        return baseline, issue

    def _apply(self, baseline, issue, payload):
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-03"],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json(),
                   "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        row = {"issue_id": issue["id"], "action": "accept",
               "requirement_id": "R-03", "reason": "补充说明",
               "policy": "default", **payload}
        rows = normalize_revision_output({"revisions": [row]}, context=context)["revisions"]
        return baseline.apply_revisions(rows, round_no=1)

    def test_appending_explanation_without_behavior_change_is_allowed(self):
        old = ["按方向键时页面不滚动",
               "驱动蛇向右撞右边界 → 立即结束、停止移动并显示结束提示"]
        baseline, issue = self._baseline(old)
        new = [
            "按方向键时页面不滚动（判定：keydown调用preventDefault，页面scrollY步进前后不变）",
            "驱动蛇向右撞右边界 → 立即结束、停止移动并显示结束提示（判定：蛇头在第20列时状态置为结束并显示游戏结束）",
        ]
        result = self._apply(baseline, issue, {"changes": {"acceptance": new}})
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.requirement("R-03")["acceptance"], new)

    def test_changed_expected_requires_review_and_removed_path_is_blocked(self):
        baseline, issue = self._baseline(["按方向键时页面不滚动"])
        result = self._apply(baseline, issue, {
            "changes": {"acceptance": ["按方向键时页面可以滚动"]}})
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        stored = baseline.issue(issue["id"])
        self.assertEqual(stored["status"], "pending_verification")
        self.assertTrue(stored["guidance"]["acceptance_review_required"])
        baseline2, issue2 = self._baseline([
            "驱动蛇向右撞右边界 → 立即结束、停止移动并显示结束提示",
            "按方向键时页面不滚动",
        ])
        result2 = self._apply(baseline2, issue2, {
            "changes": {"acceptance": ["驱动蛇向右撞右边界 → 立即结束、停止移动并显示结束提示"]}})
        self.assertEqual(result2["applied"], [])
        self.assertEqual(result2["rejected"][0]["code"], "ACCEPTANCE_COVERAGE_LOST")

    def test_acceptance_mapping_prompt_example_is_accepted_by_validator(self):
        self.assertIn('"acceptance_mapping"', STAGE_HINTS["revise_draft"])
        self.assertIn('"from":"ACC-R-03-01"', STAGE_HINTS["revise_draft"])
        baseline, issue = self._baseline(["按方向键时页面不滚动"])
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-03"],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json(),
                   "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        raw = {"baseline_version": baseline.version, "baseline_hash": baseline.hash,
               "revisions": [{
                   "issue_id": issue["id"], "action": "accept",
                   "requirement_id": "R-03",
                   "target_refs": ["R-03.acceptance"], "requirement_refs": ["R-03"],
                   "changes": {"acceptance": [
                       "按方向键时页面不滚动（判定：页面scrollY步进前后不变）"]},
                   "acceptance_mapping": [{
                       "from": "ACC-R-03-01",
                       "to": "按方向键时页面不滚动（判定：页面scrollY步进前后不变）",
                       "reason": "仅补充判定说明，动作与预期不变",
                   }],
                   "proposed_resolution": "保留原验收并补充判定说明",
                   "verification": "按键后页面滚动位置不变",
                   "reason": "补充说明", "policy": "default",
               }]}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        self.assertEqual(rows[0]["acceptance_mapping"][0]["from"], "ACC-R-03-01")
        self.assertEqual(rows[0]["acceptance_mapping"][0]["reason"], "仅补充判定说明，动作与预期不变")


class RecoveryTaskAndCountingTest(unittest.TestCase):
    def _checkpoint(self, target):
        from ideaflow.baseline import normalize_requirement
        requirement = normalize_requirement({
            "id": "R-01", "text": "方向键控制", "name": "方向键",
            "priority": "must", "actors": ["玩家"], "trigger": "按方向键",
            "normal_flow": ["按方向键移动"], "exceptions": ["撞墙结束"],
            "rules": ["按键不滚动"], "acceptance": ["按方向键时页面不滚动"],
            "sources": ["idea"],
        }, req_id="R-01", index=0)
        baseline = Baseline(idea="方向键控制", product={
            "goal": "方向键控制", "target_users": ["玩家"], "scenarios": ["游玩"],
            "platform": ["浏览器"], "non_goals": [],
        }, requirements=[requirement])
        baseline.add_reviews_for_all(round_no=1)
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01",
            field_name="acceptance", kind="acceptance",
            text="缺少可判定的验收条件", consequence="无法判定",
            suggestion="补充可观察判定", severity="blocking", blocking=True,
            extra={"target_refs": ["R-01.acceptance"],
                   "requirement_refs": ["R-01"]})[0]
        baseline.stop_reason = "round_limit"
        baseline.status = "stopped"
        baseline.budget.update({
            "review_rounds": 1, "revision_calls": 27, "local_recovery_calls": 2,
            "total_calls": 22, "cache_hits": 24,
            "calls_by_stage": {"clarify": 1, "diverge": 6, "baseline": 4,
                               "critique": 8, "revise_draft": 3},
            "limit": 6, "exhausted": False,
            "cumulative_active_seconds": 261.4, "persisted_active_seconds": 261.4,
        })
        board = Blackboard("方向键控制", [])
        board.baseline = baseline.to_json()
        events = EventLog()
        path = save_checkpoint(target, board, events, idea="方向键控制",
                               constraints=[], answers={}, options=[], max_rounds=2,
                               threshold=0.7, created_at="2026-12-20T00:00:00+08:00",
                               agent_name="test", warnings=[])
        return baseline, issue, path

    def test_recovery_reevaluates_old_false_positive_without_spinning(self):
        from ideaflow.agents import MockAgent

        class CountingAgent(MockAgent):
            def __init__(self):
                self.calls = []

            def respond(self, stage, role, context):
                self.calls.append((stage, role.id))
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            target.mkdir()
            baseline, issue, checkpoint = self._checkpoint(target)
            agent = CountingAgent()
            result = resume_final_gate(checkpoint, agent=agent)
            published = result.board.baseline
            self.assertEqual(published["status"], "published")
            self.assertEqual(agent.calls, [])
            recovery = published["budget"]["recovery"]
            self.assertEqual(recovery["recovery_task"], "rule_reevaluation")
            self.assertTrue(recovery["executed"])
            self.assertEqual(recovery["rule_reevaluated_issues"], [issue["id"]])
            self.assertEqual(published["budget"]["total_calls"], 22)
            self.assertEqual(published["budget"]["revision_calls"], 3)
            self.assertEqual(published["budget"]["legacy_counters"]["revision_calls"], 27)
            resolved = next(row for row in published["issues"] if row["id"] == issue["id"])
            self.assertEqual(resolved["status"], "resolved")
            self.assertEqual(resolved["resolution"]["verified_by"], "rule_reevaluation")

            # 再次从同一检查点恢复不会空转消耗调用或业务轮次。
            second_agent = CountingAgent()
            again = resume_final_gate(checkpoint, agent=second_agent)
            again_budget = again.board.baseline["budget"]
            self.assertEqual(second_agent.calls, [])
            self.assertEqual(again_budget["total_calls"], 22)
            self.assertEqual(again_budget["revision_calls"], 3)
            self.assertEqual(again_budget["review_rounds"], 1)


if __name__ == "__main__":
    unittest.main()
