"""输出精简、初稿分批、字段恢复与超时停止的回归测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.baseline import mock_baseline_output, normalize_baseline_output
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run
from ideaflow.resume import resume_final_gate
from ideaflow.roles import role_card


class PendingFactsRecoveryTest(unittest.TestCase):
    def test_pure_string_array_is_losslessly_joined_and_recorded(self):
        raw = mock_baseline_output("做一个加法计算器")
        raw["decision_table"] = {"pending_facts": ["事实一", "事实二"]}
        baseline = normalize_baseline_output(raw, idea="做一个加法计算器", constraints=[])
        self.assertEqual(baseline.decision_table["pending_facts"], "事实一；事实二")
        conversion = baseline.budget["decision_table_conversions"][0]
        self.assertEqual(conversion["original"], ["事实一", "事实二"])
        self.assertEqual(conversion["rule"], "string_array_joined")

    def test_mixed_or_object_pending_facts_enters_field_repair(self):
        raw = mock_baseline_output("做一个加法计算器")
        raw["decision_table"] = {"pending_facts": ["事实一", {"bad": 1}]}
        with self.assertRaises(ContractError) as caught:
            normalize_baseline_output(raw, idea="做一个加法计算器", constraints=[])
        self.assertEqual(caught.exception.code, "INVALID_FIELD")
        self.assertEqual(caught.exception.path, "decision_table.pending_facts")


class BatchedDraftTest(unittest.TestCase):
    def _product_and_reqs(self):
        full = mock_baseline_output("做一个校园二手书交易小程序，支持发布与搜索与通知功能")
        product = deepcopy(full["product"])
        base = deepcopy(full["requirements"][0])
        reqs = []
        for index, (name, text) in enumerate(
                [("发布", "用户可发布二手书"), ("搜索", "用户可搜索二手书"),
                 ("通知", "用户可收到认领通知")], start=1):
            row = deepcopy(base)
            row.update({
                "id": f"R-{index:02d}", "name": name, "text": text, "user_goal": text,
                "normal_flow": [text],
                "acceptance": [f"输入：{text} → 预期：成功显示结果"],
            })
            reqs.append(row)
        return product, reqs

    def test_outline_batches_merge_without_duplicates_and_resume_only_missing(self):
        product, reqs = self._product_and_reqs()

        class FlakyBatchAgent(MockAgent):
            def __init__(self, fail_second=True):
                self.fail_second = fail_second
                self.calls = []

            def respond(self, stage, role, context):
                if stage == "baseline":
                    self.calls.append((context.get("draft_task"), context.get("batch_id")))
                    if context.get("draft_task") == "outline":
                        return {
                            "product": product,
                            "decision_table": {"scope": "二手书"},
                            "assumptions": [], "decisions": [],
                            "requirement_index": [
                                {"id": row["id"], "name": row["name"], "priority": "must"}
                                for row in reqs],
                            "requirements": [],
                        }
                    if context.get("draft_task") == "requirement_batch":
                        if context.get("batch_id") == "B02" and self.fail_second:
                            return "not-json"
                        rows = [row for row in reqs
                                if row["id"] in (context.get("batch_requirement_ids") or [])]
                        return {"batch_id": context.get("batch_id"), "requirements": rows}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            agent = FlakyBatchAgent(True)
            failed = run("做一个校园二手书交易小程序，支持发布与搜索与通知功能",
                         out_dir=folder, agent=agent, max_rounds=2)
            self.assertEqual(failed.report["status"], "stopped")
            self.assertEqual(agent.calls.count(("requirement_batch", "B02")), 2)
            self.assertEqual(agent.calls.count(("outline", None)), 1)
            state = json.loads((Path(failed.out_dir) / "initial_draft_batches.json")
                               .read_text(encoding="utf-8"))
            self.assertEqual(state["completed_batch_ids"], ["B01"])
            self.assertEqual(state["batches"]["B02"]["status"], "error")

            resumed_agent = FlakyBatchAgent(False)
            resumed = resume_final_gate(Path(failed.out_dir) / "checkpoint.json",
                                        agent=resumed_agent)
            self.assertEqual(resumed.report["status"], "published")
            self.assertEqual(resumed_agent.calls, [("requirement_batch", "B02")])
            ids = [row["id"] for row in resumed.board.baseline["requirements"]]
            self.assertEqual(ids, ["R-01", "R-02", "R-03"])
            self.assertEqual(len(ids), len(set(ids)))

    def test_invalid_batch_reply_only_retries_that_batch(self):
        product, reqs = self._product_and_reqs()
        calls = []

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            if stage == "baseline":
                calls.append((context.get("draft_task"), context.get("batch_id")))
                if context.get("draft_task") == "outline":
                    return json.dumps({
                        "product": product, "decision_table": {"scope": "二手书"},
                        "assumptions": [], "decisions": [],
                        "requirement_index": [
                            {"id": row["id"], "name": row["name"], "priority": "must"}
                            for row in reqs],
                        "requirements": [],
                    }, ensure_ascii=False), {}
                if context.get("batch_id") == "B01" and not context.get("previous_raw_output"):
                    # 合法 JSON 但字段形状错误：只重试该批次，不触发截断拆批。
                    return '{"batch_id":"B01","requirements":[123]}', {}
                rows = [row for row in reqs
                        if row["id"] in (context.get("batch_requirement_ids") or [])]
                return json.dumps({"batch_id": context.get("batch_id"),
                                   "requirements": rows}, ensure_ascii=False), {}
            mock = MockAgent()
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        class Hybrid(MockAgent):
            def __init__(self):
                self.llm = LLMAgent(api_key="fixture", model="stub",
                                    transport=transport, retries=0)

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return self.llm.respond(stage, role, context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序，支持发布与搜索与通知功能",
                         out_dir=folder, agent=Hybrid(), max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(calls.count(("requirement_batch", "B01")), 2)
        self.assertEqual(calls.count(("requirement_batch", "B02")), 1)
        self.assertEqual(calls.count(("outline", None)), 1)


class FieldPatchAndTimeoutTest(unittest.TestCase):
    def test_pending_facts_field_patch_does_not_regenerate_whole_draft(self):
        product, reqs = BatchedDraftTest()._product_and_reqs()
        calls = []

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            calls.append((context.get("draft_task"), context.get("repair_task")))
            if stage == "baseline":
                if context.get("repair_task") == "field_patch":
                    return json.dumps({"patch": {"decision_table.pending_facts": "待验证事实"}},
                                      ensure_ascii=False), {}
                return json.dumps({
                    "product": product,
                    "decision_table": {"pending_facts": ["事实", {"bad": 1}]},
                    "assumptions": [], "decisions": [],
                    "requirement_index": [{"id": "R-01", "name": "发布", "priority": "must"}],
                    "requirements": [reqs[0]],
                }, ensure_ascii=False), {}
            mock = MockAgent()
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        class Hybrid(MockAgent):
            def __init__(self):
                self.llm = LLMAgent(api_key="fixture", model="stub",
                                    transport=transport, retries=0)

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return self.llm.respond(stage, role, context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序，支持发布与搜索", out_dir=folder,
                         agent=Hybrid(), max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        baseline_calls = [row for row in calls if row[0] or row[1]]
        self.assertEqual(baseline_calls, [("outline", None), (None, "field_patch")])
        self.assertEqual(result.board.baseline["decision_table"]["pending_facts"], "待验证事实")

    def test_cli_timeout_stops_without_unconditional_retry(self):
        class TimeoutAgent(MockAgent):
            def __init__(self):
                self.baseline_calls = 0

            def respond(self, stage, role, context):
                if stage == "baseline":
                    self.baseline_calls += 1
                    raise ContractError("CLI_TIMEOUT", "synthesizer 的 CLI 调用超过 420 秒",
                                        "baseline")
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            agent = TimeoutAgent()
            result = run("做一个加法计算器", out_dir=folder, agent=agent, max_rounds=2)
            attempts = json.loads((Path(result.out_dir) / "initial_draft_attempts.json")
                                  .read_text(encoding="utf-8"))["attempts"]
        self.assertEqual(agent.baseline_calls, 1)
        self.assertEqual(result.report["status"], "stopped")
        self.assertEqual(result.board.baseline["stop_reason"], "provider_error")
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(attempts[0]["retry"])

    def test_concise_output_contract_is_in_system_prompt(self):
        llm = LLMAgent(api_key="fixture", model="stub", retries=0,
                       transport=lambda *_: ('{"role":"ba","questions":[]}', {}))
        prompt = llm._system_prompt("diverge", role_card("user"), {"idea": "测试"})
        self.assertIn("输出精简规则", prompt)
        self.assertIn("600～1000", prompt)
        self.assertIn("3000", prompt)
        self.assertIn("不要为了缩短返回删除用户要求", prompt)
        self.assertIn("字段批次任务", llm._system_prompt(
            "baseline", role_card("synthesizer"),
            {"draft_task": "requirement_batch", "batch_requirement_ids": ["R-01"]}))



class OutputLengthAndTruncationTest(unittest.TestCase):
    def _product_and_reqs(self):
        return BatchedDraftTest()._product_and_reqs()

    def test_overlong_complete_output_is_accepted_and_recorded_without_retry(self):
        product, reqs = self._product_and_reqs()
        product = deepcopy(product)
        product["non_goals"] = [
            {"item": f"不在本版范围的功能说明第 {index} 项：仅用于验证超长合法返回不会被拒绝重调",
             "reason": "保留范围边界并记录超长原因，不通过截断或删除内容缩短"}
            for index in range(120)
        ]
        calls = []

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            if stage == "baseline":
                calls.append((context.get("draft_task"), context.get("batch_id")))
                return json.dumps({
                    "product": product,
                    "decision_table": {"scope": "二手书"},
                    "assumptions": [], "decisions": [],
                    "requirement_index": [{"id": "R-01", "name": "发布", "priority": "must"}],
                    "requirements": [reqs[0]],
                }, ensure_ascii=False), {}
            mock = MockAgent()
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        class Hybrid(MockAgent):
            def __init__(self):
                self.llm = LLMAgent(api_key="fixture", model="stub",
                                    transport=transport, retries=0)

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return self.llm.respond(stage, role, context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序，支持发布与搜索", out_dir=folder,
                         agent=Hybrid(), max_rounds=2)
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(calls, [("outline", None)])
        budget = result.board.baseline["budget"]
        self.assertTrue(budget.get("overlong_outputs"))
        overlong = budget["overlong_outputs"][0]
        self.assertEqual(overlong["task"], "outline")
        self.assertGreater(overlong["output_chars"], overlong["adjust_above"])
        self.assertIn("不因超长重新调用或截断", overlong["overlong_reason"])

    def test_truncated_batch_is_split_and_only_failed_task_recovers(self):
        product, reqs = self._product_and_reqs()
        calls = []
        truncated_once = {"done": False}

        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[-1]["content"])
            stage, role_id, context = payload["stage"], payload["role"], payload["context"]
            if stage == "baseline":
                task = context.get("draft_task")
                ids = list(context.get("batch_requirement_ids") or [])
                calls.append((task, context.get("batch_id"), ids))
                if task == "outline":
                    return json.dumps({
                        "product": product,
                        "decision_table": {"scope": "二手书"},
                        "assumptions": [], "decisions": [],
                        "requirement_index": [
                            {"id": "R-01", "name": "发布", "priority": "must"},
                            {"id": "R-02", "name": "搜索", "priority": "must"}],
                        "requirements": [],
                    }, ensure_ascii=False), {}
                if task == "requirement_batch" and ids == ["R-01", "R-02"] and not truncated_once["done"]:
                    truncated_once["done"] = True
                    # 明确模拟输出在中途被截断，缺少闭合括号。
                    return ('{"batch_id":"B01","requirements":[{"id":"R-01","name":"发布",'
                            '"text":"用户可发布二手书","normal_flow":["发布二手书"]'), {}
                rows = [row for row in reqs if row["id"] in ids]
                return json.dumps({"batch_id": context.get("batch_id"), "requirements": rows},
                                  ensure_ascii=False), {}
            mock = MockAgent()
            return json.dumps(mock.respond(stage, role_card(role_id), context),
                              ensure_ascii=False), {}

        class Hybrid(MockAgent):
            def __init__(self):
                self.llm = LLMAgent(api_key="fixture", model="stub",
                                    transport=transport, retries=0)

            def respond(self, stage, role, context):
                if stage == "baseline":
                    return self.llm.respond(stage, role, context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序，支持发布与搜索", out_dir=folder,
                         agent=Hybrid(), max_rounds=2)
            state = json.loads((Path(result.out_dir) / "initial_draft_batches.json")
                               .read_text(encoding="utf-8"))
        self.assertEqual(result.report["status"], "published")
        self.assertEqual(calls[0], ("outline", None, []))
        self.assertEqual(calls[1], ("requirement_batch", "B01", ["R-01", "R-02"]))
        self.assertEqual(calls.count(("requirement_batch", "B01", ["R-01", "R-02"])), 1)
        self.assertEqual([item[2] for item in calls[2:]], [["R-01"], ["R-02"]])
        self.assertEqual(state["batches"]["B01"]["status"], "split")
        self.assertEqual(sorted(state["completed_batch_ids"]), ["B02", "B03"])
        ids = [row["id"] for row in result.board.baseline["requirements"]]
        self.assertEqual(ids, ["R-01", "R-02"])


if __name__ == "__main__":
    unittest.main()
