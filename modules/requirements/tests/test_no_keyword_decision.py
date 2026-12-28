"""交付契约显式决定、去关键词裁决与保存补丁回放的回归测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.audit import audit_spec
from ideaflow.baseline import (
    Baseline, _mock_delivery_contract, evaluate_internal_condition,
    mock_baseline_output, normalize_baseline_output, normalize_delivery_contract,
    normalize_revision_output,
)
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.constraints import assess_constraint
from ideaflow.contracts import ContractError
from ideaflow.drafts import run_groups
from ideaflow.pipeline import save_checkpoint
from ideaflow.resume import resume_final_gate
from ideaflow.reviews import review_all
from ideaflow.snapshot import build as build_snapshot
from ideaflow.spec import frozen_delivery_contract

ROOT = Path(__file__).resolve().parents[3]
FIELDS = ("app_type", "interaction", "delivery", "launch", "entry",
          "allows_backend", "offline", "allows_network",
          "allows_external_dependencies", "required_artifacts")


def _contract(**overrides):
    row = {
        "app_type": "web", "interaction": "web", "delivery": "service",
        "launch": "http", "entry": "main.py", "allows_backend": True,
        "offline": False, "allows_network": True,
        "allows_external_dependencies": False, "required_artifacts": [],
        "decisions": [
            {"field": field, "source": "reviewed_default", "reason": "测试默认决定"}
            for field in FIELDS
        ],
    }
    row.update(overrides)
    return row


STATIC_PATCH = {
    "delivery": "static", "launch": "file", "entry": "index.html",
    "allows_backend": False, "allows_network": False, "offline": True,
}


def _requirement(**overrides):
    row = {
        "id": "R-01", "name": "基础计算", "text": "完成基础业务操作并显示结果",
        "user_goal": "完成基础业务操作", "priority": "must", "actors": ["用户"],
        "preconditions": [], "external_dependencies": [], "trigger": "用户提交输入",
        "normal_flow": ["输入内容", "执行操作", "显示结果"],
        "exceptions": ["输入为空或非法时给出明确错误提示"],
        "rules": ["按业务规则执行"], "acceptance": ["输入：合法内容 → 预期：显示结果"],
        "sources": ["idea"], "decisions": [], "assumptions": [],
    }
    row.update(overrides)
    return row


def _baseline(*, contract=None, idea="做一个网页计算器", requirements=None,
              constraints=None):
    product = {
        "goal": idea, "target_users": ["普通用户"], "scenarios": ["在浏览器中操作"],
        "platform": ["浏览器网页"], "non_goals": [], "launch_conditions": [],
        "delivery_contract": deepcopy(contract or _contract()),
    }
    b = Baseline(idea=idea, constraints=list(constraints or []), product=product,
                 requirements=list(requirements or [_requirement()]))
    b.add_reviews_for_all(round_no=1)
    return b


def _issue(b, text="交付形态需要统一"):
    return b._ensure_issue(
        role_id="ba", round_no=1, requirement_id="product", field_name="scope",
        kind="constraint", text=text, consequence="实现与验收环境分叉",
        suggestion="按显式字段统一交付契约", severity="blocking")[0]


class ExplicitDeliveryContractTest(unittest.TestCase):
    def test_static_patch_is_not_flipped_to_http_by_wu_xu_hou_duan(self):
        b = _baseline(idea="做一个网页计算器，无需后端")
        issue = _issue(b)
        b.constraints.append("无需后端")
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "product",
            "product_changes": {"delivery_contract": deepcopy(STATIC_PATCH)},
            "reason": "用户只要求网页计算器，静态页面即可满足", "policy": "scope",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        contract = b.product["delivery_contract"]
        self.assertEqual(contract["delivery"], "single_file")
        self.assertEqual(contract["launch"], "file")
        self.assertEqual(contract["entry"], "index.html")
        self.assertFalse(contract["allows_backend"])
        self.assertEqual(contract["capability"], "static_web")
        self.assertEqual(contract["source"], "reviewed_default")

    def test_same_meaning_rephrased_keeps_same_structured_result(self):
        raw = _contract(**{**STATIC_PATCH, "delivery": "single_file",
                           "required_artifacts": ["index.html"]})
        first = normalize_delivery_contract(
            raw, user_text="我想做一个 web 类型的简单计算器，可以鼠标点按键或者键盘打字输入")
        second = normalize_delivery_contract(
            raw, user_text="帮我用浏览器做一个简单的计算器页面，鼠标点击和键盘都能输入")
        self.assertEqual(first, second)
        self.assertEqual(first["capability"], "static_web")
        # 规范化幂等：再次规范化不得改变已明确字段的语义。
        self.assertEqual(normalize_delivery_contract(first, user_text="web计算器"), first)

    def test_http_service_request_is_not_changed_to_static(self):
        raw = mock_baseline_output(
            "做一个图书借还服务型 Web 应用，使用 Python 标准库启动本机 HTTP 服务", [])
        b = normalize_baseline_output(
            raw, idea="做一个图书借还服务型 Web 应用，使用 Python 标准库启动本机 HTTP 服务",
            constraints=[])
        contract = b.product["delivery_contract"]
        self.assertEqual(contract["app_type"], "web")
        self.assertEqual(contract["delivery"], "service")
        self.assertEqual(contract["launch"], "http")
        self.assertTrue(contract["allows_backend"])
        self.assertEqual(contract["capability"], "web_service")

    def test_explicit_structural_conflicts_are_rejected_with_path(self):
        cases = [
            (dict(delivery="single_file", allows_backend=True, launch="file", entry="index.html"),
             "product.delivery_contract.allows_backend"),
            (dict(delivery="service", allows_backend=False),
             "product.delivery_contract.allows_backend"),
            (dict(offline=True, allows_network=True),
             "product.delivery_contract.allows_network"),
            (dict(app_type="cli", interaction="cli", delivery="multi_file",
                  launch="http", allows_backend=False),
             "product.delivery_contract.launch"),
        ]
        for overrides, path in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ContractError) as caught:
                    normalize_delivery_contract(_contract(**overrides), idea="web")
                self.assertEqual(caught.exception.code, "DELIVERY_CONFLICT")
                self.assertEqual(caught.exception.path, path)

    def test_user_source_claim_requires_original_input_evidence(self):
        raw = _contract(decisions=[
            {"field": field, "source": "user_requirement", "reason": "模型声称"}
            for field in FIELDS
        ])
        contract = normalize_delivery_contract(raw, user_text="做一个普通工具")
        by_field = {row["field"]: row for row in contract["decisions"]}
        self.assertEqual(by_field["app_type"]["source"], "reviewed_default")
        self.assertIn("原始输入没有明确依据", by_field["app_type"]["reason"])
        self.assertEqual(contract["source"], "reviewed_default")
        # 模型生成的 platform/reason 不能把默认值升级为用户要求
        contract2 = normalize_delivery_contract(
            {**raw, "platform": ["用户明确要求 HTTP 服务，允许后端和网络"]},
            idea="做一个普通工具", platform=["用户明确要求 HTTP 服务，允许后端和网络"],
            user_text="做一个普通工具")
        self.assertEqual(contract2["source"], "reviewed_default")

    def test_interaction_and_start_grounded_from_user_text(self):
        raw = _contract(
            start="python app.py",
            decisions=[
                {"field": field, "source": "user_requirement", "reason": "用户原文明确要求"}
                for field in (*FIELDS, "start")
            ],
        )
        contract = normalize_delivery_contract(
            raw,
            user_text="构建本地可运行 Web 端教务系统，单命令 python app.py 启动并自动打开浏览器",
        )
        by_field = {row["field"]: row for row in contract["decisions"]}
        self.assertEqual(by_field["interaction"]["source"], "user_requirement")
        self.assertNotIn("原始输入没有明确依据", by_field["interaction"]["reason"])
        self.assertEqual(by_field["start"]["source"], "user_requirement")
        self.assertNotIn("原始输入没有明确依据", by_field["start"]["reason"])

    def test_patch_effect_mismatch_rejects_reverted_program_result(self):
        b = _baseline()
        issue = _issue(b)
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "product",
            "product_changes": {"delivery_contract": deepcopy(STATIC_PATCH)},
            "reason": "改为静态交付", "policy": "scope",
        }]}, context=ctx)["revisions"]
        original_product = deepcopy(b.product)
        with patch("ideaflow.baseline._normalize_product",
                   return_value=deepcopy(original_product)):
            result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        self.assertTrue(result["rejected"])
        rejected = result["rejected"][0]
        self.assertEqual(rejected["code"], "PATCH_EFFECT_MISMATCH")
        self.assertIn("diff", rejected)
        self.assertEqual(b.product["delivery_contract"]["delivery"], "service")
        self.assertEqual(b.version, 1)


class KeywordReviewOnlyTest(unittest.TestCase):
    def test_false_positives_are_gone_and_real_violation_is_review_evidence(self):
        self.assertEqual(assess_constraint("不引入数据库",
                                           "数据存进程内存，无数据库")["status"], "consistent")
        self.assertEqual(assess_constraint("不提供删除功能", "支持添加图书")["status"], "consistent")
        snapshot = build_snapshot("做一个图书业务工具",
                                  constraints=["不做在线支付"]).confirm("测试")
        drafts = run_groups(snapshot)
        spec = build_spec_safe(snapshot, drafts)
        audit = audit_spec(spec, snapshot)
        self.assertFalse(any(row["type"] == "CONSTRAINT_VIOLATION" for row in audit["issues"]))
        decision = spec.decisions[0]
        decision["choice"] = "记录成交状态，接入在线支付"
        audit = audit_spec(spec, snapshot)
        candidate = next(row for row in audit["issues"]
                         if row["type"] == "CONSTRAINT_VIOLATION")
        self.assertEqual(candidate["severity"], "major")
        self.assertFalse(candidate["blocking"])
        self.assertTrue(candidate["review_required"])
        self.assertIn("接入在线支付", candidate["evidence"]["candidate"])

    def test_reason_history_does_not_create_human_todo_or_blocking(self):
        b = _baseline()
        b.decisions.append({
            "id": "BDEC-900", "scope": "说明", "choice": "采用静态页面",
            "reason": "少数意见保留待人工裁决，数据库中记录；未采纳方案归档",
            "policy": "default", "decision_key": "", "requirement_id": "",
            "issue_id": "",
        })
        b.history_suggestions.append({
            "kind": "decision", "id": "OLD-1",
            "text": "保留少数意见待人工裁决；需要数据库",
            "outcome": "not_adopted", "reason": "历史说明",
        })
        self.assertEqual(b.human_pending_decisions(), [])
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"]
                     if row["key"] == "no_human_pending_decisions")
        self.assertTrue(check["passed"])

    def test_internal_condition_closes_and_duplicates_merge_but_external_stays(self):
        b = _baseline()
        internal_text = ("delivery_contract 已实质改为 static/file/index.html/静态页面/"
                         "allows_backend=false/allows_network=false，且 allows_backend "
                         "的 source 不再为 user_requirement")
        b._add_condition({"text": internal_text, "required": True, "status": "open"},
                         requirement_id="product", issue_id="ISS-101")
        b._add_condition({"text": internal_text, "required": True, "status": "open"},
                         requirement_id="product", issue_id="ISS-102")
        self.assertEqual(len(b.conditions), 1)
        self.assertEqual(len(b.conditions[0]["sources"]), 2)
        external_text = "第三方短信服务资质与密钥已获取"
        b._add_condition({"text": external_text, "required": True, "status": "open"},
                         requirement_id="product", issue_id="ISS-103")
        self.assertEqual(len(b.conditions), 2)
        self.assertEqual(evaluate_internal_condition(external_text, b.product)["internal"], False)
        issue = next(row for row in b.issues if row.get("field") == "condition")
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "product",
            "product_changes": {"delivery_contract": deepcopy(STATIC_PATCH)},
            "reason": "静态唯一交付形态", "policy": "scope",
        }]}, context=ctx)["revisions"]
        result = b.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        statuses = {row["text"]: row["status"] for row in b.conditions}
        self.assertEqual(statuses[internal_text], "satisfied")
        self.assertEqual(statuses[external_text], "open")
        gate = b.evaluate_gate()
        condition_check = next(row for row in gate["checks"]
                               if row["key"] == "conditions_resolved")
        self.assertFalse(condition_check["passed"])
        self.assertIn(external_text, condition_check["detail"])
        self.assertNotIn("delivery_contract", condition_check["detail"])

    def test_patch_survives_serialization_snapshot_and_freeze(self):
        b = _baseline()
        issue = _issue(b)
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
               "issues": [issue], "requirement_draft": b.to_agent_json(),
               "baseline_version": b.version, "baseline_hash": b.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "product",
            "product_changes": {"delivery_contract": deepcopy(STATIC_PATCH)},
            "reason": "静态唯一交付形态", "policy": "scope",
        }]}, context=ctx)["revisions"]
        b.apply_revisions(rows, round_no=1)
        restored = Baseline.from_json(json.loads(json.dumps(b.to_json(), ensure_ascii=False)))
        contract = restored.product["delivery_contract"]
        self.assertEqual(contract["delivery"], "single_file")
        self.assertFalse(contract["allows_backend"])
        restored.apply_verifications(
            [{"issue_id": issue["id"], "verified": True, "note": "交付契约已按补丁落地"}],
            role_id="ba")
        restored.add_reviews_for_all(round_no=2)
        restored.publish()
        snapshot = restored.to_snapshot(restored.idea).confirm("测试")
        frozen = frozen_delivery_contract(snapshot)
        self.assertEqual(frozen["delivery"], "single_file")
        self.assertEqual(frozen["launch"], "file")
        self.assertEqual(frozen["allows_backend"], False)
        self.assertTrue(frozen["reviewed"])


    def test_uncertain_semantics_is_review_candidate_not_conflict_or_fake_pass(self):
        self.assertEqual(assess_constraint("不提供删除图书", "删除缓存")["status"], "uncertain")
        snapshot = build_snapshot("做一个图书业务工具",
                                  constraints=["不提供删除图书"]).confirm("测试")
        drafts = run_groups(snapshot)
        spec = build_spec_safe(snapshot, drafts)
        decision = spec.decisions[0]
        decision["choice"] = "删除缓存"
        audit = audit_spec(spec, snapshot)
        issue = next(row for row in audit["issues"] if row["type"] == "CONSTRAINT_UNCERTAIN")
        self.assertEqual(issue["severity"], "major")
        self.assertFalse(issue["blocking"])
        self.assertTrue(issue["review_required"])
        self.assertNotIn("CONSTRAINT_VIOLATION",
                         {row["type"] for row in audit["issues"]})
        self.assertFalse(audit["passed"])
        self.assertIn("删除缓存", issue["evidence"]["candidate"])

    def test_book_service_web_stays_service_through_spec_flow(self):
        from ideaflow.specflow import run as run_spec
        idea = ("做一个图书借还服务型 Web 应用，使用 Python 标准库启动本机 HTTP 服务，"
                "支持借书、还书和查询馆藏")
        with tempfile.TemporaryDirectory() as folder:
            result = run_spec(idea, out_dir=folder, agent=MockAgent(),
                              discuss=True, confirm="测试")
            contract = result.spec.delivery_contract
        self.assertEqual(contract["capability"], "web_service")
        self.assertEqual(contract["delivery"], "service")
        self.assertEqual(contract["launch"], "http")
        self.assertTrue(contract["allows_backend"])


class CandidateReviewWiringTest(unittest.TestCase):
    def test_role_reviews_do_not_replace_individual_candidate_review(self):
        b = _baseline(constraints=["首版不做在线支付"],
                      requirements=[_requirement(text="支持在线支付并记录订单")])
        b.add_reviews_for_all(round_no=1)
        gate = b.evaluate_gate()
        self.assertFalse(gate["passed"])
        check = next(row for row in gate["checks"] if row["key"] == "hard_constraints")
        self.assertFalse(check["passed"])
        self.assertIn("CAND-001", check["detail"])
        candidate = b.constraint_review_candidates[0]
        self.assertEqual(candidate["status"], "open")
        self.assertEqual(candidate["target_ref"], "R-01")
        self.assertTrue(candidate["target_hash"])
        # 再次评估不重复追加候选，且状态保持。
        b.evaluate_gate()
        self.assertEqual(len(b.constraint_review_candidates), 1)
        restored = Baseline.from_json(json.loads(json.dumps(b.to_json(), ensure_ascii=False)))
        self.assertEqual(len(restored.constraint_review_candidates), 1)
        self.assertEqual(restored.constraint_review_candidates[0]["status"], "open")

    def test_candidate_consistent_conflict_uncertain_and_change_invalidates(self):
        b = _baseline(constraints=["首版不做在线支付"],
                      requirements=[_requirement(text="支持在线支付并记录订单")])
        b.sync_constraint_candidates()
        cid = b.constraint_review_candidates[0]["id"]
        # 一致：关闭候选，但旧审查不能代替候选复核；现在候选已有一致结论。
        b.apply_constraint_reviews("ba", [{"candidate_id": cid, "verdict": "consistent",
                                           "evidence": "原文说明本地记账不接入支付"}])
        cand = b.constraint_review_candidates[0]
        self.assertEqual(cand["status"], "consistent")
        self.assertIn("原文说明", cand["conclusion_evidence"])
        # 目标内容变化后旧结论失效，同一候选重新开放。
        issue = _issue(b, "需求需更新")
        ctx = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"], "issues": [issue],
               "requirement_draft": b.to_agent_json(), "baseline_version": b.version,
               "baseline_hash": b.hash}
        rows = normalize_revision_output({"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"text": "支持在线支付并记录订单和导出"},
            "reason": "补充导出", "policy": "default",
        }]}, context=ctx)["revisions"]
        res = b.apply_revisions(rows, round_no=1)
        self.assertEqual(res["applied"], [issue["id"]])
        cand = b.constraint_review_candidates[0]
        self.assertEqual(cand["id"], cid)
        self.assertEqual(cand["status"], "open")
        self.assertEqual(len(cand["reviews"]), 0)
        self.assertTrue(cand["history"])
        # 无法确定不会伪装成一致或冲突。
        b.apply_constraint_reviews("tech", [{"candidate_id": cid, "verdict": "uncertain",
                                             "evidence": "无法判断导出是否涉及支付"}])
        self.assertEqual(cand["status"], "uncertain")
        self.assertFalse(next(row for row in b.evaluate_gate()["checks"]
                              if row["key"] == "hard_constraints")["passed"])
        # 明确冲突进入现有问题记录。
        b.apply_constraint_reviews("ba", [{"candidate_id": cid, "verdict": "conflict",
                                           "evidence": "需求明确支持在线支付",
                                           "suggestion": "移除在线支付",
                                           "suggested_target": "R-01.text"}])
        self.assertEqual(cand["status"], "conflict")
        self.assertTrue(cand["issue_id"])
        conflict_issue = b.issue(cand["issue_id"])
        self.assertTrue(conflict_issue["blocking"])
        self.assertEqual(conflict_issue["candidate_id"], cid)

    def test_decision_table_success_failure_words_are_not_mutually_exclusive(self):
        b = _baseline()
        b.decision_table = {
            "error_handling": "服务端校验失败返回明确文字提示且不写数据，重复取消幂等",
            "output_rules": "提交成功或失败均显示明确反馈；列表按日期展示字段",
        }
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"] if row["key"] == "contradictory_behaviors")
        self.assertTrue(check["passed"], check["detail"])
        # 真正互斥才阻止：一方仅允许保存，另一方仅要求不保存。
        b.decision_table = {
            "a": "该操作允许保存记录",
            "b": "该操作禁止保存记录",
        }
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"] if row["key"] == "contradictory_behaviors")
        self.assertFalse(check["passed"])

    def test_decision_mirroring_table_with_unrelated_negation_is_not_conflict(self):
        b = _baseline()
        choice = ("验收用例之间默认共享累积内存状态、按清单顺序累积执行；"
                  "并发冲突等需隔离的用例须显式标注复位（重启服务）后在空状态下独立执行，"
                  "预期写为与累积状态无关的相对量（如该时段有效记录增量为 1）")
        b.decisions = [{
            "id": "BDEC-015", "scope": "验收用例状态隔离", "choice": choice,
            "reason": "默认", "policy": "default", "decision_key": "",
            "requirement_id": "", "issue_id": "ISS-007",
        }]
        b.decision_table = {
            "acceptance_state": choice + "，使并发防线验收可判定且不依赖执行顺序。",
        }
        gate = b.evaluate_gate()
        check = next(row for row in gate["checks"] if row["key"] == "contradictory_behaviors")
        self.assertTrue(check["passed"], check["detail"])

    def test_role_prompt_no_longer_conflicts_with_auto_policy(self):
        from ideaflow.roles import SYNTHESIZER
        joined = " ".join([*SYNTHESIZER.must_answer, SYNTHESIZER.forbidden, SYNTHESIZER.focus])
        self.assertNotIn("留给人工裁决", joined)
        self.assertNotIn("不做价值判断", joined)
        self.assertIn("默认值", joined)
        self.assertIn("硬约束", joined)


class SpecSemanticReviewWiringTest(unittest.TestCase):
    def test_spec_candidate_calls_targeted_review_and_enters_revision(self):
        from ideaflow.specflow import run as run_spec

        class RecordingAgent:
            name = "recording-spec-agent"

            def __init__(self):
                self.calls = []
                self.delegate = MockAgent()

            def respond(self, stage, role, context):
                self.calls.append((stage, getattr(role, "id", ""),
                                   context.get("review_task")))
                if stage == "draft":
                    items = [row for row in (context.get("snapshot") or {}).get("items", [])
                             if row.get("type") == "requirement"]
                    decisions = []
                    for index, item in enumerate(items):
                        decisions.append({
                            "requirement_ids": [item["id"]],
                            "choice": ("记录成交状态，接入在线支付" if index == 0
                                       else f"实现{item.get('text', '')}"),
                            "reason": "满足需求", "cost_days": 1.0,
                            "satisfies": "full", "risk": "低",
                        })
                    requirement_ids = [item["id"] for item in items]
                    design = {
                        "source": "test_agent",
                        "modules": [{
                            "module_key": "core", "name": "核心模块",
                            "responsibility": "实现快照中的全部业务操作",
                            "requirement_ids": requirement_ids,
                            "interfaces": [{
                                "name": "apply", "operation": "执行核心业务操作",
                                "caller": "用户入口",
                                "parameters": [{"name": "payload", "type": "str",
                                                "description": "用户输入"}],
                                "returns": {"type": "str", "description": "执行结果"},
                                "errors": [{"condition": "输入非法",
                                            "message": "返回明确错误提示"}],
                                "requirement_ids": requirement_ids,
                            }],
                            "write_paths": ["main.py"],
                        }],
                        "deliverables": {
                            "entry": "main.py",
                            "required": [{"category": "用户启动入口", "kind": "entry",
                                          "path": "main.py"}],
                        },
                        "shared_resources": [], "design_gaps": [],
                    }
                    return {"decisions": decisions, "claims": [], "assumptions": [],
                            "risks": [], "design": design}
                return self.delegate.respond(stage, role, context)

        agent = RecordingAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run_spec("做一个校园二手书交易小程序，学生可以发布和搜索教材",
                              constraints=["不做在线支付"], out_dir=folder,
                              agent=agent, confirm="测试")
            payload = result.payload
        review_calls = [call for call in agent.calls
                        if call[0] == "critique" and call[2] == "constraint_candidates"]
        self.assertTrue(review_calls)
        self.assertEqual({call[1] for call in review_calls}, {"ba", "tech"})
        semantic = [row for row in payload.get("repair_log", [])
                    if row.get("what") == "semantic_review"]
        self.assertTrue(semantic)
        self.assertIn("conflict", (semantic[0].get("verdicts") or {}).values())
        self.assertTrue(payload.get("revisions"))
        self.assertNotIn("接入在线支付", result.spec.decisions[0]["choice"])


class SavedCalculatorReplayTest(unittest.TestCase):
    def test_replay_saved_static_patch_via_recovery_entry(self):
        fixture_path = (Path(__file__).resolve().parent / "fixtures" /
                        "calculator_static_patch_replay.json")
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        raw = fixture["checkpoint"]
        patch = fixture["patch"]
        self.assertIsNotNone(patch)
        baseline = Baseline.from_json(raw["board"]["baseline"])
        self.assertEqual(baseline.product["delivery_contract"]["delivery"], "service")
        ctx = {"issue_ids": ["ISS-001"],
               "requirement_ids": [row["id"] for row in baseline.requirements],
               "issues": [row for row in baseline.issues if row["id"] == "ISS-001"],
               "requirement_draft": baseline.to_agent_json(),
               "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        revisions = normalize_revision_output({"revisions": [patch]}, context=ctx)["revisions"]
        result = baseline.apply_revisions(revisions, round_no=5)
        self.assertEqual(result["applied"], ["ISS-001"], result["rejected"])
        contract = baseline.product["delivery_contract"]
        self.assertEqual(contract["delivery"], "single_file")
        self.assertEqual(contract["launch"], "file")
        self.assertEqual(contract["entry"], "index.html")
        self.assertFalse(contract["allows_backend"])
        self.assertEqual(contract["capability"], "static_web")
        self.assertEqual([row["status"] for row in baseline.conditions],
                         ["satisfied", "satisfied"])
        self.assertNotIn("ISS-010", [row["id"] for row in baseline.issues
                                     if row.get("status") in {"open", "pending_verification"}])
        self.assertTrue(all(row["status"] != "open"
                            for row in baseline.issues if row["id"] == "ISS-006"))

        # 在临时目录用夹具检查点通过现有恢复入口推进新版本。
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "replay"
            target_dir = root / "discussion" / "replay-checkpoint"
            target_dir.mkdir(parents=True)
            copied_checkpoint = target_dir / "checkpoint.json"
            board = Blackboard.from_snapshot(raw["board"])
            board.baseline = baseline.to_json()
            board.stage = raw.get("stage") or "critique"
            events = EventLog()
            events.events = list(raw.get("events") or [])
            events.stage = board.stage
            events.round = board.round
            checkpoint = save_checkpoint(
                copied_checkpoint.parent, board, events, idea=raw.get("idea") or board.idea,
                constraints=list(raw.get("constraints") or board.constraints),
                answers=raw.get("answers") or {}, options=board.options,
                max_rounds=int(raw.get("max_rounds") or 2),
                threshold=float(raw.get("threshold") if raw.get("threshold") is not None else 0.7),
                created_at=str(raw.get("created_at") or ""),
                agent_name=str(raw.get("agent_name") or "mock"),
                warnings=list(raw.get("warnings") or []),
                resolutions=raw.get("resolutions"),
                cache_path=root / "model_cache.json")
            resumed = resume_final_gate(checkpoint, agent=MockAgent())
            self.assertTrue(resumed.report["gate"]["passed"])
            self.assertEqual(resumed.report["status"], "published")
            recovered = resumed.board.baseline
            self.assertEqual(recovered["version"], baseline.version)
            self.assertEqual(recovered["product"]["delivery_contract"]["delivery"],
                             "single_file")
            self.assertEqual(recovered["product"]["delivery_contract"]["capability"],
                             "static_web")
            self.assertTrue(recovered["gate"]["passed"])


def build_spec_safe(snapshot, drafts):
    from ideaflow.spec import build_spec
    return build_spec(snapshot, drafts, review_all(snapshot, drafts))


if __name__ == "__main__":
    unittest.main()
