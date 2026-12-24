"""规格粒度、验收整理、共享资源与交接视图的生产路径回归。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.audit import audit_spec
from ideaflow.baseline import Baseline, normalize_requirement
from ideaflow.drafts import run_groups
from ideaflow.features import normalize_features
from ideaflow.reviews import review_all
from ideaflow.snapshot import build
from ideaflow.spec import build_spec, collect_shared_resources
from ideaflow.spec_doc import build_handoff_views, export_spec, verify_export

from tests.test_closed_loop_baseline import baseline, requirement


def _simple_spec(requirements_count: int = 1, *, constraints=None,
                 features_count: int | None = None):
    raw = "\n".join(f"学生可以完成第 {index} 项业务操作并看到结果。"
                    for index in range(1, requirements_count + 1))
    snapshot = build(raw, constraints=list(constraints or [])).confirm("测试负责人")
    features = {"features": [{
        "id": f"F-{index:02d}",
        "name": f"业务能力{index}",
        "description": f"第 {index} 项业务能力",
        "source_refs": [snapshot.requirements[(index - 1) % len(snapshot.requirements)]["id"]],
        "inferred": False, "priority": "high",
    } for index in range(1, (features_count or 0) + 1)]} if features_count else None
    drafts = run_groups(snapshot, features=features)
    spec = build_spec(snapshot, drafts, review_all(snapshot, drafts),
                      features=features)
    return snapshot, spec


def _features_spec(feature_rows):
    b = baseline(requirements=[
        requirement("R-01", name="录入成绩", text="教师录入学生成绩",
                    acceptance=["输入：教师提交成绩 → 预期：成绩保存成功"]),
        requirement("R-02", name="查询成绩", text="学生查询个人成绩",
                    acceptance=["输入：学生查询成绩 → 预期：显示个人成绩"]),
    ])
    b.publish()
    snapshot = b.to_snapshot("成绩管理").confirm("测试负责人")
    context = {"snapshot": snapshot.to_json(), "claims": [], "options": []}
    normalized = normalize_features({"features": feature_rows}, context)["features"]
    for index, row in enumerate(normalized, 1):
        row["id"] = f"F-{index:02d}"
    feature_payload = {"features": normalized}
    drafts = run_groups(snapshot, features=feature_payload)
    spec = build_spec(snapshot, drafts, review_all(snapshot, drafts),
                      features=feature_payload)
    return snapshot, spec, normalized


class SpecGranularityTest(unittest.TestCase):
    def test_single_feature_produces_single_business_module(self):
        _snapshot, spec, normalized = _features_spec([{
            "name": "成绩录入", "description": "教师录入并保存成绩",
            "source_refs": ["R-01", "R-02"], "inferred": False, "priority": "high",
        }])
        self.assertEqual(len(normalized), 1)
        self.assertEqual(len(spec.modules), 1)
        self.assertEqual(spec.modules[0]["name"], "成绩录入")

    def test_related_features_with_same_module_key_share_one_module(self):
        _snapshot, spec, _normalized = _features_spec([
            {"name": "录入成绩", "description": "教师录入学生成绩，保存到 grade_entry.py",
             "source_refs": ["R-01"], "inferred": False, "priority": "high",
             "module_key": "grade", "module_name": "成绩管理"},
            {"name": "查询成绩", "description": "学生查询个人成绩，读取 grade_query.py",
             "source_refs": ["R-02"], "inferred": False, "priority": "high",
             "module_key": "grade", "module_name": "成绩管理"},
        ])
        self.assertEqual(len(spec.modules), 1)
        module = spec.modules[0]
        self.assertEqual(module["name"], "成绩管理")
        self.assertEqual(module["requirement_ids"], ["R-01", "R-02"])
        self.assertTrue(module["interfaces"])
        self.assertIn("grade_entry.py", module["write_paths"])
        self.assertIn("grade_query.py", module["write_paths"])
        self.assertEqual(len(module["acceptance_items"]), 2)
        self.assertEqual({row["requirement_id"] for row in spec.acceptance},
                         {"R-01", "R-02"})
        self.assertEqual({row["requirement_id"] for row in spec.mapping},
                         {"R-01", "R-02"})
        self.assertTrue(all(row["module_ids"] == [module["id"]]
                            for row in spec.mapping))

    def test_independent_module_keys_stay_separate(self):
        _snapshot, spec, _normalized = _features_spec([
            {"name": "录入成绩", "description": "教师录入学生成绩",
             "source_refs": ["R-01"], "inferred": False, "priority": "high",
             "module_key": "entry"},
            {"name": "查询成绩", "description": "学生查询个人成绩",
             "source_refs": ["R-02"], "inferred": False, "priority": "high",
             "module_key": "query"},
        ])
        self.assertEqual(len(spec.modules), 2)
        self.assertEqual([row["name"] for row in spec.modules],
                         ["录入成绩", "查询成绩"])

    def test_similar_names_without_boundary_are_not_merged_by_name(self):
        _snapshot, spec, _normalized = _features_spec([
            {"name": "成绩录入", "description": "教师录入学生成绩",
             "source_refs": ["R-01"], "inferred": False, "priority": "high"},
            {"name": "成绩查询", "description": "学生查询个人成绩",
             "source_refs": ["R-02"], "inferred": False, "priority": "high"},
        ])
        self.assertEqual(len(spec.modules), 2)

    def test_feature_shared_resources_flow_into_contract_and_audit(self):
        shared_owner = [{
            "id": "grade_store", "kind": "database_schema", "role": "owner",
            "contract_version": "v1", "access_interface": "grade_store_api",
            "contract": {"grades": ["student_id", "score"]},
        }]
        shared_consumer = [{
            "id": "grade_store", "kind": "database_schema", "role": "consumer",
            "owner_module": "entry", "contract_version": "v1",
            "access_interface": "grade_store_api",
        }]
        snapshot, spec, normalized = _features_spec([
            {"name": "录入成绩", "description": "教师录入学生成绩",
             "source_refs": ["R-01"], "inferred": False, "priority": "high",
             "module_key": "entry", "module_name": "成绩录入",
             "shared_resources": shared_owner},
            {"name": "查询成绩", "description": "学生查询个人成绩",
             "source_refs": ["R-02"], "inferred": False, "priority": "high",
             "module_key": "query", "module_name": "成绩查询",
             "shared_resources": shared_consumer},
        ])
        self.assertEqual(normalized[0]["shared_resources"][0]["id"], "grade_store")
        resources = spec.delivery_contract.get("shared_resources") or []
        self.assertEqual(len(resources), 1)
        resource = resources[0]
        self.assertEqual(resource["id"], "grade_store")
        self.assertEqual(resource["owner_module"], spec.modules[0]["id"])
        self.assertIn(spec.modules[1]["id"], resource["consumer_modules"])
        self.assertEqual(resource["access_interface"], "grade_store_api")
        self.assertEqual(resource["contract_version"], "v1")
        audit = audit_spec(spec, snapshot)
        shared_issues = [row for row in audit["issues"]
                         if str(row["type"]).startswith("SHARED_RESOURCE")]
        self.assertEqual(shared_issues, [])

    def test_feature_shared_resource_conflicts_are_detected(self):
        from ideaflow.contracts import ContractError

        with self.assertRaises(ContractError) as caught:
            _features_spec([
                {"name": "录入成绩", "description": "教师录入学生成绩",
                 "source_refs": ["R-01"], "inferred": False, "priority": "high",
                 "module_key": "entry",
                 "shared_resources": [{
                     "id": "grade_store", "role": "owner",
                     "contract_version": "v1", "access_interface": "grade_store_api",
                 }]},
                {"name": "查询成绩", "description": "学生查询个人成绩",
                 "source_refs": ["R-02"], "inferred": False, "priority": "high",
                 "module_key": "query",
                 "shared_resources": [{
                     "id": "grade_store", "role": "consumer",
                     "owner_module": "entry", "contract_version": "v2",
                     "access_interface": "grade_store_api_v2",
                 }]},
            ])
        self.assertEqual(caught.exception.code, "DRAFT_DESIGN_INCOMPLETE")
        tasks = (caught.exception.detail or {}).get("design_repair_tasks") or []
        self.assertIn("SHARED_RESOURCE_CONTRACT_CONFLICT",
                      {row.get("type") for row in tasks})

    def test_small_cli_requirement_is_not_expanded_by_fixed_modules(self):
        snapshot, spec = _simple_spec(1)
        self.assertEqual(len(snapshot.requirements), 1)
        self.assertEqual(len(spec.modules), 1)
        names = {row["name"] for row in spec.modules}
        self.assertFalse(names & {"Web 接口后端", "Web 页面结构", "Web 前端脚本",
                                  "Web 页面样式"})
        self.assertTrue(all(row["acceptance_items"] for row in spec.modules))

    def test_complex_requirements_keep_needed_modules_beyond_old_limit(self):
        snapshot, spec = _simple_spec(14)
        self.assertEqual(len(snapshot.requirements), 14)
        self.assertEqual(len(spec.modules), 14)
        _snapshot2, feature_spec = _simple_spec(14, features_count=14)
        self.assertEqual(len(feature_spec.modules) >= 14, True)

    def test_web_support_modules_are_complete_and_not_duplicated(self):
        from ideaflow.spec import build_spec as real_build_spec
        from ideaflow.drafts import run_groups as real_run_groups
        from ideaflow.reviews import review_all as real_review_all
        web_snapshot = build("做一个浏览器便签网页，可以提交内容并查看列表。").confirm("测试")
        features = {"features": [{
            "id": "F-01", "name": "提交并查看便签", "description": "提交便签并显示列表",
            "source_refs": [web_snapshot.requirements[0]["id"]],
            "inferred": False, "priority": "high"}]}
        web_drafts = real_run_groups(web_snapshot, features=features)
        web_spec = real_build_spec(web_snapshot, web_drafts,
                                   real_review_all(web_snapshot, web_drafts),
                                   features=features)
        support = [row for row in web_spec.modules
                   if "web_backend.py" in (row.get("write_paths") or [])
                   or any(str(path).startswith("web/") for path in row.get("write_paths") or [])]
        self.assertTrue(support)
        for module in support:
            self.assertIn("技术支撑模块", module["responsibility"])
            self.assertTrue(module["interfaces"])
            self.assertTrue(module["depends_on"])
        paths = [path for row in web_spec.modules for path in row.get("write_paths") or []]
        self.assertEqual(len(paths), len(set(paths)))
        # 页面/脚本重复追加不会产生同名模块。
        names = [row["name"] for row in web_spec.modules]
        self.assertEqual(len(names), len(set(names)))

    def test_same_condition_action_result_acceptance_merges_before_freeze(self):
        dup = "输入：点击提交按钮 → 预期：列表显示新记录"
        b = baseline(requirements=[requirement(acceptance=[
            dup,
            " 输入：点击提交按钮 → 预期：列表显示新记录 ",
            "输入：点击提交按钮 → 预期：列表显示两条新记录",
            "输入：空输入点击提交按钮 → 预期：列表显示错误提示",
        ])])
        b.publish()
        snapshot = b.to_snapshot("提交记录").confirm("测试负责人")
        item = next(row for row in snapshot.requirements if row["id"] == "R-01")
        self.assertEqual(len(item["acceptance"]), 3)
        self.assertEqual(item["acceptance"][0], dup)
        self.assertEqual(item["acceptance"][1], "输入：点击提交按钮 → 预期：列表显示两条新记录")
        merges = (snapshot.product or {}).get("acceptance_merges") or []
        self.assertTrue(merges)
        self.assertEqual(merges[0]["kept_text"], dup)
        self.assertEqual(len(merges[0]["merged"]), 1)
        self.assertTrue(merges[0]["merged_ids"])
        # 不同边界/结果的条目没有被误合并。
        self.assertEqual(len(item["acceptance"]), 3)

    def test_normalize_requirement_records_duplicate_mapping(self):
        req = normalize_requirement({
            "id": "R-03", "text": "提交并显示记录", "name": "记录",
            "priority": "must", "actors": ["用户"], "trigger": "点击提交",
            "normal_flow": ["点击提交"], "exceptions": ["非法输入提示"],
            "rules": ["保存记录"], "sources": ["idea"],
            "acceptance": ["输入：点击提交 → 预期：列表显示新记录",
                           "输入：点击提交 → 预期：列表显示新记录",
                           "输入：点击提交 → 预期：列表不显示记录"],
        }, req_id="R-03", index=0)
        self.assertEqual(len(req["acceptance"]), 2)
        self.assertTrue(req.get("acceptance_merges"))
        self.assertEqual(req["acceptance_merges"][0]["kept_id"],
                         req["acceptance_ids"][0])

    def test_overlapping_modules_only_create_review_item_not_auto_merge(self):
        snapshot, spec = _simple_spec(2)
        spec.modules[1]["responsibility"] = spec.modules[0]["responsibility"]
        spec.modules[1]["write_paths"] = list(spec.modules[0]["write_paths"])
        before = len(spec.modules)
        audit = audit_spec(spec, snapshot)
        overlap = [row for row in audit["issues"] if row["type"] == "MODULE_OVERLAP"]
        self.assertTrue(overlap)
        self.assertTrue(overlap[0].get("review_required"))
        self.assertEqual(len(spec.modules), before)


class ConstraintAndSharedResourceTest(unittest.TestCase):
    def test_stdlib_constraint_blocks_flask_decision_before_publish(self):
        snapshot, spec = _simple_spec(1, constraints=["仅用 Python 标准库"])
        decision = spec.decisions[0]
        decision["choice"] = "使用 Flask 提供本机 HTTP 服务"
        audit = audit_spec(spec, snapshot)
        hits = [row for row in audit["issues"] if row["type"] == "CONSTRAINT_VIOLATION"]
        self.assertTrue(hits)
        hit = next(row for row in hits if row.get("severity") == "blocking")
        self.assertIn("仅用 Python 标准库", hit["message"])
        self.assertIn("Flask", hit["message"])
        self.assertTrue(hit.get("blocking"))
        self.assertEqual(len(hit["evidence"].get("conflict_sides") or []), 2)
        self.assertFalse(audit["passed"])
        self.assertFalse(audit["ready_for_coding"])

    def test_textual_dependency_mention_goes_to_targeted_review(self):
        snapshot, spec = _simple_spec(1, constraints=["仅用 Python 标准库"])
        for decision in spec.decisions:
            decision["choice"] = "使用 Python 标准库 http.server 提供接口"
        spec.modules[0]["responsibility"] = "业务模块职责说明中提到了 Flask 作为对照"
        audit = audit_spec(spec, snapshot)
        hits = [row for row in audit["issues"]
                if row["type"] == "CONSTRAINT_UNCERTAIN"
                and any("仅用 Python 标准库" in (str(item.get("constraint") or "")
                                                 if isinstance(item, dict) else str(item))
                        for item in [row["evidence"]])]
        self.assertTrue(hits, audit["issues"])
        hit = hits[0]
        self.assertTrue(hit.get("review_required"))
        self.assertFalse(hit.get("blocking"))
        self.assertNotEqual(hit["severity"], "blocking")
        blocking = [row for row in audit["issues"]
                    if row["type"] == "CONSTRAINT_VIOLATION"
                    and row.get("severity") == "blocking"]
        self.assertEqual(blocking, [])
        self.assertFalse(audit["ready_for_coding"])

    def test_structured_dependency_declaration_blocks_under_stdlib_constraint(self):
        snapshot, spec = _simple_spec(1, constraints=["仅用 Python 标准库"])
        for decision in spec.decisions:
            decision["choice"] = "使用 Python 标准库实现业务逻辑"
        spec.decisions[0]["external_dependencies"] = ["flask"]
        audit = audit_spec(spec, snapshot)
        hits = [row for row in audit["issues"]
                if row["type"] == "CONSTRAINT_VIOLATION" and row.get("blocking")]
        self.assertTrue(hits, audit["issues"])
        self.assertFalse(audit["ready_for_coding"])

    def test_history_or_declined_framework_mention_does_not_false_block(self):
        snapshot, spec = _simple_spec(1, constraints=["仅用 Python 标准库"])
        for decision in spec.decisions:
            decision["choice"] = "使用 Python 标准库 http.server 提供接口"
        for module in spec.modules:
            module["responsibility"] = "使用 Python 标准库实现业务逻辑"
            for interface in module.get("interfaces") or []:
                interface["input_contract"] = "标准库输入"
                interface["output_contract"] = "标准库输出"
        spec.not_adopted = [{"scope": "框架", "choice": "曾评估使用 Flask 但未采纳"}]
        spec.decisions.append({
            "id": "DEC-OLD", "scope": "历史方案", "choice": "使用 Flask 提供接口",
            "reason": "历史方案未采纳", "requirement_ids": ["R-01"],
            "draft_ids": ["DRAFT-B"], "claim_ids": [], "origin": "history",
            "satisfies": "declined", "cost_days": 1.0, "needs_human": False,
        })
        audit = audit_spec(spec, snapshot)
        hits = [row for row in audit["issues"] if row["type"] == "CONSTRAINT_VIOLATION"]
        self.assertFalse(hits, hits)
        self.assertTrue(audit["passed"], audit["issues"])

    def test_delivery_contract_blocks_third_party_when_external_deps_disallowed(self):
        snapshot, spec = _simple_spec(1)
        spec.delivery_contract = copy.deepcopy(spec.delivery_contract)
        spec.delivery_contract["allows_external_dependencies"] = False
        spec.decisions[0]["choice"] = "使用 Flask 提供 HTTP 接口"
        audit = audit_spec(spec, snapshot)
        hits = [row for row in audit["issues"]
                if row["type"] == "CONSTRAINT_VIOLATION"
                and any("allows_external_dependencies" in str(cid)
                        for cid in (row.get("constraint_ids") or []))]
        self.assertTrue(hits)
        self.assertTrue(hits[0].get("blocking"))
        self.assertFalse(audit["ready_for_coding"])

    def test_shared_resource_owner_and_contract_conflicts_are_detected(self):
        snapshot, spec = _simple_spec(2)
        spec.modules[0]["shared_resources"] = [{
            "id": "course_schema", "kind": "database_schema",
            "owner_module": spec.modules[0]["id"], "contract_version": "v1",
            "access_interface": "schema_api_v1",
            "contract": {"courses": ["id", "name"]},
        }]
        spec.modules[1]["shared_resources"] = [{
            "id": "course_schema", "kind": "database_schema",
            "owner_module": spec.modules[1]["id"], "contract_version": "v2",
            "access_interface": "schema_api_v2",
            "contract": {"courses": ["id", "name", "credits"]},
        }]
        audit = audit_spec(spec, snapshot)
        types = {row["type"] for row in audit["issues"]}
        self.assertIn("SHARED_RESOURCE_CONFLICT", types)
        self.assertIn("SHARED_RESOURCE_CONTRACT_CONFLICT", types)
        self.assertFalse(audit["passed"])
        # 同一维护方 + 同一契约引用通过。
        snapshot2, spec2 = _simple_spec(2)
        spec2.modules[0]["shared_resources"] = [{
            "id": "course_schema", "owner_module": spec2.modules[0]["id"],
            "contract_version": "v1", "access_interface": "schema_api_v1",
            "contract": {"courses": ["id"]},
        }]
        spec2.modules[1]["shared_resources"] = [{
            "id": "course_schema", "owner_module": spec2.modules[0]["id"],
            "contract_version": "v1", "access_interface": "schema_api_v1",
        }]
        audit2 = audit_spec(spec2, snapshot2)
        shared_issues = [row for row in audit2["issues"]
                         if str(row["type"]).startswith("SHARED_RESOURCE")]
        self.assertEqual(shared_issues, [])
        resources = collect_shared_resources(spec2)
        self.assertEqual(resources[0]["owner_module"], spec2.modules[0]["id"])
        self.assertIn(spec2.modules[1]["id"], resources[0]["consumer_modules"])


class HandoffViewTest(unittest.TestCase):
    def test_export_handoff_views_keep_constraints_interfaces_acc_and_source(self):
        snapshot, spec = _simple_spec(2, constraints=["不做在线支付"])
        with tempfile.TemporaryDirectory() as folder:
            result = export_spec(spec, snapshot, Path(folder))
            global_view = json.loads(
                (Path(folder) / "handoff.global.json").read_text(encoding="utf-8"))
            module_doc = json.loads(
                (Path(folder) / "handoff.modules.json").read_text(encoding="utf-8"))
            check = verify_export(folder, spec.version)
        expected_source = {
            "spec_id": spec.spec_id, "version": spec.version, "hash": spec.hash,
            "snapshot_id": spec.snapshot_id, "snapshot_version": spec.snapshot_version,
            "snapshot_hash": spec.snapshot_hash,
        }
        self.assertEqual(global_view["source"], expected_source)
        self.assertEqual(module_doc["source"], expected_source)
        self.assertTrue(check["ok"], check["checks"])
        texts = {row["text"] for row in global_view["constraints"]}
        self.assertIn("不做在线支付", texts)
        self.assertTrue(global_view["shared_interfaces"])
        self.assertEqual(len(global_view["acceptance_index"]), len(spec.acceptance))
        for module in module_doc["modules"]:
            self.assertTrue(module["source"] == expected_source)
            self.assertTrue(module["module"]["interfaces"] is not None)
            self.assertTrue(module["acceptance"], module["module"]["id"])
            self.assertTrue(module["constraints"])
            for acc in module["acceptance"]:
                source_row = next(row for row in spec.acceptance if row["id"] == acc["id"])
                self.assertEqual(acc["criterion"], source_row["criterion"])
                self.assertEqual(acc["expected"], source_row["expected"])
        self.assertIn(result["handoff_global"], {"handoff.global.json"})

    def test_handoff_source_tamper_fails_export_verification(self):
        snapshot, spec = _simple_spec(1)
        with tempfile.TemporaryDirectory() as folder:
            export_spec(spec, snapshot, Path(folder))
            path = Path(folder) / "handoff.modules.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["source"]["version"] = spec.version + 9
            path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            check = verify_export(folder, spec.version)
        self.assertFalse(check["ok"])
        self.assertFalse(check["checks"]["handoff_source_matches"])


if __name__ == "__main__":
    unittest.main()
