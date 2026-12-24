"""人工输入追溯、修订协议最小化与审查调度的生产路径回归。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ideaflow.agents import revision_protocol
from ideaflow.baseline import (
    Baseline, REQUIRED_REVIEW_ROLES, normalize_revision_output,
)
from ideaflow.change_requests import (
    ChangeRequestStore, process_pending_change_requests, sync_human_inputs,
)
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run as run_discussion
from ideaflow.resume import resume_final_gate
from ideaflow.storage import read_json, write_json

from tests.test_change_requests import (
    ScriptedAgent, _confirm_and_apply, _verify_request, gpa_patch, make_baseline,
    theme_patch,
)
from tests.test_review_scheduling import (
    RecordingReviewAgent, _baseline, _checkpoint, _review_issue,
)


class ChangeRequestTraceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "run-trace"
        self.root.mkdir()
        self.baseline = make_baseline()
        write_json(self.root / "baseline.json", self.baseline.to_json())
        self.store = ChangeRequestStore(self.root)

    def test_theme_and_gpa_both_change_global_field_without_auto_supersede(self):
        first, _ = self.store.submit(
            text="绩点改为五分制", actor="测试员", reason="教务口径",
            requirement_ids=["R-03"])
        agent = ScriptedAgent(gpa_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        _confirm_and_apply(self.store, self.root, self.baseline, first["id"], agent, round_no=2)
        _verify_request(self.baseline, self.root, first["id"], "ba")
        first_applied_version = next(
            row for row in self.store.list() if row["id"] == first["id"])["applied_version"]
        write_json(self.root / "baseline.json", self.baseline.to_json())

        def theme_also_changes_output_rules(context, _call=0):
            patch = theme_patch(context)
            revision = patch["revisions"][0]
            current_rules = str(
                (context["requirement_draft"].get("decision_table") or {}).get("output_rules")
                or "")
            revision["decision_updates"][0]["choice"] = "默认采用夜间深色主题"
            revision["decision_table"] = {
                "theme": "夜间深色",
                "output_rules": current_rules + "；默认主题为夜间深色",
            }
            revision["target_refs"].append("decision_table.output_rules")
            return patch

        second, _ = self.store.submit(
            text="界面主题改为深色", actor="测试员", reason="视觉要求")
        agent2 = ScriptedAgent(theme_also_changes_output_rules)
        process_pending_change_requests(self.root, self.baseline, round_no=3, agent=agent2)
        rows = {row["id"]: row for row in self.store.list()}
        self.assertEqual(rows[second["id"]]["status"], "pending_confirmation")
        self.assertEqual(rows[second["id"]].get("supersedes") or [], [])
        _confirm_and_apply(self.store, self.root, self.baseline, second["id"], agent2, round_no=4)

        rows = {row["id"]: row for row in self.store.list()}
        self.assertEqual(rows[first["id"]]["status"], "applied")
        self.assertEqual(rows[first["id"]]["resolution"]["verified_by"], "ba")
        self.assertEqual(rows[first["id"]]["applied_version"], first_applied_version)
        self.assertEqual(rows[first["id"]]["superseded_by"], "")
        self.assertNotIn(first["id"], rows[second["id"]].get("supersedes") or [])
        decisions = {row["id"]: row for row in self.baseline.decisions}
        self.assertIn("五分制", decisions["BDEC-002"]["choice"])
        self.assertIn("夜间深色", decisions["BDEC-001"]["choice"])
        output_rules = self.baseline.decision_table["output_rules"]
        self.assertIn("五分制", output_rules)
        self.assertIn("夜间深色", output_rules)

    def test_explicit_supersede_without_basis_is_not_applied(self):
        first, _ = self.store.submit(
            text="界面主题改为深色", actor="测试员", reason="视觉要求")
        agent = ScriptedAgent(theme_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        _confirm_and_apply(self.store, self.root, self.baseline, first["id"], agent, round_no=2)
        _verify_request(self.baseline, self.root, first["id"], "ba")
        write_json(self.root / "baseline.json", self.baseline.to_json())

        def theme_green(context, _call=0):
            patch = theme_patch(context)
            revision = patch["revisions"][0]
            revision["decision_updates"][0]["choice"] = "默认采用绿色主题"
            revision["decision_table"] = {"theme": "绿色"}
            revision["supersedes_input_ids"] = [first["id"]]
            return patch

        second, _ = self.store.submit(
            text="界面主题改为绿色", actor="测试员", reason="视觉要求更新")
        agent2 = ScriptedAgent(theme_green)
        process_pending_change_requests(self.root, self.baseline, round_no=3, agent=agent2)
        rows = {row["id"]: row for row in self.store.list()}
        self.assertEqual(rows[second["id"]]["status"], "pending_confirmation")
        self.assertEqual(rows[second["id"]].get("supersedes") or [], [])
        _confirm_and_apply(self.store, self.root, self.baseline, second["id"], agent2, round_no=4)
        rows = {row["id"]: row for row in self.store.list()}
        self.assertEqual(rows[first["id"]]["status"], "applied")
        self.assertEqual(rows[first["id"]]["resolution"]["verified_by"], "ba")
        self.assertEqual(rows[first["id"]]["superseded_by"], "")

    def test_legacy_path_overlap_supersede_is_corrected_with_trace(self):
        self.baseline.budget["applied_change_requests"] = [
            {"id": "CR-A", "changed_fields": ["decision_table.output_rules"],
             "supersedes": [], "applied_version": 4},
            {"id": "CR-B", "changed_fields": ["decision_table.output_rules"],
             "supersedes": ["CR-A"], "applied_version": 5},
        ]
        self.baseline.budget["applied_change_request_ids"] = ["CR-A", "CR-B"]
        base = {
            "run_id": self.root.name, "type": "change_request", "actor": "测试员",
            "submitted_version": 3, "submitted_hash": "", "preview": None,
            "confirmation": None, "supplements": [], "stale_previews": [],
            "candidate": None, "changed_fields": [], "affected_requirements": [],
            "supersedes": [], "supersede_bases": {}, "failure_stage": "", "error_code": "",
            "error": "", "resolution": None, "applied_version": None, "applied_hash": "",
            "progress": {}, "progress_log": [], "superseded_by": "",
            "created_at": "2026-12-22T10:00:00+08:00",
            "updated_at": "2026-12-22T10:00:00+08:00",
        }
        row_a = {
            **copy.deepcopy(base), "id": "CR-A", "sequence": 1,
            "text": "绩点改为五分制", "status": "superseded",
            "applied_version": 4, "applied_hash": "hash-a",
            "resolution": {"verified_by": "ba", "note": "独立复核通过",
                           "baseline_version": 4},
            "superseded_by": "CR-B", "superseded_reason": "",
            "candidate": {"status": "passed", "result_version": 4},
            "status_history": [
                {"status": "applied", "at": "2026-12-22T10:01:00+08:00", "detail": "已落实"},
                {"status": "superseded", "at": "2026-12-22T10:02:00+08:00",
                 "detail": "被 CR-B 替代"},
            ],
        }
        row_b = {
            **copy.deepcopy(base), "id": "CR-B", "sequence": 2,
            "text": "主题改为深色", "status": "applied",
            "applied_version": 5, "applied_hash": "hash-b",
            "resolution": {"verified_by": "user", "note": "独立复核通过",
                           "baseline_version": 5},
            "supersedes": ["CR-A"],
            "candidate": {"status": "passed", "result_version": 5},
            "status_history": [
                {"status": "applied", "at": "2026-12-22T10:02:00+08:00", "detail": "已落实"}],
        }
        write_json(self.root / "change_requests.json", {
            "run_id": self.root.name, "requests": [row_a, row_b]})

        sync_human_inputs(self.root, self.baseline)
        rows = {row["id"]: row for row in ChangeRequestStore(self.root).list()}
        self.assertEqual(rows["CR-A"]["status"], "applied")
        self.assertEqual(rows["CR-A"]["superseded_by"], "")
        self.assertEqual(rows["CR-A"]["resolution"]["verified_by"], "ba")
        self.assertEqual(rows["CR-A"]["applied_version"], 4)
        self.assertEqual(rows["CR-B"]["supersedes"], [])
        corrections = rows["CR-A"].get("supersede_corrections") or []
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0]["old_superseded_by"], "CR-B")
        self.assertEqual(corrections[0]["restored_status"], "applied")
        self.assertIn("CR-A", json.dumps(
            self.baseline.budget.get("supersede_corrections") or [], ensure_ascii=False))
        self.assertEqual(self.baseline.budget["applied_change_requests"][1]["supersedes"], [])

        # 重复同步不得重复追加修正记录或篡改复核结论。
        sync_human_inputs(self.root, self.baseline)
        again = {row["id"]: row for row in ChangeRequestStore(self.root).list()}
        self.assertEqual(len(again["CR-A"].get("supersede_corrections") or []), 1)
        self.assertEqual(again["CR-A"]["resolution"]["verified_by"], "ba")
        self.assertEqual(
            len([row for row in self.baseline.budget.get("supersede_corrections") or []
                 if row.get("prior_request_id") == "CR-A"]), 1)


class RevisionProtocolMinimalTest(unittest.TestCase):
    def _context(self, baseline, issue):
        return {
            "issue_ids": [issue["id"]],
            "requirement_ids": [row["id"] for row in baseline.requirements],
            "requirement_draft": baseline.task_view_draft(),
            "issues": [baseline.task_view_issue(issue)],
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
        }

    def _issue(self, baseline, target_refs, field_name="rules"):
        return baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-03", field_name=field_name,
            kind="defect", text="需要更新口径", consequence="口径不一致",
            suggestion="更新来源实体", severity="blocking", blocking=True,
            extra={"target_refs": list(target_refs), "requirement_refs": ["R-03"]})[0]

    def test_partial_decision_and_assumption_updates_preserve_unchanged_fields(self):
        baseline = make_baseline()
        issue = self._issue(
            baseline, ["R-03.rules", "BDEC-002.choice", "ASM-003.text"])
        context = self._context(baseline, issue)
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept",
            "requirement_id": "R-03",
            "changes": {"rules": ["绩点按五分制计算"]},
            "decision_updates": [{
                "action": "update", "id": "BDEC-002",
                "choice": "绩点按五分制计算",
                "change_reason": "人工明确要求改为五分制",
            }],
            "assumption_updates": [{
                "action": "update", "id": "ASM-003",
                "text": "绩点按五分制学分加权计算",
                "change_reason": "同步更新假设",
            }],
            "target_refs": ["R-03.rules", "BDEC-002.choice", "ASM-003.text"],
            "reason": "按人工要求更新口径", "policy": "default",
        }]}
        normalized = normalize_revision_output(raw, context=context)["revisions"]
        decision_update = normalized[0]["decision_updates"][0]
        self.assertEqual(decision_update["change_reason"], "人工明确要求改为五分制")
        self.assertNotIn("scope", decision_update)
        self.assertNotIn("reason", decision_update)
        self.assertNotIn("policy", decision_update)
        assumption_update = normalized[0]["assumption_updates"][0]
        self.assertNotIn("verify_by", assumption_update)
        self.assertEqual(assumption_update["change_reason"], "同步更新假设")

        before = copy.deepcopy(baseline.decisions)
        before_assumption = copy.deepcopy(next(
            row for row in baseline.assumptions if row["id"] == "ASM-003"))
        applied = baseline.apply_revisions(normalized, round_no=1)
        self.assertIn(issue["id"], applied["applied"])
        self.assertEqual(applied["rejected"], [])
        decision = next(row for row in baseline.decisions if row["id"] == "BDEC-002")
        old = next(row for row in before if row["id"] == "BDEC-002")
        self.assertEqual(decision["choice"], "绩点按五分制计算")
        self.assertEqual(decision["scope"], old["scope"])
        self.assertEqual(decision["reason"], old["reason"])
        self.assertEqual(decision["policy"], old["policy"])
        assumption = next(row for row in baseline.assumptions if row["id"] == "ASM-003")
        self.assertEqual(assumption["text"], "绩点按五分制学分加权计算")
        self.assertEqual(assumption["verify_by"], before_assumption["verify_by"])

    def test_decision_or_assumption_update_requires_reason_and_change(self):
        draft = {
            "product": {}, "decision_table": {},
            "requirements": [{"id": "R-01", "text": "需求", "rules": ["原规则"],
                              "acceptance": ["原验收"]}],
            "assumptions": [{"id": "ASM-001", "text": "原假设", "verify_by": "原验证"}],
            "decisions": [{"id": "BDEC-001", "scope": "原范围", "choice": "原选择",
                           "reason": "原理由", "policy": "default"}],
        }
        context = {"issue_ids": ["ISS-001"], "requirement_ids": ["R-01"],
                   "requirement_draft": draft,
                   "issues": [{"id": "ISS-001", "requirement_id": "R-01",
                               "field": "rules", "target_refs": ["R-01.rules"]}],
                   "baseline_version": 1, "baseline_hash": "h"}
        base = {"issue_id": "ISS-001", "action": "accept", "requirement_id": "R-01",
                "changes": {"rules": ["新规则"]}, "reason": "修订",
                "target_refs": ["R-01.rules"]}
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output({"revisions": [{
                **base, "decision_updates": [{
                    "action": "update", "id": "BDEC-001",
                    "change_reason": "只给理由不改字段"}]}]}, context=context)
        self.assertEqual(caught.exception.code, "INVALID_FIELD")
        # 未重复填写 scope/reason/policy 的局部更新合法；修订理由由程序取条目或修订项理由。
        normalized = normalize_revision_output({"revisions": [{
            **base, "decision_updates": [{
                "action": "update", "id": "BDEC-001", "choice": "新选择"}]}]},
            context=context)["revisions"]
        update = normalized[0]["decision_updates"][0]
        self.assertEqual(update["choice"], "新选择")
        self.assertNotIn("scope", update)
        self.assertNotIn("reason", update)
        self.assertNotIn("policy", update)
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output({"revisions": [{
                **base, "assumption_updates": [{
                    "action": "update", "id": "ASM-001", "text": ""}]}]},
                context=context)
        self.assertEqual(caught.exception.code, "INVALID_FIELD")

    def test_invalid_acceptance_ids_are_not_fuzzy_mapped(self):
        draft = {
            "product": {}, "decision_table": {},
            "requirements": [{
                "id": "R-01", "text": "需求", "rules": ["原规则"],
                "acceptance": ["点击提交后显示结果"],
                "acceptance_ids": ["ACC-R-01-01"],
            }],
            "assumptions": [], "decisions": [],
        }
        context = {"issue_ids": ["ISS-001"], "requirement_ids": ["R-01"],
                   "requirement_draft": draft,
                   "issues": [{"id": "ISS-001", "requirement_id": "R-01",
                               "field": "acceptance",
                               "target_refs": ["R-01.acceptance"]}],
                   "baseline_version": 1, "baseline_hash": "h"}
        base = {"issue_id": "ISS-001", "action": "accept", "requirement_id": "R-01",
                "acceptance_requirement_id": "R-01",
                "reason": "更新验收", "target_refs": ["R-01.acceptance"]}
        for bogus in ("R-1-AC-1", "点击提交后显示结果", "ACC-R-01-99"):
            with self.assertRaises(ContractError) as caught:
                normalize_revision_output({"revisions": [{
                    **base, "acceptance_changes": [{
                        "id": bogus, "action": "update",
                        "text": "点击提交后页面显示结果", "reason": "删除歧义"}]}]},
                    context=context)
            self.assertEqual(caught.exception.code, "UNKNOWN_ACCEPTANCE_ITEM")

    def test_protocol_examples_use_minimal_update_fields(self):
        baseline = make_baseline()
        issue = self._issue(
            baseline, ["BDEC-002.choice", "ASM-003.text"],
            field_name="general")
        hint, _rule = revision_protocol(self._context(baseline, issue))
        payload = json.loads(hint)
        revision = payload["revisions"][0]
        self.assertEqual(revision["decision_updates"][0]["change_reason"], "修改依据")
        self.assertNotIn("scope", revision["decision_updates"][0])
        self.assertNotIn("reason", revision["decision_updates"][0])
        self.assertNotIn("verify_by", revision["assumption_updates"][0])
        self.assertEqual(revision["assumption_updates"][0]["change_reason"], "修改依据")


class ReviewSchedulingScopeTest(unittest.TestCase):
    def _apply_local_revision(self, baseline, *, field_name, target_ref, new_value):
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name=field_name,
            kind="defect", text="字段不明确", consequence="实现分歧",
            suggestion="明确字段", severity="blocking", blocking=True,
            extra={"target_refs": [target_ref], "requirement_refs": ["R-01"]})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
            "requirement_draft": baseline.task_view_draft(),
            "issues": [baseline.task_view_issue(issue)],
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {field_name: new_value} if field_name != "product.delivery_contract"
            else {},
            "reason": "修订", "policy": "default", "target_refs": [target_ref],
        }]}
        if field_name == "product.delivery_contract":
            raw["revisions"][0].pop("requirement_id", None)
            raw["revisions"][0]["product_changes"] = {
                "delivery_contract": {"entry": "main.py"}}
        normalized = normalize_revision_output(raw, context=context)["revisions"]
        applied = baseline.apply_revisions(normalized, round_no=1)
        self.assertIn(issue["id"], applied["applied"])
        return issue

    def test_local_trigger_revision_schedules_only_affected_roles(self):
        baseline = _baseline(reviews=False)
        baseline.requirement("R-01")["trigger"] = "用户提交输入内容"
        self._apply_local_revision(
            baseline, field_name="trigger", target_ref="R-01.trigger",
            new_value="用户点击页面上的提交按钮")
        scope = baseline.review_scope_for_current_version()
        self.assertIsNotNone(scope)
        self.assertFalse(scope["global"])
        self.assertEqual(scope["roles"], ["ba", "user", "tech"])
        self.assertEqual(baseline.scheduled_review_roles(), ["ba", "user", "tech"])
        self.assertEqual(baseline.missing_scheduled_review_roles(),
                         ["ba", "user", "tech"])
        self.assertEqual(baseline.pending_review_roles(),
                         ["innovation", "risk", "skeptic"])
        pending = baseline.budget.get("pending_review") or {}
        self.assertEqual(pending.get("pending_roles"),
                         ["innovation", "risk", "skeptic"])

        pending_issue = baseline.issues[-1]
        baseline.apply_verifications([{
            "issue_id": pending_issue["id"], "verified": True,
            "note": "触发方式已明确"}], role_id="ba")
        baseline.add_reviews_for_all(roles=("ba", "user", "tech"))
        self.assertEqual(baseline.missing_scheduled_review_roles(), [])
        self.assertEqual(baseline.pending_review_roles(),
                         ["innovation", "risk", "skeptic"])
        gate = baseline.evaluate_gate()
        self.assertEqual(gate["failure_classes"].get("role_reviews"), "review_pending")
        baseline.add_reviews_for_all(roles=("innovation", "risk", "skeptic"))
        self.assertEqual(baseline.missing_review_roles(), [])
        self.assertTrue(baseline.evaluate_gate()["passed"])

    def test_global_decision_table_change_expands_full_review(self):
        baseline = _baseline(reviews=False)
        baseline.decision_table = {"result_rule": "旧规则"}
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="全局表需要更新", consequence="规则不一致",
            suggestion="更新决策表", severity="blocking", blocking=True,
            extra={"target_refs": ["decision_table.result_rule",
                                   "R-01.rules"],
                   "requirement_refs": ["R-01"]})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
            "requirement_draft": baseline.task_view_draft(),
            "issues": [baseline.task_view_issue(issue)],
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["提交内容按输入原样保存并立即显示"]},
            "decision_table": {"result_rule": "保存后立即显示结果"},
            "reason": "更新全局表", "policy": "default",
            "target_refs": ["decision_table.result_rule", "R-01.rules"],
        }]}
        normalized = normalize_revision_output(raw, context=context)["revisions"]
        applied = baseline.apply_revisions(normalized, round_no=1)
        self.assertIn(issue["id"], applied["applied"])
        scope = baseline.review_scope_for_current_version()
        self.assertTrue(scope["global"])
        self.assertEqual(baseline.scheduled_review_roles(), list(REQUIRED_REVIEW_ROLES))
        self.assertEqual(baseline.pending_review_roles(), [])


class PipelineScopedReviewTest(unittest.TestCase):
    def test_local_revision_uses_scoped_review_then_final_full_review(self):
        class ScopedAgent(RecordingReviewAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return _baseline(reviews=False).to_json()
                if stage == "critique" and context.get("review_task") is None:
                    version = context.get("baseline_version")
                    self.calls.append((stage, role.id, version))
                    if role.id == "user" and version == 1:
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
                    if role.id == "ba" and version == 2:
                        return {"role": "ba", "issues": [{
                            "requirement_id": "R-01", "field": "rules",
                            "kind": "defect", "category": "requirement_defect",
                            "target_refs": ["R-01.rules"],
                            "requirement_refs": ["R-01"],
                            "counterexample": "重复提交时结果不确定",
                            "text": "重复提交规则不明确",
                            "consequence": "同一输入出现两种显示结果",
                            "suggestion": "补充重复提交规则",
                            "severity": "blocking", "blocking": True,
                        }]}
                    return {"role": role.id, "issues": []}
                if stage == "revise_draft":
                    self.calls.append((stage, role.id, context.get("baseline_version")))
                    issue = context["issues"][0]
                    if issue.get("field") == "trigger":
                        return {"revisions": [{
                            "issue_id": issue["id"], "action": "accept",
                            "requirement_id": "R-01",
                            "changes": {"trigger": "用户点击页面上的提交按钮"},
                            "reason": "明确触发方式", "policy": "default",
                        }]}
                    return {"revisions": [{
                        "issue_id": issue["id"], "action": "accept",
                        "requirement_id": "R-01",
                        "changes": {"rules": ["提交内容按输入原样保存，重复提交显示最后一次结果"]},
                        "reason": "补充重复提交规则", "policy": "default",
                    }]}
                if stage == "verify_fix":
                    return {"checks": [{
                        "issue_id": issue_id, "verified": True,
                        "note": "修订已落实",
                    } for issue_id in (context.get("issue_ids") or [])]}
                return super().respond(stage, role, context)

        agent = ScopedAgent()
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                os.environ, {"IDEAFLOW_DISCUSSION_MAX_CYCLES": "2",
                             "IDEAFLOW_ROLE_WORKERS": "1"}):
            result = run_discussion(
                "记录并显示结果", out_dir=Path(folder), agent=agent,
                max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        published = result.report["baseline"]
        critique_versions: dict[int, set[str]] = {}
        for stage, role_id, version in agent.calls:
            if stage == "critique":
                critique_versions.setdefault(int(version or 0), set()).add(role_id)
        self.assertEqual(critique_versions.get(1), set(REQUIRED_REVIEW_ROLES))
        self.assertEqual(critique_versions.get(2), {"ba", "user", "tech"})
        self.assertEqual(critique_versions.get(3), set(REQUIRED_REVIEW_ROLES))
        current_reviews = {
            row["role"] for row in published["reviews"]
            if row.get("baseline_version") == published["version"]
            and row.get("baseline_hash") == published["hash"]}
        self.assertEqual(current_reviews, set(REQUIRED_REVIEW_ROLES))
        scoped = [row for row in published["budget"].get("review_schedule_log") or []
                  if row.get("version") == 2 and row.get("requested_mode") == "scoped"]
        self.assertTrue(scoped)
        self.assertEqual(scoped[0]["scope_roles"], ["ba", "user", "tech"])
        self.assertEqual(sorted(scoped[0]["deferred_roles"]),
                         sorted(["innovation", "risk", "skeptic"]))
        metrics = published["budget"]["call_metrics"]["review"]
        events = [row for row in metrics["events"]
                  if row.get("context") == "pipeline"]
        scoped_events = [row for row in events if row.get("version") == 2]
        self.assertTrue(scoped_events)
        self.assertEqual(sorted(scoped_events[0]["roles"]), ["ba", "tech", "user"])
        self.assertEqual(scoped_events[0]["planned"], 3)
        self.assertEqual(scoped_events[0]["actual"], 3)


class ReviewConcurrencyAndMetricsTest(unittest.TestCase):
    def test_resume_review_records_planned_and_actual_calls(self):
        with tempfile.TemporaryDirectory() as folder:
            baseline = _baseline(reviews=False)
            checkpoint = _checkpoint(folder, baseline)
            agent = RecordingReviewAgent()
            result = resume_final_gate(checkpoint, agent=agent)
            published = result.board.baseline
            metrics = published["budget"]["call_metrics"]["review"]
            self.assertEqual(metrics["planned_calls"], 6)
            self.assertEqual(metrics["actual_calls"], 6)
            events = [row for row in metrics["events"] if row.get("context") == "resume"]
            self.assertEqual(len(events), 1)
            self.assertEqual(sorted(events[0]["roles"]),
                             sorted(REQUIRED_REVIEW_ROLES))
            again_agent = RecordingReviewAgent()
            again = resume_final_gate(checkpoint, agent=again_agent)
            self.assertEqual(again_agent.calls, [])
            again_metrics = again.board.baseline["budget"]["call_metrics"]["review"]
            self.assertEqual(again_metrics["planned_calls"], 6)
            self.assertEqual(again_metrics["actual_calls"], 6)

    def test_pipeline_reviews_run_concurrently_and_keep_metrics(self):
        class ConcurrentReviewAgent(RecordingReviewAgent):
            def __init__(self):
                super().__init__()
                self.lock = threading.Lock()
                self.active = 0
                self.max_active = 0

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return _baseline(reviews=False).to_json()
                if stage == "critique" and context.get("review_task") is None:
                    with self.lock:
                        self.active += 1
                        self.max_active = max(self.max_active, self.active)
                    time.sleep(0.08)
                    with self.lock:
                        self.active -= 1
                    return {"role": role.id, "issues": []}
                return super().respond(stage, role, context)

        agent = ConcurrentReviewAgent()
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                os.environ, {"IDEAFLOW_DISCUSSION_MAX_CYCLES": "1",
                             "IDEAFLOW_ROLE_WORKERS": "3"}):
            result = run_discussion(
                "记录并显示结果", out_dir=Path(folder), agent=agent,
                max_rounds=2)
        self.assertGreaterEqual(agent.max_active, 2)
        budget = result.report["baseline"]["budget"]
        metrics = budget["call_metrics"]["review"]
        self.assertEqual(metrics["planned_calls"], 6)
        self.assertEqual(metrics["actual_calls"], 6)
        event = next(row for row in metrics["events"]
                     if row.get("context") == "pipeline")
        self.assertEqual(sorted(event["roles"]), sorted(REQUIRED_REVIEW_ROLES))


if __name__ == "__main__":
    unittest.main()
