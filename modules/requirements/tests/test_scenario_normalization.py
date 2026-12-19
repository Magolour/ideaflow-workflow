"""Structured usage-scenario merging, stable IDs and review flags."""

from __future__ import annotations

import unittest

from ideaflow.baseline import normalize_baseline_output


def _requirement():
    return {
        "id": "R-01", "name": "提交申请", "text": "提交一条申请并保存",
        "user_goal": "完成申请", "priority": "must", "actors": ["成员"],
        "preconditions": [], "external_dependencies": [], "trigger": "成员提交",
        "normal_flow": ["填写申请", "保存记录"],
        "exceptions": ["内容为空时提示错误"], "rules": ["内容不能为空"],
        "acceptance": ["输入：提交内容 → 预期：保存并显示记录"],
        "sources": ["idea"], "decisions": [], "assumptions": [],
    }


def _normalize(scenarios):
    raw = {
        "product": {
            "goal": "申请记录", "target_users": ["成员"], "platform": ["Web"],
            "non_goals": [], "scenarios": scenarios,
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "service",
                "launch": "http", "entry": "main.py", "allows_backend": True,
                "offline": False, "allows_network": True,
                "allows_external_dependencies": False, "required_artifacts": [],
                "decisions": [
                    {"field": field, "source": "reviewed_default", "reason": "测试默认决定"}
                    for field in ("app_type", "interaction", "delivery", "launch",
                                  "entry", "allows_backend", "offline", "allows_network",
                                  "allows_external_dependencies", "required_artifacts")
                ],
            },
        },
        "requirements": [_requirement()],
    }
    return normalize_baseline_output(raw, idea="做一个申请记录工具").product


class ScenarioNormalizationTest(unittest.TestCase):
    def test_explicit_ids_stay_stable_and_merged_ids_map_to_canonical(self):
        product = _normalize([
            {"id": "SCN-07", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录"},
            {"id": "SCN-03", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录", "qualifiers": ["仅工作日"]},
            {"id": "SCN-09", "actor": "管理员", "trigger": "查看",
             "action": "查看列表", "outcome": "显示所有记录"},
        ])
        records = product["scenario_records"]
        self.assertEqual([row["id"] for row in records], ["SCN-07", "SCN-09"])
        self.assertEqual(records[0]["qualifiers"], ["仅工作日"])
        self.assertIn("SCN-03", records[0]["aliases"])
        self.assertEqual(product["scenario_id_map"], {"SCN-03": "SCN-07"})

    def test_different_qualifiers_are_not_merged_and_need_review(self):
        product = _normalize([
            {"id": "SCN-A", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录", "qualifiers": ["仅管理员"]},
            {"id": "SCN-B", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录", "qualifiers": ["所有成员"]},
        ])
        records = product["scenario_records"]
        self.assertEqual([row["id"] for row in records], ["SCN-A", "SCN-B"])
        for record in records:
            self.assertTrue(record["review_required"])
            self.assertTrue(record["review_reasons"])
        self.assertEqual(len(product["scenario_review_items"]), 2)
        self.assertEqual(product["scenario_id_map"], {})
        self.assertEqual(len(product["scenarios"]), 2)

    def test_identical_qualifiers_merge_without_review(self):
        product = _normalize([
            {"id": "SCN-A", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录", "qualifiers": ["仅管理员"]},
            {"id": "SCN-B", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录", "qualifiers": ["仅管理员"]},
        ])
        records = product["scenario_records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["id"], "SCN-A")
        self.assertEqual(records[0]["aliases"], ["SCN-B"])
        self.assertFalse(records[0]["review_required"])
        self.assertEqual(product["scenario_id_map"], {"SCN-B": "SCN-A"})

    def test_renormalizing_product_keeps_ids_without_duplicating(self):
        first = _normalize([
            {"id": "SCN-07", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录"},
            {"id": "SCN-03", "actor": "成员", "trigger": "提交",
             "action": "提交申请", "outcome": "保存记录", "qualifiers": ["仅工作日"]},
        ])
        second = normalize_baseline_output({
            "product": {**first, "scenario_records": [
                {"id": "SCN-07", "actor": "成员", "trigger": "提交",
                 "action": "提交申请", "outcome": "保存记录", "qualifiers": ["仅工作日"],
                 "aliases": ["SCN-03"], "source_refs": ["legacy_text"]},
            ]},
            "requirements": [_requirement()],
        }, idea="做一个申请记录工具").product
        self.assertEqual([row["id"] for row in second["scenario_records"]], ["SCN-07"])
        self.assertEqual(second["scenario_records"][0]["aliases"], ["SCN-03"])
        self.assertEqual(second["scenario_id_map"], {"SCN-03": "SCN-07"})


if __name__ == "__main__":
    unittest.main()
