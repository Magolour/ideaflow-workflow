"""角色公共规则、阶段切换行为、输出协议配对与角色文件哈希记录。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import (BATCH_HINT, DRAFT_REVIEW_HINT, LLMAgent, MockAgent,
                             PUBLIC_ROLE_RULES, resolve_output_protocol)
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run
from ideaflow.roles import (DISCUSSION_ROLES, SYNTHESIZER, role_card, role_doc,
                            role_doc_versions)

ROLE_IDS = ("ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer")


class RolePublicRulesTest(unittest.TestCase):
    def test_all_role_docs_include_common_public_rules(self):
        expected = [
            "仅处理当前阶段和本次分配的任务",
            "无有效缺陷时返回空列表，明确通过是合法结果",
            "每次最多新增 2 个核心问题",
            "优先处理已有问题",
            "新阻断必须引用当前有效要求",
            "不要求穷举全部异常输入",
            "已关闭问题只有新证据或条件变化才允许重开",
            "不复述背景、整份需求、其他角色发言和修改历史",
            "只返回本次任务要求的 JSON，允许空数组",
            "字数遵循阶段预算",
        ]
        for role_id in ROLE_IDS:
            text, digest = role_doc(role_id)
            self.assertEqual(len(digest), 64)
            self.assertIn("## 公共规则", text)
            self.assertIn("## 阶段行为", text)
            for phrase in expected:
                self.assertIn(phrase, text, f"{role_id} 缺少公共规则：{phrase}")

    def test_role_specific_scope_is_tightened(self):
        skeptic_text, _ = role_doc("skeptic")
        self.assertNotIn("每轮至少攻击", skeptic_text)
        self.assertNotIn("不只输出附和", skeptic_text)
        self.assertIn("允许明确通过", skeptic_text)
        self.assertNotIn("每轮至少攻击", role_card("skeptic").forbidden)
        self.assertIn("没有真实反例时返回空列表通过", role_card("skeptic").forbidden)
        self.assertIn("增强建议归档，不阻断", role_doc("innovation")[0])
        self.assertIn("不在修订阶段重新展开范围讨论", role_doc("innovation")[0])
        self.assertIn("不穷举全部输入", role_doc("risk")[0])
        self.assertIn("区分 launch/start/entry", role_doc("tech")[0])
        self.assertIn("发布前检查被引用规则是否真实定义", role_doc("ba")[0])
        self.assertIn("不增加个人偏好", role_doc("user")[0])
        self.assertIn("不关闭问题、不替角色签核、不生成系统证明",
                      role_doc("synthesizer")[0])

    def test_prompt_contains_public_rules_and_loaded_role_doc_hash(self):
        agent = LLMAgent(model="test", api_key="test-key",
                         transport=lambda *_: ("{}", {}))
        prompt = agent._system_prompt("diverge", role_card("ba"), {"idea": "测试"})
        self.assertIn("公共规则（所有角色、所有阶段必须遵守）", prompt)
        self.assertIn("仅处理当前阶段和本次分配的任务", prompt)
        _, digest = role_doc("ba")
        self.assertIn(f"MD v{digest[:12]}", prompt)
        self.assertIn(role_doc("ba")[0].splitlines()[0], prompt)


class StageProtocolSwitchTest(unittest.TestCase):
    def _prompt(self, stage, role_id, context):
        agent = LLMAgent(model="test", api_key="test-key",
                         transport=lambda *_: ("{}", {}))
        return agent._system_prompt(stage, role_card(role_id), context)

    def test_first_review_and_final_review_use_different_protocol_rules(self):
        base = {"requirement_draft": {"requirements": []}, "review_phase": "first_review"}
        first_key, first_hint, first_rule = resolve_output_protocol("critique", base)
        final_ctx = {**base, "review_phase": "final_review"}
        final_key, final_hint, final_rule = resolve_output_protocol("critique", final_ctx)
        self.assertEqual((first_key, final_key), ("first_review", "final_review"))
        self.assertEqual(first_hint, final_hint)
        self.assertNotEqual(first_rule, final_rule)
        self.assertIn("首次审查", first_rule)
        self.assertIn("发布审查", final_rule)
        self.assertIn("允许明确通过", final_rule)
        first_prompt = self._prompt("critique", "skeptic", base)
        final_prompt = self._prompt("critique", "skeptic", final_ctx)
        self.assertIn("首次审查", first_prompt)
        self.assertIn("发布审查", final_prompt)
        self.assertIn("允许明确通过", final_prompt)
        self.assertIn("不重新展开产品细节", final_prompt)

    def test_stage_behaviors_switch_for_diverge_revision_verify_and_batch(self):
        diverge_prompt = self._prompt("diverge", "innovation", {"idea": "测试"})
        self.assertIn("独立发散", diverge_prompt)
        self.assertIn("不强制新增假设", diverge_prompt)
        revise_prompt = self._prompt("revise_draft", "synthesizer",
                                     {"requirement_draft": {"requirements": []},
                                      "issue_ids": ["ISS-001"]})
        self.assertIn("修订阶段", revise_prompt)
        self.assertIn("不重写整份基线", revise_prompt)
        self.assertIn("不替其他角色签核", revise_prompt)
        verify_prompt = self._prompt("verify_fix", "ba",
                                     {"issue_ids": ["ISS-001"], "cases": []})
        self.assertIn("复核阶段", verify_prompt)
        self.assertIn("只验证本批原问题", verify_prompt)
        batch_ctx = {"draft_task": "requirement_batch", "batch_id": "B01",
                     "batch_requirement_ids": ["R-01"]}
        batch_key, batch_hint, _ = resolve_output_protocol("baseline", batch_ctx)
        self.assertEqual(batch_key, "baseline_requirement_batch")
        self.assertEqual(batch_hint, BATCH_HINT)
        batch_prompt = self._prompt("baseline", "synthesizer", batch_ctx)
        self.assertIn("需求初稿的字段批次任务", batch_prompt)
        self.assertIn('"batch_id":"B01"', batch_prompt)

    def test_prompt_protocol_matches_postprocess_validation_branch(self):
        agent = LLMAgent(model="test", api_key="test-key",
                         transport=lambda *_: ("{}", {}))
        context = {"draft_task": "requirement_batch", "batch_id": "B01",
                   "batch_requirement_ids": ["R-01"]}
        key, hint, _ = resolve_output_protocol("baseline", context)
        self.assertEqual(key, "baseline_requirement_batch")
        self.assertIn('"requirements"', hint)
        with self.assertRaises(ContractError) as caught:
            agent._postprocess("baseline", role_card("synthesizer"), context,
                               {"product": {"goal": "越权"}, "requirements": []})
        self.assertEqual(caught.exception.code, "UNAUTHORIZED_PATCH")


class RoleDocHashAuditTest(unittest.TestCase):
    def test_runtime_records_actual_role_doc_hash_in_call_logs_and_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "ai_calls.jsonl"
            agent = LLMAgent(model="test", api_key="test-key", retries=0,
                             audit_path=log,
                             transport=lambda *_: ('{"role":"ba","questions":[]}', {}))
            agent.respond("clarify", role_card("ba"), {"idea": "做一个加法计算器"})
            record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["role_doc_hash"], role_doc("ba")[1])

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序，支持发布与搜索",
                         out_dir=folder, agent=MockAgent(), max_rounds=2)
        expected = role_doc_versions(
            [*[role.id for role in DISCUSSION_ROLES], SYNTHESIZER.id])
        self.assertEqual(result.board.baseline["role_docs"], expected)


if __name__ == "__main__":
    unittest.main()
