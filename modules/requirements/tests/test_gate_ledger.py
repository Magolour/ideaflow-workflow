"""最终门账本：字段级覆盖、失败隔离、重试只重做失败条目。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.gate_ledger import GateLedger, unmapped_clauses
from ideaflow.human_gate import apply_gate_answers, gate_cover_from_answers, prepare_human_gate
from ideaflow.pipeline import _pending_items


Q008 = "计算结果的输出格式、错误输出通道（stdout/stderr）和退出码是否需要规范？"


class PartialFieldAgent(MockAgent):
    """只拆出“显示精度”，漏掉输出通道与退出码。"""

    def respond(self, stage, role, context):
        return {"items": [{"id": row["id"], "action": "human",
                           "fields": [{"key": "output.precision",
                                       "question": "计算结果要显示几位小数？",
                                       "impact": "输出格式"}],
                           "questions": [{"text": "计算结果要显示几位小数？",
                                          "options": []}]}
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
    def test_bookkeeping_note_does_not_create_a_question_or_hide_real_gaps(self):
        fields = ["首版用哪种方式输入算式？"]
        note = "是唯一无法用默认值消解的交付范围冲突（合并 Q-007~Q-011）"
        self.assertEqual(unmapped_clauses(f"首版用哪种方式输入算式。{note}。", fields), [])
        missing = unmapped_clauses(f"首版用哪种方式输入算式。{note}。日志保留多久？", fields)
        self.assertEqual(len(missing), 1)
        self.assertTrue(missing[0].endswith("日志保留多久？"))

    def make(self) -> tuple[Blackboard, GateLedger, tempfile.TemporaryDirectory]:
        tmp = tempfile.TemporaryDirectory()
        return Blackboard("命令行四则运算计算器", []), GateLedger(Path(tmp.name) / "gate.json"), tmp

    def test_retry_changed_text_clears_failure(self):
        _, ledger, tmp = self.make()
        with tmp:
            ledger.sync_items([{"id": "Q-1", "text": "old"}])
            ledger.fail("Q-1", "error")
            ledger.sync_items([{"id": "Q-1", "text": "new"}])
            self.assertEqual(ledger.failures(), [])
            self.assertEqual(ledger.item("Q-1")["status"], "open")

    def test_sync_only_keeps_active_failures(self):
        _, ledger, tmp = self.make()
        with tmp:
            rows = [{"id": "Q-1"}, {"id": "Q-2"}]
            ledger.sync_items(rows)
            for row in rows:
                ledger.fail(row["id"], "error")
            ledger.sync_items(iter(rows[:1]))
            self.assertEqual(set(ledger.data["failures"]), {"Q-1"})
            self.assertIsNone(ledger.item("Q-2")["failure"])

    def test_coverage_and_mark_clear_failure(self):
        _, ledger, tmp = self.make()
        with tmp:
            ledger.sync_items([{"id": "Q-1"}])
            ledger.set_fields("Q-1", [{"key": "decision", "text": "question"}])
            ledger.fail("Q-1", "error")
            ledger.cover("Q-1", "decision", kind="evidence", value="choice")
            self.assertFalse(ledger.failures())
            for status in ("merged", "covered", "delegated"):
                ledger.fail("Q-1", "error")
                ledger.mark("Q-1", status)
                self.assertFalse(ledger.failures())
                self.assertIsNone(ledger.item("Q-1")["failure"])

    def test_direct_answer_clears_stale_error_without_request(self):
        board, ledger, tmp = self.make()
        with tmp:
            row = board.add_question(Q008, source="review", blocking=True)
            ledger.sync_items([row])
            ledger.fail(row["id"], "error")
            row.update(triage="technical_error", review_error="error")
            board.resolve_question(row["id"], "answer", owner="human")
            gate_cover_from_answers(board, ledger)
            self.assertFalse(ledger.failures())
            self.assertNotEqual(row.get("triage"), "technical_error")
            self.assertNotIn("review_error", row)

    def test_compound_question_keeps_unmapped_fields_until_answered(self) -> None:
        board, ledger, tmp = self.make()
        with tmp:
            row = board.add_question(Q008, source="review", blocking=True)
            prepare_human_gate(board, PartialFieldAgent(), EventLog(), ledger=ledger)
            entry = ledger.item(row["id"])
            self.assertGreaterEqual(len(entry["fields"]), 2)
            self.assertFalse(ledger.is_covered(row["id"]))
            items = _pending_items(board, {})
            self.assertEqual(len(items), len(entry["fields"]))
            ledger.fail(row["id"], "stale")
            apply_gate_answers(board, {items[0]["id"]: "四位小数",
                                       items[1]["id"]: "错误写 stderr，除零非零退出"})
            gate_cover_from_answers(board, ledger)
            self.assertTrue(ledger.is_covered(row["id"]))
            self.assertFalse(ledger.failures())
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
