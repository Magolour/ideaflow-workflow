"""验收转换与规格自审：结构化动作/预期、来源绑定、可判定性与冲突检测。"""

from __future__ import annotations

import copy
import unittest

from ideaflow.audit import audit_spec
from ideaflow.drafts import run_groups
from ideaflow.reviews import review_all
from ideaflow.revisions import auto_repair_spec
from ideaflow.spec import acceptance_contract_rows, build_spec
from tests.test_closed_loop_baseline import baseline, requirement


def frozen_snapshot(acceptance):
    b = baseline(requirements=[requirement(acceptance=acceptance)])
    b.publish()
    return b, b.to_snapshot("做一个网页端教务管理系统").confirm("测试负责人")


class AcceptanceContractConversionTest(unittest.TestCase):
    def test_arrow_acceptance_splits_action_and_expected(self):
        text = "点击切换至教务管理员 → 进入管理员功能视图，无需登录步骤"
        b, snapshot = frozen_snapshot([text])
        rows = acceptance_contract_rows(snapshot.by_id("R-01"), ["M-01"], snapshot)
        row = rows[0]
        self.assertEqual(row["input"], "点击切换至教务管理员")
        self.assertEqual(row["action"], "点击切换至教务管理员")
        self.assertEqual(row["expected"], "进入管理员功能视图，无需登录步骤")
        self.assertNotIn("→", row["input"])
        self.assertEqual(row["parse_status"], "structured")
        self.assertEqual(row["source_acceptance_id"], row["id"])
        self.assertEqual(row["source"]["baseline_hash"], b.hash)

        item = {**snapshot.by_id("R-01"),
                "acceptance_ids": ["ACC-R-01-07"]}
        bound = acceptance_contract_rows(item, ["M-01"], snapshot)[0]
        self.assertEqual(bound["source_acceptance_id"], "ACC-R-01-07")
        self.assertEqual(bound["acceptance_id"], "ACC-R-01-07")

    def test_text_without_expected_is_ambiguous_not_guessed(self):
        b, snapshot = frozen_snapshot(["点击切换 → 进入管理员功能视图"])
        item = {**snapshot.by_id("R-01"), "acceptance": ["完成登录体验良好"]}
        row = acceptance_contract_rows(item, ["M-01"], snapshot)[0]
        self.assertEqual(row["expected"], "")
        self.assertEqual(row["parse_status"], "ambiguous")
        self.assertTrue(row["ambiguity_reason"])

    def test_observable_ui_acceptance_is_decidable(self):
        acceptance = [
            "点击切换至教务管理员 → 进入管理员功能视图，无需登录步骤",
            "新增课程并保存 → 列表出现该课程，刷新后仍存在",
            "在确认弹窗取消 → 数据保持恢复前状态",
        ]
        b, snapshot = frozen_snapshot(acceptance)
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        audit = audit_spec(spec, snapshot)
        acceptance_types = {row["type"] for row in audit["issues"]
                            if row["type"].startswith("ACCEPTANCE")}
        self.assertEqual(acceptance_types, set(), audit["issues"])
        self.assertEqual(audit["checks"]["acceptance"]["measurable"], len(acceptance))

    def test_ambiguous_required_acceptance_blocks_and_is_not_repaired_with_boilerplate(self):
        b, snapshot = frozen_snapshot(["点击切换 → 进入管理员功能视图"])
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        spec.acceptance[0].update({
            "criterion": "完成登录体验良好",
            "input": "完成登录体验良好",
            "action": "",
            "expected": "",
            "parse_status": "ambiguous",
            "ambiguity_reason": "验收文本未给出可分离的动作与预期",
        })
        audit = audit_spec(spec, snapshot)
        issue = next(row for row in audit["issues"]
                     if row["type"] == "ACCEPTANCE_NOT_MEASURABLE")
        self.assertEqual(issue["severity"], "blocking")
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["verdict"], "needs_revision")
        self.assertFalse(audit["ready_for_coding"])
        before = copy.deepcopy(spec)
        self.assertIsNone(auto_repair_spec(spec, snapshot, audit))
        self.assertEqual(spec.acceptance[0]["criterion"],
                         before.acceptance[0]["criterion"])
        self.assertNotIn("逐项一致", spec.acceptance[0]["criterion"])

    def test_replacing_expected_for_same_acceptance_id_is_detected(self):
        b, snapshot = frozen_snapshot(["新增课程并保存 → 列表出现该课程，刷新后仍存在"])
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        spec.acceptance[0]["expected"] = "列表不显示任何内容"
        audit = audit_spec(spec, snapshot)
        self.assertIn("ACCEPTANCE_CONFLICT",
                      [row["type"] for row in audit["issues"]])
        self.assertFalse(audit["passed"])


if __name__ == "__main__":
    unittest.main()
