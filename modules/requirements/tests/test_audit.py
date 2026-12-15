"""自审查测试：覆盖、约束冲突、验收口径三类规则。"""

from __future__ import annotations

import copy
import unittest
from pathlib import Path

from ideaflow.audit import audit_spec
from ideaflow.drafts import _constraint_checks, run_groups
from ideaflow.reviews import _disagreements, review_all
from ideaflow.snapshot import build
from ideaflow.spec import _conflict_constraint, build_spec

CASE = Path(__file__).resolve().parents[1] / "cases" / "campus-books.md"


def types(audit: dict) -> list[str]:
    return [row["type"] for row in audit["issues"]]


class AuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.snapshot = build(CASE.read_text(encoding="utf-8")).confirm("产品负责人")
        cls.drafts = run_groups(cls.snapshot)
        cls.reviews = review_all(cls.snapshot, cls.drafts)
        cls.spec = build_spec(cls.snapshot, cls.drafts, cls.reviews)

    def clone(self):
        return copy.deepcopy(self.spec)

    def test_baseline_finds_overridden_requirement(self) -> None:
        audit = audit_spec(self.spec, self.snapshot)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["counts"]["blocking"], 1)
        self.assertEqual(audit["issues"][0]["type"], "REQUIREMENT_OVERRIDDEN")
        self.assertEqual(audit["issues"][0]["requirement_ids"], ["R-03"])
        self.assertEqual(audit["checks"]["coverage"]["with_decision"], 4)
        self.assertEqual(audit["checks"]["constraints"]["verified"], 3)
        self.assertEqual(audit["checks"]["acceptance"]["measurable"], 4)

    def test_clean_spec_passes(self) -> None:
        spec = self.clone()
        decision = next(row for row in spec.decisions if row["requirement_ids"] == ["R-03"])
        decision["satisfies"] = "full"
        decision["needs_human"] = False
        decision["choice"] = "线下当面成交并记录成交状态"
        audit = audit_spec(spec, self.snapshot)
        self.assertTrue(audit["passed"], audit["issues"])

    def test_missing_acceptance_is_blocking(self) -> None:
        spec = self.clone()
        spec.acceptance = [row for row in spec.acceptance if row["requirement_id"] != "R-02"]
        audit = audit_spec(spec, self.snapshot)
        self.assertIn("COVERAGE_MISSING_ACCEPTANCE", types(audit))
        self.assertFalse(audit["passed"])

    def test_missing_module_breaks_coverage_and_mapping(self) -> None:
        spec = self.clone()
        spec.modules = [row for row in spec.modules if row["id"] != "M-02"]
        spec.mapping = [row for row in spec.mapping if row["requirement_id"] != "R-02"]
        audit = audit_spec(spec, self.snapshot)
        self.assertIn("COVERAGE_MISSING_MODULE", types(audit))
        self.assertIn("MAPPING_INCONSISTENT", types(audit))

    def test_deadline_conflict_is_detected(self) -> None:
        spec = self.clone()
        spec.effort["commit_days"] = 20.0
        audit = audit_spec(spec, self.snapshot)
        self.assertIn("CONSTRAINT_CONFLICT", types(audit))
        conflict = next(row for row in audit["issues"]
                        if row["type"] == "CONSTRAINT_CONFLICT")
        self.assertEqual(conflict["severity"], "blocking")
        self.assertEqual(conflict["constraint_ids"], ["C-01"])

    def test_exclusions_across_draft_review_merge_and_audit(self):
        snapshot = copy.deepcopy(self.snapshot)
        constraint = snapshot.constraints[0]
        constraint["text"] = "不做 变量和函数支持"
        spec = self.clone()
        decision = spec.decisions[0]
        draft = copy.deepcopy(next(iter(self.drafts.values())))
        draft.decisions = [decision]
        for violation, choices in [
            (False, ["不支持变量和函数", "变量、函数等输入均被拒绝", "检测到变量时报错",
                     "排除变量和函数", "禁止使用变量", "函数属于非目标", "不允许函数",
                     "变量和函数支持被拒绝", "不允许使用变量",
                     "拦截变量并返回错误", "不包含变量", "不做变量和函数支持"]),
            (True, ["提供变量和函数支持", "实现函数", "不支持变量但支持函数",
                    "拒绝函数；提供函数", "支持变量并拒绝函数", "不做缓存并提供变量",
                    "支持变量不支持函数", "支持变量并在异常时报错",
                    "变量被拒绝但函数可用", "支持变量，错误时才报错",
                    "不支持变量却通过扩展提供函数", "不拒绝变量", "提供变量并对无效输入报错"]),
        ]:
            for choice in choices:
                with self.subTest(choice=choice):
                    decision.update(choice=choice, satisfies="full")
                    draft.constraints_checked = _constraint_checks([decision], [constraint], {})
                    self.assertEqual(bool(_disagreements(draft)), violation)
                    self.assertEqual(bool(_conflict_constraint(choice, snapshot)), violation)
                    self.assertEqual("CONSTRAINT_VIOLATION" in types(audit_spec(spec, snapshot)),
                                     violation)

    def test_forbidden_content_is_detected(self) -> None:
        spec = self.clone()
        decision = next(row for row in spec.decisions if row["requirement_ids"] == ["R-03"])
        decision["choice"] = "站内支付 + 担保交易，覆盖下单与放款"
        decision["satisfies"] = "full"
        audit = audit_spec(spec, self.snapshot)
        self.assertIn("CONSTRAINT_VIOLATION", types(audit))

    def test_payment_constraint_does_not_conflict_with_expiry(self) -> None:
        snapshot = copy.deepcopy(self.snapshot)
        constraint = next(row for row in snapshot.items if row["type"] == "constraint").copy()
        snapshot.items = [row for row in snapshot.items if row["id"] != "C-05"]
        snapshot.items.append({**constraint, "id": "C-05", "text": "未确认前不默认采用微信支付"})
        spec = self.clone()
        decision = next(row for row in spec.decisions if row["requirement_ids"] == ["R-03"])
        decision.update(id="DEC-05", satisfies="full", choice="超期未确认自动过期")

        def payment_hits():
            return [row for row in audit_spec(spec, snapshot)["issues"]
                    if row["type"] == "CONSTRAINT_VIOLATION" and "C-05" in row["constraint_ids"]]

        self.assertEqual(payment_hits(), [])
        decision["choice"] = "超期未确认自动过期；接入微信支付"
        self.assertIn("DEC-05", payment_hits()[0]["message"])

        snapshot.items[-1]["text"] = "不做在线支付"
        decision["choice"] = "接入在线支付"
        self.assertIn("在线支付", payment_hits()[0]["message"])

    def test_unmeasurable_acceptance_is_flagged(self) -> None:
        spec = self.clone()
        spec.acceptance[0]["criterion"] = "体验要尽快达到预期"
        audit = audit_spec(spec, self.snapshot)
        self.assertIn("ACCEPTANCE_NOT_MEASURABLE", types(audit))
        issue = next(row for row in audit["issues"]
                     if row["type"] == "ACCEPTANCE_NOT_MEASURABLE")
        self.assertEqual(issue["requirement_ids"], ["R-01"])

    def test_unverified_constraint_is_flagged(self) -> None:
        snapshot = copy.deepcopy(self.snapshot)
        snapshot.items.append({
            "id": "C-09", "type": "constraint", "text": "预算不超过两万元",
            "priority": "must", "acceptance": [],
            "source": {"section": "补充约束", "start_line": 0, "end_line": 0,
                       "excerpt": "预算不超过两万元"},
        })
        audit = audit_spec(self.spec, snapshot)
        self.assertIn("CONSTRAINT_UNVERIFIED", types(audit))

    def test_audit_is_repeatable(self) -> None:
        first = audit_spec(self.spec, self.snapshot)
        second = audit_spec(self.spec, self.snapshot)
        self.assertEqual(first["issues"], second["issues"])


if __name__ == "__main__":
    unittest.main()


class AcceptanceSemanticsTest(unittest.TestCase):
    def test_feature_criterion_uses_input_output_not_approval_template(self) -> None:
        from ideaflow.spec import _feature_criterion
        criterion = _feature_criterion("单次表达式求值", "提交后返回计算结果")
        self.assertIn("输入", criterion)
        self.assertIn("预期输出", criterion)
        self.assertNotIn("待审批", criterion)

    def test_module_acceptance_uses_samples_not_business_template(self) -> None:
        from ideaflow.spec import acceptance_for
        row = acceptance_for({"scope": "单次表达式求值", "satisfies": "full",
                              "requirement_ids": ["R-01"]}, 1)
        self.assertIn("输入样例", row["criterion"])
        self.assertIn("预期输出", row["criterion"])
        self.assertNotIn("待审批", row["criterion"])

    def test_core_paths_phrase_is_not_measurable(self) -> None:
        from ideaflow.audit import MEASURABLE
        self.assertIsNone(MEASURABLE.search("3 个核心路径可用，输入输出与职责一致"))
