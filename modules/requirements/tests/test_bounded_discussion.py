"""有界讨论与证据驱动修订：分类、指引、预算累计、恢复动作共享。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.baseline import (
    Baseline, MAX_NEW_ISSUES_PER_REVIEW, normalize_baseline_output,
    normalize_review_output, normalize_revision_output, mock_baseline_output,
)
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.pipeline import save_checkpoint
from ideaflow.resume import resume_final_gate
from ideaflow.roles import role_card

FIELDS = ("app_type", "interaction", "delivery", "launch", "entry",
          "allows_backend", "offline", "allows_network",
          "allows_external_dependencies", "required_artifacts")
CONTRACT = {
    "app_type": "cli", "interaction": "cli", "delivery": "multi_file",
    "launch": "command", "entry": "main.py", "allows_backend": False,
    "offline": True, "allows_network": False,
    "allows_external_dependencies": False, "required_artifacts": [],
    "decisions": [
        {"field": field, "source": "reviewed_default", "reason": "测试默认决定"}
        for field in FIELDS
    ],
}
REQUIREMENT = {
    "id": "R-01", "name": "加法计算", "text": "计算两个整数的和",
    "user_goal": "得到计算结果", "priority": "must", "actors": ["用户"],
    "preconditions": [], "external_dependencies": [], "trigger": "用户提交算式",
    "normal_flow": ["输入算式并提交", "显示计算结果"],
    "exceptions": ["非法输入返回明确错误提示"], "rules": ["按数学规则计算"],
    "acceptance": ["输入：1+2 → 预期：输出 3"], "sources": ["idea"],
    "decisions": [], "assumptions": [],
}


def make_baseline(*, reviews=True):
    b = Baseline(
        idea="做一个加法计算器", constraints=[],
        product={"goal": "做一个加法计算器", "target_users": ["普通用户"],
                 "scenarios": ["终端计算"], "platform": ["命令行终端"],
                 "non_goals": [], "launch_conditions": ["发布前完成验收"],
                 "delivery_contract": deepcopy(CONTRACT)},
        requirements=[deepcopy(REQUIREMENT)],
    )
    if reviews:
        b.add_reviews_for_all(round_no=1)
    return b


def issue_item(**overrides):
    item = {
        "requirement_id": "R-01", "field": "acceptance", "kind": "defect",
        "category": "requirement_defect",
        "target_refs": ["R-01.acceptance"], "requirement_refs": ["R-01"],
        "counterexample": "输入非法算式时没有明确错误提示",
        "text": "验收未覆盖非法输入", "consequence": "实现与验收会分叉",
        "suggestion": "补充非法输入验收", "severity": "major", "blocking": False,
    }
    item.update(overrides)
    return item


class SharedActionTest(unittest.TestCase):
    def test_same_state_produces_same_next_action(self):
        b = make_baseline(reviews=False)
        gate = b.evaluate_gate()
        self.assertEqual(b.next_discussion_action(cycle=1, max_cycles=3, gate=gate),
                         "review")
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则需明确", consequence="歧义",
            suggestion="补充规则", severity="blocking")[0]
        gate = b.evaluate_gate()
        self.assertEqual(b.next_discussion_action(cycle=1, max_cycles=3, gate=gate),
                         "repair")
        issue["fix_attempts"] = 2
        gate = b.evaluate_gate()
        self.assertEqual(b.next_discussion_action(cycle=1, max_cycles=3, gate=gate),
                         "diagnose")
        issue["diagnosis"] = {"handling": "coordinator_default"}
        gate = b.evaluate_gate()
        self.assertEqual(b.next_discussion_action(cycle=1, max_cycles=3, gate=gate),
                         "repair")
        issue["status"] = "pending_verification"
        gate = b.evaluate_gate()
        self.assertEqual(b.next_discussion_action(cycle=1, max_cycles=3, gate=gate),
                         "verify")
        b.budget["exhausted"] = True
        self.assertEqual(b.next_discussion_action(cycle=1, max_cycles=3), "stop_budget")

    def test_resume_diagnoses_before_full_review_for_repeated_failure(self):
        b = make_baseline(reviews=False)
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则需明确", consequence="歧义",
            suggestion="按数学规则计算", severity="blocking")[0]
        issue["fix_attempts"] = 2
        issue["failed_fixes"] = [
            {"attempt": 1, "note": "未改变目标规则"},
            {"attempt": 2, "note": "仍未改变目标规则"},
        ]
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-diag"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])

            class Recording(MockAgent):
                name = "recording-order"

                def __init__(self):
                    self.calls = []

                def respond(self, stage, role, context):
                    self.calls.append((stage, context.get("review_task")))
                    return super().respond(stage, role, context)

            agent = Recording()
            result = resume_final_gate(checkpoint, agent=agent)
        self.assertEqual(result.report["status"], "published")
        diagnosis_index = next(i for i, row in enumerate(agent.calls)
                               if row == ("critique", "root_cause_diagnosis"))
        revise_index = next(i for i, row in enumerate(agent.calls)
                            if row[0] == "revise_draft")
        normal_review_index = next(i for i, row in enumerate(agent.calls)
                                   if row == ("critique", None))
        self.assertEqual(diagnosis_index, 0)
        self.assertLess(diagnosis_index, revise_index)
        self.assertLess(revise_index, normal_review_index)
        saved = next(row for row in result.board.baseline["issues"]
                     if row["id"] == issue["id"])
        self.assertGreaterEqual(saved["fix_attempts"], 2)
        self.assertEqual(len(saved["failed_fixes"]), 2)


class IssueClassificationTest(unittest.TestCase):
    def _norm(self, b, item):
        return normalize_review_output(
            {"issues": [item]}, role_id="ba",
            context={"requirement_ids": ["R-01"],
                     "requirement_draft": b.to_agent_json(),
                     "claims": [{"id": "CLM-001", "text": "主张"}]})["issues"][0]

    def test_new_issue_requires_existing_refs_and_evidence(self):
        b = make_baseline(reviews=True)
        with self.assertRaises(ContractError) as caught:
            self._norm(b, issue_item(counterexample="", evidence_refs=[]))
        self.assertEqual(caught.exception.code, "EVIDENCE_REQUIRED")
        with self.assertRaises(ContractError) as caught:
            self._norm(b, issue_item(target_refs=["R-99.acceptance"]))
        self.assertEqual(caught.exception.code, "UNKNOWN_TARGET_REF")
        with self.assertRaises(ContractError) as caught:
            self._norm(b, issue_item(requirement_refs=["R-99"]))
        self.assertEqual(caught.exception.code, "UNKNOWN_REQUIREMENT")
        with self.assertRaises(ContractError) as caught:
            self._norm(b, issue_item(evidence_refs=["CLM-999"]))
        self.assertEqual(caught.exception.code, "UNKNOWN_EVIDENCE_REF")
        with self.assertRaises(ContractError) as caught:
            self._norm(b, issue_item(category="by_keyword"))
        self.assertEqual(caught.exception.code, "INVALID_ENUM")

        # 模型自报 minor/blocking=False 不能把真实需求缺陷降级为不阻断。
        item = self._norm(b, issue_item(severity="minor", blocking=False))
        self.assertEqual(item["category"], "requirement_defect")
        self.assertTrue(item["blocking"])

        # 合法假设引用与结构化字段别名（如 R-01.flow）可用于目标/证据引用。
        b_assume = make_baseline(reviews=True)
        b_assume.assumptions.append({"id": "ASM-005", "text": "退出即清空",
                                     "verify_by": "退出后重启检查", "status": "unverified"})
        draft = b_assume.to_agent_json()
        norm = normalize_review_output({"issues": [issue_item(
            target_refs=["R-01.flow", "ASM-005"], requirement_refs=["R-01"],
            evidence_refs=["ASM-005"], text="流程与假设不一致",
            counterexample="退出后仍能查到记录")]},
            role_id="ba", context={"requirement_ids": ["R-01"],
                                   "requirement_draft": draft, "claims": []})["issues"][0]
        self.assertIn("R-01.flow", norm["target_refs"])
        self.assertIn("ASM-005", norm["evidence_refs"])

    def test_fact_to_verify_requires_evidence_and_does_not_rewrite_requirement(self):
        b = make_baseline(reviews=True)
        item = self._norm(b, issue_item(
            category="fact_to_verify", field="text", target_refs=["R-01.text"],
            text="file:// 页面同路径刷新是否保留 localStorage 数据",
            counterexample="需要实测浏览器存储行为", environment="桌面 Chrome file://",
            method="最小浏览器探测", scope="同路径刷新"))
        added = b.add_reviews("tech", [item], round_no=1)
        self.assertEqual(len(added), 1)
        issue = added[0]
        self.assertEqual(issue["category"], "fact_to_verify")
        self.assertEqual(issue["status"], "fact_pending")
        self.assertEqual(b.requirement("R-01")["text"], REQUIREMENT["text"])
        self.assertEqual(len(b.fact_checks), 1)
        gate = b.evaluate_gate()
        self.assertFalse(gate["checks"][[row["key"] for row in gate["checks"]].index(
            "facts_verified")]["passed"])
        self.assertEqual(gate["failure_classes"]["facts_verified"], "external_blocked")
        b.apply_fact_verification(
            issue["id"], result="同路径刷新后 localStorage 数据保留",
            evidence_location="probe.json#L12", scope="同路径刷新",
            environment="桌面 Chrome file://", method="浏览器最小探测")
        gate2 = b.evaluate_gate()
        self.assertTrue(next(row for row in gate2["checks"]
                             if row["key"] == "facts_verified")["passed"])
        snapshot = b.to_snapshot("做一个加法计算器")
        self.assertEqual(snapshot.product["fact_checks"][0]["evidence_location"],
                         "probe.json#L12")

    def test_implementation_risk_goes_to_task_and_optional_is_archived(self):
        b = make_baseline(reviews=True)
        risk = self._norm(b, issue_item(
            category="implementation_risk", field="text",
            target_refs=["R-01.acceptance"], requirement_refs=["R-01"],
            text="localStorage 写入可能在隐私模式抛异常",
            counterexample="隐私模式调用 setItem 抛 SecurityError",
            verification="在隐私模式执行一次写入并核对降级提示"))
        added = b.add_reviews("tech", [risk], round_no=1)
        issue = added[0]
        self.assertEqual(issue["status"], "handed_off")
        self.assertFalse(issue["blocking"])
        tasks = b.product.get("engineering_tasks") or []
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["requirement_refs"], ["R-01"])
        self.assertEqual(tasks[0]["target_refs"], ["R-01.acceptance"])
        self.assertTrue(tasks[0]["closing_evidence_required"])
        self.assertTrue(tasks[0]["verification"])
        self.assertTrue(b.evaluate_gate()["passed"])

        b2 = make_baseline(reviews=True)
        optional = self._norm(b2, issue_item(
            category="optional_enhancement", text="可选增加导出 CSV 功能",
            counterexample="当前需求未要求导出"))
        added2 = b2.add_reviews("innovation", [optional], round_no=1)
        self.assertEqual(added2[0]["status"], "deferred")
        self.assertFalse(added2[0]["blocking"])
        self.assertTrue(b2.evaluate_gate()["passed"])

    def test_new_issue_limit_backlog_and_duplicate_keeps_old_id(self):
        b = make_baseline(reviews=True)
        fields = ["acceptance", "exceptions", "rules", "trigger", "text"]
        items = [self._norm(b, issue_item(
            field=field, target_refs=[f"R-01.{field}"],
            text=f"字段 {field} 需要补充", counterexample=f"{field} 反例"))
            for field in fields]
        added = b.add_reviews("ba", items, round_no=1)
        self.assertEqual(len(added), MAX_NEW_ISSUES_PER_REVIEW)
        self.assertEqual(len(b.issue_backlog), len(fields) - MAX_NEW_ISSUES_PER_REVIEW)
        drained = b.drain_issue_backlog(limit=2)
        self.assertEqual(len(drained), len(fields) - MAX_NEW_ISSUES_PER_REVIEW)
        self.assertEqual(len(b.issue_backlog), 0)

        b2 = make_baseline(reviews=True)
        first = b2.add_reviews("ba", [self._norm(b2, issue_item(
            field="rules", target_refs=["R-01.rules"], text="规则缺失",
            counterexample="规则反例一"))], round_no=1)[0]
        second = self._norm(b2, issue_item(
            field="rules", target_refs=["R-01.rules"], text="换一种说法提出同一规则缺陷",
            counterexample="规则反例二"))
        added2 = b2.add_reviews("tech", [second], round_no=2)
        self.assertEqual(added2, [])
        same = next(row for row in b2.issues if row["id"] == first["id"])
        self.assertEqual(len(same.get("related_reports") or []), 1)
        self.assertEqual(len([row for row in b2.issues
                              if row.get("field") == "rules"]), 1)


class GuidanceAndTargetTest(unittest.TestCase):
    def test_multi_target_revision_needs_change_or_consistent_reason(self):
        b = make_baseline(reviews=True)
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="acceptance",
            kind="defect", text="同根因遗漏关联规则", consequence="验收与规则不一致",
            suggestion="同步验收与规则", severity="blocking",
            extra={"target_refs": ["R-01.acceptance", "R-01.rules"],
                   "requirement_refs": ["R-01"],
                   "counterexample": "旧规则仍允许被拒绝的输入"})[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        partial = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "target_refs": ["R-01.acceptance", "R-01.rules"],
            "requirement_refs": ["R-01"],
            "proposed_resolution": "只更新验收",
            "verification": "非法输入被拒绝",
            "changes": {"acceptance": ["输入：非法输入 → 预期：拒绝并提示"]},
            "reason": "更新验收", "policy": "default",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(partial, round_no=1)
        self.assertEqual(result["applied"], [])
        rejected = result["rejected"][0]
        self.assertEqual(rejected["code"], "PATCH_EFFECT_MISMATCH")
        self.assertIn("R-01.rules", rejected["diff"]["missing_refs"])
        full = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "target_refs": ["R-01.acceptance", "R-01.rules"],
            "requirement_refs": ["R-01"],
            "proposed_resolution": "更新验收，保留仍适用的规则",
            "verification": "非法输入被拒绝且规则一致",
            "unchanged_refs": [{"ref": "R-01.rules", "reason": "现有规则已经要求拒绝非法输入"}],
            "changes": {"acceptance": ["输入：非法输入 → 预期：拒绝并提示"]},
            "reason": "更新验收", "policy": "default",
        }]}, context=ctx)["revisions"]
        result2 = b.apply_revisions(full, round_no=1)
        self.assertEqual(result2["applied"], [issue["id"]], result2["rejected"])
        self.assertEqual(issue["status"], "pending_verification")
        guidance = issue.get("guidance") or {}
        self.assertEqual(guidance["target_refs"], ["R-01.acceptance", "R-01.rules"])
        self.assertEqual(guidance["requirement_refs"], ["R-01"])
        self.assertEqual(guidance["proposed_resolution"], "更新验收，保留仍适用的规则")
        self.assertEqual(guidance["verification"], "非法输入被拒绝且规则一致")
        self.assertEqual(guidance["unchanged_refs"][0]["ref"], "R-01.rules")


class BudgetAndRetryTest(unittest.TestCase):
    def test_resume_keeps_accumulated_budget_and_does_not_auto_extend(self):
        b = make_baseline(reviews=False)
        b.budget.update({
            "attempt": 1, "total_calls": 17, "max_total_calls": 20,
            "cumulative_active_seconds": 123.5, "persisted_active_seconds": 130.0,
            "max_seconds": 3600, "exhausted": True, "limit": 6,
        })
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        calls = []
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-budget"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])

            class NoAgent:
                name = "no-agent"

                def respond(self, *args, **kwargs):
                    calls.append(args)
                    raise AssertionError("预算耗尽不应再调用模型")

            with self.assertRaises(ContractError):
                resume_final_gate(checkpoint, agent=NoAgent())
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            budget = saved["board"]["baseline"]["budget"]
            baseline_json = json.loads((target / "baseline.json").read_text(encoding="utf-8"))
        self.assertEqual(calls, [])
        self.assertTrue(budget["exhausted"])
        self.assertEqual(budget["total_calls"], 17)
        self.assertEqual(budget["attempt"], 2)
        self.assertGreaterEqual(budget["cumulative_active_seconds"], 130.0)
        self.assertEqual(budget["max_seconds"], 3600)
        self.assertEqual(baseline_json["stop_reason"], "budget_exhausted")

    def test_cumulative_time_exhaustion_and_explicit_extension(self):
        b = make_baseline(reviews=True)
        b.budget.update({"cumulative_active_seconds": 4000.0, "max_seconds": 3600,
                         "max_total_calls": 120, "total_calls": 0})
        self.assertTrue(b.budget_exceeded())
        self.assertTrue(b.budget["exhausted"])
        b.extend_budget(seconds=120, calls=10, reason="用户明确追加预算", actor="tester")
        self.assertEqual(b.budget["max_seconds"], 3720)
        self.assertEqual(b.budget["max_total_calls"], 130)
        self.assertFalse(b.budget["exhausted"])
        self.assertEqual(b.budget["extensions"][0]["reason"], "用户明确追加预算")

    def test_retry_rejects_stale_operation_and_duplicate_recovery(self):
        from ideaflow.server import JobStore

        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            checkpoint = Path(folder) / "checkpoint.json"
            checkpoint.write_text(json.dumps({
                "board": {"baseline": {"version": 2, "hash": "abc123"}}}),
                encoding="utf-8")
            job = store.create(idea="x", constraints=[], answers={},
                               max_rounds=2, threshold=0.5, flow="spec",
                               live=False, confirmed_by="test")
            job.state = "error"
            job.state_version = 3
            job.checkpoint = checkpoint
            with patch.object(store, "_retry_execute", return_value=None) as execute:
                with self.assertRaises(ContractError) as caught:
                    store.retry(job, expected_state_version=2)
                self.assertEqual(caught.exception.code, "STALE_STATE")
                self.assertEqual(job.state, "error")
                self.assertEqual(job.state_version, 3)
                with self.assertRaises(ContractError) as caught:
                    store.retry(job, expected_state_version=3,
                                expected_baseline_version=1)
                self.assertEqual(caught.exception.code, "STALE_CHECKPOINT")
                job.state = "error"
                store.retry(job, expected_state_version=3,
                            expected_baseline_version=2,
                            expected_baseline_hash="abc123")
                deadline = time.time() + 2
                while job.state == "error" and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(job.state, "running")
                self.assertEqual(job.state_version, 4)
                with self.assertRaises(ContractError) as caught:
                    store.retry(job, expected_state_version=4)
                self.assertEqual(caught.exception.code, "NOT_FAILED")
                self.assertLessEqual(execute.call_count, 1)
