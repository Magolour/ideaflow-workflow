"""协议生成、CLI 错误分类、可选发散失败与输出统计的生产路径回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from types import SimpleNamespace

from ideaflow.agents import (
    CLI_NON_RETRYABLE_ERRORS, LLMAgent, MockAgent, output_length_observation,
    revision_protocol,
)
from ideaflow.baseline import (
    Baseline, mock_baseline_output, normalize_baseline_output,
    normalize_requirement, normalize_revision_output,
)
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run
from ideaflow.prd import validate_prd
from ideaflow.roles import role_card


def _requirement(req_id: str, name: str, trigger: str, flow: list[str], acceptance: str):
    return normalize_requirement({
        "id": req_id, "name": name, "text": f"{name}功能", "priority": "must",
        "actors": ["用户"], "trigger": trigger, "normal_flow": flow,
        "exceptions": ["输入为空时提示错误"], "rules": [f"{name}规则"],
        "acceptance": [acceptance], "sources": ["idea"],
    }, req_id=req_id, index=0)


def _two_requirement_baseline() -> Baseline:
    return Baseline(
        idea="教务系统", product={"goal": "教务系统"},
        requirements=[
            _requirement("R-01", "课程管理", "进入课程管理", ["新建课程", "保存课程"],
                         "点击保存 → 列表出现课程"),
            _requirement("R-03", "课表查看", "进入课表页", ["选择学期", "显示课表"],
                         "选择学期 → 显示该学期课表"),
        ])


class CrossRequirementRevisionTest(unittest.TestCase):
    def _issue(self, baseline: Baseline, target_refs: list[str]):
        return baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01",
            field_name="trigger", kind="flow", text="跨需求触发机制不一致",
            consequence="同一操作出现两种进入方式", suggestion="统一机制",
            severity="blocking", blocking=True,
            extra={"target_refs": target_refs, "requirement_refs": ["R-01", "R-03"]})[0]

    def test_protocol_groups_cross_requirement_changes_under_each_requirement(self):
        baseline = _two_requirement_baseline()
        issue = self._issue(baseline, ["R-01.trigger", "R-03.normal_flow"])
        context = {
            "task_view": "revision_group", "coordinator_protocol": True,
            "issues": [issue], "issue_ids": [issue["id"]],
            "issue_targets": {issue["id"]: {"target_path": "R-01.trigger"}},
            "requirement_draft": baseline.to_agent_json(),
            "requirement_ids": ["R-01", "R-03"],
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
            "constraints": [], "policy": "default", "round": 1,
        }
        hint, rule = revision_protocol(context)
        parsed = json.loads(hint)
        revision = parsed["revisions"][0]
        self.assertNotIn("changes", revision)
        self.assertEqual(set(revision["requirement_changes"]), {"R-01", "R-03"})
        self.assertEqual(revision["requirement_changes"]["R-01"]["trigger"], "完整文本")
        self.assertEqual(revision["requirement_changes"]["R-03"]["normal_flow"], ["完整条目"])
        self.assertIn("requirement_changes", rule)
        normalized = normalize_revision_output(parsed, context=context)
        self.assertEqual(set(normalized["revisions"][0]["requirement_changes"]),
                         {"R-01", "R-03"})

    def test_cross_requirement_changes_apply_atomically_and_roll_back_on_failure(self):
        baseline = _two_requirement_baseline()
        issue = self._issue(baseline, ["R-01.trigger", "R-03.normal_flow"])
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "reason": "统一触发与流程",
            "policy": "default",
            "requirement_changes": {
                "R-01": {"trigger": "管理员进入课程管理视图"},
                "R-03": {"normal_flow": ["管理员进入课表页", "显示课表"]},
            },
        }]}
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-03"],
            "issues": [issue], "requirement_draft": baseline.to_agent_json(),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        rows = normalize_revision_output(raw, context=context)["revisions"]
        version_before = baseline.version
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.version, version_before + 1)
        self.assertEqual(baseline.requirement("R-01")["trigger"], "管理员进入课程管理视图")
        self.assertEqual(baseline.requirement("R-03")["normal_flow"],
                         ["管理员进入课表页", "显示课表"])

        broken = _two_requirement_baseline()
        broken_issue = self._issue(broken, ["R-01.trigger", "R-03.normal_flow"])
        before = broken.to_agent_json()
        broken_version = broken.version
        result = broken.apply_revisions([{
            "issue_id": broken_issue["id"], "action": "accept", "reason": "统一",
            "policy": "default",
            "requirement_changes": {
                "R-01": {"trigger": "管理员进入课程管理视图"},
                "R-03": {"normal_flow": []},
            },
        }], round_no=1)
        self.assertEqual(result["applied"], [])
        self.assertTrue(any(row.get("code") == "ATOMIC_ROLLBACK"
                            for row in result["rejected"]), result["rejected"])
        self.assertEqual(broken.version, broken_version)
        self.assertEqual(broken.to_agent_json(), before)

    def _delivery_baseline(self) -> Baseline:
        raw = mock_baseline_output("做一个本地运行的网页端教务管理系统")
        base = normalize_baseline_output(
            raw, idea="做一个本地运行的网页端教务管理系统", constraints=[])
        requirements = [
            _requirement("R-01", "课程管理", "进入课程管理", ["新建课程", "保存课程"],
                         "点击保存 → 列表出现课程"),
            _requirement("R-10", "数据持久化", "打开页面", ["操作页面", "刷新页面"],
                         "关闭并重开浏览器 → 数据仍在"),
        ]
        return Baseline(idea=base.idea, product=base.product,
                        requirements=requirements)

    def test_product_delivery_change_with_second_requirement_sub_revision_applies(self):
        baseline = self._delivery_baseline()
        start_before = (baseline.product.get("delivery_contract") or {}).get("start")
        issue = baseline._ensure_issue(
            role_id="tech", round_no=1, requirement_id="product",
            field_name="constraint", kind="defect", text="启动方式冲突",
            consequence="持久化源不可判定", suggestion="固定启动方式",
            severity="blocking", blocking=True,
            extra={"target_refs": ["product.delivery_contract", "R-01.trigger",
                                   "R-10.rules", "R-10.acceptance"],
                   "requirement_refs": ["product", "R-01", "R-10"]})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-10"],
            "issues": [issue], "requirement_draft": baseline.to_agent_json(),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "reason": "统一启动方式",
            "policy": "default",
            "requirement_changes": {
                "R-01": {"trigger": "双击 index.html 打开页面"},
                "R-10": {"rules": ["持久化在同一浏览器源内成立"]},
            },
            "product_changes": {"delivery_contract": {"start": "双击 index.html 打开页面"}},
            "unchanged_refs": [{"ref": "R-10.acceptance", "reason": "原验收仍成立"}],
        }]}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        version_before = baseline.version
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.version, version_before + 1)
        self.assertEqual((baseline.product["delivery_contract"]).get("start"),
                         "双击 index.html 打开页面")
        self.assertNotEqual(start_before, "双击 index.html 打开页面")
        self.assertEqual(baseline.requirement("R-01")["trigger"], "双击 index.html 打开页面")
        self.assertEqual(baseline.requirement("R-10")["rules"], ["持久化在同一浏览器源内成立"])

    def test_acceptance_change_routes_to_matching_requirement_in_atomic_group(self):
        baseline = self._delivery_baseline()
        issue = baseline._ensure_issue(
            role_id="tech", round_no=1, requirement_id="product",
            field_name="constraint", kind="defect", text="启动方式与持久化验收",
            consequence="验收无法判定", suggestion="补充同源验收",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-01.trigger", "R-10.rules", "R-10.acceptance"],
                   "requirement_refs": ["product", "R-01", "R-10"]})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-10"],
            "issues": [issue], "requirement_draft": baseline.to_agent_json(),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        before_r01 = len(baseline.requirement("R-01")["acceptance"])
        before_r10 = len(baseline.requirement("R-10")["acceptance"])
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "reason": "补充同源验收",
            "policy": "default",
            "requirement_changes": {
                "R-01": {"trigger": "双击 index.html 打开页面"},
                "R-10": {"rules": ["持久化仅在同一源成立"]},
            },
            "acceptance_changes": [{
                "id": "", "action": "add",
                "text": "双击 index.html 打开 → 刷新后数据仍在；换源打开不载入原数据",
                "purpose": "", "reason": "补充可判定验收",
            }],
        }]}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(len(baseline.requirement("R-01")["acceptance"]), before_r01)
        self.assertEqual(len(baseline.requirement("R-10")["acceptance"]), before_r10 + 1)
        self.assertTrue(any("双击 index.html 打开" in text
                            for text in baseline.requirement("R-10")["acceptance"]))

    def test_acceptance_only_owner_is_preserved_next_to_grouped_requirement_fields(self):
        baseline = _two_requirement_baseline()
        issue = self._issue(baseline, ["R-01.trigger", "R-03.acceptance"])
        req = baseline.requirement("R-03")
        accept_id = req["acceptance_ids"][0]
        updated = req["acceptance"][0] + "，标题显示所选学期"
        original_acceptance = list(baseline.requirement("R-01")["acceptance"])
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "reason": "核对切换后的课表",
            "requirement_id": "R-03", "requirement_changes": {"R-01": {"trigger": "进入学期切换页"}},
            "acceptance_changes": [{"id": accept_id, "action": "update", "text": updated}],
        }]}
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-03"],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json()}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        broken = deepcopy(rows)
        broken[0]["acceptance_changes"][0]["id"] = "ACC-R-03-99"
        before = baseline.to_agent_json()
        rejection = baseline.apply_revisions(broken, round_no=1)
        self.assertFalse(rejection["applied"])
        self.assertIn("UNKNOWN_ACCEPTANCE_ITEM", {row["code"] for row in rejection["rejected"]})
        self.assertEqual(baseline.to_agent_json(), before)
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.requirement("R-01")["acceptance"], original_acceptance)
        self.assertEqual(baseline.requirement("R-03")["acceptance"], [updated])
        self.assertEqual(baseline.requirement("R-03")["acceptance_ids"], [accept_id])

    def test_missing_related_requirement_change_is_rejected(self):
        baseline = _two_requirement_baseline()
        issue = self._issue(baseline, ["R-01.trigger", "R-03.normal_flow"])
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "reason": "只改其中一个需求",
            "policy": "default",
            "requirement_changes": {"R-01": {"trigger": "管理员进入课程管理视图"}},
        }]}
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-03"],
            "issues": [issue], "requirement_draft": baseline.to_agent_json(),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        rows = normalize_revision_output(raw, context=context)["revisions"]
        version_before = baseline.version
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        self.assertTrue(any(row.get("code") == "PATCH_EFFECT_MISMATCH"
                            for row in result["rejected"]), result["rejected"])
        self.assertEqual(baseline.version, version_before)


class GroupVerificationAndAtomicCoverageTest(unittest.TestCase):
    def _three_requirement_baseline(self) -> Baseline:
        return Baseline(
            idea="测试系统", product={"goal": "测试系统"},
            requirements=[
                _requirement("R-01", "输入", "打开输入区", ["输入内容", "提交内容"],
                             "点击提交 → 页面显示输入内容"),
                _requirement("R-03", "规则", "打开规则区", ["查看规则", "执行规则"],
                             "查看规则 → 显示当前规则"),
                _requirement("R-05", "反馈", "打开反馈区", ["触发反馈", "显示结果"],
                             "触发反馈 → 显示结果文本"),
            ])

    def test_all_group_revisions_and_current_values_enter_same_verification(self):
        baseline = self._three_requirement_baseline()
        issue = baseline._ensure_issue(
            role_id="tech", round_no=1, requirement_id="R-01",
            field_name="rules", kind="defect", text="三处关联规则需要同时统一",
            consequence="三处输入规则不一致导致结果互斥",
            suggestion="同步修改三处规则", severity="blocking", blocking=True,
            extra={"target_refs": ["R-01.rules", "R-03.rules", "R-05.rules"],
                   "requirement_refs": ["R-01", "R-03", "R-05"]})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-03", "R-05"],
            "issues": [issue], "requirement_draft": baseline.to_agent_json(),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        raw = {"revisions": [
            {"issue_id": issue["id"], "action": "accept", "requirement_id": rid,
             "changes": {"rules": [f"{rid} 规则已统一"]},
             "reason": "统一三处规则", "policy": "default"}
            for rid in ("R-01", "R-03", "R-05")
        ]}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.version, 2)
        issue = baseline.issue(issue["id"])
        view = baseline.task_view_verification([issue], idea="测试")
        case = view["cases"][0]
        self.assertEqual(len(case["revisions"]), 3)
        self.assertEqual(len(case["revision_ids"]), 3)
        for rid in ("R-01", "R-03", "R-05"):
            self.assertEqual(case["target_current_values"][f"{rid}.rules"],
                             [f"{rid} 规则已统一"])
            self.assertEqual(case["affected_current_rules"]["related_requirements"][rid]["rules"],
                             [f"{rid} 规则已统一"])
            self.assertIn(rid, case["affected_current_rules"]["related_requirements"])
        baseline.apply_verifications([{
            "issue_id": issue["id"], "verified": False,
            "note": "三处规则仍有缺口",
        }], role_id="risk")
        failed = baseline.issue(issue["id"])["failed_fixes"][-1]
        self.assertEqual(len(failed["revisions"]), 3)
        self.assertEqual(len(failed["revision_ids"]), 3)
        self.assertTrue(all(row.get("before") and row.get("after")
                            for row in failed["revisions"]))

    def test_unchanged_acceptance_with_reason_kept_and_group_failure_rolls_back(self):
        baseline = self._three_requirement_baseline()
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-01",
            field_name="rules", kind="defect", text="规则需要补充但验收可保留",
            consequence="规则不明确", suggestion="补充规则",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-01.rules", "R-10.acceptance"],
                   "requirement_refs": ["R-01"]})[0]
        # 目标引用中的 R-10 不存在时不应被误判；补一条真实需求验证保留验收。
        baseline.requirements.append(_requirement(
            "R-10", "持久化", "打开页面", ["操作页面", "刷新页面"],
            "关闭并重开浏览器 → 数据仍在"))
        version_before = baseline.version
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-01",
            "changes": {"rules": ["R-01 规则已补充"]},
            "unchanged_refs": [{
                "ref": "R-10.acceptance",
                "reason": "本次只改 R-01 规则，R-10 验收保持一致"}],
            "reason": "补充 R-01 规则", "policy": "default",
        }]}
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-01", "R-03", "R-05", "R-10"],
            "issues": [issue], "requirement_draft": baseline.to_agent_json(),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.version, version_before + 1)
        self.assertEqual(baseline.requirement("R-10")["acceptance"],
                         ["关闭并重开浏览器 → 数据仍在"])

        broken = self._three_requirement_baseline()
        broken.requirements.append(_requirement(
            "R-10", "持久化", "打开页面", ["操作页面", "刷新页面"],
            "关闭并重开浏览器 → 数据仍在"))
        broken_issue = broken._ensure_issue(
            role_id="tech", round_no=1, requirement_id="R-01",
            field_name="rules", kind="defect", text="同一组两处字段需要一起修",
            consequence="只改一处会留下矛盾", suggestion="两处一起修",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-01.rules", "R-10.normal_flow"],
                   "requirement_refs": ["R-01", "R-10"]})[0]
        before = broken.to_agent_json()
        broken_version = broken.version
        result = broken.apply_revisions([
            {"issue_id": broken_issue["id"], "action": "accept",
             "requirement_id": "R-01", "changes": {"rules": ["R-01 规则已修"]},
             "reason": "同一组修订", "policy": "default"},
            {"issue_id": broken_issue["id"], "action": "accept",
             "requirement_id": "R-10", "changes": {"normal_flow": []},
             "reason": "同一组修订中的无效项", "policy": "default"},
        ], round_no=1)
        self.assertEqual(result["applied"], [])
        codes = {row.get("code") for row in result["rejected"]}
        self.assertIn("ATOMIC_ROLLBACK", codes)
        self.assertIn("CORE_FIELD_REMOVED", codes)
        self.assertEqual(broken.version, broken_version)
        self.assertEqual(broken.to_agent_json(), before)


class CliErrorClassificationTest(unittest.TestCase):
    def test_bad_output_is_retried_but_auth_error_is_not(self):
        self.assertIn("CLI_AUTH_REQUIRED", CLI_NON_RETRYABLE_ERRORS)
        self.assertNotIn("CLI_BAD_OUTPUT", CLI_NON_RETRYABLE_ERRORS)

        def bad_then_ok(messages, temperature, json_mode):
            calls.append("call")
            if len(calls) == 1:
                raise ContractError("CLI_BAD_OUTPUT", "bad jsonl", "transport", detail={})
            return json.dumps({"role": "ba", "questions": [], "assumptions": []}), {}

        calls: list[str] = []
        agent = LLMAgent(model="stub", api_key="k", transport=bad_then_ok, retries=1)
        self.assertEqual(
            agent.respond("clarify", role=role_card("ba"), context={})["questions"], [])
        self.assertEqual(len(calls), 2)

        def auth_only(messages, temperature, json_mode):
            calls.append("auth")
            raise ContractError("CLI_AUTH_REQUIRED", "expired", "transport")

        calls.clear()
        agent = LLMAgent(model="stub", api_key="k", transport=auth_only, retries=1)
        with self.assertRaises(ContractError) as caught:
            agent.respond("clarify", role=role_card("ba"), context={})
        self.assertEqual(caught.exception.code, "CLI_AUTH_REQUIRED")
        self.assertEqual(len(calls), 1)


class OptionalFailureAndRecoveryTest(unittest.TestCase):
    def test_optional_divergence_failure_does_not_block_release(self):
        class OptionalFailureAgent(MockAgent):
            def __init__(self):
                self.calls = 0

            def respond(self, stage, role, context):
                if stage == "diverge" and role.id == "risk":
                    self.calls += 1
                    raise ContractError("CLI_BAD_OUTPUT", "bad diverge output", "transport")
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            agent = OptionalFailureAgent()
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=agent, max_rounds=2)
            baseline = result.board.baseline
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(agent.calls, 2)
        self.assertEqual(baseline["budget"].get("missing_required_roles"), [])
        failures = baseline["budget"].get("optional_role_failures") or []
        self.assertTrue(any(row.get("stage") == "diverge" and row.get("role") == "risk"
                            for row in failures))

    def test_required_review_recovery_clears_current_block_but_keeps_history(self):
        class FlakyReviewAgent(MockAgent):
            def __init__(self):
                self.failed = 0

            def respond(self, stage, role, context):
                if (stage == "critique" and role.id == "ba"
                        and context.get("review_task") is None
                        and not context.get("repair_error") and self.failed == 0):
                    self.failed += 1
                    raise ContractError("CLI_BAD_OUTPUT", "bad review output", "transport")
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            agent = FlakyReviewAgent()
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=agent, max_rounds=2)
            baseline = result.board.baseline
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(agent.failed, 1)
        self.assertEqual(baseline["budget"].get("missing_required_roles"), [])
        history = baseline["budget"].get("role_failure_history") or []
        self.assertTrue(any(row.get("stage") == "critique" and row.get("role") == "ba"
                            for row in history))


class FocusedModeTest(unittest.TestCase):
    def test_focused_mode_skips_diverge_and_records_not_executed(self):
        class RecordingAgent(MockAgent):
            def __init__(self):
                self.diverge_calls = 0

            def respond(self, stage, role, context):
                if stage == "diverge":
                    self.diverge_calls += 1
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            agent = RecordingAgent()
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=agent, max_rounds=2, discussion_mode="focused")
            baseline = result.board.baseline
        self.assertEqual(agent.diverge_calls, 0)
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(baseline["budget"].get("discussion_mode"), "focused")
        self.assertEqual(baseline["budget"].get("skipped_substages"), ["diverge"])

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                run("做一个校园二手书交易小程序", out_dir=folder,
                    agent=MockAgent(), discussion_mode="unknown")
            self.assertEqual(caught.exception.code, "INVALID_ENUM")


class OutputLengthBreakdownTest(unittest.TestCase):
    def test_model_patch_and_merged_lengths_are_measured_separately(self):
        raw_reply = json.dumps({"patch": {"product.delivery_contract": {"launch": "file"}}},
                               ensure_ascii=False)
        merged = {"product": {"goal": "一个很长的合并初稿" * 50},
                  "requirements": [{"id": "R-01", "text": "很长" * 50}]}
        row = output_length_observation(
            "baseline", "synthesizer", {"repair_task": "field_patch"}, raw_reply,
            response={"patch": {"product.delivery_contract": {"launch": "file"}}},
            transport_stdout_chars=9000)
        self.assertEqual(row["model_content_chars"], len(raw_reply))
        self.assertEqual(row["patch_chars"], len(json.dumps(
            {"product.delivery_contract": {"launch": "file"}}, ensure_ascii=False)))
        self.assertLess(row["patch_chars"], row["model_content_chars"])
        self.assertEqual(row["transport_stdout_chars"], 9000)
        merged_row = output_length_observation(
            "baseline", "synthesizer", {"repair_task": "field_patch"}, raw_reply,
            response=merged, transport_stdout_chars=None)
        self.assertEqual(merged_row["model_content_chars"], len(raw_reply))
        self.assertEqual(merged_row["merged_artifact_chars"],
                         len(json.dumps(merged, ensure_ascii=False)))
        self.assertIsNone(merged_row["patch_chars"])


class PrdAcceptanceValidationTest(unittest.TestCase):
    def test_history_words_do_not_fail_but_placeholder_acceptance_does(self):
        valid = SimpleNamespace(requirements=[{
            "id": "R-01",
            "acceptance": ["输入：点击保存 → 预期：列表出现新课程"],
        }])
        text = "历史说明：待确认 0 条。\n- 输入：点击保存 → 预期：列表出现新课程"
        validate_prd(valid, text)
        placeholder = SimpleNamespace(requirements=[{
            "id": "R-01", "acceptance": ["待确认"],
        }])
        with self.assertRaises(ContractError) as caught:
            validate_prd(placeholder, "历史说明：待确认 0 条")
        self.assertEqual(caught.exception.code, "PRD_GENERIC_ACCEPTANCE")


if __name__ == "__main__":
    unittest.main()
