"""第 14 条：讨论等待、答复提交与同一运行恢复。"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run
from ideaflow.server import Job


class DiscussGateTest(unittest.TestCase):
    def test_gate_answers_before_continuing(self) -> None:
        seen: list[list[dict]] = []

        def gate(questions):
            seen.append(questions)
            return {row["id"]: f"人工答复 {row['id']}" for row in questions}

        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=MockAgent(), await_answers=True, answer_gate=gate)
            self.assertTrue(seen)
            rows = result.board.open_questions
            self.assertTrue(rows)
            for row in rows:
                if row.get("blocking") and row.get("human_ready"):
                    self.assertEqual(row["owner"], "human")
                else:
                    self.assertTrue(row["owner"] == "human" or row["owner"].startswith("system:"))
            self.assertTrue(result.proposal_path.exists())

    def test_pending_items_cover_blocking_and_optional(self) -> None:
        """阻断项与讨论中追加的待澄清问题都要出现在待处理清单里。"""
        seen: list[list[dict]] = []

        def gate(items):
            seen.append(items)
            return {row["id"]: f"人工答复 {row['id']}"
                    for row in items if row["blocking"]}

        with tempfile.TemporaryDirectory() as folder:
            run("做一个校园二手书交易小程序", out_dir=folder,
                agent=MockAgent(), await_answers=True, answer_gate=gate)

        items = [row for batch in seen for row in batch]
        self.assertTrue(items)
        for row in items:
            self.assertIn(row["kind"], ("question", "objection"))
            self.assertIn("blocking", row)
            self.assertTrue(row["text"].strip())
        self.assertTrue(any(row["blocking"] for row in items))
        self.assertLessEqual(len([row for row in items if not row["blocking"]]), 5)
        questions = [row for row in items if row["kind"] == "question"]
        self.assertTrue(questions)
        for row in items:
            if row["options"]:
                self.assertGreaterEqual(len(row["options"]), 2)
                self.assertEqual([option["key"] for option in row["options"]][:2], ["A", "B"])

    def test_explicit_options_are_copied_without_extras(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options("计算器应支持整数、浮点数还是两者？")
        self.assertEqual([row["text"] for row in rows], ["整数", "浮点数", "两者"])
        rows = _clarify_options("首版必须支持哪些输入格式：单个表达式、多个 token、标准输入管道？")
        self.assertEqual([row["text"] for row in rows],
                         ["单个表达式", "多个 token", "标准输入管道"])

    def test_option_does_not_include_undecided_consequence(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options(
            "这个计算器主要给谁在什么场景下使用：是偶尔输入一道算式并得到结果，"
            "还是会在一次使用中连续输入多道算式？如果不回答，只能假设单次使用。")
        self.assertEqual([row["text"] for row in rows],
                         ["偶尔输入一道算式并得到结果", "在一次使用中连续输入多道算式"])

    def test_option_does_not_include_question_stem_or_consequence(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options(
            "使用者输入算式时，是希望一次输入完整算式（如“3 + 4 * 2”），"
            "还是一次只输入两个数和一种运算？如果不回答，无法确定计算范围、优先级和交互方式。")
        self.assertEqual([row["text"] for row in rows],
                         ["一次输入完整算式（如“3 + 4 * 2”）", "一次只输入两个数和一种运算"])

    def test_original_q002_and_q003_do_not_split_into_fragments(self) -> None:
        from ideaflow.pipeline import _clarify_options
        q2 = ("使用者输入算式时，是希望一次输入完整算式（如“3 + 4 * 2”），"
              "还是一次只输入两个数和一种运算？如果不回答，无法确定计算范围、优先级和交互方式。")
        q3 = ("需要处理哪些数字形式和异常情况：整数、小数、负数是否必须支持，"
              "除零后是提示后停止还是允许用户重新输入？如果不回答，无法确定业务验收标准和错误处理流程。")
        self.assertEqual([row["text"] for row in _clarify_options(q2)],
                         ["一次输入完整算式（如“3 + 4 * 2”）", "一次只输入两个数和一种运算"])
        rows = _clarify_options(q3)
        self.assertEqual(rows, [])
        self.assertNotIn("整数", " ".join(row["text"] for row in rows))

    def test_user_type_alternative_gets_options(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options(
            "目标用户是否主要为终端用户，还是希望普通非技术用户也能使用？")
        self.assertEqual([row["text"] for row in rows],
                         ["终端用户", "普通非技术用户也能使用"])

    def test_leading_yes_no_question_gets_options_even_with_followup(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options(
            "是否采用 `decimal.Decimal` 作为首版唯一数值类型？"
            "如果是，舍入规则和输出位数由谁定义？")
        self.assertEqual([row["text"] for row in rows], ["是", "否"])

    def test_yes_no_question_only_gets_yes_no(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options("是否需要支持负数、小数、科学计数法？")
        self.assertEqual([row["text"] for row in rows], ["是", "否"])

    def test_specific_question_gets_fallback_options(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options("目标用户是谁？是否熟悉终端和命令行工具？")
        self.assertEqual(rows, [])
        self.assertTrue(all(row["text"] for row in rows))

    def test_option_text_matches_question_intent(self) -> None:
        from ideaflow.pipeline import _clarify_options
        target = _clarify_options("目标用户是谁？是否熟悉终端和命令行工具？")
        launch = [row["text"] for row in _clarify_options(
            "用户期望如何启动计算器：python calc.py 1+2、交互式 stdin，还是其他形式？")]
        self.assertEqual(target, [])
        self.assertEqual(launch[:2], ["python calc.py 1+2", "交互式 stdin"])

    def test_target_user_alternatives_drop_the_question_stem(self) -> None:
        from ideaflow.pipeline import _clarify_options
        rows = _clarify_options(
            "原始描述是否明确目标用户是人工命令行用户、脚本自动化调用，"
            "还是通用表达式计算？")
        self.assertEqual([row["text"] for row in rows],
                         ["人工命令行用户", "脚本自动化调用", "通用表达式计算"])
        rows = _clarify_options(
            "目标用户是谁？是脚本开发者、普通终端用户、教学演示，还是其他人群？")
        self.assertEqual([row["text"] for row in rows],
                         ["脚本开发者", "普通终端用户", "教学演示", "其他人群"])
        self.assertFalse(any("是谁" in row["text"] or "明确" in row["text"]
                             for row in rows))

    def test_compound_user_questions_with_different_choices_stay_distinct(self) -> None:
        from ideaflow.blackboard import Blackboard
        board = Blackboard("做一个命令行计算器", [])
        first = board.add_question(
            "原始描述是否明确目标用户是人工命令行用户、脚本自动化调用，还是通用表达式计算？",
            source="review", blocking=True)
        second = board.add_question(
            "目标用户是谁？是脚本开发者、普通终端用户、教学演示，还是其他人群？",
            source="respond", blocking=True)
        from ideaflow.triage import triage_questions
        triage_questions(board)
        self.assertNotIn("duplicate_of", second)
        self.assertNotEqual(first["id"], second["id"])

    def test_distinct_blocking_objections_hold_for_review(self) -> None:
        from ideaflow.blackboard import Blackboard, EventLog
        from ideaflow.pipeline import _pending_items
        from ideaflow.triage import merge_duplicates
        board = Blackboard("做一个命令行计算器", [])
        for text in ("表达式的优先级和括号处理未定义。",
                     "命令行参数解析方式未定义，无法确定 argv 结构。"):
            board.objections.append({
                "id": f"OBJ-{len(board.objections) + 1:03d}", "role": "system",
                "round": 0, "target": "CLM-001", "text": text,
                "consequence": "必须确认输入方式", "severity": "blocking",
                "status": "open"})
        merge_duplicates(board, EventLog())
        self.assertEqual([row["status"] for row in board.objections],
                         ["open", "open"])
        self.assertNotIn("duplicate_of", board.objections[1])
        items = _pending_items(board, {})
        self.assertEqual(items, [])
        self.assertEqual(len(board.unresolved_blocking()), 2)

    def test_unresolved_legacy_questions_require_review_before_display(self) -> None:
        from ideaflow.blackboard import Blackboard
        from ideaflow.pipeline import _pending_items
        board = Blackboard("做一个命令行计算器", [])
        board.open_questions.extend([
            {"id": "Q-001", "text": "目标用户是谁？", "source": "review",
             "blocking": True, "owner": "human", "resolution": None},
            {"id": "Q-002", "text": "目标用户是脚本开发者还是普通用户？",
             "source": "respond", "blocking": True, "owner": "human",
             "resolution": None},
        ])
        items = _pending_items(board, {})
        self.assertEqual(items, [])
        self.assertTrue(all(row["blocking"] and row["resolution"] is None
                            for row in board.open_questions))

    def test_convergence_refuses_to_skip_unanswered_blockers(self) -> None:
        from unittest.mock import patch

        from ideaflow.human_gate import prepare_human_gate
        from ideaflow.specflow import run as run_spec

        shown = []

        def prepare(board, agent, events, **kwargs):
            if board.round:
                board.objections.append({
                    "id": "OBJ-LATE", "severity": "blocking", "status": "open",
                    "text": "必须明确数据更新冲突的处理方式",
                })
            prepare_human_gate(board, agent, events, **kwargs)

        def gate(items):
            shown.extend(items)
            return {row["id"]: "按假设继续" for row in items if row["id"] != "OBJ-LATE"}

        with tempfile.TemporaryDirectory() as folder:
            with patch("ideaflow.pipeline.prepare_human_gate", side_effect=prepare):
                with self.assertRaises(ContractError) as failure:
                    run_spec("做一个预约系统", out_dir=folder, discuss=True,
                             agent=MockAgent(), await_answers=True, answer_gate=gate)
            self.assertEqual(failure.exception.code, "UNRESOLVED_BLOCKING")
            self.assertIn("OBJ-LATE", str(failure.exception))
            self.assertTrue(any(item["id"] == "OBJ-LATE" and item["repair_fallback"] for item in shown))
            self.assertTrue(list(Path(folder).rglob("events.jsonl")))
            self.assertFalse(list(Path(folder).rglob("snapshot.json")))
            self.assertFalse(list(Path(folder).rglob("spec.json")))

    def test_timeout_does_not_approve_assumptions(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as result:
                run("做一个校园二手书交易小程序", out_dir=folder,
                    agent=MockAgent(), await_answers=True,
                    answer_gate=lambda items: {"__timeout__": "1"})
            self.assertEqual(result.exception.code, "UNRESOLVED_BLOCKING")
            self.assertFalse(list(Path(folder).rglob("proposal.md")))

    def test_explicit_assumption_resolves_blockers_as_human_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个预约系统", out_dir=folder, agent=MockAgent(),
                         await_answers=True,
                         answer_gate=lambda items: {row["id"]: "按假设继续" for row in items})
            self.assertTrue(result.proposal_path.exists())
            self.assertEqual(result.board.unresolved_blocking(), [])
            self.assertTrue(any(row["owner"] == "human" and row["resolution"] == "按假设继续"
                                for row in result.board.open_questions))

    def test_default_semantics_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=MockAgent())
            owners = {row["owner"] for row in result.board.open_questions}
            self.assertIn("human:assumed", owners)


def wait_state(job: Job, state: str, timeout: float = 2.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if job.state == state:
            return
        time.sleep(0.01)
    raise AssertionError(f"任务没有进入 {state}，当前 {job.state}")


class JobAnswerTest(unittest.TestCase):
    def _job(self) -> Job:
        return Job(id="job-test", idea="测试", constraints=[], answers={},
                   max_rounds=2, threshold=0.7)

    def test_wait_then_submit_resumes(self) -> None:
        job = self._job()
        questions = [{"kind": "question", "id": "Q-001", "text": "谁验收？",
                      "blocking": True, "source": "clarify", "round": 0,
                      "options": [{"key": "A", "text": "产品"}], "if_undecided": ""}]
        holder: dict = {}

        def worker():
            holder["answers"] = job.wait_for_answers(questions)

        thread = threading.Thread(target=worker)
        thread.start()
        wait_state(job, "awaiting_human")
        job.submit_answer(question_id="Q-001", option="A", answer="",
                          actor="tester", expected_version=job.state_version)
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(holder["answers"]["Q-001"], "产品")
        self.assertEqual(job.state, "running")
        self.assertTrue((job.run_dir is None))

    def test_optional_items_need_continue(self) -> None:
        """阻断项答完后，若还有待澄清项，要人主动点继续才放行。"""
        job = self._job()
        items = [
            {"kind": "question", "id": "Q-001", "text": "谁验收？",
             "blocking": True, "options": []},
            {"kind": "question", "id": "Q-002", "text": "要不要导出？",
             "blocking": False, "options": []},
        ]
        holder: dict = {}
        thread = threading.Thread(target=lambda: holder.update(ans=job.wait_for_answers(items)))
        thread.start()
        wait_state(job, "awaiting_human")

        with self.assertRaises(ContractError) as ctx:
            job.request_continue()
        self.assertEqual(ctx.exception.code, "BLOCKING_UNANSWERED")

        job.submit_answer(question_id="Q-001", option="", answer="学生会",
                          actor="tester", expected_version=job.state_version)
        time.sleep(0.1)
        self.assertTrue(thread.is_alive())
        self.assertTrue(job.can_continue())

        job.request_continue()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(holder["ans"], {"Q-001": "学生会"})

    def test_objection_is_answerable(self) -> None:
        """需要人裁决的阻断异议走同一条答复通道。"""
        job = self._job()
        items = [{"kind": "objection", "id": "OBJ-003", "text": "支付通道不可用",
                  "blocking": True, "severity": "blocking", "options": [],
                  "consequence": "无法闭环"}]
        thread = threading.Thread(target=lambda: job.wait_for_answers(items))
        thread.start()
        wait_state(job, "awaiting_human")
        record = job.submit_answer(question_id="OBJ-003", option="", answer="接受风险，二期补",
                                   actor="tester", expected_version=None)
        self.assertEqual(record["answer"], "接受风险，二期补")
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(job.state, "running")

    def test_wait_timeout_returns_sentinel(self) -> None:
        job = Job(id="job-timeout", idea="测试", constraints=[], answers={},
                  max_rounds=2, threshold=0.7, answer_timeout=0.2)
        questions = [{"kind": "question", "id": "Q-001", "text": "谁验收？",
                      "blocking": True, "source": "clarify", "round": 0}]
        started = time.monotonic()
        answers = job.wait_for_answers(questions)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(answers.get("__timeout__"), "1")
        self.assertEqual(job.state, "running")

    def test_duplicate_and_stale_are_rejected(self) -> None:
        job = self._job()
        questions = [{"kind": "question", "id": "Q-001", "text": "谁验收？",
                      "blocking": True, "source": "clarify", "round": 0, "options": []}]
        thread = threading.Thread(target=lambda: job.wait_for_answers(questions))
        thread.start()
        wait_state(job, "awaiting_human")
        job.submit_answer(question_id="Q-001", option="", answer="产品",
                          actor="tester", expected_version=job.state_version)
        with self.assertRaises(ContractError) as ctx:
            job.submit_answer(question_id="Q-001", option="", answer="重复",
                              actor="tester", expected_version=job.state_version)
        self.assertEqual(ctx.exception.code, "QUESTION_ALREADY_ANSWERED")
        with self.assertRaises(ContractError) as ctx:
            job.submit_answer(question_id="Q-999", option="", answer="x",
                              actor="tester", expected_version=job.state_version)
        self.assertEqual(ctx.exception.code, "STALE_QUESTION")
        thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
