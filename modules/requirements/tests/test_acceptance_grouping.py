"""验收退化保护与跨角色根因归并的回归。"""

from __future__ import annotations

import json
import unittest

from ideaflow.agents import revision_protocol
from ideaflow.baseline import (
    Baseline, mock_baseline_output, normalize_baseline_output,
    normalize_requirement, normalize_review_output, normalize_revision_output,
    normalize_revision_output_partial,
)
from ideaflow.contracts import ContractError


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

    def test_rev003_replacement_requires_review_instead_of_heuristic_rejection(self):
        baseline, issue = self._baseline()
        version = baseline.version
        rows = self._revision(baseline, issue, {"acceptance": list(self.NEW)})
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.version, version + 1)
        stored = baseline.issue(issue["id"])
        self.assertEqual(stored["status"], "pending_verification")
        self.assertTrue(stored["guidance"]["acceptance_review_required"])
        revision = next(row for row in baseline.revisions if row.get("issue_id") == issue["id"])
        self.assertTrue(revision["acceptance_control"]["pending_independent_review"])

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

    def test_expected_value_change_keeps_stable_id_and_enters_review(self):
        baseline, issue = self._baseline(["操作：点击按钮，预期结果为 7"])
        version = baseline.version
        old_id = baseline.requirement("R-03")["acceptance_ids"][0]
        result = self._apply(baseline, issue, {"changes": {"acceptance": [
            "操作：点击按钮，预期结果为 5"]}})
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertEqual(baseline.version, version + 1)
        updated = baseline.requirement("R-03")
        self.assertEqual(updated["acceptance_ids"][0], old_id)
        stored = baseline.issue(issue["id"])
        self.assertEqual(stored["status"], "pending_verification")
        self.assertTrue(stored["guidance"]["acceptance_review_required"])
        revision = next(row for row in baseline.revisions if row.get("issue_id") == issue["id"])
        self.assertTrue(revision["acceptance_control"]["pending_independent_review"])
        # 仅凭 mapping 也不能伪造复核通过，仍需独立复核。
        baseline2, issue2 = self._baseline(["操作：点击按钮，预期结果为 7"])
        mapping = {"acceptance_mapping": [{
            "from": "操作：点击按钮，预期结果为 7",
            "to": "操作：点击按钮，预期结果为 5",
            "reason": "模型自称等价"}]}
        result2 = self._apply(baseline2, issue2, {
            "changes": {"acceptance": ["操作：点击按钮，预期结果为 5"]},
            **mapping})
        self.assertEqual(result2["applied"], [issue2["id"]])
        stored2 = baseline2.issue(issue2["id"])
        self.assertTrue(stored2["guidance"]["acceptance_review_required"])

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


class AcceptanceRevisionReliabilityTest(unittest.TestCase):
    OLD = [
        "开放期进入选课页 → 列出当前学期课程且选退课按钮可用",
        "点击选课 → 课表新增该课并提示成功",
        "点击退课 → 课表移除该课并提示成功，关联成绩与学分按R-09回滚",
        "关闭选课后进入选课页 → 入口禁用并显示未开放提示",
        "选课冲突或名额满 → 即时失败提示且不产生选课",
        "开放期选课 → 无名额满或时间冲突校验，选课成功并记录提示成功",
    ]

    def _baseline(self, constraints=None):
        requirement = normalize_requirement({
            "id": "R-07", "name": "学生选课退课", "text": "学生浏览课程并选课退课",
            "priority": "must", "actors": ["学生"], "trigger": "进入选课页",
            "normal_flow": ["点击选课", "系统记录并提示"], "exceptions": ["选课未开放时提示"],
            "rules": ["本版不校验名额满与时间冲突"],
            "acceptance": list(self.OLD), "sources": ["idea"],
        }, req_id="R-07", index=0)
        baseline = Baseline(idea="多页面教务系统", product={"goal": "教务系统"},
                            requirements=[requirement], constraints=list(constraints or []))
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-07",
            field_name="acceptance", kind="defect",
            text="R-07 验收『选课冲突或名额满 → 即时失败提示且不产生选课』与不校验名额满冲突",
            consequence="同一选课结果两种口径无法判定",
            suggestion="统一按本版不校验名额满处理",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-07.acceptance", "R-07.rules"],
                   "requirement_refs": ["R-07"], "rule_status": "contradiction",
                   "counterexample": "开放期选课：规则说成功，验收说名额满失败，结果矛盾"})[0]
        other = baseline._ensure_issue(
            role_id="skeptic", round_no=1, requirement_id="R-07",
            field_name="exceptions", kind="defect",
            text="名额满异常无前提", consequence="异常不可判定",
            suggestion="移除名额满失败异常", severity="major", blocking=True,
            extra={"target_refs": ["R-07.exceptions", "R-07.acceptance"],
                   "requirement_refs": ["R-07"], "rule_status": "contradiction"})[0]
        return baseline, issue, other

    def _context(self, baseline, issues):
        return {"issue_ids": [row["id"] for row in issues],
                "requirement_ids": ["R-07"], "issues": issues,
                "requirement_draft": baseline.to_agent_json(),
                "baseline_version": baseline.version, "baseline_hash": baseline.hash}

    def test_saved_acceptance_field_errors_repair_without_rewriting_other_patch(self):
        baseline, issue, other = self._baseline()
        ids = baseline.requirement("R-07")["acceptance_ids"]
        context = self._context(baseline, [issue, other])
        other_revision = {
            "issue_id": other["id"], "action": "accept", "requirement_id": "R-07",
            "changes": {"exceptions": ["选课未开放时提示并禁用入口"]},
            "reason": "移除无前提异常", "policy": "default",
        }
        saved_error_ops = [
            {"id": "R-07-AC-05", "action": "delete",
             "text": self.OLD[4], "reason": "删除冲突验收"},
            {"id": self.OLD[4], "action": "remove",
             "text": self.OLD[4], "reason": "正文被误填进 ID"},
            {"action": "remove", "text": self.OLD[4],
             "reason": "漏填 ID 但给出原验收正文"},
        ]
        for index, op in enumerate(saved_error_ops):
            raw = {"revisions": [{
                "issue_id": issue["id"], "action": "accept", "requirement_id": "R-07",
                "acceptance_changes": [dict(op)], "reason": "统一口径", "policy": "default",
            }, dict(other_revision)]}
            with self.subTest(case=index):
                # 非法验收 ID 不再被模糊映射到 ACC 编号；同批另一条合法修订必须保留。
                partial = normalize_revision_output_partial(raw, context=context)
                self.assertEqual(partial["accepted_issue_ids"], [other["id"]])
                self.assertEqual(partial["missing_issue_ids"], [issue["id"]])
                self.assertTrue(partial["row_errors"])
                self.assertIn(
                    partial["row_errors"][0]["code"],
                    {"UNKNOWN_ACCEPTANCE_ITEM", "INVALID_FIELD"})
                self.assertEqual(len(partial["revisions"]), 1)
                self.assertEqual(partial["revisions"][0]["issue_id"], other["id"])
                self.assertEqual(partial["revisions"][0]["changes"]["exceptions"],
                                 ["选课未开放时提示并禁用入口"])
                self.assertNotIn(ids[4], json.dumps(partial["revisions"][0]))

    def test_saved_r4_conflict_acceptance_revision_requires_mapping_and_review(self):
        baseline, issue, other = self._baseline()
        ids = baseline.requirement("R-07")["acceptance_ids"]
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-07",
            "changes": {}, "acceptance_changes": [{
                "id": ids[4], "action": "remove", "text": self.OLD[4],
                "reason": "与R-07.rules及非目标不校验名额满口径冲突"}],
            "target_refs": ["R-07.acceptance", "R-07.rules"],
            "requirement_refs": ["R-07"],
            "unchanged_refs": [{"ref": "R-07.rules", "reason": "规则已明确不校验名额满"}],
            "proposed_resolution": "删除冲突验收", "verification": "选课不再出现名额满失败",
            "reason": "消除名额满矛盾", "policy": "default",
        }]}
        rows = normalize_revision_output(raw, context=self._context(baseline, [issue]))["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        updated = baseline.requirement("R-07")
        self.assertNotIn(ids[4], updated["acceptance_ids"])
        self.assertTrue(any(row.get("id") == ids[4]
                            for row in updated.get("acceptance_history") or []))
        stored = baseline.issue(issue["id"])
        self.assertEqual(stored["status"], "pending_verification")
        self.assertTrue(stored["guidance"]["acceptance_review_required"])
        revision = next(row for row in baseline.revisions if row.get("issue_id") == issue["id"])
        self.assertTrue(revision["acceptance_control"]["pending_independent_review"])
        self.assertEqual(revision["acceptance_control"]["source_issue"], issue["id"])

        # 没有来源矛盾问题、只有普通映射时仍不能绕过覆盖保护。
        plain, plain_issue, _ = self._baseline()
        plain.issue(plain_issue["id"]).pop("rule_status", None)
        plain.issue(plain_issue["id"])["kind"] = "defect"
        raw_plain = {"revisions": [{
            "issue_id": plain_issue["id"], "action": "accept", "requirement_id": "R-07",
            "acceptance_changes": [{
                "id": plain.requirement("R-07")["acceptance_ids"][4],
                "action": "remove", "text": self.OLD[4], "reason": "模型自称可删除"}],
            "acceptance_mapping": [{
                "from": plain.requirement("R-07")["acceptance_ids"][4],
                "to": self.OLD[5], "reason": "模型自称等价"}],
            "target_refs": ["R-07.acceptance", "R-07.rules"],
            "requirement_refs": ["R-07"],
            "unchanged_refs": [{"ref": "R-07.rules", "reason": "规则未变"}],
            "reason": "普通删除", "policy": "default",
        }]}
        rows_plain = normalize_revision_output(
            raw_plain, context=self._context(plain, [plain_issue]))["revisions"]
        rejected = plain.apply_revisions(rows_plain, round_no=1)
        self.assertEqual(rejected["applied"], [])
        self.assertEqual(rejected["rejected"][0]["code"], "ACCEPTANCE_COVERAGE_LOST")

    def test_grouped_issue_revision_rows_all_apply_in_same_batch(self):
        baseline, issue, other = self._baseline()
        groups = baseline.sync_issue_groups([issue, other])
        self.assertTrue(groups)
        ids = baseline.requirement("R-07")["acceptance_ids"]
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-07",
            "acceptance_changes": [{
                "id": ids[4], "action": "remove", "text": self.OLD[4],
                "reason": "与规则及非目标冲突"}],
            "target_refs": ["R-07.acceptance", "R-07.rules"], "requirement_refs": ["R-07"],
            "unchanged_refs": [{"ref": "R-07.rules", "reason": "规则一致"}],
            "reason": "移除矛盾验收", "policy": "default",
        }, {
            "issue_id": other["id"], "action": "accept", "requirement_id": "R-07",
            "changes": {"exceptions": ["选课未开放时提示并禁用入口"]},
            "target_refs": ["R-07.exceptions", "R-07.acceptance"],
            "requirement_refs": ["R-07"],
            "unchanged_refs": [{"ref": "R-07.acceptance", "reason": "由同组修订移除矛盾项"}],
            "reason": "移除无前提异常", "policy": "default",
        }]}
        rows = normalize_revision_output(
            raw, context=self._context(baseline, [issue, other]))["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(set(result["applied"]), {issue["id"], other["id"]}, result["rejected"])
        updated = baseline.requirement("R-07")
        self.assertEqual(updated["exceptions"], ["选课未开放时提示并禁用入口"])
        self.assertNotIn(ids[4], updated["acceptance_ids"])

    def test_controlled_change_cannot_weaken_hard_constraint(self):
        baseline, issue, _ = self._baseline(constraints=["禁止使用外部数据库"])
        ids = baseline.requirement("R-07")["acceptance_ids"]
        new_text = "点击选课 → 从外部数据库读取课程并显示成功"
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-07",
            "acceptance_changes": [{
                "id": ids[4], "action": "update", "text": new_text,
                "reason": "改为外部数据库以统一口径"}],
            "acceptance_mapping": [{
                "from": ids[4], "to": new_text, "reason": "修改验收"}],
            "target_refs": ["R-07.acceptance", "R-07.rules"],
            "requirement_refs": ["R-07"],
            "unchanged_refs": [{"ref": "R-07.rules", "reason": "规则未变"}],
            "reason": "修改验收", "policy": "default",
        }]}
        rows = normalize_revision_output(raw, context=self._context(baseline, [issue]))["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        self.assertEqual(result["rejected"][0]["code"], "ACCEPTANCE_COVERAGE_LOST")
        self.assertIn("硬约束", result["rejected"][0]["reason"])

    def test_protocol_injects_catalog_and_uses_actual_target_acceptance(self):
        baseline, issue, _ = self._baseline()
        ids = baseline.requirement("R-07")["acceptance_ids"]
        draft = baseline.task_view_draft()
        self.assertIn("acceptance_ids", draft["requirements"][0])
        catalog = baseline.acceptance_catalog([issue])
        self.assertEqual([row["id"] for row in catalog["R-07"]], ids)
        context = self._context(baseline, [issue])
        context["requirement_draft"] = draft
        context["acceptance_catalog"] = catalog
        hint, rule = revision_protocol(context)
        parsed = json.loads(hint)
        revision = parsed["revisions"][0]
        self.assertEqual(revision["acceptance_changes"][0]["id"], ids[4])
        self.assertEqual(revision["acceptance_mapping"][0]["from"], ids[4])
        self.assertIn("context.acceptance_catalog", rule)
        for phrase in ("add/update/remove/keep", "delete", "acceptance_mapping", "硬约束"):
            self.assertIn(phrase, rule)

    def _cross_requirement_baseline(self):
        r3 = normalize_requirement({
            "id": "R-03", "name": "选课开关控制", "text": "管理员控制当前学期选课开关",
            "priority": "must", "actors": ["管理员"], "trigger": "切换选课开关",
            "normal_flow": ["管理员切换当前学期选课开关"], "exceptions": ["状态保存失败提示"],
            "rules": ["选课开关决定学生能否选退课"],
            "acceptance": ["管理员关闭开关 → 学生选退课被阻止并提示"],
            "sources": ["idea"],
        }, req_id="R-03", index=0)
        r4 = normalize_requirement({
            "id": "R-04", "name": "一键恢复示例数据", "text": "管理员一键恢复初始示例数据",
            "priority": "must", "actors": ["管理员"], "trigger": "点击恢复并确认",
            "normal_flow": ["恢复写入多学期课程、成绩、在读课程、教师班级"],
            "exceptions": ["取消确认不改变数据"],
            "rules": ["恢复覆盖选课与成绩"],
            "acceptance": ["管理员确认恢复 → 选课与成绩重置为初始示例数据并提示成功"],
            "sources": ["idea"],
        }, req_id="R-04", index=1)
        baseline = Baseline(idea="做一个本地教务系统", product={"goal": "教务管理"},
                            requirements=[r3, r4])
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-04",
            field_name="general", kind="defect",
            text="R-04 恢复覆盖范围自相矛盾：normal_flow 写入多学期数据，"
                 "rules 与 ACC-R-04-02 仅覆盖选课与成绩；R-03 选课开关未列入恢复范围",
            consequence="恢复后是否清除新增课程无法判定", suggestion="统一恢复覆盖范围",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-04.normal_flow", "R-04.rules",
                                   "R-04.acceptance", "R-03.rules"],
                   "requirement_refs": ["R-04", "R-03"],
                   "rule_status": "contradiction"})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-03", "R-04"],
            "issues": [issue], "requirement_draft": baseline.task_view_draft(),
            "acceptance_catalog": baseline.acceptance_catalog([issue]),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        return baseline, issue, context

    def test_cross_requirement_acceptance_and_rule_protocol_self_check_passes(self):
        baseline, issue, context = self._cross_requirement_baseline()
        hint, rule = revision_protocol(context)
        parsed = json.loads(hint)
        revision = parsed["revisions"][0]
        self.assertEqual(revision.get("acceptance_requirement_id"), "R-04")
        self.assertIn("R-04", revision["requirement_changes"])
        self.assertIn("R-03", revision["requirement_changes"])
        self.assertEqual(revision["acceptance_changes"][0]["id"], "ACC-R-04-01")
        self.assertIn("acceptance_requirement_id", rule)
        normalized = normalize_revision_output(parsed, context=context)["revisions"]
        self.assertEqual(normalized[0]["acceptance_requirement_id"], "R-04")
        self.assertEqual(normalized[0]["acceptance_changes"][0]["requirement_id"], "R-04")

        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept",
            "requirement_changes": {
                "R-04": {
                    "normal_flow": ["恢复写入多学期课程、成绩、在读课程、教师班级与选课开关"],
                    "rules": ["恢复覆盖课程、成绩、选课记录与选课开关"],
                },
                "R-03": {"rules": ["管理员控制选课开关，开关状态纳入一键恢复范围"]},
            },
            "acceptance_requirement_id": "R-04",
            "acceptance_changes": [{
                "id": "ACC-R-04-01", "action": "update",
                "text": "管理员确认恢复 → 课程、成绩、选课记录与选课开关重置为初始示例数据",
                "reason": "原验收仅覆盖选课与成绩，与恢复范围矛盾"}],
            "acceptance_mapping": [{
                "from": "ACC-R-04-01",
                "to": "管理员确认恢复 → 课程、成绩、选课记录与选课开关重置为初始示例数据",
                "reason": "恢复范围统一"}],
            "target_refs": ["R-04.normal_flow", "R-04.rules",
                            "R-04.acceptance", "R-03.rules"],
            "requirement_refs": ["R-04", "R-03"],
            "reason": "统一恢复范围", "policy": "default",
        }]}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertIn("选课开关", " ".join(baseline.requirement("R-03")["rules"]))
        self.assertIn("选课开关", baseline.requirement("R-04")["acceptance"][0])
        owners = {row.get("requirement_id") for row in baseline.revisions
                  if row.get("issue_id") == issue["id"]}
        self.assertEqual(owners, {"R-03", "R-04"})

    def test_multi_requirement_acceptance_changes_are_organized_by_owner(self):
        r3 = normalize_requirement({
            "id": "R-03", "name": "选课开关控制", "text": "管理员控制选课开关",
            "priority": "must", "actors": ["管理员"], "trigger": "切换开关",
            "normal_flow": ["切换开关"], "exceptions": ["保存失败提示"],
            "rules": ["开关影响选退课"],
            "acceptance": ["管理员关闭开关 → 学生选退课被阻止并提示"],
            "sources": ["idea"],
        }, req_id="R-03", index=0)
        r4 = normalize_requirement({
            "id": "R-04", "name": "一键恢复示例数据", "text": "管理员一键恢复示例数据",
            "priority": "must", "actors": ["管理员"], "trigger": "点击恢复",
            "normal_flow": ["恢复初始数据"], "exceptions": ["取消不改变数据"],
            "rules": ["恢复覆盖课程与成绩"],
            "acceptance": ["管理员确认恢复 → 数据重置为初始示例数据并提示成功"],
            "sources": ["idea"],
        }, req_id="R-04", index=1)
        baseline = Baseline(idea="做一个本地教务系统", product={"goal": "教务管理"},
                            requirements=[r3, r4])
        issue = baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-04",
            field_name="general", kind="defect",
            text="恢复范围与选课开关的验收口径都需要统一",
            consequence="两条验收口径不一致", suggestion="按所属需求分别修订验收",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-04.acceptance", "R-03.acceptance"],
                   "requirement_refs": ["R-04", "R-03"],
                   "rule_status": "contradiction"})[0]
        context = {
            "issue_ids": [issue["id"]], "requirement_ids": ["R-03", "R-04"],
            "issues": [issue], "requirement_draft": baseline.task_view_draft(),
            "acceptance_catalog": baseline.acceptance_catalog([issue]),
            "baseline_version": baseline.version, "baseline_hash": baseline.hash,
        }
        hint, _rule = revision_protocol(context)
        revision = json.loads(hint)["revisions"][0]
        self.assertIsInstance(revision["acceptance_changes"], dict)
        self.assertEqual(set(revision["acceptance_changes"]), {"R-03", "R-04"})
        rows = normalize_revision_output(json.loads(hint), context=context)["revisions"]
        self.assertEqual(
            {op["requirement_id"] for op in rows[0]["acceptance_changes"]},
            {"R-03", "R-04"})
        result = baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        self.assertIn("修订后的完整验收文本", baseline.requirement("R-03")["acceptance"][0])
        self.assertIn("修订后的完整验收文本", baseline.requirement("R-04")["acceptance"][0])

    def test_acceptance_id_from_other_requirement_or_missing_is_still_rejected(self):
        baseline, issue, context = self._cross_requirement_baseline()
        for bad_id in ("ACC-R-03-01", "ACC-R-04-99"):
            raw = {"revisions": [{
                "issue_id": issue["id"], "action": "accept",
                "requirement_id": "R-04",
                "acceptance_requirement_id": "R-04",
                "acceptance_changes": [{
                    "id": bad_id, "action": "remove", "text": "原验收",
                    "reason": "尝试删除"}],
                "target_refs": ["R-04.acceptance"], "requirement_refs": ["R-04"],
                "reason": "删除验收", "policy": "default",
            }]}
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ContractError) as caught:
                    normalize_revision_output(raw, context=context)
                self.assertEqual(caught.exception.code, "UNKNOWN_ACCEPTANCE_ITEM")

        # 归属正确但把其他需求的验收 ID 塞进 R-04 目录，同样拒绝。
        wrong_owner = {"revisions": [{
            "issue_id": issue["id"], "action": "accept",
            "requirement_id": "R-04",
            "acceptance_requirement_id": "R-03",
            "acceptance_changes": [{
                "id": "ACC-R-04-01", "action": "remove", "text": "原验收",
                "reason": "冒用 R-03 目录"}],
            "target_refs": ["R-04.acceptance"], "requirement_refs": ["R-04"],
            "reason": "冒用目录", "policy": "default",
        }]}
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output(wrong_owner, context=context)
        self.assertEqual(caught.exception.code, "UNKNOWN_ACCEPTANCE_ITEM")

        # 同时改 R-03/R-04 规则但未显式绑定验收所属需求：不能回退到空目录猜测。
        missing_binding = {"revisions": [{
            "issue_id": issue["id"], "action": "accept",
            "requirement_changes": {
                "R-04": {"rules": ["恢复覆盖选课与成绩"]},
                "R-03": {"rules": ["开关纳入恢复范围"]},
            },
            "acceptance_changes": [{
                "id": "ACC-R-04-01", "action": "remove", "text": "原验收",
                "reason": "未绑定所属需求"}],
            "target_refs": ["R-04.rules", "R-03.rules", "R-04.acceptance"],
            "requirement_refs": ["R-04", "R-03"],
            "reason": "未绑定", "policy": "default",
        }]}
        # 问题本身没有可唯一确定验收归属的 target_refs 时，也不能按问题主归属猜测。
        context_without_target = json.loads(json.dumps(context, ensure_ascii=False))
        context_without_target["issues"][0]["target_refs"] = ["R-04.rules", "R-03.rules"]
        with self.assertRaises(ContractError) as caught:
            normalize_revision_output(missing_binding, context=context_without_target)
        self.assertEqual(caught.exception.code, "INVALID_FIELD")
        self.assertIn("显式绑定", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
