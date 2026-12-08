"""问题分诊：内部裁决、去重与人工升级边界。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.blackboard import Blackboard
from ideaflow.triage import triage_questions


class TriageTest(unittest.TestCase):
    def test_routes_implementation_dedupes_and_escalates_user_facts(self) -> None:
        board = Blackboard("做一个命令行计算器", [])
        decimal = board.add_question("是否采用 Decimal 作为首版数值类型？", source="critique")
        duplicate = dict(decimal, id="Q-999")
        board.open_questions.append(duplicate)
        owner = board.add_question("首版由谁验收？", source="critique")
        blocking = board.add_question("是否必须支持表达式？", source="critique", blocking=True)

        with tempfile.TemporaryDirectory() as folder:
            report = triage_questions(board, out_dir=Path(folder))
            self.assertTrue((Path(folder) / "resolutions.json").exists())
            saved = json.loads((Path(folder) / "resolutions.json").read_text(encoding="utf-8"))

        by_id = {row["question_id"]: row for row in report["questions"]}
        self.assertEqual(by_id[decimal["id"]]["status"], "needs_discussion")
        self.assertEqual(by_id[decimal["id"]]["resolution"], "")
        self.assertNotIn("计算器", by_id[decimal["id"]]["resolution"])
        self.assertEqual(by_id[duplicate["id"]]["status"], "duplicate")
        self.assertEqual(by_id[owner["id"]]["status"], "needs_human")
        self.assertEqual(saved["summary"], {"resolved": 0, "duplicates": 1, "needs_human": 2})
        self.assertIsNone(blocking["resolution"])
        self.assertTrue(blocking["blocking"])
        self.assertIsNone(decimal["resolution"])
        self.assertIsNone(owner["resolution"])
        self.assertTrue(owner["blocking"])

    def test_cli_and_expression_questions_stay_for_discussion(self) -> None:
        board = Blackboard("做一个命令行计算器", [])
        source = board.add_question(
            "输入来源是仅 argv、仅 stdin，还是两者都支持？若两者都支持，优先级和冲突处理是什么？",
            source="critique")
        grammar = board.add_question(
            "表达式语法支持哪些运算符、优先级、括号、一元负号、空格和多运算符？",
            source="critique")
        report = triage_questions(board)
        self.assertEqual(report["summary"]["needs_human"], 0)
        for question in (source, grammar):
            self.assertIsNone(question["resolution"])
            self.assertEqual(question["triage"], "needs_discussion")
            self.assertNotIn("+ - * /", (question["resolution"] or ""))

    def test_implementation_is_discussed_and_user_visible_error_policy_is_escalated(self) -> None:
        board = Blackboard("做一个命令行计算器", [])
        version = board.add_question(
            "目标 Python 版本是什么，标准库范围是否允许 argparse、decimal、fractions、shlex、sys 等？",
            source="diverge")
        zero = board.add_question(
            "除零错误应输出到 stderr 还是 stdout，期望退出码是什么？", source="diverge")
        report = triage_questions(board)
        self.assertEqual(report["summary"]["needs_human"], 1)
        self.assertIsNone(version["resolution"])
        self.assertEqual(version["triage"], "needs_discussion")
        self.assertIsNone(zero["resolution"])
        self.assertEqual(zero["triage"], "needs_human")
        self.assertTrue(zero["blocking"])

    def test_business_tradeoffs_override_internal_triage(self):
        board = Blackboard("做一个预约系统", [])
        for text in ("预约取消的业务规则是什么？", "首版是否支持多人预约？",
                     "如何判定验收通过？", "输出格式选 JSON 还是 CSV？",
                     "请求失败应提示什么，是否重试？"):
            row = board.add_question(text, source="critique")
            row["triage"] = "needs_discussion"
        triage_questions(board)
        for row in board.open_questions:
            self.assertEqual(row["triage"], "needs_human", row["text"])
            self.assertTrue(row["human_ready"], row["text"])
            self.assertTrue(row["blocking"], row["text"])

    def test_resolution_does_not_inject_calculator_rules(self) -> None:
        board = Blackboard("做一个可配置的库存规则引擎", ["规则必须可审计"])
        question = board.add_question(
            "表达式语法支持哪些运算符、优先级、括号和一元负号？", source="critique")
        report = triage_questions(board)
        self.assertEqual(report["summary"]["needs_human"], 0)
        for forbidden in ("计算器", "四则", "+ - * /", "Decimal"):
            self.assertNotIn(forbidden, (question["resolution"] or ""))
        evidence = " ".join(report["questions"][0]["evidence"])
        self.assertEqual(evidence, "")
        self.assertEqual(question["triage"], "needs_discussion")


if __name__ == "__main__":
    unittest.main()
