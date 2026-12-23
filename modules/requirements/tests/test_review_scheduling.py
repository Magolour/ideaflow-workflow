"""末轮审查调度与发布恢复的生产路径回归。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.baseline import (
    Baseline, REVIEW_PROTOCOL_VERSION, normalize_requirement,
)
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run as run_discussion, save_checkpoint
from ideaflow.resume import resume_final_gate


def _requirement():
    return normalize_requirement({
        "id": "R-01", "name": "记录结果", "text": "用户提交内容后记录并显示结果",
        "priority": "must", "actors": ["用户"], "trigger": "用户提交输入内容",
        "normal_flow": ["用户填写内容并点击提交", "系统保存并显示提交结果"],
        "exceptions": ["输入为空时提示错误且不保存"],
        "rules": ["提交内容按输入原样保存"],
        "acceptance": ["输入：用户点击提交 → 预期：页面显示刚保存的内容"],
        "sources": ["idea"],
    }, req_id="R-01", index=0)


def _baseline(*, reviews: bool = False, version: int = 6) -> Baseline:
    baseline = Baseline(
        idea="记录并显示结果",
        product={
            "goal": "记录并显示结果", "target_users": ["普通用户"],
            "scenarios": ["在浏览器中提交内容"], "platform": ["浏览器网页"],
            "non_goals": [], "launch_conditions": [],
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "single_file",
                "launch": "file", "entry": "index.html", "allows_backend": False,
                "offline": True, "allows_network": False,
                "allows_external_dependencies": False,
                "required_artifacts": ["单文件 HTML"], "source": "reviewed_default",
                "decisions": [
                    {"field": field, "source": "reviewed_default",
                     "reason": "测试默认决定"}
                    for field in (
                        "app_type", "interaction", "delivery", "launch", "entry",
                        "allows_backend", "offline", "allows_network",
                        "allows_external_dependencies", "required_artifacts")
                ],
            },
        },
        requirements=[_requirement()],
    )
    baseline.version = version
    baseline.budget.update({
        "review_rounds": 6, "limit": 6, "configured_max_rounds": 2,
        "max_total_calls": 240, "total_calls": 135, "exhausted": False,
        "revision_calls": 0, "verification_calls": 0,
        "max_seconds": 10800, "cumulative_active_seconds": 100.0,
        "persisted_active_seconds": 100.0,
    })
    if reviews:
        baseline.add_reviews_for_all(round_no=1)
    return baseline


def _checkpoint(folder: str, baseline: Baseline, *, max_rounds: int = 2) -> Path:
    baseline.status = "stopped"
    baseline.stop_reason = "round_limit"
    board = Blackboard(baseline.idea, [])
    board.baseline = baseline.to_json()
    events = EventLog()
    target = Path(folder) / "run-review"
    target.mkdir(parents=True, exist_ok=True)
    return save_checkpoint(
        target, board, events, idea=baseline.idea, constraints=[], answers={},
        options=[], max_rounds=max_rounds, threshold=0.7,
        created_at="2026-12-20T00:00:00+08:00", agent_name="test", warnings=[])


def _review_issue(**overrides):
    item = {
        "requirement_id": "R-01", "field": "rules", "kind": "defect",
        "category": "requirement_defect",
        "target_refs": ["R-01.rules"], "requirement_refs": ["R-01"],
        "counterexample": "同一输入保存出两种不同结果",
        "text": "保存规则没有说明重复提交如何处理",
        "consequence": "实现与验收会分叉",
        "suggestion": "补充重复提交规则",
        "severity": "blocking", "blocking": True,
    }
    item.update(overrides)
    return {"role": "ba", "issues": [item]}


class RecordingReviewAgent(MockAgent):
    name = "recording-review-agent"

    def __init__(self, *, invalid_roles=None, issues_by_role=None):
        self.calls: list[tuple[str, str, int | None]] = []
        self.invalid_roles = set(invalid_roles or [])
        self.issues_by_role = dict(issues_by_role or {})

    def respond(self, stage, role, context):
        if stage == "critique" and context.get("review_task") is None:
            self.calls.append((stage, role.id, context.get("baseline_version")))
            if role.id in self.invalid_roles:
                return {"role": role.id, "issues": [{
                    "requirement_id": "R-01", "field": "rules", "text": "",
                    "consequence": "", "suggestion": "",
                }]}
            if role.id in self.issues_by_role:
                payload = self.issues_by_role[role.id]
                return payload(role, context) if callable(payload) else payload
            return {"role": role.id, "issues": []}
        if stage == "revise_draft":
            self.calls.append((stage, role.id, context.get("baseline_version")))
        return super().respond(stage, role, context)


class ReviewSchedulingActionTest(unittest.TestCase):
    def test_last_round_missing_review_is_scheduled_before_stop(self):
        baseline = _baseline(reviews=False)
        gate = baseline.evaluate_gate()
        self.assertEqual(gate["failure_classes"]["role_reviews"], "review_pending")
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "review")
        # 硬预算不能被审查任务绕过
        baseline.budget["exhausted"] = True
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "stop_budget")
        baseline.budget["exhausted"] = False
        baseline.budget["total_calls"] = baseline.budget["max_total_calls"]
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "stop_budget")
        baseline.budget["total_calls"] = 1
        baseline.budget["cumulative_active_seconds"] = baseline.budget["max_seconds"]
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "stop_budget")

    def test_round_limit_only_after_reviews_complete_or_revision_needed(self):
        baseline = _baseline(reviews=True)
        gate = baseline.evaluate_gate()
        self.assertTrue(gate["passed"])
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "publish")
        # 业务修订轮次耗尽后发现新缺陷：不能自动开启新一轮修订，也不能发布。
        issue = baseline._ensure_issue(
            role_id="ba", round_no=6, requirement_id="R-01",
            field_name="rules", kind="defect", text="规则冲突",
            consequence="实现分叉", suggestion="明确规则",
            severity="blocking", blocking=True)[0]
        gate = baseline.evaluate_gate()
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "stop_round")
        self.assertEqual(issue["status"], "open")

    def test_exhausted_review_task_is_not_retried_forever(self):
        baseline = _baseline(reviews=False)
        baseline.missing_review_roles()
        baseline.note_review_task_attempt("ba")
        baseline.budget["exhausted"] = False
        gate = baseline.evaluate_gate()
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "review")
        for role in baseline.missing_review_roles():
            baseline.note_review_task_attempt(role)
        gate = baseline.evaluate_gate()
        self.assertEqual(
            baseline.next_discussion_action(cycle=6, max_cycles=6, gate=gate),
            "stop_verification")


class ResumeReviewSchedulingTest(unittest.TestCase):
    def test_round_limit_checkpoint_completes_missing_review_and_publishes(self):
        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=False)
            checkpoint = _checkpoint(folder, baseline)
            agent = RecordingReviewAgent()
            result = resume_final_gate(checkpoint, agent=agent)
            self.assertEqual(result.report["status"], "published")
            published = result.board.baseline
            self.assertEqual(published["version"], 6)
            self.assertEqual(published["status"], "published")
            self.assertEqual(
                sorted(role for _stage, role, _ver in agent.calls),
                sorted(["ba", "user", "tech", "innovation", "risk", "skeptic"]))
            current = [row for row in published["reviews"]
                       if row.get("baseline_version") == 6
                       and row.get("baseline_hash") == published["hash"]]
            self.assertEqual({row["role"] for row in current},
                             {"ba", "user", "tech", "innovation", "risk", "skeptic"})
            for row in current:
                self.assertEqual(row["review_protocol_version"], REVIEW_PROTOCOL_VERSION)
                self.assertEqual(row["task_id"],
                                 f"review:v6:{published['hash']}:{row['role']}:{REVIEW_PROTOCOL_VERSION}")
            self.assertEqual(published["budget"]["recovery"]["old_stop_reason"],
                             "round_limit")
            self.assertTrue(published["budget"]["recovery"]["executed"])
            self.assertEqual(published["stop_reason"], "")
            delivery_check = next(
                row for row in published["gate"]["checks"]
                if row["key"] == "delivery_contract_reviewed")
            self.assertTrue(delivery_check["passed"])

            # 同一检查点已经发布了当前版本有效审查，再次恢复不应重复调用模型。
            again_agent = RecordingReviewAgent()
            again = resume_final_gate(checkpoint, agent=again_agent)
            self.assertEqual(again.report["status"], "published")
            self.assertEqual(again_agent.calls, [])

    def test_invalid_role_only_repairs_that_role_and_records_block(self):
        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=False)
            checkpoint = _checkpoint(folder, baseline)
            agent = RecordingReviewAgent(invalid_roles={"tech"})
            with self.assertRaises(ContractError) as caught:
                resume_final_gate(checkpoint, agent=agent)
            self.assertEqual(caught.exception.code, "REQUIREMENT_GATE_FAILED")
            source = checkpoint.parent
            saved = __import__("json").loads(
                (source / "baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "stopped")
            self.assertEqual(saved["stop_reason"], "protocol_recovery_failed")
            roles_called = [role for stage, role, _ver in agent.calls if stage == "critique"]
            self.assertEqual(roles_called.count("tech"), 2)
            for role in ("ba", "user", "innovation", "risk", "skeptic"):
                self.assertEqual(roles_called.count(role), 1)
            failures = saved["budget"].get("review_task_failures") or []
            self.assertTrue(any(row["role"] == "tech"
                                and row["baseline_version"] == 6
                                and row["review_protocol_version"] == REVIEW_PROTOCOL_VERSION
                                for row in failures))
            current = [row["role"] for row in saved["reviews"]
                       if row.get("baseline_version") == 6]
            self.assertNotIn("tech", current)

    def test_final_review_new_defect_stops_without_forced_publish_or_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=False)
            checkpoint = _checkpoint(folder, baseline)
            agent = RecordingReviewAgent(issues_by_role={
                "ba": lambda _role, _ctx: _review_issue()})
            with self.assertRaises(ContractError) as caught:
                resume_final_gate(checkpoint, agent=agent)
            self.assertEqual(caught.exception.code, "REQUIREMENT_GATE_FAILED")
            saved = __import__("json").loads(
                (checkpoint.parent / "baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "stopped")
            self.assertEqual(saved["stop_reason"], "review_defects_pending")
            self.assertFalse(saved["gate"]["passed"])
            open_issues = [row for row in saved["issues"] if row["status"] == "open"]
            self.assertEqual(len(open_issues), 1)
            self.assertEqual(open_issues[0]["counterexample"],
                             "同一输入保存出两种不同结果")
            self.assertEqual(open_issues[0]["target_refs"], ["R-01.rules"])
            self.assertFalse(any(stage == "revise_draft"
                                 for stage, _role, _ver in agent.calls))
            self.assertEqual(
                len([1 for stage, _role, _ver in agent.calls if stage == "critique"]), 6)

    def test_budget_exhausted_does_not_start_review(self):
        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=False)
            baseline.budget["exhausted"] = True
            checkpoint = _checkpoint(folder, baseline)
            agent = RecordingReviewAgent()
            with self.assertRaises(ContractError):
                resume_final_gate(checkpoint, agent=agent)
            self.assertEqual(agent.calls, [])
            saved = __import__("json").loads(
                (checkpoint.parent / "baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["stop_reason"], "budget_exhausted")

    def test_hash_or_protocol_version_change_invalidates_old_reviews(self):
        baseline = _baseline(reviews=True)
        self.assertEqual(baseline.missing_review_roles(), [])
        baseline.version = 7
        self.assertEqual(len(baseline.missing_review_roles()), 6)
        gate = baseline.evaluate_gate()
        self.assertEqual(gate["failure_classes"]["role_reviews"], "review_pending")
        baseline.version = 6
        self.assertEqual(baseline.missing_review_roles(), [])
        baseline.requirements[0]["rules"].append("内容发生变化")
        self.assertEqual(len(baseline.missing_review_roles()), 6)
        for row in baseline.reviews:
            row["review_protocol_version"] = "old-protocol"
        baseline.version = 6
        self.assertEqual(len(baseline.missing_review_roles()), 6)
        self.assertTrue(all(not baseline.review_row_valid(row)
                            for row in baseline.reviews))


class ResumeRecoveryRegressionTest(unittest.TestCase):
    def test_product_issue_retry_does_not_call_requirement_product(self):
        class ProductRepairAgent(MockAgent):
            def __init__(self):
                self.stages = []

            def respond(self, stage, role, context):
                self.stages.append(stage)
                if stage == "revise_draft":
                    issue_ids = list(context.get("issue_ids") or [])
                    if not issue_ids:
                        issue_ids = [row.get("id") for row in context.get("issues") or []
                                     if row.get("id")]
                    return {"revisions": [{
                        "issue_id": issue_ids[0], "action": "accept",
                        "requirement_id": "product",
                        "product_changes": {"delivery_contract": {
                            "start": "双击 index.html 打开页面（file:// 源）"}},
                        "unchanged_refs": [{
                            "ref": "R-01.acceptance",
                            "reason": "验收内容不因产品启动描述修订而变化"}],
                        "reason": "修正产品交付启动描述", "policy": "default"}]}
                if stage == "verify_fix":
                    return {"checks": [{
                        "issue_id": issue_id, "verified": True,
                        "note": "已核对产品交付描述与需求验收",
                    } for issue_id in (context.get("issue_ids") or [])]}
                return MockAgent.respond(self, stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=True)
            baseline.budget["review_rounds"] = 1
            issue = baseline._ensure_issue(
                role_id="tech", round_no=1, requirement_id="product",
                field_name="flow", kind="defect",
                text="产品交付启动描述同时给出两种方式",
                consequence="实现者不知道以哪种启动方式为准",
                suggestion="固定唯一启动方式",
                severity="blocking", blocking=True,
                extra={"target_refs": ["product.delivery_contract", "R-01.acceptance"],
                       "requirement_refs": ["product", "R-01"]})[0]
            checkpoint = _checkpoint(folder, baseline)
            agent = ProductRepairAgent()
            result = resume_final_gate(checkpoint, agent=agent)
            published = result.report["baseline"]
        self.assertEqual(result.report["status"], "published")
        self.assertIn("revise_draft", agent.stages)
        resolved = next(row for row in published["issues"] if row["id"] == issue["id"])
        self.assertEqual(resolved["status"], "resolved")
        self.assertNotEqual((resolved.get("resolution") or {}).get("verified_by"),
                            "rule_reevaluation")

    def test_business_conflict_with_valid_acceptance_is_not_auto_closed(self):
        class StopOnReviseAgent(MockAgent):
            def __init__(self):
                self.revise_calls = 0

            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    self.revise_calls += 1
                    raise ContractError("CLI_AUTH_REQUIRED", "stop before retry", "transport")
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=True)
            baseline.budget["review_rounds"] = 1
            added = baseline.add_reviews("tech", [{
                "requirement_id": "R-01", "field": "flow", "kind": "defect",
                "category": "requirement_defect",
                "target_refs": ["R-01.acceptance"], "requirement_refs": ["R-01"],
                "text": "业务冲突：验收文字可判定但不代表业务冲突已经解决",
                "consequence": "实际业务仍有两个互斥结果",
                "suggestion": "按业务冲突修订需求字段",
                "counterexample": "同一输入下实现 A 与实现 B 结果互斥",
                "severity": "blocking", "blocking": True,
            }], round_no=1)
            issue = added[0]
            checkpoint = _checkpoint(folder, baseline)
            agent = StopOnReviseAgent()
            with self.assertRaises(ContractError):
                resume_final_gate(checkpoint, agent=agent)
            saved = __import__("json").loads(
                (checkpoint.parent / "baseline.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(agent.revise_calls, 1)
        stored = next(row for row in saved["issues"] if row["id"] == issue["id"])
        self.assertEqual(stored["status"], "open")
        self.assertIsNone(stored.get("resolution"))
        self.assertFalse(any(issue["id"] in (entry.get("issue_ids") or [])
                             for entry in (saved.get("budget") or {}).get("rule_reevaluations") or []))

    def test_legacy_rule_reevaluation_closure_becomes_controlled_review_task(self):
        class VerifyOnlyAgent(MockAgent):
            def __init__(self):
                self.verify_calls = 0

            def respond(self, stage, role, context):
                if stage == "verify_fix":
                    self.verify_calls += 1
                    return {"checks": [{
                        "issue_id": issue_id, "verified": False,
                        "note": "受控复核：实际字段仍缺小数点统一规则",
                    } for issue_id in (context.get("issue_ids") or [])]}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=True)
            baseline.budget["review_rounds"] = 1
            issue = baseline._ensure_issue(
                role_id="tech", round_no=1, requirement_id="R-01",
                field_name="flow", kind="defect",
                text="角色提出的业务冲突", consequence="同一用例结果互斥",
                suggestion="核对实际字段", severity="blocking", blocking=True,
                extra={"target_refs": ["R-01.acceptance"],
                       "requirement_refs": ["R-01"]})[0]
            issue.update({
                "system": False,
                "status": "resolved", "revision_id": "REV-900",
                "resolution": {"verified_by": "rule_reevaluation",
                               "note": "旧版自动关闭",
                               "baseline_version": baseline.version},
            })
            baseline.revisions.append({
                "id": "REV-900", "issue_id": issue["id"], "requirement_id": "R-01",
                "action": "accept", "changed_fields": ["rules"], "reason": "旧修订",
                "before": {"rules": ["旧规则"]}, "after": {"rules": ["新规则"]},
                "baseline_version": baseline.version, "baseline_hash": baseline.hash,
            })
            checkpoint = _checkpoint(folder, baseline)
            agent = VerifyOnlyAgent()
            with self.assertRaises(ContractError):
                resume_final_gate(checkpoint, agent=agent)
            saved = __import__("json").loads(
                (checkpoint.parent / "baseline.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(agent.verify_calls, 1)
        stored = next(row for row in saved["issues"] if row["id"] == issue["id"])
        self.assertIn("legacy_rule_reevaluation", stored)
        self.assertEqual(stored["resolution_history"][-1]["verified_by"],
                         "rule_reevaluation")
        self.assertEqual(stored["controlled_review_task"]["kind"], "controlled_review")
        self.assertTrue(any(task["issue_id"] == issue["id"]
                            for task in (saved.get("budget") or {}).get(
                                "controlled_review_tasks") or []))


class LocalReviewAgent(RecordingReviewAgent):
    attempts = 0
    revise_again = False

    def respond(self, stage, role, context):
        if stage == 'baseline':
            return _baseline().to_json()
        if stage == 'revise_draft':
            self.attempts += 1
            revision = {'issue_id': context['issues'][0]['id'], 'requirement_id': 'R-01',
                        'action': 'refute', 'reason': '规则明确重复提交均新增一条记录', 'policy': 'default'}
            if self.attempts == 1:
                revision.update(action='accept', reason='明确重复提交规则',
                                changes={'rules': ['提交内容按输入原样保存', '重复提交均新增一条记录']})
            elif self.revise_again:
                revision.update(action='accept', reason='补充重复提交的保留规则',
                                changes={'rules': ['提交内容按输入原样保存', '重复提交均新增一条记录，不覆盖原记录']})
            return {'revisions': [revision]}
        if stage == 'verify_fix':
            return {'checks': [{'issue_id': issue_id, 'verified': self.attempts == 2,
                                'note': '规则已覆盖' if self.attempts == 2 else '请说明重复提交依据'}
                               for issue_id in context['issue_ids']]}
        return super().respond(stage, role, context)


class NormalPipelineReviewSchedulingTest(unittest.TestCase):
    def test_local_verification_closes_last_issue_before_current_review(self):
        for cycles, latest, new_defect in [(2, 2, False), (3, 2, False), (2, 3, False), (2, 2, True)]:
            with (self.subTest(cycles=cycles, latest=latest, new_defect=new_defect),
                  tempfile.TemporaryDirectory() as folder,
                  patch.dict(os.environ, {'IDEAFLOW_DISCUSSION_MAX_CYCLES': str(cycles)})):
                def review(role, context):
                    if context['baseline_version'] == 1:
                        return _review_issue()
                    if new_defect:
                        return _review_issue(field='trigger', target_refs=['R-01.trigger'],
                                             text='未明确离线提交触发方式', counterexample='断网时按钮不可用',
                                             suggestion='明确离线提交方式')
                    return {'role': role.id, 'issues': []}

                agent = LocalReviewAgent(issues_by_role={'ba': review})
                agent.revise_again = latest == 3
                result = run_discussion('记录并显示结果', out_dir=Path(folder), agent=agent, max_rounds=2)
                saved = result.report['baseline']
                self.assertEqual(agent.attempts, 2)
                self.assertEqual(saved['version'], latest)
                self.assertEqual(saved['budget']['progress_log'][1]['issues_resolved'], 1)
                self.assertEqual(saved['stop_reason'], 'review_defects_pending' if new_defect else '')
                roles = ['ba', 'user', 'tech', 'innovation', 'risk', 'skeptic']
                self.assertCountEqual([role for stage, role, version in agent.calls
                                       if stage == 'critique' and version == latest], roles)
                self.assertCountEqual([row['role'] for row in saved['reviews']
                                       if row['baseline_version'] == latest
                                       and row['baseline_hash'] == saved['hash']], roles)
                checks = {row['key']: row['passed'] for row in saved['gate']['checks']}
                self.assertTrue(checks['delivery_contract_reviewed'])
                self.assertEqual(checks['issues_closed'], not new_defect)
                self.assertEqual(saved['gate']['passed'], not new_defect)
                self.assertEqual(saved['status'], 'stopped' if new_defect else 'published')

    def test_last_round_revision_reviews_new_version_before_round_limit(self):
        class LastRoundAgent(RecordingReviewAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return _baseline(reviews=False).to_json()
                if stage == "critique" and context.get("review_task") is None:
                    self.calls.append((stage, role.id, context.get("baseline_version")))
                    if role.id == "user" and context.get("baseline_version") == 1:
                        return {"role": "user", "issues": [{
                            "requirement_id": "R-01", "field": "trigger",
                            "kind": "flow", "category": "requirement_defect",
                            "target_refs": ["R-01.trigger"],
                            "requirement_refs": ["R-01"],
                            "counterexample": "用户不知道如何提交输入",
                            "text": "触发方式不明确",
                            "consequence": "无法判断何时开始流程",
                            "suggestion": "明确提交按钮触发方式",
                            "severity": "blocking", "blocking": True,
                        }]}
                    return {"role": role.id, "issues": []}
                if stage == "revise_draft":
                    self.calls.append((stage, role.id, context.get("baseline_version")))
                    return {"revisions": [{
                        "issue_id": context["issues"][0]["id"], "action": "accept",
                        "requirement_id": "R-01",
                        "changes": {"trigger": "用户点击页面上的提交按钮"},
                        "reason": "明确触发方式", "policy": "default",
                    }]}
                if stage == "verify_fix":
                    return {"checks": [{
                        "issue_id": issue_id, "verified": True,
                        "note": "触发方式已明确",
                    } for issue_id in (context.get("issue_ids") or [])]}
                return MockAgent.respond(self, stage, role, context)

        with tempfile.TemporaryDirectory() as folder,                 patch.dict(os.environ, {"IDEAFLOW_DISCUSSION_MAX_CYCLES": "1"}):
            agent = LastRoundAgent()
            result = run_discussion(
                "记录并显示结果", out_dir=Path(folder), agent=agent,
                max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        published = result.report["baseline"]
        self.assertEqual(published["version"], 2)
        current = [row for row in published["reviews"]
                   if row.get("baseline_version") == 2
                   and row.get("baseline_hash") == published["hash"]]
        self.assertEqual({row["role"] for row in current},
                         {"ba", "user", "tech", "innovation", "risk", "skeptic"})
        self.assertTrue(any(row["review_protocol_version"] == REVIEW_PROTOCOL_VERSION
                            for row in current))
        self.assertIn(("revise_draft", "synthesizer", 1),
                      [call for call in agent.calls if call[0] == "revise_draft"])


if __name__ == "__main__":
    unittest.main()
