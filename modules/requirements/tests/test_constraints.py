"""约束主题匹配：长主题收紧到 3 字，避免短词误伤。"""

from __future__ import annotations

import unittest

from ideaflow.constraints import forbidden_subjects, shares_topic


class SharesTopicTest(unittest.TestCase):
    def test_short_subject_still_matches_payment(self) -> None:
        self.assertTrue(shares_topic("在线支付", "买家付款跳转至微信支付"))

    def test_long_subject_ignores_partial_overlap(self) -> None:
        self.assertFalse(shares_topic("跨校区自提调度或预约", "支持填写自提点（下拉单选）"))

    def test_long_subject_ignores_collection_notice(self) -> None:
        self.assertFalse(shares_topic("实现收藏后的实时通知", "支持收藏，仅前端标记"))

    def test_long_subject_still_matches_shared_business_phrase(self) -> None:
        self.assertTrue(shares_topic("跨校区自提调度或预约", "支持跨校区自提点预约"))
        self.assertTrue(shares_topic("实现收藏后的实时通知", "支持收藏后实时通知"))

    def test_graphical_calculator_is_not_command_line_calculator(self) -> None:
        self.assertFalse(shares_topic("不做长期图形计算器体验",
                                      "实现命令行参数输入，接收单个二元表达式"))


    def test_conditional_prohibition_extracts_only_the_subject(self) -> None:
        self.assertEqual(forbidden_subjects("未确认前不默认采用微信支付"), ["微信支付"])
        self.assertFalse(shares_topic("未确认前不默认采用微信支付", "超期未确认自动过期"))
        self.assertFalse(shares_topic("系统支持实名认证功能", "系统支持导出功能"))

    def test_business_topics_still_match(self) -> None:
        for topic in ("在线支付", "微信支付", "第三方支付", "实名认证", "跨校区自提调度"):
            with self.subTest(topic=topic):
                self.assertTrue(shares_topic(topic, f"系统支持{topic}功能"))


if __name__ == "__main__":
    unittest.main()


class IdentifierAndNegationTest(unittest.TestCase):
    def test_stdin_does_not_match_stdout_or_stderr(self) -> None:
        from ideaflow.constraints import shares_topic
        self.assertFalse(shares_topic("stdin", "正常结果写入 stdout，错误信息写入 stderr"))
        self.assertTrue(shares_topic("stdin", "不读取 stdin"))

    def test_negated_scope_covers_wuyou_expression(self) -> None:
        from ideaflow.drafts import NEGATIONS
        self.assertIn("无需", NEGATIONS)
        self.assertIn("不需要", NEGATIONS)
