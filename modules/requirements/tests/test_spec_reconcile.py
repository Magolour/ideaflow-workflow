"""验证现有答复的作用范围，以及旧规格预览和应用的一致性。"""

import tempfile
import unittest

from ideaflow.audit import audit_spec, save_audit
from ideaflow.blackboard import Blackboard
from ideaflow.contracts import ContractError
from ideaflow.snapshot import load, reconcile_discussion_answers
from ideaflow.spec import load_spec, save_spec
from ideaflow.spec_reconcile import reconcile_spec
from ideaflow.specflow import run
from ideaflow.storage import write_json


def _discussion():
    board = Blackboard("管理项目档案", [])
    answer = board.add_question("首版是否支持导出 CSV？", source="ba", blocking=True)
    board.resolve_question(answer["id"], "首版支持导出 CSV。")
    duplicate = board.add_question("首版能否下载 CSV？", source="tech", blocking=True)
    decision = {"subject": "项目档案", "condition": "首版", "dimension": "导出 CSV"}
    answer["decision_key"] = duplicate["decision_key"] = decision
    independent = board.add_question("导出的 CSV 保留多少天？", source="risk", blocking=True)
    independent["decision_key"] = {**decision, "dimension": "保留时长"}
    parent = board.add_question("确认导出能力和保留期限", source="ba", blocking=True)
    parent["gate_children"] = [duplicate["id"], independent["id"]]
    return board, answer, duplicate, independent, parent


class SpecReconcileTest(unittest.TestCase):
    def test_applies_only_matching_answer_and_leaves_incomplete_parent_open(self):
        board, answer, duplicate, independent, parent = _discussion()
        self.assertEqual(reconcile_discussion_answers(board), {duplicate["id"]: [answer["id"]]})
        self.assertEqual(duplicate["owner"], "system:discussion")
        self.assertIsNone(independent["resolution"])
        self.assertIsNone(parent["resolution"])
        self.assertEqual(reconcile_discussion_answers(board), {})

    def test_preview_and_apply_keep_independent_blocker_and_hard_constraint(self):
        board, answer, duplicate, independent, _ = _discussion()
        with tempfile.TemporaryDirectory() as directory:
            result = run("档案管理员可以按名称检索档案", out_dir=directory, discuss=False, confirm="human:test",
                         constraints=["禁用外部网络", "不做 导出 CSV（默认范围外，待裁决）"])
            root = result.out_dir
            write_json(root / "discussion" / "saved" / "blackboard.json", board.snapshot())
            spec = load_spec(root)
            for row in (duplicate, independent):
                spec.open_items.append({
                    "id": f"OPEN-{len(spec.open_items) + 1:02d}",
                    "question": f"讨论未决（{row['id']}）：{row['text']}",
                    "origin": "discussion", "resolution": None, "blocking": True,
                    "impact": [], "candidates": [],
                })
            spec.review = None
            save_spec(spec, root)
            save_audit(audit_spec(spec, result.snapshot), root, spec.version)
            before = (root / "spec.json").read_bytes()
            preview = reconcile_spec(root)
            self.assertEqual((root / "spec.json").read_bytes(), before)
            self.assertEqual(preview["closed_discussion"][0]["answer_ids"], [answer["id"]])
            self.assertEqual(len(preview["superseded_constraints"]), 1)
            self.assertTrue(any(independent["id"] in row["message"] for row in preview["remaining_blockers"]))
            args = dict(actor="human:test", expected_version=preview["version"],
                        expected_hash=preview["hash"])
            with self.assertRaisesRegex(ContractError, "请重新预览"):
                reconcile_spec(root, expected_preview="stale", **args)
            self.assertEqual((root / "spec.json").read_bytes(), before)
            updated = reconcile_spec(root, expected_preview=preview["preview_hash"], **args)
            self.assertEqual(updated["version"], spec.version + 1)
            latest = load_spec(root)
            snapshot = load(root / f"snapshot.v{latest.snapshot_version}.json")
            self.assertEqual([row["text"] for row in snapshot.constraints], ["禁用外部网络"])
            self.assertFalse(updated["audit"]["passed"])
            self.assertIn(f"（{independent['id']}）", latest.blocking_open_items[-1]["question"])
            self.assertEqual(latest.decisions, spec.decisions)
            self.assertEqual((root / f"spec.v{spec.version}.json").read_bytes(), before)
            self.assertFalse(reconcile_spec(root)["can_apply"])
