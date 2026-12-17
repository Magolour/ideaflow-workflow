"""模型等待可观测，不因复核关卡增加嵌套重试。"""
import threading
import time
import unittest

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.call_progress import call_with_progress
from ideaflow.contracts import ContractError
from ideaflow.human_gate import prepare_human_gate
from ideaflow.question_gate import audit_human_gate
from ideaflow.roles import role_card


class CallProgressTest(unittest.TestCase):
    def test_call_reports_only_completion(self):
        messages = []

        def slow():
            time.sleep(0.05)
            return True

        result = call_with_progress(slow, messages.append, "测试调用", interval=0.01)
        self.assertTrue(result)
        self.assertEqual(len(messages), 1)
        self.assertIn("模型已返回，耗时", messages[0])
        self.assertFalse(any(thread.name == "ideaflow-model-heartbeat" for thread in threading.enumerate()))

    def test_failed_call_reports_failure_and_preserves_exception(self):
        messages = []

        def fail():
            raise TimeoutError("model timeout")

        with self.assertRaisesRegex(TimeoutError, "model timeout"):
            call_with_progress(fail, messages.append, "问题收敛")
        self.assertIn("调用未完成", messages[-1])
        self.assertFalse(any(thread.name == "ideaflow-model-heartbeat" for thread in threading.enumerate()))

    def test_gate_progress_distinguishes_internal_convergence_and_audit(self):
        board = Blackboard("预约工具")
        board.stage = "clarify"
        row = board.add_question("由谁验收项目？", source="ba", blocking=True)
        row.update(human_ready=True, options=[])
        messages = []
        audit_human_gate(board, MockAgent(), EventLog(), progress=messages.append)
        self.assertTrue(any("人工问题独立复核：第 1/1 批" in text for text in messages))
        board = Blackboard("预约工具")
        board.add_question("预约是否支持多次提交？", source="tech", blocking=True)
        messages.clear()
        prepare_human_gate(board, MockAgent(), EventLog(), final=False, progress=messages.append)
        self.assertTrue(any("问题收敛：第 1/1 批" in text for text in messages))

    def test_review_stages_leave_retries_to_the_outer_gate(self):
        for stage in ("human_review", "question_audit"):
            with self.subTest(stage=stage):
                calls = []

                def invalid(*args):
                    calls.append(args)
                    return "invalid JSON", {}

                agent = LLMAgent(api_key="test", model="test", retries=2, transport=invalid)
                with self.assertRaises(ContractError):
                    agent.respond(stage, role_card("ba"), {})
                self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
