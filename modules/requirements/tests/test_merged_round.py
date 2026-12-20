"""合并轮次：初稿完整性、角色公共约束单一来源、协调者最小协议与伪签核拦截。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import LLMAgent, revision_protocol
from ideaflow.baseline import (
    Baseline, normalize_baseline_batch_output, normalize_revision_output,
    requirement_draft_missing_fields,
)
from ideaflow.contracts import ContractError
from ideaflow.roles import ROLE_COMMON_RULES, role_card, role_doc


class DraftCompletenessTest(unittest.TestCase):
    def test_incomplete_batch_row_is_rejected(self):
        rows = [{
            "id": "R-01", "name": "管理员课程管理", "text": "文本不变",
            "preconditions": ["已打开页面"], "rules": ["按学期管理"],
            "acceptance": ["点击保存 → 列表出现课程"],
        }]
        with self.assertRaises(ContractError) as caught:
            normalize_baseline_batch_output(
                {"batch_id": "B01", "requirements": rows},
                context={"batch_id": "B01", "batch_requirement_ids": ["R-01"]})
        self.assertEqual(caught.exception.code, "INCOMPLETE_REQUIREMENT")
        self.assertIn("actors", str(caught.exception))
        self.assertIn("normal_flow", str(caught.exception))

    def test_complete_batch_row_is_accepted(self):
        row = {
            "id": "R-01", "name": "管理员课程管理", "text": "管理员管理课程与排课",
            "actors": ["教务管理员"], "trigger": "管理员进入课程管理视图",
            "normal_flow": ["管理员点击新建课程并填写信息", "系统保存并显示课程"],
            "exceptions": ["缺少必填项时提示错误"], "rules": ["课程归属当前学期"],
            "acceptance": ["点击保存 → 列表出现新课程"],
        }
        self.assertEqual(requirement_draft_missing_fields(row), [])
        out = normalize_baseline_batch_output(
            {"batch_id": "B01", "requirements": [row]},
            context={"batch_id": "B01", "batch_requirement_ids": ["R-01"]})
        self.assertEqual(out["requirements"][0]["id"], "R-01")


class SlimRoleDocsTest(unittest.TestCase):
    def test_common_rules_are_injected_once(self):
        for role_id in ("ba", "user", "tech", "innovation", "risk",
                        "skeptic", "synthesizer"):
            text, digest = role_doc(role_id)
            self.assertEqual(len(digest), 64)
            self.assertEqual(text.count("## 公共规则（所有角色、所有阶段必须遵守）"), 1)
            self.assertIn("## 输出与发言边界", text)
            self.assertIn("单角色审查最多两个核心新问题", text)
            self.assertIn("不输出 JSON 外的分析、总结和解释", text)
            self.assertIn("字符数包括完整 JSON", text)
            # 角色文件本身只保留职责内容，公共约束来自统一加载器。
            from ideaflow.roles import ROLE_DOC_DIR, ROLE_DOC_FILES
            body = (ROLE_DOC_DIR / ROLE_DOC_FILES[role_id]).read_text(encoding="utf-8")
            self.assertNotIn("## 公共规则", body)
            self.assertLess(len(body), 1200, role_id)
        self.assertIn("## 公共规则（所有角色、所有阶段必须遵守）", ROLE_COMMON_RULES)
        agent = LLMAgent(model="test", api_key="test-key",
                         transport=lambda *_: ("{}", {}))
        prompt = agent._system_prompt("diverge", role_card("ba"), {"idea": "测试"})
        self.assertEqual(prompt.count("## 公共规则（所有角色、所有阶段必须遵守）"), 1)
        self.assertIn(role_doc("ba")[0].splitlines()[0], prompt)


class ExplicitAcceptanceContractTest(unittest.TestCase):
    def test_explicit_input_expected_contract_is_decidable_without_keyword_match(self):
        from ideaflow.baseline import acceptance_semantics, is_valid_acceptance
        text = "输入：用户点击提交 → 预期：弹出对话框，条目未被选中"
        self.assertTrue(is_valid_acceptance(text), acceptance_semantics(text))
        self.assertEqual(acceptance_semantics(text)["status"], "valid")
        self.assertFalse(is_valid_acceptance("用户体验要尽快达到预期"))


class CoordinatorProtocolTest(unittest.TestCase):
    def _context(self):
        draft = {
            "product": {"goal": "教务演示", "platform": ["浏览器"]},
            "decision_table": {"scope": "数字校园"},
            "requirements": [{"id": "R-01", "text": "管理员管理课程",
                              "trigger": "进入课程管理", "normal_flow": ["新建课程"],
                              "acceptance": ["保存后列表出现课程"]}],
            "assumptions": [], "decisions": [], "issues": [], "revisions": [],
        }
        issue = {
            "id": "ISS-001", "requirement_id": "R-01", "field": "trigger",
            "target_refs": ["R-01.trigger"], "requirement_refs": ["R-01"],
            "text": "触发方式缺失", "counterexample": "管理员不知道如何进入课程页",
            "must_preserve": ["R-01.acceptance"],
        }
        return draft, issue, {
            "task_view": "revision_group", "coordinator_protocol": True,
            "issues": [issue], "issue_ids": ["ISS-001"],
            "issue_targets": {"ISS-001": {"target_path": "R-01.trigger",
                                            "target_value": "",
                                            "counterexample": issue["counterexample"]}},
            "requirement_draft": draft, "requirement_ids": ["R-01"],
            "baseline_version": 1, "baseline_hash": "a" * 64,
            "constraints": [], "policy": "default", "round": 1,
        }

    def test_protocol_exposes_only_relevant_container_and_type(self):
        draft, issue, context = self._context()
        hint, rule = revision_protocol(context)
        parsed_hint = json.loads(hint)
        self.assertEqual(parsed_hint["revisions"][0]["changes"]["trigger"], "完整文本")
        self.assertNotIn("product_changes", hint)
        self.assertNotIn("decision_table", hint)
        self.assertNotIn("acceptance_mapping", hint)
        self.assertNotIn("acceptance_changes", hint)
        self.assertNotIn("acceptance_review", hint)
        self.assertIn("未列出的容器不得输出", rule)
        self.assertIn("字符串", rule)
        # 示例通过生产校验器。
        raw = parsed_hint
        normalized = normalize_revision_output(raw, context=context)
        self.assertEqual(normalized["revisions"][0]["requirement_id"], "R-01")
        self.assertEqual(normalized["revisions"][0]["changes"]["trigger"], "完整文本")

    def test_normal_flow_protocol_declares_string_array(self):
        draft, issue, context = self._context()
        issue.update({"field": "normal_flow", "target_refs": ["R-01.normal_flow"]})
        context["issues"] = [issue]
        context["issue_targets"] = {"ISS-001": {"target_path": "R-01.normal_flow"}}
        hint, rule = revision_protocol(context)
        parsed_hint = json.loads(hint)
        self.assertEqual(parsed_hint["revisions"][0]["changes"]["normal_flow"], ["完整条目"])
        self.assertIn("normal_flow：字符串数组", rule)

    def test_group_protocol_covers_every_issue_with_valid_examples(self):
        draft = {
            "product": {"goal": "教务演示", "platform": ["浏览器"]},
            "decision_table": {"scope": "数字校园", "pending_facts": "无"},
            "requirements": [{
                "id": "R-04", "text": "三种角色切换",
                "rules": ["前端内存虚拟用户+userId过滤"],
                "normal_flow": ["点击角色切换"], "acceptance": ["切换后显示对应视图"],
            }],
            "assumptions": [], "decisions": [], "issues": [], "revisions": [],
        }
        first = {
            "id": "ISS-011", "requirement_id": "product", "field": "constraint",
            "target_refs": ["decision_table.pending_facts"],
            "requirement_refs": ["product"], "text": "决定项缺少 id",
            "counterexample": "BDEC-004 无法被交叉引用",
        }
        second = {
            "id": "ISS-012", "requirement_id": "R-04", "field": "rules",
            "target_refs": ["R-04.rules", "decision_table.pending_facts"],
            "requirement_refs": ["R-04"], "text": "角色隔离依赖前端过滤",
            "counterexample": "控制台修改 localStorage 可伪造角色",
        }
        context = {
            "task_view": "revision_group", "coordinator_protocol": True,
            "issues": [first, second], "issue_ids": ["ISS-011", "ISS-012"],
            "issue_targets": {
                "ISS-011": {"target_path": "decision_table.pending_facts"},
                "ISS-012": {"target_path": "R-04.rules"},
            },
            "requirement_draft": draft, "requirement_ids": ["R-04"],
            "baseline_version": 2, "baseline_hash": "a" * 64,
            "constraints": [], "policy": "default", "round": 3,
        }
        hint, rule = revision_protocol(context)
        parsed_hint = json.loads(hint)
        self.assertEqual([row["issue_id"] for row in parsed_hint["revisions"]],
                         ["ISS-011", "ISS-012"])
        self.assertIn("ISS-011、ISS-012", rule)
        self.assertNotIn("target_refs", hint)
        normalized = normalize_revision_output(parsed_hint, context=context)
        self.assertEqual([row["issue_id"] for row in normalized["revisions"]],
                         ["ISS-011", "ISS-012"])
        self.assertEqual(normalized["revisions"][1]["changes"]["rules"], ["完整条目"])

    def test_acceptance_protocol_targets_invalid_item_and_uses_add_when_empty(self):
        draft = {
            "product": {"goal": "教务演示"},
            "requirements": [{
                "id": "R-13", "text": "界面清晰，本地一键启动",
                "acceptance": [
                    "操作：执行启动命令 → 预期：命令行打印访问地址",
                    "无需配置外部数据库、云服务或生产级权限系统即可完成三类身份演示流程",
                ],
                "acceptance_ids": ["ACC-R-13-01", "ACC-R-13-02"],
            }],
            "assumptions": [], "decisions": [],
        }
        issue = {
            "id": "ISS-007", "requirement_id": "R-13", "field": "acceptance",
            "target_refs": ["R-13.acceptance"], "requirement_refs": ["R-13"],
            "text": "存在不可判定的验收条件", "counterexample": "第 2 条验收无法判定",
        }
        context = {
            "task_view": "revision_group", "coordinator_protocol": True,
            "issues": [issue], "issue_ids": ["ISS-007"],
            "issue_targets": {"ISS-007": {"target_path": "R-13.acceptance"}},
            "requirement_draft": draft, "requirement_ids": ["R-13"],
            "baseline_version": 1, "baseline_hash": "a" * 64,
            "constraints": [], "policy": "default", "round": 2,
        }
        hint, rule = revision_protocol(context)
        example = json.loads(hint)["revisions"][0]["acceptance_changes"][0]
        self.assertEqual(example["id"], "ACC-R-13-02")
        self.assertEqual(example["action"], "update")
        self.assertIn("ACC-R-13-02", rule)
        self.assertIn("不得只追加", rule)
        normalized = normalize_revision_output(json.loads(hint), context=context)
        self.assertEqual(normalized["revisions"][0]["acceptance_changes"][0]["id"],
                         "ACC-R-13-02")

        draft["requirements"][0].update({"acceptance": [], "acceptance_ids": []})
        context["issues"][0].pop("counterexample", None)
        hint2, _rule2 = revision_protocol(context)
        example2 = json.loads(hint2)["revisions"][0]["acceptance_changes"][0]
        self.assertEqual(example2["action"], "add")
        self.assertNotIn("id", example2)

    def test_product_goal_issue_protocol_does_not_require_table_or_decision_shortcut(self):
        draft = {
            "product": {"goal": "教务演示", "platform": ["浏览器"]},
            "decision_table": {"scope": "数字校园"},
            "requirements": [{"id": "R-01", "text": "管理课程"}],
            "assumptions": [], "decisions": [], "issues": [], "revisions": [],
        }
        issue = {
            "id": "ISS-001", "requirement_id": "product", "field": "general",
            "target_refs": ["product.goal"], "requirement_refs": ["product"],
            "text": "目标与范围不一致", "counterexample": "同一目标出现两种范围",
        }
        context = {
            "task_view": "revision_group", "coordinator_protocol": True,
            "issues": [issue], "issue_ids": ["ISS-001"],
            "issue_targets": {"ISS-001": {"target_path": "product.goal"}},
            "requirement_draft": draft, "requirement_ids": ["R-01"],
            "baseline_version": 5, "baseline_hash": "a" * 64,
            "constraints": [], "policy": "default", "round": 5,
        }
        hint, rule = revision_protocol(context)
        parsed_hint = json.loads(hint)
        self.assertEqual(parsed_hint["revisions"][0]["product_changes"]["goal"], "完整文本")
        self.assertIn("未列出的容器不得输出", rule)

    def test_coordinator_cannot_write_independent_review_signoff(self):
        draft, issue, context = self._context()
        raw = {"revisions": [{
            "issue_id": "ISS-001", "action": "accept", "requirement_id": "R-01",
            "changes": {"trigger": "管理员进入课程管理视图"},
            "acceptance_review": {"verified": True, "reviewer": "risk", "note": "自签"},
            "reason": "补充触发方式", "policy": "default",
        }]}
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output(raw, context=context)
        self.assertEqual(caught.exception.code, "AUTHORIZATION_REQUIRED")
        self.assertIn("acceptance_review", str(caught.exception))


class CallLedgerTest(unittest.TestCase):
    def test_shared_ledger_reconciles_duplicate_logs_and_retries(self):
        from ideaflow.call_ledger import call_log_paths, reconcile_call_ledger
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            discussion = root / "discussion" / "20261220-demo"
            discussion.mkdir(parents=True)
            rows = [
                {"call_id": "a1", "attempt": 0, "stage": "revise_draft", "status": "invalid"},
                {"call_id": "a1", "attempt": 1, "stage": "revise_draft", "status": "ok"},
                {"call_id": "b2", "attempt": 0, "stage": "critique", "status": "ok"},
            ]
            text = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
            # 同一请求同时写入运行根与讨论目录时按 call_id+attempt 去重。
            (root / "ai_calls.jsonl").write_text(text, encoding="utf-8")
            (discussion / "ai_calls.jsonl").write_text(text, encoding="utf-8")
            budget = {"total_calls": 1, "cache_hits": 2, "revision_calls": 4}
            summary = reconcile_call_ledger(
                call_log_paths(discussion), budget,
                index_path=discussion / "calls_index.json")
            self.assertEqual(summary["unique_calls"], 3)
            self.assertEqual(summary["request_rows"], 6)
            self.assertEqual(budget["total_calls"], 3)
            self.assertEqual(budget["legacy_counters"]["total_calls"], 1)
            self.assertTrue(summary["budget_matches_ledger"])
            self.assertEqual(summary["by_stage"], {"revise_draft": 2, "critique": 1})
            self.assertTrue((discussion / "calls_index.json").is_file())


class PatchPreservesOmittedFieldsTest(unittest.TestCase):
    def test_revision_patch_does_not_clear_unmentioned_fields(self):
        from ideaflow.baseline import normalize_requirement
        requirement = normalize_requirement({
            "id": "R-01", "text": "管理员管理课程", "name": "课程管理",
            "priority": "must", "actors": ["教务管理员"], "trigger": "进入课程管理",
            "normal_flow": ["点击新建课程", "保存后列表显示"], "exceptions": ["缺少名称提示错误"],
            "rules": ["课程属于当前学期"], "acceptance": ["点击保存 → 列表出现课程"],
            "sources": ["idea"],
        }, req_id="R-01", index=0)
        baseline = Baseline(idea="教务系统", product={"goal": "教务系统"},
                            requirements=[requirement])
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01",
            field_name="trigger", kind="flow", text="触发方式缺失",
            consequence="不知道如何开始", suggestion="补充触发方式",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-01.trigger"], "requirement_refs": ["R-01"]})[0]
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01"],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json(),
                   "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"trigger": "管理员进入课程管理视图"},
            "reason": "补充触发方式", "policy": "default",
        }]}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        updated = baseline.requirement("R-01")
        self.assertEqual(updated["trigger"], "管理员进入课程管理视图")
        self.assertEqual(updated["normal_flow"], ["点击新建课程", "保存后列表显示"])
        self.assertEqual(updated["actors"], ["教务管理员"])


if __name__ == "__main__":
    unittest.main()
