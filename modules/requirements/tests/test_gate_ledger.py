"""最终门账本：字段级覆盖、失败隔离、重试只重做失败条目。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.gate_ledger import GateLedger
from ideaflow.human_gate import apply_gate_answers, gate_cover_from_answers, prepare_human_gate
from ideaflow.pipeline import _pending_items


Q008 = "计算结果要显示几位小数？错误日志保留多少天？"


class PartialFieldAgent(MockAgent):
    """初次漏掉日志保留期限，修复后才提交两道完整的题。"""

    def respond(self, stage, role, context):
        questions = [{"text": "计算结果要显示几位小数？", "options": []}]
        fields = [{"key": "output.precision", "impact": "结果显示精度"}]
        if context.get("repair_errors"):
            questions.append({"text": "错误日志保留多少天？", "options": []})
            fields.append({"key": "error_log.retention", "impact": "日志留存期"})
        return {"items": [{"id": row["id"], "action": "human",
                           "fields": fields, "questions": questions}
                          for row in context["items"]]}


class MixedAgent(MockAgent):
    """一个条目内部整理失败，另一个条目正常生成人工卡。"""

    def respond(self, stage, role, context):
        items = []
        for row in context["items"]:
            if "输出通道" in row["text"]:
                items.append({"id": row["id"], "action": "resolved",
                              "resolution": "错误写入 stderr",
                              "basis_ids": ["FAKE"]})
            else:
                items.append({"id": row["id"], "action": "human",
                              "questions": [{"text": "导出结果使用什么格式？",
                                             "options": []}]})
        return {"items": items}


class Recorder(MockAgent):
    def __init__(self):
        self.seen: list[list[str]] = []

    def respond(self, stage, role, context):
        self.seen.append([row["id"] for row in context["items"]])
        return {"items": [{"id": row["id"], "action": "human",
                           "questions": [{"text": row["text"],
                                          "options": []}]}
                          for row in context["items"]]}


class GateLedgerTest(unittest.TestCase):
    def make(self) -> tuple[Blackboard, GateLedger, tempfile.TemporaryDirectory]:
        tmp = tempfile.TemporaryDirectory()
        return Blackboard("命令行四则运算计算器", []), GateLedger(Path(tmp.name) / "gate.json"), tmp

    def test_compound_question_is_repaired_before_registering_fields(self) -> None:
        board, ledger, tmp = self.make()
        with tmp:
            row = board.add_question(Q008, source="review", blocking=True)
            prepare_human_gate(board, PartialFieldAgent(), EventLog(), ledger=ledger)
            entry = ledger.item(row["id"])
            self.assertGreaterEqual(len(entry["fields"]), 2)
            self.assertFalse(ledger.is_covered(row["id"]))
            items = _pending_items(board, {})
            self.assertEqual(len(items), len(entry["fields"]))
            apply_gate_answers(board, {items[0]["id"]: "四位小数",
                                       items[1]["id"]: "30 天"})
            gate_cover_from_answers(board, ledger)
            self.assertTrue(ledger.is_covered(row["id"]))
            self.assertEqual(board.open_questions[0]["id"], row["id"])
            require_no_pending = _pending_items(board, {})
            self.assertEqual(require_no_pending, [])

    def test_one_failed_item_does_not_block_a_valid_card(self) -> None:
        board, ledger, tmp = self.make()
        with tmp:
            bad = board.add_question("错误输出通道是否需要规范？",
                                     source="review", blocking=True)
            good = board.add_question("导出结果使用什么格式？", source="review", blocking=True)
            prepare_human_gate(board, MixedAgent(), EventLog(), ledger=ledger)
            self.assertIn(bad["id"], {row["item_id"] for row in ledger.failures()})
            self.assertEqual(bad.get("triage"), "technical_error")
            pending = _pending_items(board, {})
            self.assertTrue(pending)
            self.assertTrue(all(item["id"] in good.get("gate_children", []) for item in pending))
            apply_gate_answers(board, {item["id"]: "项目负责人" for item in pending})
            gate_cover_from_answers(board, ledger)
            self.assertTrue(ledger.is_covered(good["id"]))

    def test_retry_only_reviews_failed_items_and_reuses_pending_cards(self) -> None:
        board, ledger, tmp = self.make()
        with tmp:
            bad = board.add_question("错误输出通道是否需要规范？",
                                     source="review", blocking=True)
            good = board.add_question("导出结果使用什么格式？", source="review", blocking=True)
            prepare_human_gate(board, MixedAgent(), EventLog(), ledger=ledger)
            children_before = list(good.get("gate_children", []))

            agent = Recorder()
            prepare_human_gate(board, agent, EventLog(), ledger=ledger)
            self.assertEqual(agent.seen, [[bad["id"]]])
            self.assertEqual(good.get("gate_children"), children_before)
            self.assertEqual(len(_pending_items(board, {})), len(children_before) + 1)

    def test_repeated_gate_run_does_not_duplicate_requests(self) -> None:
        board, ledger, tmp = self.make()
        with tmp:
            board.add_question(Q008, source="review", blocking=True)
            prepare_human_gate(board, PartialFieldAgent(), EventLog(), ledger=ledger)
            first = len(ledger.pending_requests())
            prepare_human_gate(board, PartialFieldAgent(), EventLog(), ledger=ledger)
            self.assertEqual(len(ledger.pending_requests()), first)
            self.assertEqual(first, 2)


if __name__ == "__main__":
    unittest.main()
