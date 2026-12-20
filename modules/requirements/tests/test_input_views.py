"""任务视图压缩输入、协议错误一次汇总和统一输出预算回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import (LLMAgent, MockAgent, _compact_model_context,
                             allowed_reference_prompt, output_budget_prompt)
from ideaflow.baseline import (Baseline, allowed_references, mock_baseline_output,
                               normalize_baseline_output, normalize_review_output,
                               normalize_verify_output)
from ideaflow.contracts import ContractError
from ideaflow.pipeline import role_repair_context, run
from ideaflow.resume import resume_final_gate
from ideaflow.roles import role_card, role_doc


def _baseline():
    raw = mock_baseline_output("做一个校园二手书交易小程序，支持发布与搜索")
    return normalize_baseline_output(
        raw, idea="做一个校园二手书交易小程序，支持发布与搜索", constraints=[])


class InputTaskViewTest(unittest.TestCase):
    def test_review_and_revision_views_drop_full_history_but_keep_effective_content(self):
        baseline = _baseline()
        closed_marker = "很久以前已关闭问题的超长历史解释：" + "重复说明" * 200
        baseline.issues.append({
            "id": "ISS-900", "role": "ba", "round": 1, "requirement_id": "R-01",
            "field": "rules", "text": closed_marker, "status": "resolved",
            "resolution": {"note": closed_marker}, "failed_fixes": [closed_marker],
        })
        baseline.reviews.append({
            "role": "ba", "baseline_version": 1, "baseline_hash": baseline.hash,
            "reviewed_at": "2026-01-01T00:00:00", "issues": [closed_marker],
        })
        baseline.revisions.append({
            "id": "REV-900", "issue_id": "ISS-900", "requirement_id": "R-01",
            "action": "accept", "changed_fields": ["rules"], "reason": closed_marker,
            "before": closed_marker, "after": closed_marker,
        })
        baseline.budget["huge_history"] = closed_marker

        view = baseline.task_view_draft()
        serialized = json.dumps(view, ensure_ascii=False)
        self.assertNotIn(closed_marker, serialized)
        self.assertNotIn("budget", view)
        self.assertNotIn("reviews", view)
        self.assertTrue(view["requirements"][0]["text"])
        self.assertIn("acceptance", view["requirements"][0])
        self.assertIn("delivery_contract", view["product"])
        self.assertEqual(view["version"], baseline.version)
        self.assertEqual(view["hash"], baseline.hash)
        self.assertEqual(view["revisions"], [{"id": "REV-900"}])
        self.assertEqual([row["id"] for row in view["issues"]][-1], "ISS-900")

        full_size = len(json.dumps(baseline.to_agent_json(), ensure_ascii=False))
        self.assertLess(len(serialized), full_size)

    def test_verification_view_only_contains_assigned_issue_and_readonly_ids(self):
        baseline = _baseline()
        baseline.issues = [
            {"id": "ISS-001", "role": "ba", "requirement_id": "R-01", "field": "rules",
             "kind": "defect", "category": "requirement_defect", "text": "规则需要补充",
             "consequence": "行为不明确", "suggestion": "补充规则",
             "counterexample": "输入边界时结果不确定", "severity": "major",
             "status": "pending_verification", "revision_id": "REV-001",
             "target_refs": ["R-01.rules"], "requirement_refs": ["R-01"],
             "verification": "核对规则原文"},
            {"id": "ISS-002", "role": "risk", "requirement_id": "R-01",
             "field": "acceptance", "text": "另一个已分配问题", "status": "open"},
            {"id": "ISS-003", "role": "ba", "requirement_id": "R-01", "field": "text",
             "text": "不应带入复核的其他问题：" + "历史细节" * 100,
             "status": "resolved"},
        ]
        baseline.revisions = [{
            "id": "REV-001", "issue_id": "ISS-001", "requirement_id": "R-01",
            "action": "accept", "changed_fields": ["rules"], "reason": "已补规则",
            "before": ["旧规则"], "after": ["新规则"], "baseline_version": baseline.version,
            "baseline_hash": baseline.hash, "verified": None,
        }]
        context = baseline.task_view_verification([baseline.issues[0]], idea="测试")
        self.assertEqual(context["issue_ids"], ["ISS-001"])
        self.assertEqual(context["other_issue_ids_readonly"], ["ISS-002", "ISS-003"])
        self.assertIn("只读参考", context["readonly_reference_note"])
        case = context["cases"][0]
        self.assertEqual(case["issue"]["id"], "ISS-001")
        self.assertIn("closure_conditions", case)
        self.assertEqual(case["closure_conditions"]["counterexample"], "输入边界时结果不确定")
        self.assertIn("must_preserve", case["closure_conditions"])
        self.assertEqual(case["requirement_before"], ["旧规则"])
        self.assertEqual(case["requirement_after"], ["新规则"])
        self.assertIn("affected_current_rules", case)
        serialized = json.dumps(context, ensure_ascii=False)
        self.assertNotIn("不应带入复核的其他问题", serialized)
        self.assertNotIn("budget", serialized)
        self.assertLess(len(serialized), 12000)
        with self.assertRaises(ContractError) as caught:
            normalize_verify_output({"role": "ba", "checks": [
                {"issue_id": "ISS-002", "verified": True, "note": "顺手复核"}]},
                role_id="ba", context=context)
        self.assertEqual(caught.exception.code, "UNKNOWN_ISSUE")

    def test_llm_model_context_strips_target_catalog_and_scopes_revision_draft(self):
        baseline = _baseline()
        # 构造多条需求，验证局部修订视图只展开焦点需求，其余需求以紧凑索引呈现
        for idx in range(2, 6):
            req = deepcopy(baseline.requirements[0])
            req["id"] = f"R-0{idx}"
            req["name"] = f"扩展需求{idx}"
            req["text"] = f"扩展需求正文{idx}：" + "业务规则细节" * 40
            baseline.requirements.append(req)
        issue = {
            "id": "ISS-010", "role": "ba", "requirement_id": "R-01",
            "field": "rules", "text": "R-01 缺少规则", "status": "open",
            "target_refs": ["R-01.rules"], "requirement_refs": ["R-01"],
            "target_path": "R-01.rules", "target_value": baseline.requirements[0]["rules"],
            "counterexample": "输入边界值时无定义",
        }
        full_draft = baseline.task_view_draft()
        focus_ids = baseline.focused_requirement_ids([issue])
        self.assertEqual(focus_ids, {"R-01"})
        scoped_draft = baseline.task_view_draft(focus_requirement_ids=focus_ids)
        self.assertIn("acceptance", scoped_draft["requirements"][0])
        self.assertEqual(scoped_draft["requirements"][1]["id"], "R-02")
        self.assertNotIn("text", scoped_draft["requirements"][1])
        self.assertLess(len(json.dumps(scoped_draft, ensure_ascii=False)),
                        len(json.dumps(full_draft, ensure_ascii=False)))

        raw_ctx = {
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
            "requirement_draft": scoped_draft,
            "_full_requirement_draft": full_draft,
            "issues": [issue],
            "issue_targets": {"ISS-010": {"target_path": "R-01.rules", "target_value": []}},
            "issue_ids": ["ISS-010"],
        }
        raw_ctx["allowed_references"] = allowed_references({**raw_ctx, "requirement_draft": full_draft})
        self.assertIn("target_catalog", raw_ctx["allowed_references"])

        compact = _compact_model_context("revise_draft", raw_ctx)
        self.assertNotIn("_full_requirement_draft", compact)
        self.assertIn("allowed_references", compact)
        self.assertNotIn("target_catalog", compact["allowed_references"])
        self.assertNotIn("target_refs", compact["allowed_references"])
        self.assertIn("requirement_fields", compact["allowed_references"])
        self.assertNotIn("issue_targets", compact)
        prompt_refs = allowed_reference_prompt(raw_ctx)
        self.assertIn("<R-ID>.{", prompt_refs)
        self.assertNotIn("R-05.acceptance", prompt_refs)

    def test_verification_view_compacts_product_diffs_and_old_revisions(self):
        baseline = _baseline()
        unchanged_goal = baseline.product["goal"]
        product_v1 = deepcopy(baseline.product)
        product_v2 = deepcopy(baseline.product)
        product_v2["non_goals"] = [{"item": "不做云同步", "reason": "首版离线"}]
        product_v3 = deepcopy(product_v2)
        product_v3["launch_conditions"] = ["完成本地验收"]
        baseline.product = deepcopy(product_v3)
        baseline.version = 3
        baseline.issues = [{
            "id": "ISS-020", "role": "ba", "requirement_id": "product",
            "field": "launch_conditions", "kind": "defect",
            "category": "requirement_defect", "text": "缺少上线条件",
            "counterexample": "无法判断上线门槛", "status": "pending_verification",
            "revision_id": "REV-002", "target_refs": ["product.launch_conditions"],
            "requirement_refs": ["product"],
        }]
        baseline.revisions = [
            {"id": "REV-001", "issue_id": "ISS-020", "requirement_id": "product",
             "action": "accept", "changed_fields": ["non_goals"], "reason": "旧轮次尝试",
             "product_before": product_v1, "product_after": product_v2,
             "baseline_version": 2, "baseline_hash": "old"},
            {"id": "REV-002", "issue_id": "ISS-020", "requirement_id": "product",
             "action": "accept", "changed_fields": ["launch_conditions"], "reason": "补充上线条件",
             "product_before": product_v2, "product_after": product_v3,
             "baseline_version": 3, "baseline_hash": baseline.hash},
        ]
        view = baseline.task_view_verification(baseline.issues, idea="测试")
        case = view["cases"][0]
        # 仅保留发生变化的 product 字段 diff，不回灌未变化的 product.goal
        self.assertIn("launch_conditions", case["revision"]["product_after"])
        self.assertNotIn("goal", case["revision"]["product_after"])
        self.assertNotEqual(case["revision"]["product_before"], case["revision"]["product_after"])
        # 旧版本历史修订仅保留摘要，不携带完整快照；外层不重复 product_before/after
        self.assertEqual(len(case["revisions"]), 2)
        self.assertNotIn("product_before", case["revisions"][0]["revision"])
        self.assertNotIn("product_before", case["revisions"][1])
        # 模型序列化视图去重最新修订
        compact = _compact_model_context("verify_fix", view)
        self.assertEqual(compact["cases"][0]["revisions"][1],
                         {"id": "REV-002", "ref": "same_as_case.revision"})
        self.assertNotIn("requirement_before", compact["cases"][0])
        self.assertIn(unchanged_goal, json.dumps(view["cases"][0]["affected_current_rules"], ensure_ascii=False))


class ProtocolErrorAggregationTest(unittest.TestCase):
    def test_multiple_missing_rule_fields_are_reported_once_for_repair(self):
        baseline = _baseline()
        context = {
            "requirement_ids": ["R-01"],
            "requirement_draft": baseline.to_agent_json(),
            "issue_ids": [],
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
        }
        bad = {"role": "risk", "issues": [{
            "requirement_id": "R-01", "field": "rules", "kind": "defect",
            "category": "requirement_defect", "text": "规则存在确定结果",
            "consequence": "实现分叉", "suggestion": "转测试",
            "counterexample": "8-3-2 的结果不确定", "severity": "major",
            "target_refs": ["R-01.rules"], "requirement_refs": ["R-01"],
            "rule_status": "determined",
        }]}
        with self.assertRaises(ContractError) as caught:
            normalize_review_output(bad, role_id="risk", context=context)
        error = caught.exception
        error.raw_output = json.dumps(bad, ensure_ascii=False)
        error.parse_result = bad
        self.assertEqual(error.code, "RULE_EVIDENCE_REQUIRED")
        errors = (error.detail or {}).get("errors") or []
        paths = {row.get("field_path") for row in errors}
        self.assertIn("issues[0].rule_refs", paths)
        self.assertIn("issues[0].unique_expectation", paths)
        self.assertIn("issues[0].preconditions", paths)
        self.assertIn("issues[0].verification", paths)
        repair, detail = role_repair_context(context, error, stage="critique", source_version=1)
        self.assertEqual(len(repair["validation_errors"]), len(errors))
        self.assertIn("issues[0].rule_refs", repair["authorized_paths"])
        self.assertIn("issues[0].unique_expectation", repair["authorized_paths"])
        self.assertIn("unique_expectation", repair["repair_error"])
        self.assertIn("rule_refs", repair["repair_error"])
        self.assertIn("previous_raw_output", repair)
        self.assertIn("previous_parse_result", repair)
        self.assertEqual(detail.get("errors"), errors)

    def test_overlong_valid_field_patch_is_accepted_with_one_request(self):
        baseline = _baseline()
        calls = []

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            context = payload["context"]
            calls.append(context)
            if context.get("repair_task") == "field_patch":
                return json.dumps({"patch": {
                    "decision_table.pending_facts": "待验证事实：" + "很长的合法说明" * 500,
                }}, ensure_ascii=False), {}
            raw = baseline.to_agent_json()
            raw["decision_table"] = {"pending_facts": ["仅纯字符串", {"object": "需修复"}]}
            raw["requirements"] = raw["requirements"][:1]
            raw["product"] = baseline.product
            raw.pop("reviews", None)
            raw.pop("revisions", None)
            raw.pop("issues", None)
            return json.dumps(raw, ensure_ascii=False), {}

        class Hybrid(MockAgent):
            def __init__(self):
                self.llm = LLMAgent(api_key="fixture", model="stub",
                                    transport=transport, retries=0)

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return self.llm.respond(stage, role, context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序，支持发布与搜索", out_dir=folder,
                         agent=Hybrid(), max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].get("draft_task"), "outline")
        self.assertEqual(calls[1].get("repair_task"), "field_patch")
        pending = result.board.baseline["decision_table"]["pending_facts"]
        self.assertTrue(pending.startswith("待验证事实："))
        budget = result.board.baseline["budget"]
        self.assertTrue(any(row.get("overlong") for row in budget["output_length_observations"]))


class BudgetAndPromptRulesTest(unittest.TestCase):
    def test_budget_prompt_comes_from_unified_config(self):
        agent = LLMAgent(model="test", api_key="test-key",
                         transport=lambda *_: ("{}", {}))
        cases = [
            ("diverge", role_card("innovation"), {"idea": "测试"},
             "不超过 1000 字符", "超过 1500 字符"),
            ("critique", role_card("risk"),
             {"requirement_draft": {"requirements": []}, "review_phase": "first_review"},
             "不超过 1500 字符", "超过 2200 字符"),
            ("verify_fix", role_card("ba"), {"issue_ids": ["ISS-001"], "cases": []},
             "不超过 800 字符", "超过 1200 字符"),
            ("revise_draft", role_card("synthesizer"),
             {"requirement_draft": {"requirements": []}, "issue_ids": ["ISS-001"]},
             "不超过 2200 字符", "超过 3000 字符"),
        ]
        for stage, role, context, target_text, adjust_text in cases:
            prompt = agent._system_prompt(stage, role, context)
            self.assertIn("统一配置 output_target_for", prompt)
            self.assertIn(target_text, prompt, stage)
            self.assertIn(adjust_text, prompt, stage)
            self.assertIn("有效结果的自动退回条件", prompt)
        self.assertIn("不超过 1000 字符",
                      output_budget_prompt("diverge", {"idea": "测试"}))

    def test_role_docs_define_speech_boundaries_without_number_drift(self):
        for role_id in ("ba", "user", "tech", "innovation", "risk", "skeptic",
                        "synthesizer"):
            text, _ = role_doc(role_id)
            self.assertIn("## 输出与发言边界", text)
            self.assertIn("单角色发散最多两条主要观点", text)
            self.assertIn("单角色审查最多两个核心新问题，允许空列表", text)
            self.assertIn("复核只返回本批分配的 issue_id", text)
            self.assertIn("不输出 JSON 外的分析、总结和解释", text)
            self.assertIn("字符数包括完整 JSON", text)
            self.assertIn("不是有效结果的自动退回条件", text)
        self.assertEqual(role_card("skeptic").forbidden.count("每轮至少"), 0)


if __name__ == "__main__":
    unittest.main()
