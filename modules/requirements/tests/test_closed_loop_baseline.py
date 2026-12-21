"""需求基线闭环与发布门禁的回归测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.baseline import (Baseline, REQUIRED_REVIEW_ROLES, mock_baseline_output,
                               normalize_baseline_output, normalize_revision_output)
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run as run_discussion, save_checkpoint
from ideaflow.prd import acceptance_rows, save_prd
from ideaflow.resume import resume_final_gate
from ideaflow.snapshot import build as build_snapshot
from ideaflow.specflow import run as run_specflow


def requirement(req_id="R-01", **overrides):
    row = {
        "id": req_id, "name": "加法计算", "text": "计算两个整数的和",
        "user_goal": "快速得到计算结果", "priority": "must", "actors": ["用户"],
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
             product=None, conditions=None, reviews=True):
    product_value = {
        "goal": idea, "target_users": ["普通用户"], "scenarios": ["终端计算"],
        "platform": ["命令行终端"], "non_goals": [],
        "delivery_contract": deepcopy(DEFAULT_CLI_CONTRACT),
    }
    if product:
        product_value.update(deepcopy(product))
        if "delivery_contract" in product:
            product_value["delivery_contract"] = deepcopy(product["delivery_contract"])
    b = Baseline(
        idea=idea,
        constraints=list(constraints or []),
        product=product_value,
        requirements=list(requirements if requirements is not None else [requirement()]),
        conditions=list(conditions or []),
    )
    if reviews:
        b.add_reviews_for_all(round_no=1)
    return b


class GateInvariantTest(unittest.TestCase):
    def test_no_candidates_or_stances_never_conditional_pass(self):
        from ideaflow.blackboard import Blackboard
        from ideaflow.convergence import consensus_from, evaluate_termination

        board = Blackboard("做一个计算器")
        termination = evaluate_termination(board, max_rounds=2)
        self.assertNotEqual(termination["reason"], "conditional")
        self.assertFalse(termination["stop"])
        self.assertEqual(consensus_from(board, termination)["state"], "no_consensus")

    def test_no_baseline_or_no_reviews_cannot_publish(self):
        b = Baseline(idea="做一个加法计算器", product={
            "goal": "做一个加法计算器", "target_users": ["普通用户"],
            "scenarios": ["终端计算"], "platform": ["命令行终端"], "non_goals": [],
        }, requirements=[])
        gate = b.evaluate_gate()
        self.assertFalse(gate["passed"])
        self.assertFalse(next(row for row in gate["checks"]
                              if row["key"] == "baseline_present")["passed"])

        b2 = baseline(reviews=False)
        gate2 = b2.evaluate_gate()
        self.assertFalse(gate2["passed"])
        self.assertFalse(next(row for row in gate2["checks"]
                              if row["key"] == "role_reviews")["passed"])

    def test_accept_without_actual_change_cannot_close_issue(self):
        b = baseline()
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="exceptions",
            kind="boundary", text="异常规则未覆盖空输入", consequence="非法输入行为不明确",
            suggestion="补充空输入时的错误处理", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        for changes in ({}, {"exceptions": list(requirement()["exceptions"])}):
            revisions = normalize_revision_output({"revisions": [{
                "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
                "changes": changes, "reason": "接受异议", "policy": "default",
            }]}, context=ctx)["revisions"]
            result = b.apply_revisions(revisions, round_no=1)
            self.assertEqual(issue["status"], "open")
            self.assertFalse(result["changed"])
            self.assertTrue(result["rejected"])
        self.assertFalse(b.evaluate_gate()["passed"])

    def test_refute_and_accept_require_independent_verification(self):
        b = baseline()
        issue = b._ensure_issue(
            role_id="skeptic", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="计算规则可能有歧义", consequence="实现分叉",
            suggestion="说明规则", severity="major")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        revisions = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "refute", "requirement_id": "R-01",
            "reason": "已有规则明确按数学运算", "policy": "default",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(revisions, round_no=1)
        self.assertEqual(issue["status"], "pending_verification")
        self.assertFalse(b.evaluate_gate()["passed"])
        b.apply_verifications([{"issue_id": issue["id"], "verified": False,
                                "note": "理由不充分"}], role_id="skeptic")
        self.assertEqual(issue["status"], "open")
        self.assertFalse(result["changed"])
        issue["status"] = "pending_verification"
        b.apply_verifications([{"issue_id": issue["id"], "verified": True,
                                "note": "规则可复核"}], role_id="skeptic")
        self.assertEqual(issue["status"], "resolved")

    def test_business_precondition_does_not_block_but_external_dependency_does(self):
        # 业务前置状态写在流程/验收中，不是开发阻塞；外部依赖才进入门禁。
        b = baseline(requirements=[requirement(preconditions=["已成功解析运算符和右操作数"])])
        self.assertTrue(b.evaluate_gate()["passed"])

        b2 = baseline(requirements=[requirement(external_dependencies=["外部账号可用"])])
        gate = b2.evaluate_gate()
        self.assertFalse(gate["passed"])
        self.assertFalse(next(row for row in gate["checks"]
                              if row["key"] == "conditions_resolved")["passed"])
        b2.conditions.append({"id": "COND-001", "requirement_id": "R-01",
                              "text": "外部账号可用", "required": True, "status": "open"})
        b2.reviews.clear()
        b2.add_reviews_for_all(round_no=1)
        self.assertFalse(b2.evaluate_gate()["passed"])
        b2.conditions[0]["status"] = "satisfied"
        self.assertTrue(b2.evaluate_gate()["passed"])

    def test_revision_invalidates_old_reviews(self):
        b = baseline()
        self.assertTrue(b.evaluate_gate()["passed"])
        issue = b._ensure_issue(
            role_id="tech", round_no=1, requirement_id="R-01", field_name="exceptions",
            kind="boundary", text="异常规则缺少除法场景", consequence="除零行为未定义",
            suggestion="补充除零处理", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        revisions = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"exceptions": list(requirement()["exceptions"]) + ["除零返回明确错误"]},
            "reason": "补充除零处理", "policy": "default",
        }]}, context=ctx)["revisions"]
        b.apply_revisions(revisions, round_no=1)
        self.assertGreater(b.version, 1)
        gate = b.evaluate_gate()
        self.assertFalse(gate["passed"])
        self.assertFalse(next(row for row in gate["checks"]
                              if row["key"] == "role_reviews")["passed"])
        b.apply_verifications([{"issue_id": issue["id"], "verified": True,
                                "note": "已补充除零处理"}], role_id="tech")
        b.add_reviews_for_all(round_no=2)
        self.assertTrue(b.evaluate_gate()["passed"])

    def test_conflicting_hard_constraints_not_silently_rewritten(self):
        b = baseline(
            idea="做一个支持在线支付的计算器",
            constraints=["首版不做在线支付"],
            requirements=[requirement(text="支持在线支付并计算两个数的和")],
        )
        gate = b.evaluate_gate()
        # 候选未经对应角色复核前，门禁不能放行；但也不再凭关键词直接改写需求。
        self.assertFalse(gate["passed"])
        self.assertFalse(next(row for row in gate["checks"]
                              if row["key"] == "hard_constraints")["passed"])
        candidate = next(row for row in b.constraint_review_candidates
                         if row.get("constraint") == "首版不做在线支付"
                         and row.get("target_ref") == "R-01")
        self.assertEqual(candidate["status"], "open")
        b.apply_constraint_reviews("ba", [{
            "candidate_id": candidate["id"], "verdict": "conflict",
            "evidence": "需求明确包含支持在线支付",
            "suggestion": "移除在线支付内容", "suggested_target": "R-01.text",
        }])
        self.assertEqual(candidate["status"], "conflict")
        self.assertTrue(candidate.get("issue_id"))
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="scope",
            kind="constraint", text="与硬约束冲突：首版不做在线支付",
            consequence="需求与约束冲突", suggestion="移除在线支付内容",
            severity="blocking", extra={"forbidden_subject": "在线支付"})[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        revisions = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"text": "支持在线支付并显示结果"},
            "reason": "尝试保留在线支付", "policy": "default",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(revisions, round_no=1)
        self.assertTrue(result["changed"])
        self.assertEqual(result["rejected"], [])
        self.assertEqual(b.constraints, ["首版不做在线支付"])
        self.assertIn("支持在线支付", b.requirement("R-01")["text"])
        # 假设文本不直接生成阻断候选；关键词不再撤销已接受的修订。
        self.assertFalse(any(row.get("issue_id") == issue["id"]
                             for row in b.constraint_review_candidates))

        b2 = baseline(
            idea="做一个支持在线支付且不做在线支付的计算器",
            constraints=["必须支持在线支付", "首版不做在线支付"],
            requirements=[requirement()],
        )
        b2.evaluate_gate()
        self.assertTrue(any(row.get("constraint") in {"必须支持在线支付", "首版不做在线支付"}
                            for row in b2.constraint_review_candidates))


class BaselineIntegrationTest(unittest.TestCase):
    def test_two_candidate_options_never_enter_formal_requirement(self):
        b = baseline()
        b.publish()
        self.assertTrue(b.evaluate_gate()["passed"])

        class Board:
            baseline = b.to_json()
            options = [
                {"id": "OPT-A", "key": "A", "name": "离线方案",
                 "scope": ["仅本地离线"], "role": "synthesizer"},
                {"id": "OPT-B", "key": "B", "name": "联网方案",
                 "scope": ["联网账号", "云同步"], "role": "synthesizer"},
            ]

        snapshot = build_snapshot("做一个加法计算器", board=Board())
        texts = [item["text"] for item in snapshot.items]
        self.assertIn("计算两个整数的和", texts)
        self.assertFalse(any("联网账号" in text or "云同步" in text or "仅本地离线" in text
                             for text in texts))
        self.assertEqual([item["id"] for item in snapshot.requirements], ["R-01"])

    def test_prd_rejects_missing_acceptance(self):
        b = baseline(requirements=[requirement(acceptance=[])])
        snapshot = b.to_snapshot("做一个加法计算器").confirm("agent_consensus")
        with self.assertRaises(ContractError) as caught:
            acceptance_rows(snapshot)
        self.assertEqual(caught.exception.code, "PRD_ACCEPTANCE_MISSING")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                save_prd(snapshot, folder)
            self.assertEqual(caught.exception.code, "PRD_ACCEPTANCE_MISSING")

    def test_plain_idea_publishes_without_human_answers(self):
        called = []

        def answer_gate(items):
            called.append(items)
            return {}

        with tempfile.TemporaryDirectory() as folder:
            result = run_specflow("做一个团队值班排班工具，支持换班和请假。",
                                  out_dir=folder, discuss=True, await_answers=True,
                                  answer_gate=answer_gate)
            self.assertEqual(called, [])
            self.assertEqual(result.snapshot.status, "confirmed")
            self.assertEqual(result.snapshot.confirmed_by, "agent_consensus")
            self.assertEqual(result.snapshot.publication["source"], "agent_consensus")
            self.assertTrue((result.out_dir / "baseline.json").is_file())
            prd = (result.out_dir / "prd.md").read_text(encoding="utf-8")
            self.assertIn("发布来源：AI 多角色共识", prd)
            self.assertNotIn("出现一个可交互的操作入口", prd)
            self.assertIn("验收标准", prd)
            baseline_data = json.loads((result.out_dir / "baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(baseline_data["status"], "published")
            self.assertTrue(baseline_data["gate"]["passed"])

    def test_budget_exhaustion_stops_without_fake_consensus(self):
        class BrokenCoordinator(MockAgent):
            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    return {"revisions": [{
                        "issue_id": row["id"], "action": "accept",
                        "requirement_id": row["requirement_id"] if row["requirement_id"] != "product" else "",
                        "changes": {}, "reason": "接受但未修改", "policy": "default",
                    } for row in context.get("issues") or []]}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=BrokenCoordinator(), max_rounds=2)
            report = result.report
            self.assertEqual(report["status"], "stopped")
            self.assertFalse(report["gate"]["passed"])
            # 无进展被拒绝不能写成预算耗尽；只有实际达到预算才记录 budget_exhausted。
            self.assertEqual(report["baseline"]["stop_reason"], "patch_rejected")
            self.assertFalse(report["baseline"]["budget"]["exhausted"])
            self.assertNotEqual(report["consensus"]["state"], "consensus")
            with self.assertRaises(ContractError) as caught:
                run_specflow("做一个加法计算器", out_dir=folder, agent=BrokenCoordinator(),
                             discuss=True)
            self.assertEqual(caught.exception.code, "REQUIREMENT_GATE_FAILED")

    def test_resume_checkpoint_cannot_bypass_gate(self):
        class NeverFix(MockAgent):
            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    return {"revisions": [{
                        "issue_id": row["id"], "action": "accept",
                        "requirement_id": row["requirement_id"] if row["requirement_id"] != "product" else "",
                        "changes": {}, "reason": "未修改", "policy": "default",
                    } for row in context.get("issues") or []]}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=NeverFix(), max_rounds=2)
            checkpoint = result.out_dir / "checkpoint.json"
            self.assertTrue(checkpoint.is_file())
            # 恢复后仍必须真正修订、复核并通过门禁；不修需求的代理不能让基线发布。
            with self.assertRaises(ContractError) as caught:
                resume_final_gate(checkpoint, agent=NeverFix())
            self.assertEqual(caught.exception.code, "REQUIREMENT_GATE_FAILED")

    def test_structured_fields_are_populated_from_idea(self):
        raw = mock_baseline_output("做一个学生用的命令行记账工具", [])
        b = normalize_baseline_output(raw, idea="做一个学生用的命令行记账工具", constraints=[])
        self.assertIn("学生", b.product["target_users"])
        self.assertIn("命令行终端", b.product["platform"])
        self.assertTrue(b.requirements)
        self.assertEqual(b.requirements[0]["actors"], ["学生"])
        self.assertEqual(b.requirements[0]["sources"], ["idea"])

    def test_gate_checks_explicit_requirement_coverage(self):
        b = baseline(idea="做一个加法计算器，必须支持负数运算",
                     requirements=[requirement(text="计算两个正整数的和")])
        gate = b.evaluate_gate()
        self.assertFalse(gate["passed"])
        self.assertFalse(next(row for row in gate["checks"]
                              if row["key"] == "explicit_coverage")["passed"])


class AcceptanceContractTest(unittest.TestCase):
    def test_spec_inherits_frozen_requirement_acceptance_without_rewriting(self):
        from ideaflow.spec import acceptance_contract_rows, build_spec
        from ideaflow.drafts import run_groups
        from ideaflow.reviews import review_all
        from ideaflow.features import claim_requirements

        frozen = "AC-R001-01 输入：终端执行 calc 3 + 4 → 预期：stdout 输出 7，退出码 0"
        b = baseline(requirements=[requirement(acceptance=[frozen])])
        b.publish()
        snapshot = b.to_snapshot("做一个加法计算器").confirm("agent_consensus")
        rows = acceptance_contract_rows(snapshot.by_id("R-01"), ["M-01"], snapshot)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], "ACC-R001-01")
        self.assertEqual(row["source_acceptance_id"], "AC-R001-01")
        self.assertIn("calc 3 + 4", row["input"])
        self.assertIn("stdout 输出 7", row["expected"])
        self.assertEqual(row["source"]["baseline_hash"], b.hash)
        self.assertEqual(row["module_ids"], ["M-01"])

        drafts = run_groups(snapshot)
        features = {"features": [{
            "id": "F-01", "name": "加法求值", "description": "二元加法求值",
            "source_refs": ["R-01"], "inferred": False, "priority": "high",
        }]}
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts),
                          features=features, claim_refs=claim_requirements(snapshot, None))
        spec_rows = [item for item in spec.acceptance if item["requirement_id"] == "R-01"]
        self.assertEqual([item["id"] for item in spec_rows], ["ACC-R001-01"])
        self.assertEqual(spec_rows[0]["criterion"],
                         "输入：终端执行 calc 3 + 4 → 预期：stdout 输出 7，退出码 0")
        self.assertNotIn("至少 2 组输入样例", " ".join(
            item["criterion"] for item in spec.acceptance))
        self.assertIn("AC-R001-01", spec.modules[0]["acceptance_items"][0])


class AdvancedClosedLoopTest(unittest.TestCase):
    def test_revision_updates_requirement_assumption_decision_and_product_atomically(self):
        b = baseline(constraints=["首版不做在线支付"])
        b.assumptions.append({
            "id": "ASM-001", "text": "支持括号与运算符优先级",
            "verify_by": "2+3*4=14", "status": "unverified", "source": "baseline",
        })
        b.reviews.clear()
        b.add_reviews_for_all(round_no=1)
        issue = b._ensure_issue(
            role_id="system", round_no=1, requirement_id="R-01", field_name="scope",
            kind="scope", text="规则与假设冲突", consequence="实现分叉",
            suggestion="统一为二元运算", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        from ideaflow.baseline import normalize_revision_output
        normalized = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["仅支持二元运算"]},
            "product_changes": {"non_goals": [{"item": "括号与运算符优先级", "reason": "移出本版"}]},
            "assumption_updates": [{"action": "update", "id": "ASM-001",
                                    "text": "首版仅支持二元运算，不含括号与优先级",
                                    "verify_by": "执行 2+3*4 判为非法输入"}],
            "decision_updates": [{"action": "add", "scope": "输入语法",
                                  "choice": "仅二元运算", "reason": "最小切口", "policy": "scope"}],
            "decision_table": {"scope": "仅支持单行二元运算"},
            "reason": "统一冲突来源", "policy": "scope",
        }]}, context=ctx)["revisions"]
        old_version = b.version
        result = b.apply_revisions(normalized, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]])
        self.assertEqual(b.version, old_version + 1)
        self.assertEqual(b.requirement("R-01")["rules"], ["仅支持二元运算"])
        self.assertIn("仅支持二元运算", b.assumptions[0]["text"])
        self.assertTrue(any(row.get("choice") == "仅二元运算" for row in b.decisions))
        self.assertEqual(b.product["non_goals"][0]["item"], "括号与运算符优先级")
        self.assertEqual(b.decision_table["scope"], "仅支持单行二元运算")
        self.assertEqual(b.issues[0]["status"], "pending_verification")

        # 任一子修改失败时整条修订不落地（原子性）。
        issue2 = b._ensure_issue(
            role_id="system", round_no=2, requirement_id="R-01", field_name="general",
            kind="defect", text="需要统一输出规则", consequence="验收歧义",
            suggestion="补充规则", severity="blocking")[0]
        ctx2 = {"issue_ids": [issue2["id"]], "requirement_ids": ["R-01"]}
        bad = normalize_revision_output({"revisions": [{
            "issue_id": issue2["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["新的规则"]},
            "assumption_updates": [{"action": "update", "id": "ASM-999",
                                    "text": "不存在", "verify_by": "x"}],
            "reason": "应原子失败", "policy": "default",
        }]}, context=ctx2)["revisions"]
        before = deepcopy(b.requirement("R-01"))
        version = b.version
        failed = b.apply_revisions(bad, round_no=2)
        self.assertFalse(failed["changed"])
        self.assertEqual(b.requirement("R-01"), before)
        self.assertEqual(b.version, version)
        self.assertEqual(issue2["status"], "open")

    def test_assumption_change_conflicting_with_hard_constraint_is_rejected(self):
        from ideaflow.baseline import normalize_revision_output
        b = baseline(constraints=["首版不做在线支付"])
        issue = b._ensure_issue(
            role_id="tech", round_no=1, requirement_id="R-01", field_name="general",
            kind="defect", text="支付能力假设冲突", consequence="实现分叉",
            suggestion="统一假设", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        row = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["保持计算规则"]},
            "assumption_updates": [{"action": "add", "text": "默认支持在线支付", "verify_by": "x"}],
            "reason": "尝试覆盖", "policy": "default",
        }]}, context=ctx)["revisions"]
        before = deepcopy(b.assumptions)
        result = b.apply_revisions(row, round_no=1)
        # 关键词不再直接撤销修订；只登记候选冲突交给独立复核角色。
        self.assertTrue(result["changed"])
        self.assertEqual(result["rejected"], [])
        self.assertNotEqual(b.assumptions, before)
        self.assertEqual(issue["status"], "pending_verification")
        self.assertFalse(any(candidate.get("issue_id") == issue["id"]
                             for candidate in b.constraint_review_candidates))

    def test_role_docs_are_loaded_and_versioned(self):
        from ideaflow.agents import LLMAgent
        from ideaflow.roles import role_card, role_doc, role_doc_versions
        for role_id in ("ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer"):
            text, digest = role_doc(role_id)
            self.assertEqual(len(digest), 64)
            for heading in ("职责", "检查范围", "权限", "结束条件"):
                self.assertIn(heading, text)
        versions = role_doc_versions()
        self.assertEqual(set(versions), {"ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer"})
        agent = LLMAgent(model="test", api_key="test-key",
                         transport=lambda messages, temperature, json_mode: ("{}", {}))
        prompt = agent._system_prompt("baseline", role_card("ba"), {"idea": "测试"})
        self.assertIn("角色行为约定（MD v", prompt)
        self.assertIn(role_doc("ba")[0].splitlines()[0], prompt)

    def test_verify_fix_batches_by_role_and_reuses_immutable_version(self):
        class CaptureVerify(MockAgent):
            def __init__(self):
                self.calls = []

            def respond(self, stage, role, context):
                if stage == "verify_fix":
                    self.calls.append((role.id, context.get("issue_ids"),
                                       (context.get("requirement_draft") or {}).get("hash")))
                return super().respond(stage, role, context)

        agent = CaptureVerify()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=2)
        self.assertTrue(agent.calls)
        self.assertTrue(any(len(ids) > 1 for _, ids, _ in agent.calls),
                        f"应批量复核多个问题：{agent.calls}")
        # 同一批只读取同一个不可变版本哈希
        for _, _, digest in agent.calls:
            self.assertTrue(digest)
        baseline_issues = result.report["baseline"]["issues"]
        total_verifications = sum(len(ids) for _, ids, _ in agent.calls)
        self.assertGreaterEqual(total_verifications, len([i for i in baseline_issues if i.get("revision_id")]))
        self.assertLessEqual(len(agent.calls), total_verifications)

    def test_resume_continues_unfinished_baseline_loop(self):
        from ideaflow.agents import MockAgent
        from ideaflow.blackboard import Blackboard, EventLog
        from ideaflow.baseline import mock_baseline_output, normalize_baseline_output
        from ideaflow.resume import resume_final_gate
        from ideaflow.roles import role_doc_versions
        raw = mock_baseline_output("做一个加法计算器")
        b = normalize_baseline_output(raw, idea="做一个加法计算器", constraints=[])
        b.role_docs = role_doc_versions()
        b.budget["limit"] = 3
        board = Blackboard("做一个加法计算器", [])
        board.baseline = b.to_json()
        events = EventLog()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            target.mkdir()
            checkpoint = save_checkpoint(
                target, board, events, idea="做一个加法计算器", constraints=[],
                answers={}, options=[], max_rounds=2, threshold=0.7,
                created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])
            result = resume_final_gate(checkpoint, agent=MockAgent())
            self.assertEqual(result.report["status"], "published")
            self.assertTrue(result.report["gate"]["passed"])
            self.assertTrue((target / "baseline.json").exists())
            self.assertTrue((target / "proposal.md").exists())

    def test_resume_refutes_false_acceptance_comparison_using_cited_records(self):
        from ideaflow.blackboard import Blackboard, EventLog

        original = requirement()
        target_req = requirement("R-02", name="清空输入", text="用户可以清空输入框",
                                 user_goal="输入更正", acceptance=[])
        drafted = baseline(requirements=[original, target_req], reviews=False)
        missing = next(row for row in drafted.ensure_structural_issues(round_no=1)
                       if row["requirement_id"] == "R-02" and row["field"] == "acceptance")
        acceptance = "输入数字后点击清空 → 输入框为空"
        drafted.apply_revisions([{"issue_id": missing["id"], "requirement_id": "R-02",
                                  "action": "accept", "reason": "补齐清空操作的验收", "policy": "default",
                                  "acceptance_changes": [{"action": "add", "text": acceptance}]}], round_no=1)
        added_revision = drafted.revisions[-1]["id"]
        drafted.apply_verifications([{"issue_id": missing["id"], "verified": True,
                                      "note": "操作及预期结果符合需求"}], role_id="ba")
        issue = drafted._ensure_issue(
            role_id="tech", round_no=2, requirement_id="R-02", field_name="acceptance",
            kind="acceptance", text="新增验收逐字复制了 R-01，未验收清空操作",
            consequence="清空操作无法验收", suggestion="补清空操作验收", severity="major",
            extra={"evidence_refs": ["R-01", added_revision]})[0]
        drafted.stop_reason = "patch_rejected"
        drafted.budget["limit"] = 3
        board = Blackboard(drafted.idea, [])
        board.baseline = drafted.to_json()
        case = self

        class EvidenceAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    evidence = next(row for row in context["issues"]
                                    if row["id"] == issue["id"])["acceptance_evidence"]
                    case.assertEqual(evidence["current"], [acceptance])
                    case.assertEqual(evidence["comparisons"], [{"requirement_id": "R-01",
                                      "acceptance": original["acceptance"], "exact_matches": []}])
                    case.assertEqual(evidence["revisions"][0]["after"], [acceptance])
                    return {"revisions": [{"issue_id": issue["id"], "requirement_id": "R-02",
                                           "action": "refute", "reason": "引用修订实际已验收清空操作"}]}
                if stage == "verify_fix" and issue["id"] in context["issue_ids"]:
                    review = next(row for row in context["cases"] if row["issue"]["id"] == issue["id"])
                    case.assertEqual(review["revision"]["action"], "refute")
                    case.assertEqual(review["issue"]["acceptance_evidence"]["current"], [acceptance])
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            checkpoint = save_checkpoint(
                Path(folder), board, EventLog(), idea=drafted.idea, constraints=[], answers={}, options=[],
                max_rounds=3, threshold=0.7, created_at="2026-12-17T00:00:00+08:00", agent_name="mock", warnings=[])
            result = resume_final_gate(checkpoint, agent=EvidenceAgent())
        published = Baseline.from_json(result.report["baseline"])
        self.assertTrue(published.gate["passed"])
        self.assertEqual(published.issue(issue["id"])["status"], "resolved")
        self.assertEqual(published.requirement("R-02")["acceptance"], [acceptance])


class UniqueDecisionAndFailureLoopTest(unittest.TestCase):
    def test_history_suggestions_keep_old_assumption_but_not_active(self):
        from ideaflow.baseline import normalize_revision_output
        b = baseline()
        b.assumptions.append({
            "id": "ASM-001", "text": "支持括号与运算符优先级",
            "verify_by": "2+3*4=14", "status": "unverified", "source": "baseline",
        })
        b.reviews.clear()
        b.add_reviews_for_all(round_no=1)
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="scope",
            kind="scope", text="历史假设与范围冲突", consequence="实现分叉",
            suggestion="移除括号支持", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "baseline_version": b.version, "baseline_hash": b.hash}
        row = normalize_revision_output({"baseline_version": b.version,
                                         "baseline_hash": b.hash,
                                         "revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "assumption_updates": [{"action": "update", "id": "ASM-001",
                                    "text": "仅支持二元运算，不含括号与优先级",
                                    "verify_by": "2+3*4 判为非法输入"}],
            "decision_table": {"scope": "仅支持二元运算"},
            "reason": "裁决范围", "policy": "scope",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(row, round_no=1)
        self.assertTrue(result["changed"])
        self.assertEqual(b.assumptions[0]["text"], "仅支持二元运算，不含括号与优先级")
        history = b.history_suggestions
        self.assertTrue(any("支持括号" in row["text"] and row["outcome"] == "superseded"
                            for row in history))
        self.assertFalse(any("支持括号" in row.get("text", "") for row in b.assumptions))

    def test_stale_baseline_and_acceptance_removal_are_rejected(self):
        from ideaflow.baseline import normalize_revision_output
        b = baseline()
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="acceptance",
            kind="acceptance", text="验收需要调整", consequence="口径不清",
            suggestion="调整验收", severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "baseline_version": b.version, "baseline_hash": b.hash}
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output({"baseline_version": b.version + 1,
                                       "baseline_hash": b.hash,
                                       "revisions": [{"issue_id": issue["id"],
                                                      "action": "accept",
                                                      "requirement_id": "R-01",
                                                      "changes": {},
                                                      "reason": "过期", "policy": "default"}]},
                                      context=ctx)
        self.assertEqual(caught.exception.code, "STALE_BASELINE")
        row = normalize_revision_output({"baseline_version": b.version,
                                         "baseline_hash": b.hash,
                                         "revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"acceptance": []}, "reason": "删验收", "policy": "default",
        }]}, context=ctx)["revisions"]
        before = deepcopy(b.requirement("R-01"))
        result = b.apply_revisions(row, round_no=1)
        self.assertFalse(result["changed"])
        self.assertEqual(b.requirement("R-01"), before)
        self.assertEqual(issue["status"], "open")

    def test_same_field_cannot_be_overwritten_by_two_revisions_in_one_batch(self):
        from ideaflow.baseline import normalize_revision_output
        b = baseline()
        first = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则问题一", consequence="歧义",
            suggestion="改规则一", severity="blocking")[0]
        second = b._ensure_issue(
            role_id="tech", round_no=1, requirement_id="R-01", field_name="rules2",
            kind="defect", text="规则问题二", consequence="歧义",
            suggestion="改规则二", severity="blocking")[0]
        ctx = {"issue_ids": [first["id"], second["id"]], "requirement_ids": ["R-01"]}
        rows = normalize_revision_output({"revisions": [
            {"issue_id": first["id"], "action": "accept", "requirement_id": "R-01",
             "changes": {"rules": ["规则一"]}, "reason": "改一", "policy": "default"},
            {"issue_id": second["id"], "action": "accept", "requirement_id": "R-01",
             "changes": {"rules": ["规则二"]}, "reason": "改二", "policy": "default"},
        ]}, context=ctx)["revisions"]
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [first["id"]])
        self.assertEqual([row["issue_id"] for row in result["rejected"]], [second["id"]])
        self.assertEqual(b.requirement("R-01")["rules"], ["规则一"])

    def test_launch_conditions_do_not_block_requirements_gate(self):
        b = baseline(product={
            "goal": "做一个加法计算器", "target_users": ["普通用户"],
            "scenarios": ["终端计算"], "platform": ["命令行终端"], "non_goals": [],
            "launch_conditions": ["发布前完成性能与部署检查"],
        })
        self.assertTrue(b.evaluate_gate()["passed"])

    def test_no_version_change_does_not_repeat_full_review(self):
        class RejectAll(MockAgent):
            def __init__(self):
                self.critique_calls = 0

            def respond(self, stage, role, context):
                if stage == "critique" and context.get("requirement_draft"):
                    self.critique_calls += 1
                if stage == "revise_draft":
                    return {"revisions": [{
                        "issue_id": row["id"], "action": "accept",
                        "requirement_id": row["requirement_id"] if row["requirement_id"] != "product" else "",
                        "changes": {}, "reason": "未修改", "policy": "default",
                    } for row in context.get("issues") or []]}
                return super().respond(stage, role, context)

        agent = RejectAll()
        with tempfile.TemporaryDirectory() as folder:
            result = run_discussion("做一个加法计算器", out_dir=Path(folder),
                                    agent=agent, max_rounds=3)
        # 只审查一轮，不因没有产生新版本而重复六角色审查。
        self.assertEqual(agent.critique_calls, 6)
        self.assertEqual(result.report["status"], "stopped")
        self.assertFalse(result.report["gate"]["passed"])

    def test_runtime_dependency_is_reclassified_as_precondition(self):
        from ideaflow.baseline import normalize_requirement
        row = normalize_requirement(requirement(
            external_dependencies=["目标机器具备 Python 3（或等价 Node.js）运行时"],
            preconditions=["终端已就绪"],
        ), req_id="R-01")
        self.assertEqual(row["external_dependencies"], [])
        self.assertIn("目标机器具备 Python 3（或等价 Node.js）运行时", row["preconditions"])
        self.assertIn("终端已就绪", row["preconditions"])

    def test_gate_rejects_pending_human_decision_language(self):
        b = baseline()
        b.decision_table["scope"] = "输入范围须人工裁决：二元 vs 表达式"
        gate = b.evaluate_gate()
        self.assertFalse(gate["passed"])
        check = next(row for row in gate["checks"]
                     if row["key"] == "no_human_pending_decisions")
        self.assertFalse(check["passed"])

    def test_product_scoped_revision_field_is_routed_to_issue_requirement(self):
        b = baseline()
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="acceptance",
            kind="acceptance", text="验收太泛", consequence="无法判定", suggestion="补具体验收",
            severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue]}
        row = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "product",
            "changes": {"acceptance": ["输入：1+2 → 预期：输出 3"]},
            "reason": "补验收", "policy": "default",
        }]}, context=ctx)["revisions"][0]
        self.assertEqual(row["requirement_id"], "R-01")

    def test_duplicate_global_changes_are_idempotent_and_do_not_wipe_scope(self):
        b = baseline(product={
            "goal": "做一个加法计算器", "target_users": ["普通用户"],
            "scenarios": ["终端计算"], "platform": ["命令行终端"],
            "non_goals": [{"item": "括号与优先级", "reason": "首版不做"}],
            "launch_conditions": ["发布前完成验收"],
        })
        first = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则问题", consequence="歧义", suggestion="改规则",
            severity="blocking")[0]
        second = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="acceptance",
            kind="defect", text="验收问题", consequence="歧义", suggestion="改验收",
            severity="blocking")[0]
        ctx = {"issue_ids": [first["id"], second["id"]], "requirement_ids": ["R-01"],
               "issues": [first, second]}
        rows = normalize_revision_output({"revisions": [
            {"issue_id": first["id"], "action": "accept", "requirement_id": "R-01",
             "changes": {"rules": ["按数学规则计算", "保留唯一范围"]},
             "product_changes": {"non_goals": [], "launch_conditions": []},
             "decision_table": {"scope": "仅加法"},
             "reason": "修规则", "policy": "default"},
            {"issue_id": second["id"], "action": "accept", "requirement_id": "R-01",
             "changes": {"acceptance": ["输入：2+3 → 预期：输出 5"]},
             "product_changes": {"non_goals": []},
             "decision_table": {"scope": "仅加法"},
             "reason": "修验收", "policy": "default"},
        ]}, context=ctx)["revisions"]
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [first["id"], second["id"]])
        self.assertEqual(result["rejected"], [])
        self.assertEqual(b.version, 2)
        self.assertTrue(any(row["item"] == "括号与优先级" for row in b.product["non_goals"]))
        self.assertIn("发布前完成验收", b.product["launch_conditions"])

    def test_non_goals_product_change_merges_instead_of_replacing(self):
        b = baseline(product={
            "goal": "做一个加法计算器", "target_users": ["普通用户"],
            "scenarios": ["终端计算"], "platform": ["命令行终端"],
            "non_goals": [{"item": "历史记录", "reason": "首版不做"}],
        })
        issue = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="规则问题", consequence="歧义", suggestion="改规则",
            severity="blocking")[0]
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"]}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["按数学规则计算", "验证边界"]},
            "product_changes": {"non_goals": [{"item": "在线同步", "reason": "首版不做"}]},
            "reason": "修规则", "policy": "default",
        }]}, context=ctx)["revisions"]
        b.apply_revisions(rows, round_no=1)
        items = [row["item"] for row in b.product["non_goals"]]
        self.assertEqual(items, ["历史记录", "在线同步"])

    def test_revision_must_cover_every_given_issue(self):
        b = baseline()
        first = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="rules",
            kind="defect", text="问题一", consequence="歧义", suggestion="改一",
            severity="blocking")[0]
        second = b._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01", field_name="acceptance",
            kind="defect", text="问题二", consequence="歧义", suggestion="改二",
            severity="blocking")[0]
        ctx = {"issue_ids": [first["id"], second["id"]], "requirement_ids": ["R-01"]}
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output({"revisions": [{
                "issue_id": first["id"], "action": "accept", "requirement_id": "R-01",
                "changes": {"rules": ["按数学规则计算并四舍五入"]},
                "reason": "改一", "policy": "default",
            }]}, context=ctx)
        self.assertEqual(caught.exception.code, "INCOMPLETE_REVISION")


if __name__ == "__main__":
    unittest.main()
