"""稳定性两轮改造回归：公共判定、初稿门禁、来源维护、局部恢复与规格修复。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.audit import audit_spec
from ideaflow.baseline import (
    Baseline, mock_baseline_output, normalize_baseline_output,
    normalize_delivery_contract, normalize_revision_output,
)
from ideaflow.constraints import assess_constraint
from ideaflow.contracts import ContractError
from ideaflow.drafts import run_groups
from ideaflow.pipeline import run as run_discussion
from ideaflow.reviews import review_all
from ideaflow.revisions import auto_repair_spec, upstream_compliance_problems
from ideaflow.snapshot import build as build_snapshot
from ideaflow.spec import build_spec
from ideaflow.specflow import load_case, run as run_spec


def requirement(req_id="R-01", **overrides):
    row = {
        "id": req_id, "name": "计算加法", "text": "计算两个整数的和",
        "user_goal": "得到计算结果", "priority": "must", "actors": ["用户"],
        "preconditions": [], "external_dependencies": [], "trigger": "用户提交算式",
        "normal_flow": ["输入算式并提交", "显示计算结果"],
        "exceptions": ["非法输入返回明确错误提示"], "rules": ["按数学规则计算"],
        "acceptance": ["输入：1+2 → 预期：输出 3"], "sources": ["idea"],
        "decisions": [], "assumptions": [],
    }
    row.update(overrides)
    return row


DEFAULT_CLI_CONTRACT = {
    "app_type": "cli", "interaction": "cli", "delivery": "multi_file",
    "launch": "command", "entry": "main.py", "allows_backend": False,
    "offline": True, "allows_network": False,
    "allows_external_dependencies": False, "required_artifacts": [],
    "decisions": [
        {"field": field, "source": "reviewed_default", "reason": "测试基线默认决定"}
        for field in ("app_type", "interaction", "delivery", "launch", "entry",
                      "allows_backend", "offline", "allows_network",
                      "allows_external_dependencies", "required_artifacts")
    ],
}


def baseline(*, idea="做一个加法计算器", constraints=None, requirements=None,
             product=None):
    product_value = {
        "goal": idea, "target_users": ["普通用户"], "scenarios": ["终端计算"],
        "platform": ["命令行终端"], "non_goals": [],
        "delivery_contract": deepcopy(DEFAULT_CLI_CONTRACT),
    }
    if product:
        product_value.update(deepcopy(product))
    b = Baseline(
        idea=idea, constraints=list(constraints or []),
        product=product_value,
        requirements=list(requirements if requirements is not None else [requirement()]),
    )
    b.add_reviews_for_all(round_no=1)
    return b


class ConstraintPrecisionTest(unittest.TestCase):
    def test_same_rules_work_for_books_patients_orders_and_stock(self):
        cases = [
            ("不引入数据库", "数据存进程内存，无数据库", "consistent"),
            ("不引入数据库", "使用 SQLite 数据库持久化记录", "conflict"),
            ("不提供删除功能", "支持添加图书", "consistent"),
            ("不提供删除功能", "提供删除图书功能", "conflict"),
            ("不做患者资料修改", "查看患者资料", "consistent"),
            ("不做患者资料修改", "编辑患者资料", "conflict"),
            ("不做订单修改", "创建订单并查询", "consistent"),
            ("不做订单修改", "修改订单金额", "conflict"),
            ("不做库存导出", "查看库存列表", "consistent"),
            ("不做库存导出", "提供库存导出", "conflict"),
        ]
        for constraint, choice, expected in cases:
            with self.subTest(constraint=constraint, choice=choice):
                result = assess_constraint(constraint, choice)
                self.assertEqual(result["status"], expected, result)
                if expected == "conflict":
                    self.assertTrue(result["evidence"])

    def test_audit_conflict_keeps_constraint_candidate_and_snippet(self):
        snapshot = build_snapshot("做一个校园二手书交易小程序", constraints=["不做在线支付"]).confirm("测试")
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        decision = spec.decisions[0]
        decision["choice"] = "记录成交状态，接入在线支付"
        audit = audit_spec(spec, snapshot)
        issue = next(row for row in audit["issues"] if row["type"] == "CONSTRAINT_VIOLATION")
        evidence = issue["evidence"]
        self.assertEqual(evidence["constraint"], "不做在线支付")
        self.assertEqual(evidence["decision_id"], decision["id"])
        self.assertEqual(evidence["candidate"], "记录成交状态，接入在线支付")
        self.assertIn("接入在线支付", evidence["snippet"])

    def test_non_goal_phrases_do_not_create_conflicts(self):
        for constraint, choice in [
            ("不引入数据库", "无数据库，采用内存存储"),
            ("不提供删除功能", "管理页面仅支持新增与查询图书"),
        ]:
            with self.subTest(choice=choice):
                self.assertEqual(assess_constraint(constraint, choice)["status"], "consistent")


class InitialDraftGateTest(unittest.TestCase):
    def test_invalid_initial_draft_stops_before_six_role_review(self):
        class EmptyBaselineAgent(MockAgent):
            name = "empty-baseline"

            def __init__(self):
                self.stages = []

            def respond(self, stage, role, context):
                self.stages.append(stage)
                if stage == "baseline":
                    return {"product": {"goal": "图书借阅", "target_users": ["读者"],
                                        "scenarios": ["借书"],
                                        "delivery_contract": deepcopy(DEFAULT_CLI_CONTRACT)},
                            "requirements": []}
                return super().respond(stage, role, context)

        agent = EmptyBaselineAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个图书借阅管理工具", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
            report = result.report
            self.assertEqual(report["status"], "stopped")
            self.assertEqual(report["failure_reason"], "initial_draft_invalid")
            self.assertEqual(report["baseline"]["stop_reason"], "initial_draft_invalid")
            self.assertNotIn("critique", agent.stages)
            self.assertNotIn("revise_draft", agent.stages)
            evidence = json.loads((result.out_dir / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))
            self.assertLessEqual(len(evidence["attempts"]), 3)
            self.assertEqual(evidence["attempts"][0]["raw_output"]["requirements"], [])
            self.assertIn("INITIAL_DRAFT", evidence["attempts"][0]["code"])
            self.assertFalse(result.out_dir.joinpath("baseline.json").read_text(
                encoding="utf-8").count('"R-01"'))

    def test_invalid_initial_draft_is_repaired_locally_then_reviewed(self):
        class FlakyBaselineAgent(MockAgent):
            name = "flaky-baseline"

            def __init__(self):
                self.calls = 0

            def respond(self, stage, role, context):
                if stage == "baseline":
                    self.calls += 1
                    if self.calls == 1:
                        return {"requirements": []}
                return super().respond(stage, role, context)

        agent = FlakyBaselineAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
            self.assertEqual(result.report["status"], "published")
            attempts = json.loads((result.out_dir / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0]["mode"], "repair")
            self.assertEqual(attempts[0]["retry"]["what"], "initial_draft_format")
            self.assertEqual(attempts[1]["status"], "valid")


class SourceMaintenanceTest(unittest.TestCase):
    def test_unknown_model_source_does_not_fail_or_grant_user_identity(self):
        contract = normalize_delivery_contract(
            {"app_type": "web", "interaction": "web", "source": "hard_constraint",
             "delivery": "service", "entry": "main.py", "launch": "http",
             "allows_backend": True, "offline": False, "allows_network": True,
             "allows_external_dependencies": False, "required_artifacts": []},
            idea="做一个网页图书借阅系统，通过本机 HTTP 服务运行",
            platform=["浏览器网页"])
        self.assertEqual(contract["declared_source"], "hard_constraint")
        self.assertIn(contract["source"], ("user_requirement", "reviewed_default"))
        self.assertEqual(contract["capability"], "web_service")
        with self.assertRaises(ContractError) as caught:
            normalize_delivery_contract({"source": "user_requirement"},
                                        idea="做一个普通工具", platform=[])
        self.assertEqual(caught.exception.code, "MISSING_DELIVERY_FIELD")

    def test_revision_source_fields_are_program_controlled(self):
        b = baseline()
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则需明确", consequence="歧义", suggestion="补充",
            severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"], "issues": [issue]}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["按数学规则计算", "明确非法输入提示"], "sources": ["hard_constraint"]},
            "product_changes": {"delivery_contract": {"entry": "app.py",
                                                       "source": "hard_constraint"}},
            "reason": "修规则", "policy": "default",
        }]}, context=ctx)["revisions"]
        self.assertNotIn("sources", rows[0]["changes"])
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(b.requirement("R-01")["sources"], ["idea"])
        contract = b.product["delivery_contract"]
        self.assertEqual(contract["entry"], "app.py")
        self.assertNotEqual(contract.get("source"), "hard_constraint")


class RevisionRecoveryTest(unittest.TestCase):
    def test_rejected_revision_reports_field_allowed_and_version(self):
        b = baseline()
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="acceptance",
            kind="acceptance", text="验收太泛", consequence="无法判定", suggestion="补具体验收",
            severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"], "issues": [issue]}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "defer", "requirement_id": "R-01",
            "reason": "暂缓", "policy": "out_of_scope",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        rejected = result["rejected"][0]
        self.assertEqual(rejected["issue_id"], issue["id"])
        self.assertEqual(rejected["field"], "action")
        self.assertIn("accept", rejected["allowed"])
        self.assertEqual(rejected["baseline_version"], 1)
        self.assertEqual(result["changed"], False)

    def test_pipeline_retries_rejected_patch_with_feedback(self):
        class OnceDeferAgent(MockAgent):
            name = "once-defer"

            def __init__(self):
                self.revise_calls = 0
                self.feedback_seen = []

            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    self.revise_calls += 1
                    if context.get("rejection_feedback"):
                        self.feedback_seen.append(context["rejection_feedback"])
                    if self.revise_calls == 1:
                        return {"revisions": [{
                            "issue_id": row["id"], "action": "defer",
                            "requirement_id": row["requirement_id"]
                            if row["requirement_id"] != "product" else "",
                            "reason": "暂缓", "policy": "out_of_scope",
                        } for row in context.get("issues") or []]}
                return super().respond(stage, role, context)

        agent = OnceDeferAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
            self.assertGreaterEqual(agent.revise_calls, 2)
            self.assertTrue(agent.feedback_seen)
            self.assertIn("field", agent.feedback_seen[0][0])
            self.assertIn("allowed", agent.feedback_seen[0][0])
            retry_log = result.report["baseline"]["budget"].get("retry_log") or []
            self.assertTrue(any(item.get("what") == "patch" for item in retry_log))
            self.assertEqual(result.report["status"], "published")


class SpecAutoRepairTest(unittest.TestCase):
    def test_constraint_candidate_is_reviewed_not_auto_rewritten_by_keywords(self):
        snapshot = build_snapshot(
            "做一个校园二手书交易小程序", constraints=["不做在线支付"]).confirm("测试")
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        decision = spec.decisions[0]
        decision["choice"] = "记录成交状态，接入在线支付"
        audit = audit_spec(spec, snapshot)
        issue = next(row for row in audit["issues"] if row["type"] == "CONSTRAINT_VIOLATION")
        self.assertEqual(issue["severity"], "major")
        self.assertFalse(issue.get("blocking"))
        self.assertTrue(issue.get("review_required"))
        self.assertIn("接入在线支付", issue["evidence"]["candidate"])
        self.assertEqual(upstream_compliance_problems(spec, snapshot, before=spec), [])
        # 关键词不能直接自动改写已复核决定；该候选需要审查角色复核。
        self.assertIsNone(auto_repair_spec(spec, snapshot, audit))
        self.assertIn("接入在线支付", spec.decisions[0]["choice"])

    def test_flow_records_waiting_reason_and_repair_log(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_spec(load_case("campus-books-tight"), out_dir=folder,
                              case_name="campus-books-tight", confirm="测试确认人")
            flow = json.loads((result.out_dir / "flow.json").read_text(encoding="utf-8"))
            self.assertEqual(flow["stop_reason"], "awaiting_approval")
            repair_log = json.loads((result.out_dir / "repair_log.json")
                                    .read_text(encoding="utf-8"))["rounds"]
            self.assertTrue(repair_log)
            self.assertEqual(repair_log[0]["status"], "applied")
            self.assertIn("snapshot", repair_log[0]["reused"])


class ConvergenceAndStopReasonTest(unittest.TestCase):
    def test_mutually_exclusive_behaviors_block_publish(self):
        b = baseline()
        b.decisions.extend([
            {"id": "BDEC-001", "scope": "提交后结果", "choice": "提交后显示成功并保存记录",
             "reason": "默认", "policy": "default", "decision_key": "result_success",
             "requirement_id": "R-01", "issue_id": ""},
            {"id": "BDEC-002", "scope": "提交后结果", "choice": "提交后显示失败且不保存记录",
             "reason": "默认", "policy": "default", "decision_key": "result_failure",
             "requirement_id": "R-01", "issue_id": ""},
        ])
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"]
                     if row["key"] == "contradictory_behaviors")
        self.assertFalse(check["passed"])
        self.assertFalse(gate["passed"])

    def test_major_core_issue_cannot_be_passed_by_severity_alone(self):
        b = baseline()
        b.issues.append({
            "id": "ISS-900", "role": "ba", "round": 1, "requirement_id": "R-01",
            "field": "acceptance", "kind": "acceptance", "text": "输入输出约定不唯一",
            "consequence": "实现可能分叉", "suggestion": "统一约定", "severity": "major",
            "blocking": False, "status": "open", "revision_id": None, "resolution": None,
        })
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"] if row["key"] == "issues_closed")
        self.assertFalse(check["passed"])
        self.assertFalse(gate["passed"])

    def test_waiting_and_stop_reasons_are_distinct(self):
        self.assertIn("awaiting_approval", {
            "initial_draft_invalid", "patch_rejected", "verification_failed",
            "no_progress", "budget_exhausted", "provider_error",
            "environment_blocked", "awaiting_approval"})
        from ideaflow.server import Job
        job = Job(id="J1", idea="做一个工具", constraints=[], answers={},
                  max_rounds=2, threshold=0.7, flow="spec")
        job.state = "awaiting_human"
        payload = job.view()
        self.assertEqual(payload["waiting_state"], "awaiting_approval")
        self.assertEqual(payload["state"], "awaiting_human")


if __name__ == "__main__":
    unittest.main()
