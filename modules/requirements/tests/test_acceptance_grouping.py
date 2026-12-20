"""验收退化保护与跨角色根因归并的回归。"""

from __future__ import annotations

import json
import unittest

from ideaflow.baseline import (
    Baseline, mock_baseline_output, normalize_baseline_output,
    normalize_requirement, normalize_review_output, normalize_revision_output,
)


class AcceptancePreservationTest(unittest.TestCase):
    OLD = [
        "操作：依次点击 2、+、3、×、4 → 预期：输入框显示『2+3×4』，提交后结果区显示 14",
        "操作：键盘键入 (2+3)×4 并回车 → 预期：输入框显示该式，结果区显示 20",
    ]
    NEW = [
        "操作：断网后用浏览器打开 index.html 并输入 1+1 → 预期：结果区显示 2",
        "操作：以 file:// 打开页面输入 2*3 → 预期：结果区显示 6（乘号按钮标注 ×，写入 *）",
    ]

    def _baseline(self):
        requirement = normalize_requirement({
            "id": "R-03", "text": "用户通过页面按钮或键盘输入算式，两种方式等价",
            "name": "按钮与键盘双输入", "priority": "must", "actors": ["普通用户"],
            "trigger": "点击按钮或键盘输入", "normal_flow": ["输入算式并提交"],
            "exceptions": ["非法表达式提示错误"], "rules": ["按钮与键盘等价"],
            "acceptance": list(self.OLD), "sources": ["idea"],
        }, req_id="R-03", index=0)
        baseline = Baseline(idea="做一个网页计算器", product={"goal": "计算器"},
                            requirements=[requirement])
        issue = baseline._ensure_issue(
            role_id="risk", round_no=1, requirement_id="R-03",
            field_name="acceptance", kind="acceptance",
            text="乘号按钮与文件输入口径冲突", consequence="按钮验收可能被删除",
            suggestion="保留按钮操作与键盘操作验收", severity="blocking",
            blocking=True, extra={"target_refs": ["R-03.acceptance"],
                                  "requirement_refs": ["R-03"]})[0]
        return baseline, issue

    def _revision(self, baseline, issue, changes, **extra):
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-03"],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json(),
                   "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        row = {"issue_id": issue["id"], "action": "accept",
               "requirement_id": "R-03", "changes": changes,
               "reason": "修正乘号表示", "policy": "default", **extra}
        return normalize_revision_output({"revisions": [row]}, context=context)["revisions"]

    def test_rev003_replacement_deleting_button_acceptance_is_rejected_before_apply(self):
        baseline, issue = self._baseline()
        before = json.loads(json.dumps(baseline.requirement("R-03"), ensure_ascii=False))
        version = baseline.version
        rows = self._revision(baseline, issue, {"acceptance": list(self.NEW)})
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        self.assertEqual(result["rejected"][0]["code"], "ACCEPTANCE_COVERAGE_LOST")
        self.assertEqual(baseline.version, version)
        self.assertEqual(baseline.requirement("R-03"), before)
        self.assertEqual(baseline.issue(issue["id"])["status"], "open")

    def test_patch_fixing_multiplication_symbol_and_keeping_button_purpose_passes(self):
        baseline, issue = self._baseline()
        preserved = [
            self.OLD[0].replace("×", "*").replace("2+3×4", "2+3*4")
            + "（乘号按钮标注 ×，写入 *）",
            self.OLD[1],
        ]
        rows = self._revision(baseline, issue, {"acceptance": preserved})
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        updated = baseline.requirement("R-03")["acceptance"]
        self.assertTrue(any("点击" in item and "按钮" in item for item in updated))
        self.assertTrue(any("键盘" in item for item in updated))

    def test_acceptance_changes_use_stable_ids_for_add_and_update(self):
        baseline, issue = self._baseline()
        ids = baseline.requirement("R-03")["acceptance_ids"]
        self.assertEqual(len(ids), 2)
        rows = self._revision(baseline, issue, {}, acceptance_changes=[
            {"id": ids[0], "action": "update",
             "text": self.OLD[0] + "；乘号按钮仍标注 ×"},
            {"action": "add", "text": "操作：以 file:// 打开页面点击 2、×、3 → 预期：结果区显示 6"},
        ])
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        req = baseline.requirement("R-03")
        self.assertEqual(len(req["acceptance"]), 3)
        self.assertEqual(req["acceptance_ids"][0], ids[0])
        self.assertEqual(len(req["acceptance_ids"]), 3)


class AcceptanceIdentityAndSemanticTest(unittest.TestCase):
    def _baseline(self, items):
        requirement = normalize_requirement({
            "id": "R-03", "text": "点击按钮得到预期结果", "name": "按钮计算",
            "priority": "must", "actors": ["普通用户"], "trigger": "点击按钮",
            "normal_flow": ["点击按钮"], "exceptions": ["错误输入提示"],
            "rules": ["按钮计算正确"], "acceptance": list(items),
            "sources": ["idea"],
        }, req_id="R-03", index=0)
        baseline = Baseline(idea="做一个计算器", product={"goal": "计算器"},
                            requirements=[requirement])
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-03",
            field_name="acceptance", kind="acceptance",
            text="验收需要调整", consequence="验收口径变化",
            suggestion="按需求修订验收", severity="blocking", blocking=True,
            extra={"target_refs": ["R-03.acceptance"],
                   "requirement_refs": ["R-03"]})[0]
        return baseline, issue

    def _apply(self, baseline, issue, payload):
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-03"],
                   "issues": [issue], "requirement_draft": baseline.to_agent_json(),
                   "baseline_version": baseline.version, "baseline_hash": baseline.hash}
        row = {"issue_id": issue["id"], "action": "accept",
               "requirement_id": "R-03", "reason": "需求修订",
               "policy": "default", **payload}
        rows = normalize_revision_output({"revisions": [row]}, context=context)["revisions"]
        return baseline.apply_revisions(rows, round_no=1)

    def test_structural_issue_names_invalid_acceptance_id_and_text(self):
        baseline, issue = self._baseline([
            "操作：点击按钮 → 预期：页面显示结果为 1",
            "无需配置外部数据库、云服务或生产级权限系统即可完成三类身份演示流程",
        ])
        ids = baseline.requirement("R-03")["acceptance_ids"]
        self.assertEqual(len(ids), 2)
        baseline.issues = []
        added = baseline.ensure_structural_issues(round_no=1)
        target = next(row for row in added
                      if row["requirement_id"] == "R-03" and row["field"] == "acceptance")
        self.assertIn(ids[1], target["text"])
        self.assertIn("无需配置外部数据库", target["text"])
        self.assertIn(ids[1], target["suggestion"])
        self.assertIn(ids[1], target["counterexample"])

    def test_delete_then_add_never_reuses_or_duplicates_acceptance_ids(self):
        baseline, issue = self._baseline([
            "操作：点击按钮，预期结果为 7",
            "操作：非法输入，预期提示错误",
            "操作：键盘输入，预期结果为 10",
        ])
        ids = baseline.requirement("R-03")["acceptance_ids"]
        self.assertEqual(ids, ["ACC-R-03-01", "ACC-R-03-02", "ACC-R-03-03"])
        result = self._apply(baseline, issue, {
            "acceptance_changes": [
                {"id": ids[1], "action": "remove", "reason": "合并错误路径"},
                {"action": "add", "text": "操作：点击按钮，预期结果为 9"},
            ],
            "acceptance_review": {
                "verified": True, "reviewer": "risk", "note": "需求已批准调整",
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
            },
        })
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        req = baseline.requirement("R-03")
        new_ids = req["acceptance_ids"]
        self.assertEqual(len(new_ids), len(set(new_ids)))
        self.assertEqual(new_ids[:2], [ids[0], ids[2]])
        self.assertNotIn(new_ids[2], ids)
        self.assertEqual(new_ids[2], "ACC-R-03-04")
        self.assertTrue(any(row["id"] == ids[1] for row in req["acceptance_history"]))
        # 再次删除并新增也不复用已删除编号
        result2 = self._apply(baseline, issue, {
            "acceptance_changes": [
                {"id": new_ids[2], "action": "remove"},
                {"action": "add", "text": "操作：点击按钮，预期结果为 11"},
            ],
            "acceptance_review": {
                "verified": True, "reviewer": "risk", "note": "再次批准",
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
            },
        })
        self.assertTrue(result2["applied"] or result2["rejected"])
        # 使用原始列表替换删除后再新增也不能重复
        baseline2, issue2 = self._baseline(["操作：a 预期 1", "操作：b 预期 2", "操作：c 预期 3"])
        result3 = self._apply(baseline2, issue2, {
            "changes": {"acceptance": [
                "操作：b 预期 2", "操作：c 预期 3", "操作：d 预期 4"]},
            "acceptance_review": {
                "verified": True, "reviewer": "risk", "note": "需求已批准替换",
                "baseline_version": baseline2.version,
                "baseline_hash": baseline2.hash,
            },
        })
        self.assertEqual(result3["applied"], [issue2["id"]], result3["rejected"])
        ids2 = baseline2.requirement("R-03")["acceptance_ids"]
        self.assertEqual(len(ids2), len(set(ids2)))
        self.assertEqual(ids2[0], "ACC-R-03-02")
        self.assertEqual(ids2[1], "ACC-R-03-03")
        self.assertEqual(ids2[2], "ACC-R-03-04")

    def test_expected_value_change_7_to_5_is_rejected_even_with_mapping(self):
        baseline, issue = self._baseline(["操作：点击按钮，预期结果为 7"])
        version = baseline.version
        result = self._apply(baseline, issue, {"changes": {"acceptance": [
            "操作：点击按钮，预期结果为 5"]}})
        self.assertEqual(result["applied"], [])
        self.assertEqual(result["rejected"][0]["code"], "ACCEPTANCE_COVERAGE_LOST")
        self.assertEqual(baseline.version, version)
        # 只写 mapping 没有有效复核不能放行
        mapping = {"acceptance_mapping": [{
            "from": "操作：点击按钮，预期结果为 7",
            "to": "操作：点击按钮，预期结果为 5",
            "reason": "模型自称等价"}]}
        result = self._apply(baseline, issue, {
            "changes": {"acceptance": ["操作：点击按钮，预期结果为 5"]},
            **mapping})
        self.assertEqual(result["applied"], [])
        self.assertEqual(result["rejected"][0]["code"], "ACCEPTANCE_COVERAGE_LOST")

    def test_reviewed_legitimate_acceptance_change_is_allowed(self):
        baseline, issue = self._baseline(["操作：点击按钮，预期结果为 7"])
        result = self._apply(baseline, issue, {
            "changes": {"acceptance": ["操作：点击按钮，预期结果为 5"]},
            "acceptance_review": {
                "verified": True, "reviewer": "risk",
                "note": "需求方明确将预期由 7 调整为 5",
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
            },
        })
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.requirement("R-03")["acceptance"],
                         ["操作：点击按钮，预期结果为 5"])


class IssueGroupingTest(unittest.TestCase):
    REPORTS = [
        ("ba", "R-01", "general",
         ["R-01.acceptance", "decision_table.output_rules", "R-01.rules"],
         "除法舍入与精确小数口径冲突", "1/3 应显示 0.3333333333 还是 0.33？"),
        ("user", "R-01", "acceptance",
         ["R-01.acceptance", "decision_table.output_rules"],
         "结果小数位与舍入方式未定", "0.1+0.2 显示 0.3 还是 0.30000000000000004？"),
        ("ba", "R-03", "acceptance",
         ["R-01.acceptance", "R-03.acceptance", "decision_table.input_form"],
         "乘号按钮与文本输入乘号口径不一致", "点击乘号按钮后输入框显示 × 但校验拒绝？"),
        ("tech", "R-03", "general",
         ["R-03.acceptance", "R-01.acceptance", "R-01.text", "decision_table.input_form"],
         "乘号按钮写入字符与校验冲突", "页面按钮写 × 与表达式 * 不一致"),
        ("tech", "R-02", "exceptions",
         ["R-02.exceptions", "R-01.rules", "decision_table.error_handling",
          "decision_table.input_form"],
         "一元负号与连续运算符规则冲突", "5*-2 应显示 -10 还是格式错误？"),
        ("risk", "R-01", "exceptions",
         ["R-01.exceptions", "R-01.acceptance", "decision_table.error_handling"],
         "一元负号与连续运算符冲突", "2+-3 应为 -1 还是格式错误？"),
    ]

    def _baseline(self):
        baseline = normalize_baseline_output(
            mock_baseline_output("做一个校园二手书交易小程序", []),
            idea="做一个校园二手书交易小程序", constraints=[])
        for rid in ("R-02", "R-03"):
            extra = normalize_requirement({
                "id": rid, "text": f"补充需求 {rid}", "name": rid,
                "priority": "must", "actors": ["普通用户"], "trigger": "用户操作",
                "normal_flow": ["执行操作"], "exceptions": ["非法输入提示"],
                "rules": ["按规则执行"], "acceptance": ["操作：执行 → 预期：得到结果"],
                "sources": ["idea"],
            }, req_id=rid, index=len(baseline.requirements))
            baseline.requirements.append(extra)
        return baseline

    def test_six_reports_form_three_root_cause_groups_preserving_all_reports(self):
        baseline = self._baseline()
        context = {"requirement_ids": ["R-01", "R-02", "R-03"],
                   "requirement_draft": baseline.to_agent_json()}
        for idx, (role, req_id, field, target_refs, text, counterexample) in enumerate(self.REPORTS, 1):
            normalized = normalize_review_output({
                "role": role,
                "issues": [{
                    "requirement_id": req_id, "field": field, "kind": "defect",
                    "category": "requirement_defect", "target_refs": target_refs,
                    "requirement_refs": [req_id], "text": text,
                    "consequence": "实现与验收分叉", "suggestion": "统一规则",
                    "counterexample": counterexample, "severity": "major",
                }],
            }, role_id=role, context=context)["issues"][0]
            issue = baseline._create_review_issue(
                normalized, role_id=role, round_no=1,
                version=baseline.version, digest=baseline.hash)
            issue["id"] = f"ISS-{idx:03d}"
            baseline.issues.append(issue)
        groups = baseline.sync_issue_groups([row for row in baseline.issues
                                             if row.get("status") == "open"])
        self.assertEqual(len(groups), 3)
        self.assertEqual(sorted(len(group["reports"]) for group in groups), [2, 2, 2])
        self.assertEqual(len({report["counterexample"] for group in groups
                              for report in group["reports"]}), 6)
        self.assertEqual(len({issue for group in groups for issue in group["issue_ids"]}), 6)


class RuleCoverageRoutingTest(unittest.TestCase):
    def _baseline(self):
        return normalize_baseline_output(
            mock_baseline_output("做一个加法计算器", []),
            idea="做一个加法计算器", constraints=[])

    def _review(self, baseline, **overrides):
        context = {"requirement_ids": ["R-01"],
                   "requirement_draft": baseline.to_agent_json()}
        row = {
            "requirement_id": "R-01", "field": "rules", "kind": "defect",
            "category": "requirement_defect", "target_refs": ["R-01.rules"],
            "requirement_refs": ["R-01"], "text": "输入 8-3-2 的结果不确定",
            "consequence": "实现与验收分叉", "suggestion": "补充规则",
            "counterexample": "8-3-2 可能是 3 也可能是 7", "severity": "major",
        }
        row.update(overrides)
        return normalize_review_output({"role": "ba", "issues": [row]},
                                       role_id="ba", context=context)["issues"][0]

    def test_rule_determined_counterexample_becomes_test_task_without_requirement_change(self):
        baseline = self._baseline()
        item = self._review(
            baseline, rule_status="determined",
            rule_refs=["R-01.rules"], unique_expectation="8-3-2 按左结合为 3",
            preconditions=["数字与减号组成合法表达式"], verification="新增左结合单元测试")
        self.assertEqual(item["category"], "implementation_risk")
        added = baseline.add_reviews("ba", [item], round_no=1)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["status"], "handed_off")
        tasks = baseline.product.get("engineering_tasks") or []
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_type"], "test")
        self.assertEqual(tasks[0]["rule_refs"], ["R-01.rules"])
        self.assertEqual(baseline.version, 1)
        self.assertFalse(baseline.open_issues())

    def test_determined_without_rule_evidence_is_rejected_not_auto_handed_off(self):
        baseline = self._baseline()
        context = {"requirement_ids": ["R-01"],
                   "requirement_draft": baseline.to_agent_json()}
        with self.assertRaises(Exception) as ctx:
            normalize_review_output({"role": "ba", "issues": [{
                "requirement_id": "R-01", "field": "rules", "kind": "defect",
                "category": "requirement_defect", "target_refs": ["R-01.rules"],
                "requirement_refs": ["R-01"], "text": "输入 8-3-2 的结果不确定",
                "consequence": "实现与验收分叉", "suggestion": "补充规则",
                "counterexample": "8-3-2 可能是 3 也可能是 7", "severity": "major",
                "rule_status": "determined"}]}, role_id="ba", context=context)
        self.assertEqual(getattr(ctx.exception, "code", ""), "RULE_EVIDENCE_REQUIRED")

    def test_rule_contradiction_still_enters_requirement_revision(self):
        baseline = self._baseline()
        item = self._review(baseline, rule_status="contradiction")
        self.assertEqual(item["category"], "requirement_defect")
        added = baseline.add_reviews("ba", [item], round_no=1)
        self.assertEqual(added[0]["status"], "open")
        self.assertTrue(baseline.open_issues())


class GroupingPrecisionTest(unittest.TestCase):
    def test_same_field_different_defects_are_not_merged_by_similarity(self):
        baseline = normalize_baseline_output(
            mock_baseline_output("做一个加法计算器", []),
            idea="做一个加法计算器", constraints=[])
        context = {"requirement_ids": ["R-01"],
                   "requirement_draft": baseline.to_agent_json()}
        rows = [
            {"requirement_id": "R-01", "field": "rules", "kind": "defect",
             "category": "requirement_defect", "target_refs": ["R-01.rules"],
             "requirement_refs": ["R-01"], "text": "负数输入未定义",
             "consequence": "实现分叉", "suggestion": "补负数规则",
             "counterexample": "输入 -5+3 会发生什么", "severity": "major"},
            {"requirement_id": "R-01", "field": "rules", "kind": "defect",
             "category": "requirement_defect", "target_refs": ["R-01.rules"],
             "requirement_refs": ["R-01"], "text": "除零错误提示缺失",
             "consequence": "崩溃风险", "suggestion": "补除零规则",
             "counterexample": "输入 1/0 页面是否崩溃", "severity": "major"},
        ]
        for idx, item in enumerate(rows, 1):
            normalized = normalize_review_output({"role": "ba", "issues": [item]},
                                                 role_id="ba", context=context)["issues"][0]
            issue = baseline._create_review_issue(
                normalized, role_id="ba", round_no=1,
                version=baseline.version, digest=baseline.hash)
            issue["id"] = f"ISS-{idx:03d}"
            baseline.issues.append(issue)
        groups = baseline.sync_issue_groups([row for row in baseline.issues
                                             if row.get("status") == "open"])
        self.assertEqual(len(groups), 2)
        self.assertEqual(sorted(len(group["reports"]) for group in groups), [1, 1])

    def test_self_reported_root_cause_key_alone_does_not_merge(self):
        baseline = normalize_baseline_output(
            mock_baseline_output("做一个加法计算器", []),
            idea="做一个加法计算器", constraints=[])
        context = {"requirement_ids": ["R-01"],
                   "requirement_draft": baseline.to_agent_json()}
        rows = [
            {"requirement_id": "R-01", "field": "rules", "kind": "defect",
             "category": "requirement_defect", "target_refs": ["R-01.rules"],
             "requirement_refs": ["R-01"], "text": "负数输入未定义",
             "consequence": "实现分叉", "suggestion": "补负数规则",
             "counterexample": "输入 -5+3 会发生什么", "severity": "major",
             "root_cause_key": "同根因"},
            {"requirement_id": "R-01", "field": "acceptance", "kind": "defect",
             "category": "requirement_defect", "target_refs": ["R-01.acceptance"],
             "requirement_refs": ["R-01"], "text": "界面文案缺失",
             "consequence": "验收不清", "suggestion": "补文案验收",
             "counterexample": "页面空白没有提示", "severity": "major",
             "root_cause_key": "同根因"},
        ]
        for idx, item in enumerate(rows, 1):
            normalized = normalize_review_output({"role": "ba", "issues": [item]},
                                                 role_id="ba", context=context)["issues"][0]
            issue = baseline._create_review_issue(
                normalized, role_id="ba", round_no=1,
                version=baseline.version, digest=baseline.hash)
            issue["id"] = f"ISS-{idx:03d}"
            baseline.issues.append(issue)
        groups = baseline.sync_issue_groups([row for row in baseline.issues
                                             if row.get("status") == "open"])
        self.assertEqual(len(groups), 2)


if __name__ == "__main__":
    unittest.main()
