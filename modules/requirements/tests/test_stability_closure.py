"""需求讨论稳定性闭环：行为冲突候选、门禁分类、重试唯一管理、进展与恢复。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.baseline import (
    Baseline, mock_baseline_output, normalize_baseline_output,
    normalize_delivery_contract, normalize_revision_output,
)
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run as run_discussion, save_checkpoint
from ideaflow.resume import resume_final_gate
from ideaflow.roles import role_card, role_doc_versions
from ideaflow.snapshot import build as build_snapshot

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


def make_baseline(*, decisions=None, decision_table=None, reviews=True):
    b = Baseline(
        idea="做一个加法计算器",
        constraints=[],
        product={
            "goal": "做一个加法计算器", "target_users": ["普通用户"],
            "scenarios": ["终端计算"], "platform": ["命令行终端"],
            "non_goals": [], "delivery_contract": deepcopy(CONTRACT),
        },
        requirements=[deepcopy(REQUIREMENT)],
        decisions=list(decisions or []),
        decision_table=dict(decision_table or {}),
    )
    if reviews:
        b.add_reviews_for_all(round_no=1)
    return b


class BehaviorCandidateTest(unittest.TestCase):
    def test_mirror_and_different_condition_are_not_direct_conflicts(self):
        choice = ("验收用例之间默认共享累积内存状态、按清单顺序累积执行；"
                  "并发冲突等需隔离的用例须显式标注复位后在空状态下独立执行，"
                  "预期写为与累积状态无关的相对量")
        b = make_baseline(
            decisions=[{"id": "BDEC-015", "scope": "验收用例状态隔离",
                        "choice": choice, "reason": "默认", "policy": "default",
                        "decision_key": "", "requirement_id": "", "issue_id": ""}],
            decision_table={"acceptance_state": choice + "，使并发防线不依赖执行顺序。"})
        check = next(row for row in b.evaluate_gate()["checks"]
                     if row["key"] == "contradictory_behaviors")
        self.assertTrue(check["passed"], check["detail"])
        self.assertFalse([row for row in b.constraint_review_candidates
                          if row.get("kind") == "behavior"])

        c = make_baseline(decisions=[
            {"id": "BDEC-001", "scope": "成功时", "choice": "允许保存记录",
             "reason": "默认", "policy": "default", "decision_key": "ok",
             "requirement_id": "R-01", "issue_id": ""},
            {"id": "BDEC-002", "scope": "失败时", "choice": "禁止保存记录",
             "reason": "默认", "policy": "default", "decision_key": "fail",
             "requirement_id": "R-01", "issue_id": ""},
        ])
        check = next(row for row in c.evaluate_gate()["checks"]
                     if row["key"] == "contradictory_behaviors")
        self.assertTrue(check["passed"], check["detail"])
        self.assertFalse([row for row in c.constraint_review_candidates
                          if row.get("kind") == "behavior"])

    def test_same_condition_conflict_is_reviewed_not_decided_by_keywords(self):
        b = make_baseline(decisions=[
            {"id": "BDEC-001", "scope": "提交后结果", "choice": "提交后允许保存记录",
             "reason": "默认", "policy": "default", "decision_key": "a",
             "requirement_id": "R-01", "issue_id": ""},
            {"id": "BDEC-002", "scope": "提交后结果", "choice": "提交后禁止保存记录",
             "reason": "默认", "policy": "default", "decision_key": "b",
             "requirement_id": "R-01", "issue_id": ""},
        ])
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"]
                     if row["key"] == "contradictory_behaviors")
        self.assertFalse(check["passed"])
        self.assertIn("CAND-", check["detail"])
        self.assertEqual(gate["failure_classes"]["contradictory_behaviors"],
                         "candidate_pending")
        candidate = next(row for row in b.constraint_review_candidates
                         if row.get("kind") == "behavior")
        self.assertEqual(candidate["status"], "open")
        self.assertTrue(candidate["left_hash"] and candidate["right_hash"])
        self.assertTrue(candidate["question"])

        cid = candidate["id"]
        b.apply_constraint_reviews("ba", [{
            "candidate_id": cid, "verdict": "compatible",
            "same_condition": True, "same_action": True,
            "evidence": "两条分别描述成功与失败两个不同行为维度，可同时成立",
        }])
        self.assertEqual(candidate["status"], "compatible")
        self.assertTrue(b.evaluate_gate()["passed"])

        # 被引用内容改变后，旧的兼容结论失效，需要重新复核。
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="product", field_name="decision",
            kind="defect", text="决定措辞需更新", consequence="实现歧义",
            suggestion="更新决定", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        revisions = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "product",
            "decision_updates": [{
                "action": "update", "id": "BDEC-001", "scope": "提交后结果",
                "choice": "提交后允许保存记录并展示成功反馈",
                "reason": "更新决定措辞", "policy": "default",
            }],
            "reason": "更新决定", "policy": "default",
        }]}, context=ctx)["revisions"]
        self.assertEqual(b.apply_revisions(revisions, round_no=1)["applied"],
                         [issue["id"]])
        changed = next(row for row in b.constraint_review_candidates
                       if row.get("id") == cid)
        self.assertEqual(changed["status"], "open")
        self.assertEqual(changed["reviews"], [])
        self.assertTrue(changed["history"])

    def test_behavior_conflict_issue_and_insufficient_not_fake_pass(self):
        b = make_baseline(decisions=[
            {"id": "BDEC-001", "scope": "提交后结果", "choice": "提交后允许保存记录",
             "reason": "默认", "policy": "default", "decision_key": "a",
             "requirement_id": "R-01", "issue_id": ""},
            {"id": "BDEC-002", "scope": "提交后结果", "choice": "提交后禁止保存记录",
             "reason": "默认", "policy": "default", "decision_key": "b",
             "requirement_id": "R-01", "issue_id": ""},
        ])
        b.evaluate_gate()
        cid = next(row["id"] for row in b.constraint_review_candidates
                   if row.get("kind") == "behavior")
        b.apply_constraint_reviews("ba", [{
            "candidate_id": cid, "verdict": "conflict", "same_condition": True,
            "same_action": True, "evidence": "同一提交结果同一条件同时允许和禁止保存",
            "suggestion": "统一为允许保存", "suggested_target": "BDEC-002.choice",
        }])
        candidate = next(row for row in b.constraint_review_candidates
                         if row.get("id") == cid)
        self.assertEqual(candidate["status"], "conflict")
        issue = b.issue(candidate["issue_id"])
        self.assertEqual(issue["kind"], "behavior_conflict")
        self.assertTrue(issue["blocking"])
        self.assertIn("failure_classes", b.evaluate_gate())

        # 信息不足两次后保留 uncertain，不伪造通过。
        b2 = make_baseline(decision_table={
            "a": "该操作允许保存记录",
            "b": "该操作禁止保存记录",
        })
        b2.evaluate_gate()
        cid2 = next(row["id"] for row in b2.constraint_review_candidates
                    if row.get("kind") == "behavior")
        for _ in range(2):
            b2.apply_constraint_reviews("tech", [{
                "candidate_id": cid2, "verdict": "insufficient",
                "same_condition": False, "same_action": True,
                "evidence": "无法确定两个条目是否同一适用条件",
            }])
        candidate2 = next(row for row in b2.constraint_review_candidates
                          if row.get("id") == cid2)
        self.assertEqual(candidate2["status"], "uncertain")
        self.assertEqual(b2.pending_behavior_candidates(), [])
        gate2 = b2.evaluate_gate()
        self.assertFalse(gate2["passed"])
        self.assertEqual(gate2["failure_classes"]["contradictory_behaviors"],
                         "candidate_pending")


class GateClassificationTest(unittest.TestCase):
    def test_each_failed_check_has_actionable_class(self):
        no_reviews = make_baseline(reviews=False)
        gate = no_reviews.evaluate_gate()
        self.assertFalse(gate["passed"])
        self.assertEqual(gate["failure_classes"]["role_reviews"], "review_pending")
        self.assertFalse(gate["stop"])

        broken = make_baseline()
        broken.product["delivery_contract"] = {"app_type": "cli"}
        gate = broken.evaluate_gate()
        self.assertEqual(gate["failure_classes"]["delivery_contract_valid"],
                         "repair_required")

        blocked = make_baseline()
        blocked.issues.append({
            "id": "ISS-900", "role": "system", "round": 1,
            "requirement_id": "R-01", "field": "precondition",
            "kind": "precondition", "text": "外部账号尚未提供",
            "consequence": "无法联调", "suggestion": "等待提供", "severity": "blocking",
            "blocking": True, "status": "blocked", "revision_id": None, "resolution": None,
        })
        gate = blocked.evaluate_gate()
        self.assertEqual(gate["failure_classes"]["no_blocked"], "external_blocked")
        self.assertTrue(gate["stop"])


class RetryAndProgressTest(unittest.TestCase):
    def test_llm_adapter_does_not_retry_when_pipeline_owns_retry(self):
        calls = []

        def transport(messages, temperature, json_mode):
            calls.append(1)
            return '{"claims": []}', {}

        agent = LLMAgent(model="test", api_key="test-key", retries=2,
                         transport=transport)
        with self.assertRaises(ContractError) as caught:
            agent.respond("diverge", role_card("ba"),
                          {"idea": "测试", "_retry_owner": "pipeline"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(caught.exception.code, "LLM_BAD_OUTPUT")
        self.assertEqual(caught.exception.raw_output, '{"claims": []}')
        self.assertEqual(caught.exception.stage, "diverge")

        calls.clear()
        with self.assertRaises(ContractError):
            agent.respond("diverge", role_card("ba"), {"idea": "测试"})
        self.assertEqual(len(calls), 3)

    def test_initial_draft_repair_gets_field_error_without_full_raw_output(self):
        class CaptureRepair(MockAgent):
            name = "capture-repair"

            def __init__(self):
                self.baseline_contexts = []

            def respond(self, stage, role, context):
                if stage == "baseline":
                    self.baseline_contexts.append(deepcopy(context))
                    if len(self.baseline_contexts) == 1:
                        raw = mock_baseline_output("做一个加法计算器")
                        raw["requirements"] = []
                        return raw
                return super().respond(stage, role, context)

        agent = CaptureRepair()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
            attempts = json.loads((result.out_dir / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(len(agent.baseline_contexts), 2)
        repair = agent.baseline_contexts[1]
        self.assertNotIn("previous_raw_output", repair)
        self.assertNotIn("previous_parse_result", repair)
        self.assertEqual(repair["patch_targets"], ["requirements"])
        self.assertEqual(repair["current_value"], [])
        self.assertEqual(repair["validation_error"]["code"], "INITIAL_DRAFT_INVALID")
        self.assertEqual(repair["validation_error"]["field_path"], "requirements")
        self.assertEqual(repair["validation_error"]["actual_type"], "list")
        self.assertEqual(attempts[0]["raw_output"]["requirements"], [])
        self.assertEqual(attempts[0]["field_path"], "requirements")
        self.assertEqual(attempts[0]["stage"], "baseline")
        self.assertIn("source_version", attempts[0])
        self.assertLessEqual(len(attempts), 3)

    def test_version_increase_without_verified_closure_is_not_progress(self):
        b = make_baseline()
        before = b.progress_signature()
        b.version += 1
        b.requirements[0]["rules"].append("只改措辞")
        self.assertEqual(b.progress_signature(), before)

    def test_second_failed_fix_triggers_diagnosis(self):
        class NeverVerify(MockAgent):
            name = "never-verify"

            def __init__(self):
                self.diagnosis_calls = []
                self.rev_calls = 0

            def respond(self, stage, role, context):
                if stage == "verify_fix":
                    checks = []
                    for case in context.get("cases") or []:
                        issue = case.get("issue") or {}
                        checks.append({"issue_id": issue.get("id"), "verified": False,
                                       "note": "修订后仍未覆盖原反例"})
                    return {"role": role.id, "checks": checks}
                if stage == "revise_draft":
                    self.rev_calls += 1
                    revisions = []
                    for issue in context.get("issues") or []:
                        field = issue.get("target_field") or issue.get("field") or "rules"
                        if field == "exceptions":
                            changes = {"exceptions": [f"第{self.rev_calls}次异常边界提示"]}
                        elif field == "acceptance":
                            changes = {"acceptance": [f"输入：第{self.rev_calls}次 → 预期：明确结果"]}
                        elif field == "rules":
                            changes = {"rules": [f"第{self.rev_calls}次规则"]}
                        else:
                            changes = {"rules": [f"第{self.rev_calls}次规则"]}
                        revisions.append({
                            "issue_id": issue["id"], "action": "accept",
                            "requirement_id": issue.get("requirement_id")
                            if issue.get("requirement_id") != "product" else "",
                            "changes": changes,
                            "reason": "针对失败复核局部重修", "policy": "default",
                        })
                    return {"revisions": revisions}
                if stage == "critique" and context.get("review_task") == "root_cause_diagnosis":
                    self.diagnosis_calls.append(context.get("issue_ids"))
                return super().respond(stage, role, context)

        agent = NeverVerify()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
        baseline = result.report["baseline"]
        self.assertEqual(result.report["status"], "stopped")
        self.assertTrue(agent.diagnosis_calls)
        self.assertTrue(baseline["budget"].get("diagnoses"))
        self.assertTrue(any(row.get("fix_attempts", 0) >= 2
                            for row in baseline["issues"]))
        self.assertTrue(any(row.get("failed_fixes")
                            for row in baseline["issues"]))
        log = baseline["budget"].get("progress_log") or []
        self.assertTrue(log)
        self.assertTrue(any(item.get("effective") is False and
                            item.get("version_after", 0) > item.get("version_before", 0)
                            for item in log))


class ResumeClosureTest(unittest.TestCase):
    def test_resume_preserves_failure_history_fills_reviews_and_records_recovery(self):
        b = make_baseline(reviews=False)
        b.version = 2
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则需明确禁止保存时的提示",
            consequence="实现会分叉", suggestion="补充失败提示规则",
            severity="blocking")[0]
        issue["fix_attempts"] = 2
        issue["failed_fixes"] = [
            {"attempt": 1, "note": "第一次复核未通过", "role": "ba"},
            {"attempt": 2, "note": "第二次复核未通过", "role": "ba"},
        ]
        issue["counterexample"] = "输入非法算式时没有提示"
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-recover"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])

            class ResumeAgent(MockAgent):
                name = "resume-agent"

                def respond(self, stage, role, context):
                    if stage == "critique" and context.get("review_task") == "root_cause_diagnosis":
                        return {"role": role.id, "issue_id": context["issue_ids"][0],
                                "handling": "coordinator_default",
                                "root_cause": "已两次未解决，需要明确失败提示规则",
                                "evidence": "两次复核均未通过",
                                "next_action": "补一条失败提示规则",
                                "suggested_change": "rules"}
                    return super().respond(stage, role, context)

            result = resume_final_gate(checkpoint, agent=ResumeAgent())
            self.assertEqual(result.report["status"], "published")
            recovered = result.board.baseline
            self.assertTrue(recovered["gate"]["passed"])
            saved_issue = next(row for row in recovered["issues"]
                               if row["id"] == issue["id"])
            self.assertEqual(saved_issue["status"], "resolved")
            self.assertGreaterEqual(saved_issue["fix_attempts"], 2)
            self.assertEqual(len(saved_issue["failed_fixes"]), 2)
            self.assertTrue(saved_issue.get("diagnosis"))
            current_roles = {
                row["role"] for row in recovered["reviews"]
                if row.get("baseline_version") == recovered["version"]
                and row.get("baseline_hash") == recovered["hash"]}
            self.assertEqual(current_roles,
                             {"ba", "user", "tech", "innovation", "risk", "skeptic"})
            recovery = json.loads((target / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(recovery["old_version"], 2)
            self.assertTrue(recovery["archived_failed_checkpoint"])
            self.assertTrue((target / recovery["archived_failed_checkpoint"]).is_file())
            self.assertTrue(recovery["rechecked_gate"]["passed"])
            self.assertTrue(recovery.get("rule_version", {}).get("baseline_py_hash"))

            snapshot = build_snapshot("做一个加法计算器", constraints=[],
                                      board=result.board).confirm("agent_consensus")
            self.assertEqual(snapshot.status, "confirmed")
            req_items = [row for row in snapshot.items
                         if row.get("type") == "requirement"]
            self.assertTrue(req_items)
            self.assertTrue(all(row["source"].get("baseline_hash") == recovered["hash"]
                                for row in req_items))
            self.assertTrue(all(row["source"].get("baseline_version")
                                == recovered["version"] for row in req_items))

    def test_final_review_finding_real_issue_blocks_publish(self):
        class FinalIssueAgent(MockAgent):
            name = "final-issue"

            def respond(self, stage, role, context):
                if stage == "critique" and context.get("requirement_draft"):
                    draft = context["requirement_draft"]
                    if draft.get("version", 1) == 1:
                        return {"role": role.id, "issues": [{
                            "requirement_id": "R-01", "field": "acceptance",
                            "kind": "acceptance", "category": "requirement_defect",
                            "target_refs": ["R-01.acceptance"], "requirement_refs": ["R-01"],
                            "counterexample": "验收未写失败输入时的结果",
                            "text": "验收失败结果未写清",
                            "consequence": "验收无法判定", "suggestion": "补充失败结果",
                            "severity": "blocking", "blocking": True,
                        }]}
                    return {"role": role.id, "issues": [{
                        "requirement_id": "R-01", "field": "rules",
                        "kind": "defect", "category": "requirement_defect",
                        "target_refs": ["R-01.rules"], "requirement_refs": ["R-01"],
                        "counterexample": "同条件下两条规则要求相反行为",
                        "text": "最终审查发现同条件互斥规则",
                        "consequence": "实现与验收会分叉", "suggestion": "统一规则",
                        "severity": "blocking", "blocking": True,
                    }]}
                if stage == "revise_draft":
                    issues = context.get("issues") or []
                    revisions = []
                    for issue in issues:
                        if "最终审查" in str(issue.get("text") or ""):
                            revisions.append({
                                "issue_id": issue["id"], "action": "defer",
                                "requirement_id": "R-01", "reason": "暂缓",
                                "policy": "out_of_scope",
                            })
                        else:
                            field = issue.get("target_field") or issue.get("field")
                            if field == "exceptions":
                                changes = {"exceptions": ["非法输入返回明确错误提示"]}
                            else:
                                changes = {"acceptance": ["输入：合法算式 → 预期：输出结果；"
                                                          "输入非法 → 预期：提示错误且不改变结果"]}
                            revisions.append({
                                "issue_id": issue["id"], "action": "accept",
                                "requirement_id": "R-01",
                                "changes": changes,
                                "reason": "补充失败验收", "policy": "default",
                            })
                    return {"revisions": revisions}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=FinalIssueAgent(), max_rounds=2)
        self.assertEqual(result.report["status"], "stopped")
        self.assertFalse(result.report["gate"]["passed"])
        self.assertFalse(result.report["baseline"]["status"] == "published")
        self.assertTrue(any("最终审查发现" in str(row.get("text"))
                            for row in result.report["baseline"]["issues"]
                            if row.get("status") == "open"))


class GateDefinitionTest(unittest.TestCase):
    def test_diagnosis_internal_error_stops_instead_of_business_loop(self):
        b = make_baseline()
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则问题", consequence="歧义", suggestion="补充",
            severity="blocking")[0]
        b.record_diagnosis(issue["id"], {
            "issue_id": issue["id"], "handling": "patch_ineffective",
            "root_cause": "补丁未实际改变目标字段", "evidence": "before==after",
            "next_action": "修复补丁应用接线", "suggested_change": "",
        }, role_id="ba")
        self.assertEqual(b.stop_reason, "internal_error")
        self.assertIn("internal_error", b.budget)


if __name__ == "__main__":
    unittest.main()


class FieldProtocolAndRepairTest(unittest.TestCase):
    def test_structural_acceptance_repair_must_replace_the_invalid_item(self):
        b = make_baseline(reviews=False)
        req = b.requirement("R-01")
        req["acceptance"] = ["输入：1+2 → 预期：输出 3", "无需复杂配置即可完成演示流程"]
        req["acceptance_ids"] = ["ACC-R-01-01", "ACC-R-01-02"]
        issue, = b.ensure_structural_issues(round_no=1)
        plan = b.revision_must_preserve(issue)
        self.assertEqual(plan["acceptance"], [req["acceptance"][0]])
        self.assertEqual([item["id"] for item in plan["acceptance_to_replace"]], ["ACC-R-01-02"])
        context = {"requirement_draft": b.to_agent_json(), "issues": [issue],
                   "issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        corrected = "操作：在未设置项目配置的环境运行 4+5 → 预期：输出 9，退出码为 0"
        patch_data = {"revisions": [{
            "issue_id": issue["id"], "requirement_id": "R-01", "reason": "明确演示条件",
            "acceptance_changes": [{"action": "add", "text": corrected, "reason": "补上可观察结果"}],
        }]}
        rows = normalize_revision_output(patch_data, context=context)["revisions"]
        rejected = b.apply_revisions(rows, round_no=1)
        self.assertEqual(rejected["rejected"][0]["code"], "ACCEPTANCE_STILL_UNDECIDABLE")
        self.assertEqual(rejected["rejected"][0]["diff"]["invalid_acceptance"][0]["id"], "ACC-R-01-02")
        self.assertEqual(b.version, 1)
        self.assertEqual(b.issue(issue["id"])["status"], "open")

        patch_data["revisions"][0]["acceptance_changes"][0].update(action="update", id="ACC-R-01-02")
        rows = normalize_revision_output(patch_data, context=context)["revisions"]
        accepted = b.apply_revisions(rows, round_no=1)
        self.assertEqual(accepted["pending"], [issue["id"]], accepted["rejected"])
        self.assertEqual(b.requirement("R-01")["acceptance_ids"], req["acceptance_ids"])
        self.assertEqual(b.requirement("R-01")["acceptance"], [req["acceptance"][0], corrected])
        self.assertFalse(b.evaluate_gate()["passed"])

    def test_start_protocol_prompt_schema_and_validation_share_definition(self):
        from ideaflow import agents
        from ideaflow.baseline import (
            DELIVERY_ALLOWED_DECISION_FIELDS, DELIVERY_OPTIONAL_FIELDS,
            DELIVERY_REQUIRED_FIELDS,
        )

        self.assertIn("start", DELIVERY_ALLOWED_DECISION_FIELDS)
        self.assertIn("start", DELIVERY_OPTIONAL_FIELDS)
        self.assertNotIn("start", DELIVERY_REQUIRED_FIELDS)
        root = Path(__file__).resolve().parents[3]
        schema = json.loads((root / "contracts" / "v2" / "spec.schema.json")
                            .read_text(encoding="utf-8"))
        dc = schema["properties"]["delivery_contract"]
        self.assertEqual(set(dc["properties"]), set(DELIVERY_ALLOWED_DECISION_FIELDS))
        self.assertEqual(set(dc["required"]), set(DELIVERY_REQUIRED_FIELDS))
        self.assertNotIn("start", dc["required"])
        pattern = "|".join(DELIVERY_ALLOWED_DECISION_FIELDS)
        self.assertIn(pattern, agents.STAGE_HINTS["baseline"])
        self.assertIn(pattern, agents.STAGE_HINTS["revise_draft"])
        self.assertIn("、".join(DELIVERY_ALLOWED_DECISION_FIELDS),
                      agents.STAGE_RULES["baseline"])
        self.assertIn("/".join(DELIVERY_ALLOWED_DECISION_FIELDS),
                      agents.STAGE_RULES["revise_draft"])

        # start 可以记录来源，但不是所有项目必须填写的启动命令。
        raw = deepcopy(CONTRACT)
        raw["decisions"] = [
            {"field": field, "source": "reviewed_default", "reason": "测试默认决定"}
            for field in FIELDS
        ] + [{"field": "start", "source": "reviewed_default",
              "reason": "CLI 通过命令启动"}]
        raw["start"] = "python main.py"
        contract = normalize_delivery_contract(raw, idea="做一个命令行工具")
        start_rows = [row for row in contract["decisions"] if row["field"] == "start"]
        self.assertEqual(len(start_rows), 1)
        self.assertEqual(contract["start"], "python main.py")

        static_raw = deepcopy(CONTRACT)
        static_raw.update({
            "app_type": "web", "interaction": "web", "delivery": "single_file",
            "launch": "file", "entry": "index.html", "allows_backend": False,
            "offline": True, "allows_network": False,
        })
        static_raw.pop("start", None)
        static = normalize_delivery_contract(static_raw,
                                             idea="做一个单文件静态页面")
        self.assertEqual(static["capability"], "static_web")
        self.assertNotIn("start", [row["field"] for row in static["decisions"]])

        bad = deepcopy(raw)
        bad["decisions"].append({"field": "unknown_field", "source": "reviewed_default",
                                 "reason": "非法"})
        with self.assertRaises(ContractError) as caught:
            normalize_delivery_contract(bad, idea="做一个命令行工具")
        self.assertEqual(caught.exception.code, "INVALID_ENUM")
        self.assertIn("start", caught.exception.expected)

    def test_requirement_decisions_empty_and_blank_cleanup_recorded(self):
        raw = mock_baseline_output("做一个加法计算器")
        raw["requirements"][0]["decisions"] = []
        b = normalize_baseline_output(raw, idea="做一个加法计算器", constraints=[])
        self.assertEqual(b.requirements[0]["decisions"], [])

        raw2 = mock_baseline_output("做一个加法计算器")
        raw2["requirements"][0]["decisions"] = ["", "   ", "普通决定"]
        b2 = normalize_baseline_output(raw2, idea="做一个加法计算器", constraints=[])
        self.assertEqual(b2.requirements[0]["decisions"], ["普通决定"])
        cleanups = b2.budget.get("normalization_cleanups") or []
        self.assertTrue(any(row.get("path") == "requirements[0].decisions"
                            and row.get("action") == "dropped_blank_strings"
                            and row.get("indices") == [0, 1] for row in cleanups))

        raw3 = mock_baseline_output("做一个加法计算器")
        raw3["requirements"][0]["decisions"] = [123]
        with self.assertRaises(ContractError) as caught:
            normalize_baseline_output(raw3, idea="做一个加法计算器", constraints=[])
        self.assertEqual(caught.exception.code, "INVALID_FIELD")
        self.assertEqual(caught.exception.path, "requirements[0].decisions[0]")

    def test_wrapped_llm_error_exposes_cause_and_parse_result(self):
        calls = []

        def transport(messages, temperature, json_mode):
            calls.append(1)
            return '{"claims": []}', {}

        agent = LLMAgent(model="test", api_key="test-key", retries=2,
                         transport=transport)
        with self.assertRaises(ContractError) as caught:
            agent.respond("diverge", role_card("ba"),
                          {"idea": "测试", "_retry_owner": "pipeline"})
        error = caught.exception
        self.assertEqual(error.code, "LLM_BAD_OUTPUT")
        self.assertEqual(error.parse_result, {"claims": []})
        self.assertEqual(error.cause.get("code"), "EMPTY_DIVERGE")
        self.assertEqual(error.cause.get("field_path"), "claims")
        self.assertEqual(error.payload()["cause"]["field_path"], "claims")
        self.assertEqual(len(calls), 1)

    def test_llm_bad_output_with_parse_result_enters_field_repair(self):
        good = mock_baseline_output("做一个加法计算器")
        bad = deepcopy(good)
        bad["requirements"][0]["acceptance"] = 123
        outputs = [json.dumps(bad, ensure_ascii=False),
                   json.dumps(good, ensure_ascii=False)]
        calls = []

        def transport(messages, temperature, json_mode):
            calls.append(json.dumps(messages, ensure_ascii=False))
            return outputs[len(calls) - 1], {}

        llm = LLMAgent(model="test", api_key="test-key", retries=2,
                       transport=transport)

        class BaselineLLMAgent(MockAgent):
            name = "baseline-llm"

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return llm.respond(stage, role, context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=BaselineLLMAgent(), max_rounds=2)
            attempts = json.loads((result.out_dir / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(len(calls), 2)
        self.assertEqual(attempts[0]["code"], "INVALID_FIELD")
        self.assertEqual(attempts[0]["field_path"], "requirements[0].acceptance")
        self.assertEqual(attempts[0]["mode"], "repair")
        self.assertNotIn("previous_parse_result", calls[1])
        self.assertNotIn("previous_raw_output", calls[1])
        self.assertIn("requirements[0].acceptance", calls[1])
        self.assertIn("current_value", calls[1])

    def test_field_repair_rejects_unrelated_rewrite_and_then_accepts_scoped_fix(self):
        good = mock_baseline_output("做一个加法计算器")
        broken = deepcopy(good)
        broken["requirements"][0]["acceptance"] = 123

        class ScopeAgent(MockAgent):
            name = "scope-agent"

            def __init__(self):
                self.contexts = []
                self.calls = 0

            def respond(self, stage, role, context):
                if stage == "baseline":
                    self.calls += 1
                    self.contexts.append(deepcopy(context))
                    if self.calls == 1:
                        return deepcopy(broken)
                    if self.calls == 2:
                        unrelated = deepcopy(good)
                        unrelated["product"]["goal"] = "被改写的无关目标"
                        return unrelated
                    return deepcopy(good)
                return super().respond(stage, role, context)

        agent = ScopeAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
            attempts = json.loads((result.out_dir / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[1]["code"], "REPAIR_SCOPE_VIOLATION")
        self.assertEqual(attempts[1]["status"], "scope_rejected")
        repair_ctx = agent.contexts[1]
        self.assertEqual(repair_ctx.get("error_field_path"),
                         "requirements[0].acceptance")
        self.assertNotIn("previous_parse_result", repair_ctx)
        self.assertNotIn("previous_raw_output", repair_ctx)
        self.assertIn("current_value", repair_ctx)
        self.assertIn("expected", repair_ctx.get("validation_error") or {})
        self.assertEqual(result.report["baseline"]["product"]["goal"],
                         good["product"]["goal"])

    def test_target_product_launch_conditions_mismatch_rejected_before_verify(self):
        b = make_baseline()
        b.product["launch_conditions"] = ["发布前完成验收"]
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="product",
            field_name="launch_conditions", kind="defect",
            text="上线条件需要明确", consequence="上线判定含糊",
            suggestion="修改上线条件", severity="blocking")[0]
        self.assertEqual(issue["target_path"], "product.launch_conditions")
        self.assertEqual(b.issue_target_value(issue), ["发布前完成验收"])
        issue["counterexample"] = "上线前没有可核对的真实条件"
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept",
            "requirement_id": "R-01",
            "changes": {"acceptance": ["输入：合法 → 预期：显示结果"]},
            "decision_updates": [{
                "action": "add", "scope": "说明", "choice": "补充理由",
                "reason": "只加理由", "policy": "default",
            }],
            "reason": "声称修复上线条件", "policy": "default",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        rejected = result["rejected"][0]
        self.assertEqual(rejected["code"], "PATCH_EFFECT_MISMATCH")
        self.assertIn("product.launch_conditions", rejected["path"])
        self.assertEqual(rejected["diff"]["target_path"], "product.launch_conditions")
        self.assertEqual(rejected["diff"]["before"], ["发布前完成验收"])
        self.assertEqual(rejected["diff"]["after"], ["发布前完成验收"])
        self.assertEqual(rejected["diff"]["counterexample"],
                         "上线前没有可核对的真实条件")

        # 历史问题缺少 target_path 时只按结构化字段补齐，不解析理由/文本。
        legacy = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="历史问题里出现 launch_conditions 字样",
            consequence="歧义", suggestion="修规则", severity="blocking")[0]
        legacy.pop("target_path", None)
        restored = Baseline.from_json(json.loads(json.dumps(b.to_json(), ensure_ascii=False)))
        found = next(row for row in restored.issues if row["id"] == legacy["id"])
        self.assertEqual(found["target_path"], "R-01.rules")


class ResumeConcurrencyTest(unittest.TestCase):
    def test_resume_reviews_missing_roles_concurrently_and_repairs_only_failed_role(self):
        import threading
        import time as _time
        from unittest.mock import patch

        b = make_baseline(reviews=False)
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        progress_events = []
        barrier = threading.Barrier(3)
        lock = threading.Lock()
        state = {"calls": 0, "max_active": 0, "active": 0}
        role_calls = {}
        risk_failed_once = {"done": False}

        class BarrierAgent(MockAgent):
            name = "barrier-agent"

            def respond(self, stage, role, context):
                if stage == "critique" and context.get("review_task") is None:
                    with lock:
                        role_calls[role.id] = role_calls.get(role.id, 0) + 1
                        state["calls"] += 1
                        call_no = state["calls"]
                        state["active"] += 1
                        state["max_active"] = max(state["max_active"], state["active"])
                    try:
                        if call_no <= 3:
                            # 受控阻塞：3 个并发工作线程必须同时进入，串行实现会超时失败。
                            barrier.wait(timeout=3)
                        if role.id == "risk" and not risk_failed_once["done"]:
                            risk_failed_once["done"] = True
                            return {"role": role.id, "issues": "not-a-list"}
                        return {"role": role.id, "issues": []}
                    finally:
                        with lock:
                            state["active"] -= 1
                return super().respond(stage, role, context)

        agent = BarrierAgent()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-concurrent"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])
            with patch.dict("os.environ", {"IDEAFLOW_ROLE_WORKERS": "3"}):
                result = resume_final_gate(
                    checkpoint, agent=agent,
                    on_progress_event=lambda event: progress_events.append(event))
            recovered = result.board.baseline
        self.assertEqual(result.report["status"], "published")
        self.assertGreaterEqual(state["max_active"], 3)
        self.assertEqual(state["max_active"], 3)
        self.assertEqual(role_calls.get("ba"), 1)
        self.assertEqual(role_calls.get("user"), 1)
        self.assertEqual(role_calls.get("tech"), 1)
        self.assertEqual(role_calls.get("innovation"), 1)
        self.assertEqual(role_calls.get("skeptic"), 1)
        self.assertEqual(role_calls.get("risk"), 2)
        current_roles = {row["role"] for row in recovered["reviews"]
                         if row["baseline_version"] == recovered["version"]
                         and row["baseline_hash"] == recovered["hash"]}
        self.assertEqual(current_roles,
                         {"ba", "user", "tech", "innovation", "risk", "skeptic"})
        self.assertTrue(any(event.get("type") == "substage_start"
                            and event.get("substage") == "critique"
                            for event in progress_events))
        role_starts = [event.get("role") for event in progress_events
                       if event.get("type") == "role_start"]
        role_dones = [event.get("role") for event in progress_events
                      if event.get("type") == "role_done"]
        for role_id in ("ba", "user", "tech", "innovation", "risk", "skeptic"):
            self.assertIn(role_id, role_starts)
            self.assertIn(role_id, role_dones)
        self.assertTrue(any(event.get("type") == "role_failed"
                            and event.get("role") == "risk"
                            for event in progress_events))
        self.assertEqual(role_calls.get("risk"), 2)

    def test_resume_skips_already_valid_reviews(self):
        import threading
        from unittest.mock import patch

        b = make_baseline()
        # 只让除 skeptic 外的角色审查有效
        b.reviews = [row for row in b.reviews if row["role"] != "skeptic"]
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        called = []

        class OneRoleAgent(MockAgent):
            name = "one-role-agent"

            def respond(self, stage, role, context):
                if stage == "critique" and context.get("review_task") is None:
                    called.append(role.id)
                    return {"role": role.id, "issues": []}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-one"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])
            with patch.dict("os.environ", {"IDEAFLOW_ROLE_WORKERS": "3"}):
                result = resume_final_gate(checkpoint, agent=OneRoleAgent())
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(called, ["skeptic"])


class RevisionContextAndVersionBindingTest(unittest.TestCase):
    def test_revision_request_carries_target_value_and_counterexample(self):
        captured = []

        class CaptureContext(MockAgent):
            name = "capture-context"

            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    captured.append(deepcopy(context))
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=CaptureContext(), max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        self.assertTrue(captured)
        targets = captured[0].get("issue_targets") or {}
        self.assertTrue(targets)
        sample = next(iter(targets.values()))
        self.assertIn("target_path", sample)
        self.assertIn("target_value", sample)
        self.assertIn("counterexample", sample)
        self.assertTrue(any(str(row.get("target_path") or "").startswith("R-01.")
                            for row in targets.values()))

    def test_old_version_review_results_are_not_applied_after_content_change(self):
        from unittest.mock import patch

        b = make_baseline(reviews=False)
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        mutated = {"done": False}
        applied = []

        class SilentAgent(MockAgent):
            name = "silent-agent"

            def respond(self, stage, role, context):
                if stage == "critique" and context.get("review_task") is None:
                    return {"role": role.id, "issues": []}
                return super().respond(stage, role, context)

        original_add = Baseline.add_reviews

        def mutating_add(self, role_id, raw_issues, *, round_no):
            result = original_add(self, role_id, raw_issues, round_no=round_no)
            applied.append((role_id, self.version, self.hash))
            if role_id == "ba" and not mutated["done"]:
                mutated["done"] = True
                self.version += 1
                self.requirements[0]["rules"].append("并发审查期间内容变化")
            return result

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-version"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])
            with patch.dict("os.environ", {"IDEAFLOW_ROLE_WORKERS": "1"}), \
                    patch.object(Baseline, "add_reviews", mutating_add):
                result = resume_final_gate(checkpoint, agent=SilentAgent())
        recovered = result.board.baseline
        self.assertEqual(result.report["status"], "published")
        old_hash = [row for role, ver, row in applied if role == "ba"][0]
        # 内容变更后的旧版本结果被丢弃；后续只针对新版本完成全部审查。
        self.assertTrue(any(row["baseline_version"] == 1 for row in recovered["reviews"]))
        old_reviews = [row for row in recovered["reviews"]
                       if row["baseline_version"] == 1 and row["role"] != "ba"]
        self.assertEqual(old_reviews, [])
        current_roles = {row["role"] for row in recovered["reviews"]
                         if row["baseline_version"] == recovered["version"]
                         and row["baseline_hash"] == recovered["hash"]}
        self.assertEqual(current_roles,
                         {"ba", "user", "tech", "innovation", "risk", "skeptic"})
        self.assertNotEqual(old_hash, recovered["hash"])
