"""工程边界设计、接口契约、共享资源、依赖和交付路径的生产路径回归。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.audit import audit_spec
from ideaflow.drafts import run_groups
from ideaflow.reviews import review_all
from ideaflow.spec import build_spec
from ideaflow.spec_doc import export_spec, verify_export

from tests.test_closed_loop_baseline import baseline, requirement


def _interface(name="save_note", *, operation="保存一条笔记", ptype="str", rtype="str"):
    return {
        "name": name,
        "operation": operation,
        "caller": "命令入口",
        "parameters": [{"name": "payload", "type": ptype, "description": "业务输入"}],
        "returns": {"type": rtype, "description": "业务处理结果"},
        "errors": [{"condition": "输入非法", "message": "返回明确错误提示"}],
        "requirement_ids": ["R-01"],
    }


def _deliverables(entry="main.py", path="main.py"):
    return {
        "entry": entry,
        "required": [{"kind": "entry", "category": "用户启动入口", "path": path,
                      "required": True, "runtime_generated": False}],
    }


def _design(interfaces=None, *, modules=None, deliverables=None,
            shared_resources=None, design_gaps=None, calls=None):
    if modules is None:
        modules = [{
            "module_key": "notes",
            "name": "笔记模块",
            "responsibility": "保存和读取笔记",
            "requirement_ids": ["R-01"],
            "calls": list(calls or []),
            "write_paths": ["notes.py"],
            "interfaces": interfaces if interfaces is not None else [_interface()],
        }]
    if deliverables is None:
        first_paths = (modules[0].get("write_paths") if modules else []) or ["main.py"]
        entry_path = str(first_paths[0])
        deliverables = _deliverables(entry_path, entry_path)
    return {
        "source": "test_design",
        "modules": modules,
        "deliverables": deliverables,
        "shared_resources": list(shared_resources or []),
        "design_gaps": list(design_gaps or []),
    }


def _build(design, features=None):
    b = baseline(requirements=[
        requirement("R-01", name="保存笔记", text="保存标题和内容",
                    acceptance=["输入：保存笔记 → 预期：显示已保存"]),
    ])
    b.publish()
    snapshot = b.to_snapshot("本地笔记").confirm("测试负责人")
    drafts = run_groups(snapshot)
    for draft in drafts.values():
        draft.design = copy.deepcopy(design)
    reviews = review_all(snapshot, drafts)
    if not reviews["verdict"].get("base_draft"):
        # 这些用例专门验证审计能发现设计缺陷；生产评审仍禁止选择不合格草案。
        reviews = copy.deepcopy(reviews)
        reviews["verdict"].update({
            "base_draft": "DRAFT-A",
            "weighted": reviews["drafts"]["DRAFT-A"]["weighted"],
        })
    feature_payload = {"features": features or [{
        "id": "F-01", "name": "保存笔记", "description": "保存标题和内容",
        "source_refs": ["R-01"], "inferred": False, "priority": "high",
        "module_key": "notes", "module_name": "笔记模块",
    }]}
    spec = build_spec(snapshot, drafts, reviews, features=feature_payload)
    return snapshot, spec


class DesignContractTest(unittest.TestCase):
    def test_placeholder_interface_blocks_new_spec(self):
        placeholder = {
            "name": "handle01",
            "signature": "handle01(payload: str) -> str",
            "input": "payload: str",
            "output": "处理结果",
            "input_contract": "业务输入文本",
            "output_contract": "业务处理结果",
            "errors": ["ValueError"],
            "caller": "应用层",
        }
        design = _design([placeholder])
        design["modules"][0]["responsibility"] = "处理笔记"
        snapshot, spec = _build(design)
        audit = audit_spec(spec, snapshot)
        self.assertIn("INTERFACE_PLACEHOLDER",
                      [row["type"] for row in audit["issues"]])
        self.assertFalse(audit["ready_for_coding"])

    def test_legitimate_text_interface_passes_without_forced_layer(self):
        deliverables = _deliverables("notes.py", "notes.py")
        deliverables["runtime_generated"] = [{
            "path": "sessions", "module_id": "notes",
            "mechanism": "首次登录创建会话目录",
        }]
        design = _design([_interface(ptype="str", rtype="str")], deliverables=deliverables)
        snapshot, spec = _build(design)
        audit = audit_spec(spec, snapshot)
        self.assertTrue(audit["passed"], audit["issues"])
        self.assertTrue(audit["ready_for_coding"])
        self.assertEqual(len(spec.modules), 1)
        self.assertFalse(spec.delivery_contract.get("shared_resources"))
        self.assertNotIn("共享资源", [row.get("kind") for row in spec.modules])

    def test_review_penalizes_design_dependency_cycle_and_picks_acyclic_draft(self):
        from ideaflow.drafts import run_groups
        from ideaflow.reviews import review_all

        b = baseline(requirements=[
            requirement("R-01", name="保存笔记", text="保存标题和内容",
                        acceptance=["输入：保存笔记 → 预期：显示已保存"]),
        ])
        b.publish()
        snapshot = b.to_snapshot("本地笔记").confirm("测试负责人")
        drafts = run_groups(snapshot)
        cyclic = [
            {"module_key": "a", "name": "A", "responsibility": "调用 B",
             "requirement_ids": ["R-01"], "calls": ["b"],
             "interfaces": [_interface("a_api")], "write_paths": ["a.py"]},
            {"module_key": "b", "name": "B", "responsibility": "调用 A",
             "requirement_ids": ["R-01"], "calls": ["a"],
             "interfaces": [_interface("b_api")], "write_paths": ["b.py"]},
        ]
        acyclic = [
            {"module_key": "a", "name": "A", "responsibility": "调用 B",
             "requirement_ids": ["R-01"], "calls": ["b"],
             "interfaces": [_interface("a_api")], "write_paths": ["a.py"]},
            {"module_key": "b", "name": "B", "responsibility": "保存笔记",
             "requirement_ids": ["R-01"],
             "interfaces": [_interface("b_api")], "write_paths": ["b.py"]},
        ]
        drafts["A"].design = _design(modules=cyclic)
        drafts["B"].design = _design(modules=acyclic)
        for decision in drafts["B"].decisions:
            decision["satisfies"] = "declined"
        reviews = review_all(snapshot, drafts)
        self.assertEqual(reviews["verdict"]["base_draft"], "DRAFT-B")
        self.assertGreater(reviews["drafts"]["DRAFT-A"]["weighted"],
                           reviews["drafts"]["DRAFT-B"]["weighted"])
        self.assertFalse(reviews["drafts"]["DRAFT-A"]["eligible"])
        self.assertTrue(reviews["drafts"]["DRAFT-B"]["eligible"])
        self.assertEqual(reviews["verdict"]["eligible_drafts"], ["DRAFT-B"])
        self.assertEqual(reviews["verdict"]["ineligible_drafts"], ["DRAFT-A"])
        a_issues = [row for row in reviews["drafts"]["DRAFT-A"]["disagreements"]
                    if row.get("design_issue")]
        self.assertTrue(any("依赖环" in str(row.get("issue")) for row in a_issues))

    def test_all_ineligible_drafts_are_not_selected(self):
        from ideaflow.contracts import ContractError
        from ideaflow.drafts import run_groups
        from ideaflow.reviews import review_all

        b = baseline(requirements=[
            requirement("R-01", name="保存笔记", text="保存标题和内容",
                        acceptance=["输入：保存笔记 → 预期：显示已保存"]),
        ])
        b.publish()
        snapshot = b.to_snapshot("本地笔记").confirm("测试负责人")
        drafts = run_groups(snapshot)
        cyclic = [
            {"module_key": "a", "name": "A", "responsibility": "调用 B",
             "requirement_ids": ["R-01"], "calls": ["b"],
             "interfaces": [_interface("a_api")], "write_paths": ["a.py"]},
            {"module_key": "b", "name": "B", "responsibility": "调用 A",
             "requirement_ids": ["R-01"], "calls": ["a"],
             "interfaces": [_interface("b_api")], "write_paths": ["b.py"]},
        ]
        drafts["A"].design = _design(modules=copy.deepcopy(cyclic))
        drafts["B"].design = _design(modules=copy.deepcopy(cyclic))
        reviews = review_all(snapshot, drafts)
        self.assertFalse(reviews["verdict"]["eligible"])
        self.assertIsNone(reviews["verdict"]["base_draft"])
        self.assertEqual(reviews["ranking"], [])
        with self.assertRaises(ContractError) as caught:
            build_spec(snapshot, drafts, reviews, features={"features": [{
                "id": "F-01", "name": "保存笔记", "description": "保存标题和内容",
                "source_refs": ["R-01"], "inferred": False, "priority": "high",
                "module_key": "notes",
            }]})
        self.assertEqual(caught.exception.code, "NO_ELIGIBLE_DRAFT")

    def test_deliverable_owner_path_and_runtime_mechanism_consistency(self):
        # 交付路径没有模块覆盖。
        deliverables = _deliverables("notes.py", "notes.py")
        deliverables["required"] = [{
            "kind": "entry", "category": "用户启动入口", "path": "notes.py"},
            {"kind": "asset", "category": "静态资源", "path": "web/assets/app.js"}]
        snapshot, spec = _build(_design(deliverables=deliverables))
        audit = audit_spec(spec, snapshot)
        self.assertIn("DELIVERABLE_OWNER_MISSING",
                      [row["type"] for row in audit["issues"]])
        self.assertFalse(audit["ready_for_coding"])

        # 显式产出模块与写路径不一致。
        wrong = _deliverables("notes.py", "notes.py")
        wrong["required"] = [{
            "kind": "entry", "category": "用户启动入口", "path": "other.py",
            "module_id": "notes"}]
        snapshot2, spec2 = _build(_design(deliverables=wrong))
        audit2 = audit_spec(spec2, snapshot2)
        self.assertIn("DELIVERABLE_PATH_MISMATCH",
                      [row["type"] for row in audit2["issues"]])

        # 运行时生成文件缺少创建机制。
        runtime = _deliverables("notes.py", "notes.py")
        runtime["runtime_generated"] = [{"path": "data/runtime.db"}]
        snapshot3, spec3 = _build(_design(deliverables=runtime))
        audit3 = audit_spec(spec3, snapshot3)
        self.assertIn("DELIVERABLE_RUNTIME_MECHANISM_MISSING",
                      [row["type"] for row in audit3["issues"]])

    def test_web_startup_entry_and_http_backend_relation_is_required(self):
        snapshot, spec = _build(_design())
        spec = copy.deepcopy(spec)
        spec.delivery_contract["deliverables"]["entry"] = "notes.py"
        spec.modules.append({
            "id": "M-02", "name": "Web 接口后端", "responsibility": "技术支撑模块",
            "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
            "interfaces": [{
                "name": "handle_request", "operation": "处理 HTTP 请求",
                "caller": "Web 入口", "signature": "handle_request(...)",
                "input": "method,path,payload", "output": "status,body",
                "input_contract": "请求", "output_contract": "响应",
                "parameters": [{"name": "payload", "type": "dict"}],
                "returns": {"type": "dict"}, "errors": [], "error_defined": True,
                "requirement_ids": ["R-01"], "acceptance_ids": [spec.acceptance[0]["id"]],
            }], "estimate_days": 1.0, "deliverable": "web_backend.py",
            "acceptance_items": [spec.acceptance[0]["raw"]],
            "depends_on": [], "write_paths": ["web_backend.py"],
            "suggested_role": "ai",
        })
        audit = audit_spec(spec, snapshot)
        self.assertIn("DELIVERABLE_ENTRY_MISMATCH",
                      [row["type"] for row in audit["issues"]])
        spec.delivery_contract["deliverables"]["startup"] = {
            "entry_module": "notes", "backend_module": "Web 接口后端",
            "connection": "notes.py 启动并调用 web_backend.handle_request",
        }
        audit2 = audit_spec(spec, snapshot)
        self.assertNotIn("DELIVERABLE_ENTRY_MISMATCH",
                         [row["type"] for row in audit2["issues"]])

    def test_missing_deliverables_or_descriptive_path_blocks(self):
        snapshot, spec = _build(_design(deliverables={"entry": "启动脚本",
                                                       "required": [{
                                                           "category": "启动脚本",
                                                           "path": "启动脚本"}]}))
        audit = audit_spec(spec, snapshot)
        self.assertIn("DELIVERABLE_PATH_MISSING",
                      [row["type"] for row in audit["issues"]])
        self.assertFalse(audit["ready_for_coding"])

        snapshot2, spec2 = _build(_design(deliverables={}))
        audit2 = audit_spec(spec2, snapshot2)
        self.assertIn("DELIVERABLE_PATH_MISSING",
                      [row["type"] for row in audit2["issues"]])

    def test_shared_resource_owner_drift_and_dependency_are_checked(self):
        owner_module = {
            "module_key": "store", "name": "存储模块", "responsibility": "维护共享数据",
            "requirement_ids": ["R-01"], "interfaces": [_interface("store_api")],
            "write_paths": ["store.py"],
        }
        consumer_module = {
            "module_key": "ui", "name": "界面模块", "responsibility": "读取共享数据",
            "requirement_ids": ["R-01"], "calls": ["store"],
            "interfaces": [_interface("show_note")], "write_paths": ["ui.py"],
        }
        features = [
            {"id": "F-01", "name": "存储", "description": "维护数据", "source_refs": ["R-01"],
             "inferred": False, "priority": "high", "module_key": "store"},
            {"id": "F-02", "name": "界面", "description": "展示数据", "source_refs": ["R-01"],
             "inferred": False, "priority": "high", "module_key": "ui"},
        ]
        valid = _design(
            modules=[owner_module, consumer_module],
            shared_resources=[{
                "id": "notes_store", "owner_module": "store", "consumers": ["ui"],
                "kind": "data_store", "contract_version": "v1",
                "contract": {"notes": ["id", "title"]},
                "access_interface": "store_api",
            }],
        )
        snapshot, spec = _build(valid, features=features)
        audit = audit_spec(spec, snapshot)
        self.assertTrue(audit["passed"], audit["issues"])
        owner = next(m for m in spec.modules if "store.py" in m["write_paths"])
        consumer = next(m for m in spec.modules if "ui.py" in m["write_paths"])
        self.assertIn(owner["id"], consumer["depends_on"])
        resources = spec.delivery_contract.get("shared_resources") or []
        self.assertEqual(resources[0]["owner_module"], owner["id"])
        self.assertIn(consumer["id"], resources[0]["consumer_modules"])

        # 维护方缺失。
        missing_owner = copy.deepcopy(valid)
        missing_owner["shared_resources"][0].pop("owner_module")
        snapshot_missing, spec_missing = _build(missing_owner, features=features)
        audit_missing = audit_spec(spec_missing, snapshot_missing)
        self.assertIn("SHARED_RESOURCE_OWNER_MISSING",
                      [row["type"] for row in audit_missing["issues"]])

        # 契约版本漂移。
        drift = copy.deepcopy(valid)
        drift["modules"][1]["shared_resources"] = [{
            "id": "notes_store", "owner_module": "store", "role": "consumer",
            "contract_version": "v2", "access_interface": "store_api",
        }]
        snapshot_drift, spec_drift = _build(drift, features=features)
        audit_drift = audit_spec(spec_drift, snapshot_drift)
        self.assertIn("SHARED_RESOURCE_CONTRACT_CONFLICT",
                      [row["type"] for row in audit_drift["issues"]])

        # 依赖遗漏会被发现，不能只清空依赖。
        broken = copy.deepcopy(spec)
        broken_consumer = next(m for m in broken.modules if "ui.py" in m["write_paths"])
        broken_consumer["depends_on"] = []
        audit_broken = audit_spec(broken, snapshot)
        self.assertIn("MODULE_DEPENDENCY_MISSING",
                      [row["type"] for row in audit_broken["issues"]])
        self.assertFalse(audit_broken["ready_for_coding"])

    def test_dependency_cycle_is_reported(self):
        modules = [
            {"module_key": "a", "name": "A", "responsibility": "调用 B",
             "requirement_ids": ["R-01"], "calls": ["b"],
             "interfaces": [_interface("a_api")], "write_paths": ["a.py"]},
            {"module_key": "b", "name": "B", "responsibility": "调用 A",
             "requirement_ids": ["R-01"], "calls": ["a"],
             "interfaces": [_interface("b_api")], "write_paths": ["b.py"]},
        ]
        features = [
            {"id": "F-01", "name": "A", "description": "a", "source_refs": ["R-01"],
             "inferred": False, "priority": "high", "module_key": "a"},
            {"id": "F-02", "name": "B", "description": "b", "source_refs": ["R-01"],
             "inferred": False, "priority": "high", "module_key": "b"},
        ]
        snapshot, spec = _build(_design(modules=modules), features=features)
        audit = audit_spec(spec, snapshot)
        self.assertIn("模块依赖成环",
                      " ".join(row["message"] for row in audit["issues"]))
        self.assertIn("MODULE_DEPENDENCY_INVALID",
                      [row["type"] for row in audit["issues"]])

    def test_unresolved_design_gap_blocks_but_suggestion_does_not(self):
        blocking = _design(design_gaps=[{
            "question": "未确定笔记存储路径", "blocking": True,
            "requirement_ids": ["R-01"],
        }])
        snapshot, spec = _build(blocking)
        audit = audit_spec(spec, snapshot)
        self.assertIn("DESIGN_GAP_UNRESOLVED",
                      [row["type"] for row in audit["issues"]])
        self.assertFalse(audit["ready_for_coding"])

        suggestion = _design(design_gaps=[{
            "question": "未来可增加 Markdown 预览",
            "category": "optional_enhancement", "blocking": False,
        }])
        snapshot2, spec2 = _build(suggestion)
        audit2 = audit_spec(spec2, snapshot2)
        self.assertNotIn("DESIGN_GAP_UNRESOLVED",
                         [row["type"] for row in audit2["issues"]])
        self.assertTrue(audit2["ready_for_coding"], audit2["issues"])

    def test_design_completion_preserves_frozen_requirements_and_acceptance(self):
        snapshot, spec_one = _build(_design())
        before = [(row["id"], row["criterion"], row.get("raw"))
                  for row in spec_one.acceptance]
        design_two = _design(modules=[{
            "module_key": "notes", "name": "笔记模块", "responsibility": "保存和读取笔记",
            "requirement_ids": ["R-01"], "interfaces": [_interface("save_note_v2")],
            "write_paths": ["notes2.py"],
        }])
        snapshot_two, spec_two = _build(design_two)
        self.assertEqual(spec_two.snapshot_hash, snapshot_two.hash)
        self.assertEqual([row["text"] for row in spec_two.requirements],
                         [row["text"] for row in spec_one.requirements])
        self.assertEqual([(row["id"], row["criterion"], row.get("raw"))
                          for row in spec_two.acceptance], before)

    def test_legacy_spec_without_design_contract_is_still_loadable(self):
        snapshot, spec = _build(_design())
        payload = spec.to_json()
        payload.pop("design_contract", None)
        payload.pop("hash", None)
        legacy = type(spec).from_json(payload)
        audit = audit_spec(legacy, snapshot)
        types = {row["type"] for row in audit["issues"]}
        self.assertNotIn("DESIGN_CONTRACT_MISSING", types)
        self.assertNotIn("INTERFACE_PLACEHOLDER", types)

    def test_export_handoff_contains_design_contract_fields_and_source(self):
        design = _design(shared_resources=[{
            "id": "notes_store", "owner_module": "notes", "consumers": [],
            "contract_version": "v1", "access_interface": "save_note",
        }])
        snapshot, spec = _build(design)
        with tempfile.TemporaryDirectory() as folder:
            export_spec(spec, snapshot, Path(folder))
            global_view = json.loads(
                (Path(folder) / "handoff.global.json").read_text(encoding="utf-8"))
            module_view = json.loads(
                (Path(folder) / "handoff.modules.json").read_text(encoding="utf-8"))
            check = verify_export(folder, spec.version)
        self.assertTrue(check["ok"], check["checks"])
        self.assertEqual(global_view["source"]["hash"], spec.hash)
        self.assertEqual(module_view["modules"][0]["source"]["hash"], spec.hash)
        self.assertTrue(global_view["shared_interfaces"][0]["parameters"])
        self.assertTrue(global_view["shared_interfaces"][0]["returns"])
        self.assertTrue(global_view["shared_interfaces"][0]["acceptance_ids"])
        self.assertTrue(global_view["deliverables"]["entry"])
        self.assertTrue(global_view["shared_resources"])
        self.assertEqual(module_view["modules"][0]["acceptance_ids"],
                         [row["id"] for row in spec.acceptance])


if __name__ == "__main__":
    unittest.main()
