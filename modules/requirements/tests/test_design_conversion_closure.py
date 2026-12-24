"""设计→规格转换闭环：旧运行离线回放与反向回归。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.acceptance import parse_acceptance
from ideaflow.audit import audit_spec
from ideaflow.contracts import ContractError
from ideaflow.drafts import Draft, design_contract_problems, run_groups
from ideaflow.reviews import review_all
from ideaflow.snapshot import Snapshot, build as build_snapshot
from ideaflow.spec import (acceptance_contract_rows, build_spec,
                           convert_design_to_spec, design_problems,
                           spec_binding_problems)
from ideaflow.spec_doc import export_spec, verify_export
from tests.test_closed_loop_baseline import baseline, requirement


REPLAY = Path(__file__).resolve().parent / "fixtures" / "design_conversion_replay"


def _interface(name: str = "apply") -> dict:
    return {
        "name": name,
        "operation": "处理业务操作",
        "caller": "用户入口",
        "parameters": [{"name": "payload", "type": "dict", "description": "业务输入"}],
        "returns": {"type": "dict", "description": "处理结果"},
        "errors": [{"condition": "输入非法", "message": "返回明确错误"}],
    }


def _module(key: str, refs: list[str], paths: list[str], **extra) -> dict:
    return {
        "module_key": key, "name": key, "kind": "business",
        "responsibility": f"{key} 的职责", "requirement_ids": refs,
        "interfaces": [_interface(f"{key}_api")], "write_paths": paths,
        **extra,
    }


def _design(modules, *, entry="main.py", required=None, pages=None,
            startup=None) -> dict:
    deliverables = {
        "entry": entry,
        "required": required if required is not None else [{
            "category": "用户启动入口", "kind": "entry", "path": entry}],
    }
    if pages is not None:
        deliverables["pages"] = pages
        deliverables["static_assets"] = []
    if startup:
        deliverables["startup"] = startup
    return {
        "source": "test_design", "modules": modules,
        "deliverables": deliverables, "shared_resources": [], "design_gaps": [],
    }


def _snapshot(reqs):
    b = baseline(requirements=reqs)
    b.publish()
    return b.to_snapshot("设计转换回归").confirm("测试负责人")


def _drafts(snapshot):
    return run_groups(snapshot)


class SavedRunReplayTest(unittest.TestCase):
    def _load(self):
        if not REPLAY.is_dir():
            self.skipTest("saved run directory is not available")
        snapshot = Snapshot.from_json(json.loads(
            (REPLAY / "snapshot.json").read_text(encoding="utf-8")))
        self.assertTrue(snapshot.legacy_verified)
        self.assertEqual(snapshot.hash_version, 2)
        features = json.loads((REPLAY / "features.json").read_text(encoding="utf-8"))
        drafts = {
            group: Draft.from_json(json.loads(
                (REPLAY / "drafts" / f"DRAFT-{group}.json").read_text(encoding="utf-8")))
            for group in ("A", "B")
        }
        return snapshot, features, drafts

    def _convert(self, snapshot, features, draft):
        acceptance = []
        for item in snapshot.requirements:
            acceptance.extend(acceptance_contract_rows(item, [], snapshot))
        return convert_design_to_spec(
            snapshot, draft.design, decisions=copy.deepcopy(draft.decisions),
            acceptance=acceptance, features=features, base=draft)

    def test_replay_keeps_design_modules_and_does_not_add_template_backend(self):
        snapshot, features, drafts = self._load()
        converted_a = self._convert(snapshot, features, drafts["A"])
        self.assertEqual(converted_a["errors"], [])
        self.assertEqual(converted_a["unresolved_calls"], [])
        keys_a = [module["module_key"] for module in converted_a["modules"]]
        self.assertIn("HTTP后端与文件库", keys_a)
        self.assertEqual(len(keys_a), 6)
        self.assertFalse(any(name in keys_a for name in
                             ("Web 接口后端", "Web 页面结构", "Web 前端脚本", "Web 页面样式")))
        backend = next(module for module in converted_a["modules"]
                       if module["module_key"] == "HTTP后端与文件库")
        run_ui = next(module for module in converted_a["modules"]
                      if module["module_key"] == "运行与前端底座")
        self.assertIn(backend["id"], run_ui["depends_on"])
        resource = next(row for row in converted_a["shared_resources"]
                        if row["id"] == "store_json")
        self.assertEqual(resource["owner_module"], backend["id"])
        self.assertIn(run_ui["id"], resource["consumer_modules"])
        self.assertEqual(converted_a["startup"]["entry_module"], run_ui["id"])
        self.assertEqual(converted_a["startup"]["backend_module"], backend["id"])
        pages = {page["path"] for page in converted_a["deliverables"]["pages"]}
        self.assertIn("web/courses.html", pages)
        self.assertTrue(all(page.get("module_id") for page in
                            converted_a["deliverables"]["pages"]))

        converted_b = self._convert(snapshot, features, drafts["B"])
        self.assertEqual(converted_b["errors"], [])
        self.assertEqual(len(converted_b["modules"]), 5)
        paths_b = {path for module in converted_b["modules"]
                   for path in module["write_paths"]}
        self.assertIn("server/app.py", paths_b)
        self.assertIn("server/store.py", paths_b)
        self.assertFalse(any(path in paths_b for path in
                             ("web_backend.py", "web/index.html", "web/app.js")))
        self.assertEqual(converted_b["shared_resources"][0]["owner_module"], "M-01")

    def test_replay_parses_mixed_acceptance_and_reports_real_design_gaps(self):
        snapshot, features, drafts = self._load()
        for draft in drafts.values():
            converted = self._convert(snapshot, features, draft)
            self.assertTrue(all(row["parse_status"] == "structured"
                                for row in converted["acceptance"]))
            row = next(row for row in converted["acceptance"]
                       if row["id"] == "ACC-R-01-01")
            self.assertEqual(row["action"], "运行启动脚本并访问输出地址")
            self.assertIn("多页面前端与后端均可用", row["expected"])
            self.assertIn("干净本机首次启动", " ".join(row["preconditions"]))

        issues_a, _ = design_problems(
            snapshot, drafts["A"].design, features=features,
            decisions=drafts["A"].decisions, base=drafts["A"])
        types_a = {row["type"] for row in issues_a}
        self.assertEqual(types_a, {"DESIGN_CAPABILITY_GAP",
                                   "MULTIPAGE_NOT_DESIGNED"}, issues_a)
        issues_b, _ = design_problems(
            snapshot, drafts["B"].design, features=features,
            decisions=drafts["B"].decisions, base=drafts["B"])
        types_b = {row["type"] for row in issues_b}
        self.assertIn("DESIGN_CAPABILITY_GAP", types_b)
        self.assertIn("MULTIPAGE_NOT_DESIGNED", types_b)
        for types in (types_a, types_b):
            for unexpected in ("SUPPORT_MODULE_INCOMPLETE", "MODULE_DEPENDENCY_INVALID",
                               "DELIVERABLE_OWNER_MISSING", "DELIVERABLE_PATH_MISMATCH"):
                self.assertNotIn(unexpected, types)

        reviews = review_all(snapshot, drafts)
        self.assertFalse(reviews["verdict"]["eligible"])
        self.assertIsNone(reviews["verdict"]["base_draft"])
        blocker_types = {
            task["type"] for task in reviews["verdict"].get("design_repair_tasks") or []
            if task.get("type")
        }
        self.assertIn("DESIGN_CAPABILITY_GAP", blocker_types)


class ReverseRegressionTest(unittest.TestCase):
    def test_multipage_requirement_rejects_single_page_multiple_views(self):
        snapshot = build_snapshot(
            "做一个多页面 Web 系统，不是单页面应用。").confirm("测试负责人")
        drafts = _drafts(snapshot)
        req_ids = [row["id"] for row in snapshot.requirements]
        bad = _design(
            [_module("app", req_ids, ["main.py", "web/index.html"])],
            pages=[{"route": "/", "path": "web/index.html"},
                   {"route": "/courses", "path": "web/index.html", "view": "courses"}],
        )
        for draft in drafts.values():
            draft.design = copy.deepcopy(bad)
        reviews = review_all(snapshot, drafts)
        self.assertFalse(reviews["verdict"]["eligible"])
        blockers = reviews["verdict"].get("design_repair_tasks") or []
        self.assertIn("MULTIPAGE_NOT_DESIGNED", {row.get("type") for row in blockers})
        self.assertIsNone(reviews["verdict"]["base_draft"])
        with self.assertRaises(ContractError) as caught:
            build_spec(snapshot, drafts, reviews, features={"features": []})
        self.assertEqual(caught.exception.code, "NO_ELIGIBLE_DRAFT")

    def test_startup_script_without_producing_module_blocks(self):
        snapshot = _snapshot([requirement(
            "R-01", name="启动", text="本地启动应用",
            acceptance=["输入：运行启动脚本 → 预期：服务启动"])])
        drafts = _drafts(snapshot)
        bad = _design([_module("app", ["R-01"], ["main.py"])],
                      entry="start.sh",
                      required=[{"category": "用户启动入口", "kind": "entry",
                                 "path": "start.sh"}])
        issues, _ = design_problems(snapshot, bad)
        types = {row["type"] for row in issues}
        self.assertIn("DELIVERABLE_OWNER_MISSING", types)
        for draft in drafts.values():
            draft.design = copy.deepcopy(bad)
        reviews = review_all(snapshot, drafts)
        self.assertFalse(reviews["verdict"]["eligible"])

    def test_missing_module_dangling_ref_and_cycle_still_block(self):
        snapshot = _snapshot([
            requirement("R-01", name="录入", text="录入数据",
                        acceptance=["输入：保存 → 预期：显示已保存"]),
            requirement("R-02", name="查询", text="查询数据",
                        acceptance=["输入：查询 → 预期：显示结果"]),
        ])
        missing = _design([_module("entry", ["R-01"], ["main.py"])])
        issues, _ = design_problems(snapshot, missing)
        self.assertIn("REQUIREMENT_DESIGN_UNBOUND",
                      {row["type"] for row in issues})

        dangling = _design([
            _module("entry", ["R-01", "R-02"], ["main.py"], calls=["ghost"]),
        ])
        issues, _ = design_problems(snapshot, dangling)
        self.assertIn("MODULE_DEPENDENCY_INVALID", {row["type"] for row in issues})

        cyclic = _design([
            _module("a", ["R-01"], ["a.py"], calls=["b"]),
            _module("b", ["R-02"], ["b.py"], calls=["a"]),
        ])
        issues, _ = design_problems(snapshot, cyclic)
        messages = " ".join(row["message"] for row in issues)
        self.assertIn("MODULE_DEPENDENCY_INVALID", {row["type"] for row in issues})
        self.assertIn("依赖环", messages)

    def test_review_and_audit_reach_same_design_conclusion(self):
        snapshot = _snapshot([
            requirement("R-01", name="录入", text="录入数据",
                        acceptance=["输入：保存 → 预期：显示已保存"]),
            requirement("R-02", name="查询", text="查询数据",
                        acceptance=["输入：查询 → 预期：显示结果"]),
        ])
        drafts = _drafts(snapshot)
        bad = _design([_module("only_one", ["R-01"], ["main.py"])])
        for draft in drafts.values():
            draft.design = copy.deepcopy(bad)
        reviews = review_all(snapshot, drafts)
        review_types = {
            row.get("type") for row in reviews["drafts"]["DRAFT-A"]["disagreements"]
            if row.get("design_issue")
        }
        problem_types = {
            row["type"] for row in design_contract_problems(drafts["A"], snapshot)
        }
        self.assertIn("REQUIREMENT_DESIGN_UNBOUND", review_types)
        self.assertEqual(review_types, problem_types)

        forced = copy.deepcopy(reviews)
        forced["verdict"].update({"base_draft": "DRAFT-A",
                                  "weighted": reviews["drafts"]["DRAFT-A"]["weighted"]})
        spec = build_spec(snapshot, drafts, forced,
                          features={"features": [{
                              "id": "F-01", "name": "录入", "description": "录入数据",
                              "source_refs": ["R-01"], "inferred": False,
                              "priority": "high"}]})
        audit_types = {row["type"] for row in audit_spec(spec, snapshot)["issues"]}
        self.assertIn("REQUIREMENT_DESIGN_UNBOUND", audit_types)

    def test_same_acceptance_id_with_rewritten_behavior_is_detected(self):
        text = "前提：已登录；操作：点击保存 → 预期：显示保存成功"
        parsed = parse_acceptance(text)
        self.assertEqual(parsed["parse_status"], "structured")
        self.assertEqual(parsed["action"], "点击保存")
        self.assertEqual(parsed["expected"], "显示保存成功")
        self.assertIn("已登录", parsed["preconditions"])

        snapshot = _snapshot([requirement(
            "R-01", name="保存", text="保存记录", acceptance=[text])])
        drafts = _drafts(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts),
                          features={"features": [{
                              "id": "F-01", "name": "保存记录", "description": "保存记录",
                              "source_refs": ["R-01"], "inferred": False,
                              "priority": "high"}]})
        rewritten = copy.deepcopy(spec)
        rewritten.acceptance[0]["expected"] = "直接覆盖旧记录且不提示"
        types = {row["type"] for row in audit_spec(rewritten, snapshot)["issues"]}
        self.assertIn("ACCEPTANCE_CONFLICT", types)

    def test_old_export_and_stale_spec_binding_are_detected(self):
        snapshot = _snapshot([requirement(
            "R-01", name="保存", text="保存记录",
            acceptance=["输入：保存 → 预期：显示已保存"])])
        drafts = _drafts(snapshot)
        reviews = review_all(snapshot, drafts)
        spec = build_spec(snapshot, drafts, reviews,
                          features={"features": [{
                              "id": "F-01", "name": "保存记录", "description": "保存记录",
                              "source_refs": ["R-01"], "inferred": False,
                              "priority": "high"}]})
        with tempfile.TemporaryDirectory() as folder:
            export_spec(spec, snapshot, folder)
            handoff = Path(folder) / "handoff.global.json"
            payload = json.loads(handoff.read_text(encoding="utf-8"))
            payload["modules"][0]["responsibility"] = "被篡改的职责"
            handoff.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            check = verify_export(folder, spec.version)
            self.assertFalse(check["ok"])
            self.assertTrue(any(not value for value in check["checks"].values()))
            with self.assertRaises(ContractError) as caught:
                verify_export(folder, spec.version + 1)
            self.assertEqual(caught.exception.code, "EXPORT_NOT_FOUND")
        drafts["A"].decisions[0]["choice"] = "被改写的旧草案内容"
        self.assertTrue(spec_binding_problems(spec, snapshot, drafts=drafts))


class DesignPromptBoundaryTest(unittest.TestCase):
    def test_design_budget_has_no_short_fixed_cap(self):
        from ideaflow.agents import output_budget_prompt
        for stage, context in (("draft", {}),
                               ("draft", {"draft_task": "design_repair"})):
            text = output_budget_prompt(stage, context)
            self.assertIn("不设固定短字数上限", text)
            self.assertNotIn("不超过", text)

    def test_role_common_rules_limit_output_and_editable_paths(self):
        from ideaflow.roles import ROLE_COMMON_RULES
        for phrase in ("不重抄 PRD 和全部 ACC", "只修改本次允许路径",
                       "不改需求、不伪造审查结果", "由运行时统一注入"):
            self.assertIn(phrase, ROLE_COMMON_RULES)


class StructuredDesignBoundaryTest(unittest.TestCase):
    def test_web_handle_request_signature_is_validated(self):
        snapshot = build_snapshot("做一个本地 Web 教务系统。").confirm("测试负责人")
        req_ids = [row["id"] for row in snapshot.requirements]
        wrong_interface = {
            "name": "handle_request", "operation": "处理请求", "caller": "入口",
            "parameters": [{"name": "wrong", "type": "str"}],
            "returns": {"type": "str", "description": "结果"},
            "errors": [{"condition": "非法", "message": "错误"}],
        }
        wrong = _design([_module("backend", req_ids, ["main.py", "web_backend.py"],
                                 interfaces=[wrong_interface])],
                        startup={"entry_module": "backend", "backend_module": "backend",
                                 "connection": "main.py 启动后端"})
        issues, _ = design_problems(snapshot, wrong)
        types = {row["type"] for row in issues}
        self.assertIn("DESIGN_CAPABILITY_GAP", types)
        self.assertTrue(any("handle_request" in row["message"] for row in issues))

    def test_navigation_requires_structured_edges_not_keywords(self):
        snapshot = build_snapshot("做一个多页面 Web 系统，不是单页面应用。").confirm("测试负责人")
        req_ids = [row["id"] for row in snapshot.requirements]
        module = _module("pages", req_ids, ["main.py", "web/index.html", "web/main.html"])
        module["responsibility"] = "本模块不提供导航，仅返回页面与数据"
        design = _design([module], pages=[
            {"route": "/", "path": "web/index.html", "direct_access": True},
            {"route": "/main", "path": "web/main.html", "direct_access": True},
        ])
        issues, _ = design_problems(snapshot, design)
        self.assertIn("MULTIPAGE_NOT_DESIGNED", {row["type"] for row in issues})

        good = copy.deepcopy(design)
        good["deliverables"]["pages"][0]["navigation"] = ["/main"]
        good["deliverables"]["pages"][1]["navigation"] = ["/"]
        issues_good, _ = design_problems(snapshot, good)
        self.assertNotIn("MULTIPAGE_NOT_DESIGNED", {row["type"] for row in issues_good})

        broken = copy.deepcopy(good)
        broken["deliverables"]["pages"][0]["navigation"] = ["/ghost"]
        issues_broken, _ = design_problems(snapshot, broken)
        self.assertIn("MULTIPAGE_NOT_DESIGNED", {row["type"] for row in issues_broken})

    def test_auto_open_requires_structured_startup_behavior(self):
        snapshot = _snapshot([requirement(
            "R-01", name="启动", text="一键启动后自动打开首页",
            acceptance=["输入：运行启动脚本 → 预期：自动打开首页"])])
        req_ids = [row["id"] for row in snapshot.requirements]
        module = _module("app", req_ids, ["main.py"])
        module["responsibility"] = "自动打开首页"
        issues, _ = design_problems(snapshot, _design([module]))
        self.assertIn("STARTUP_AUTO_OPEN_MISSING", {row["type"] for row in issues})

        good = _design([module], startup={
            "entry_module": "app", "connection": "启动后打开首页", "auto_open": True})
        issues_good, _ = design_problems(snapshot, good)
        self.assertNotIn("STARTUP_AUTO_OPEN_MISSING", {row["type"] for row in issues_good})

    def test_legacy_snapshot_migration_creates_new_version(self):
        snapshot = _snapshot([requirement(
            "R-01", name="保存", text="保存记录",
            acceptance=["前提：已登录；操作：点击保存 → 预期：显示保存成功"])])
        payload = snapshot.to_json()
        old = copy.deepcopy(payload)
        old["hash_version"] = 2
        old.pop("acceptance_protocol_version", None)
        for item in old["items"]:
            item.pop("acceptance_semantics", None)
            item.pop("acceptance_protocol_version", None)
        from ideaflow.snapshot import Snapshot as Snap
        legacy_probe = Snap.from_json({**old, "hash": None})
        legacy_probe.hash_version = 2
        old["hash"] = legacy_probe.hash
        loaded = Snap.from_json(old)
        self.assertEqual(loaded.hash_version, 2)
        migrated = loaded.migrate_acceptance()
        self.assertEqual(migrated.version, loaded.version + 1)
        self.assertEqual(migrated.hash_version, 3)
        self.assertEqual(migrated.status, "draft")
        self.assertNotEqual(migrated.hash, loaded.hash)


class SnapshotFreezingTest(unittest.TestCase):
    def _snapshot(self):
        return _snapshot([requirement(
            "R-01", name="保存", text="保存记录",
            acceptance=["前提：已登录；操作：点击保存 → 预期：显示保存成功"])])

    def test_saved_v3_semantics_survive_parser_change(self):
        import ideaflow.snapshot as snap_mod
        payload = self._snapshot().to_json()
        original = snap_mod.parse_acceptance
        try:
            snap_mod.parse_acceptance = lambda value: {
                "source_id": "", "body": "changed", "raw": str(value),
                "input": "", "expected": "changed", "action": "",
                "preconditions": "", "parse_status": "ambiguous",
                "ambiguity_reason": "changed"}
            loaded = Snapshot.from_json(copy.deepcopy(payload))
        finally:
            snap_mod.parse_acceptance = original
        self.assertEqual(loaded.hash, payload["hash"])
        self.assertEqual(loaded.items[0]["acceptance_semantics"],
                         payload["items"][0]["acceptance_semantics"])

    def test_modified_frozen_semantics_or_text_is_rejected(self):
        payload = self._snapshot().to_json()
        changed_semantics = copy.deepcopy(payload)
        changed_semantics["items"][0]["acceptance_semantics"][0]["expected"] = "被改写"
        with self.assertRaises(ContractError) as caught:
            Snapshot.from_json(changed_semantics)
        self.assertEqual(caught.exception.code, "HASH_MISMATCH")

        changed_text = copy.deepcopy(payload)
        changed_text["items"][0]["acceptance"][0] = "前提：已登录；操作：点击保存 → 预期：直接成功"
        with self.assertRaises(ContractError) as caught_text:
            Snapshot.from_json(changed_text)
        self.assertEqual(caught_text.exception.code, "HASH_MISMATCH")

        missing = copy.deepcopy(payload)
        missing["items"][0].pop("acceptance_semantics")
        with self.assertRaises(ContractError) as caught_missing:
            Snapshot.from_json(missing)
        self.assertEqual(caught_missing.exception.code, "SNAPSHOT_FROZEN_FIELDS_MISSING")

    def test_explicit_v3_cannot_downgrade_to_legacy_hash(self):
        payload = self._snapshot().to_json()
        legacy = {**copy.deepcopy(payload), "hash": None, "hash_version": 1}
        for item in legacy["items"]:
            item.pop("acceptance_semantics", None)
            item.pop("acceptance_protocol_version", None)
        legacy.pop("acceptance_protocol_version", None)
        legacy_hash = Snapshot.from_json(legacy).hash
        explicit = copy.deepcopy(payload)
        explicit["hash"] = legacy_hash
        with self.assertRaises(ContractError) as caught:
            Snapshot.from_json(explicit)
        self.assertEqual(caught.exception.code, "HASH_MISMATCH")

    def test_revision_refreezes_new_version(self):
        snapshot = self._snapshot()
        revised = snapshot.revise([{"op": "update", "id": "R-01",
                                    "acceptance": ["前提：已登录；操作：点击保存 → 预期：显示保存失败"]}],
                                  reason="重新冻结验收")
        self.assertEqual(revised.version, 2)
        self.assertEqual(revised.hash_version, 3)
        self.assertNotEqual(revised.hash, snapshot.hash)
        loaded = Snapshot.from_json(revised.to_json())
        self.assertEqual(loaded.hash, revised.hash)


class HandleRequestSignatureTest(unittest.TestCase):
    WEB_RAW = "做一个本地 Web 教务系统。"

    def _snapshot(self):
        return build_snapshot(self.WEB_RAW).confirm("测试负责人")

    def _design(self, interface):
        snapshot = self._snapshot()
        req_ids = [row["id"] for row in snapshot.requirements]
        module = _module("backend", req_ids, ["main.py", "web_backend.py"],
                         interfaces=[interface])
        return snapshot, _design([module], startup={
            "entry_module": "backend", "backend_module": "backend",
            "connection": "main.py 启动后端"})

    def _interface(self, *, params=None, returns=None, signature=None):
        return {
            "name": "handle_request", "operation": "处理请求", "caller": "入口",
            "parameters": params if params is not None else [
                {"name": "method", "type": "str"},
                {"name": "path", "type": "str"},
                {"name": "payload", "type": "dict"},
            ],
            "returns": returns if returns is not None else {
                "type": "tuple[int, dict]", "description": "响应结果"},
            "signature": signature or "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
            "errors": [{"condition": "非法", "message": "错误"}],
        }

    def test_correct_type_with_plain_description_passes(self):
        snapshot, design = self._design(self._interface(
            returns={"type": "tuple[int, dict]", "description": "响应结果"}))
        issues, _ = design_problems(snapshot, design)
        self.assertNotIn("DESIGN_CAPABILITY_GAP", {row["type"] for row in issues})

    def test_wrong_type_with_correct_description_is_rejected(self):
        snapshot, design = self._design(self._interface(
            returns={"type": "str", "description": "(status: int, body: dict)"}))
        issues, _ = design_problems(snapshot, design)
        self.assertIn("DESIGN_CAPABILITY_GAP", {row["type"] for row in issues})

    def test_extra_required_parameter_is_rejected(self):
        params = [{"name": "method", "type": "str"},
                  {"name": "path", "type": "str"},
                  {"name": "payload", "type": "dict"},
                  {"name": "context", "type": "dict"}]
        snapshot, design = self._design(self._interface(params=params))
        issues, _ = design_problems(snapshot, design)
        self.assertIn("DESIGN_CAPABILITY_GAP", {row["type"] for row in issues})

    def test_wrong_param_type_and_return_order_are_rejected(self):
        bad_params = [{"name": "method", "type": "int"},
                      {"name": "path", "type": "str"},
                      {"name": "payload", "type": "dict"}]
        snapshot, design = self._design(self._interface(
            params=bad_params,
            signature="handle_request(method: int, path: str, payload: dict) -> tuple[int, dict]"))
        issues, _ = design_problems(snapshot, design)
        self.assertIn("DESIGN_CAPABILITY_GAP", {row["type"] for row in issues})

        snapshot2, design2 = self._design(self._interface(
            returns={"type": "tuple[dict, int]", "description": "顺序错误"},
            signature="handle_request(method: str, path: str, payload: dict) -> tuple[dict, int]"))
        issues2, _ = design_problems(snapshot2, design2)
        self.assertIn("DESIGN_CAPABILITY_GAP", {row["type"] for row in issues2})

    def test_review_and_audit_agree_on_bad_signature(self):
        snapshot, design = self._design(self._interface(
            returns={"type": "str", "description": "(status: int, body: dict)"}))
        drafts = _drafts(snapshot)
        for draft in drafts.values():
            draft.design = copy.deepcopy(design)
        reviews = review_all(snapshot, drafts)
        review_types = {
            row.get("type") for row in reviews["drafts"]["DRAFT-A"]["disagreements"]
            if row.get("design_issue")
        }
        audit_types = {row["type"] for row in design_problems(snapshot, design)[0]}
        self.assertIn("DESIGN_CAPABILITY_GAP", review_types)
        self.assertEqual(review_types, audit_types)


class DesignGapRepairTest(unittest.TestCase):
    def test_gap_tasks_carry_concrete_targets_contract_and_page_ids(self):
        snapshot = build_snapshot("做一个本地 Web 教务系统。").confirm("测试负责人")
        req_ids = [row["id"] for row in snapshot.requirements]
        bad = _design([_module("backend", req_ids, ["main.py", "web_backend.py"])],
                      startup={"entry_module": "backend", "backend_module": "backend",
                               "connection": "main.py 启动后端"})
        issues, _ = design_problems(snapshot, bad)
        gap = next(row for row in issues if row["type"] == "DESIGN_CAPABILITY_GAP")
        self.assertTrue(gap.get("target_modules"))
        required = gap.get("required_interface") or {}
        self.assertEqual(required.get("name"), "handle_request")
        self.assertEqual([p["name"] for p in required.get("parameters") or []],
                         ["method", "path", "payload"])

        multipage = build_snapshot("做一个多页面 Web 系统，不是单页面应用。").confirm("测试负责人")
        ids = [row["id"] for row in multipage.requirements]
        design = _design([_module("pages", ids, ["main.py", "web/index.html", "web/main.html"])],
                         pages=[{"route": "/", "path": "web/index.html", "direct_access": True},
                                {"route": "/main", "path": "web/main.html", "direct_access": True}])
        nav_issue = next(row for row in design_problems(multipage, design)[0]
                         if row["type"] == "MULTIPAGE_NOT_DESIGNED")
        pages = nav_issue.get("existing_pages") or []
        self.assertEqual({row["route"] for row in pages}, {"/", "/main"})

    def test_checkpoint_resume_runs_directed_design_repair_and_continues(self):
        from ideaflow.race import load_race, retry_failed, run_race, save_race

        snapshot = build_snapshot("做一个本地 Web 教务系统。").confirm("测试负责人")
        req_ids = [row["id"] for row in snapshot.requirements]
        bad_design = _design(
            [_module("backend", req_ids, ["main.py", "web_backend.py"])],
            startup={"entry_module": "backend", "backend_module": "backend",
                     "connection": "main.py 启动后端"})
        good_design = copy.deepcopy(bad_design)
        good_design["modules"][0]["interfaces"].append({
            "name": "handle_request", "operation": "处理 HTTP 请求", "caller": "Web 入口",
            "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
            "parameters": [{"name": "method", "type": "str"},
                           {"name": "path", "type": "str"},
                           {"name": "payload", "type": "dict"}],
            "returns": {"type": "tuple[int, dict]", "description": "响应结果"},
            "errors": [{"condition": "请求非法", "message": "返回错误"}],
        })

        def decisions_payload():
            return {
                "decisions": [{
                    "requirement_ids": [rid], "choice": "实现需求",
                    "reason": "最小实现", "cost_days": 2.0,
                    "satisfies": "full", "risk": "低",
                } for rid in req_ids],
                "claims": [{"text": "主张", "requirement_ids": req_ids[:1],
                            "evidence": "rule"}],
                "assumptions": [], "risks": [],
            }

        class BadAgent:
            name = "bad"
            def respond(self, stage, role, context):
                if stage != "draft":
                    raise AssertionError(stage)
                payload = decisions_payload()
                payload["design"] = (copy.deepcopy(bad_design)
                                     if context.get("draft_task") == "design_repair"
                                     else copy.deepcopy(bad_design))
                return payload

        class GoodAgent:
            name = "good"
            def __init__(self):
                self.repair_tasks = []
            def respond(self, stage, role, context):
                if stage != "draft":
                    raise AssertionError(stage)
                payload = decisions_payload()
                if context.get("draft_task") == "design_repair":
                    repair = context.get("design_repair") or {}
                    self.repair_tasks.extend(repair.get("tasks") or [])
                    self.allowed_paths = repair.get("allowed_paths")
                    payload["design"] = copy.deepcopy(good_design)
                else:
                    payload["design"] = copy.deepcopy(bad_design)
                return payload

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            from ideaflow.snapshot import save as save_snapshot
            save_snapshot(snapshot, root)
            race = run_race(snapshot, max_attempts=1, agent=BadAgent(), directory=root)
            self.assertEqual(set(race.failed_groups), {"A", "B"})
            saved = load_race(root)
            self.assertEqual(set(saved.failed_groups), {"A", "B"})
            stored_tasks = []
            for group in ("A", "B"):
                error = saved.groups[group].error or {}
                detail = error.get("detail") or {}
                stored_tasks.extend(detail.get("design_repair_tasks") or [])
            self.assertTrue(any(row.get("target_modules") for row in stored_tasks))
            self.assertTrue(any(row.get("required_interface") for row in stored_tasks))

            agent = GoodAgent()
            resumed = retry_failed(root, max_attempts=1, agent=agent)
            self.assertEqual(resumed.failed_groups, [])
            self.assertEqual(set(resumed.drafts), {"A", "B"})
            self.assertTrue(any(row.get("type") == "DESIGN_CAPABILITY_GAP"
                                and row.get("target_modules") for row in agent.repair_tasks))
            self.assertIn("design.modules", agent.allowed_paths or [])
            for group in ("A", "B"):
                path = root / "drafts" / f"DRAFT-{group}.json"
                saved_draft = Draft.from_json(json.loads(path.read_text(encoding="utf-8")))
                self.assertEqual(saved_draft.hash, resumed.drafts[group].hash)
                self.assertNotEqual(saved_draft.hash,
                                    __import__("ideaflow.drafts", fromlist=["Draft"]).Draft(
                                        **{**saved_draft.__dict__, "design": bad_design}).hash)
            reviews = review_all(snapshot, resumed.drafts)
            self.assertTrue(reviews["verdict"]["eligible"], reviews["verdict"])
            spec = build_spec(snapshot, resumed.drafts, reviews,
                              features={"features": [{
                                  "id": "F-01", "name": "Web 教务",
                                  "description": "Web 教务系统",
                                  "source_refs": [req_ids[0]], "inferred": False,
                                  "priority": "high"}]})
            audit = audit_spec(spec, snapshot)
            self.assertTrue(audit["passed"], audit["issues"])
            save_race(resumed, root)


class R4GapClosureTest(unittest.TestCase):
    def test_multi_arrow_acceptance_preserves_steps_and_marks_uncertain(self):
        from ideaflow.acceptance import parse_acceptance
        labeled = parse_acceptance(
            "前提：教师已登录且当前学期本人教学班有已选课学生 → 打开成绩录入页 → 仅显示本人教学班及对应学生名单")
        self.assertEqual(labeled["parse_status"], "structured")
        self.assertIn("教师已登录", labeled["preconditions"])
        self.assertEqual(labeled["action"], "打开成绩录入页")
        self.assertIn("仅显示本人教学班", labeled["expected"])
        self.assertEqual(labeled["steps"][0], labeled["preconditions"])
        unlabeled = parse_acceptance(
            "管理员登录且当前学期已确定 → 提交无冲突教学班 → 页面提示成功")
        self.assertEqual(unlabeled["parse_status"], "needs_normalization")
        self.assertEqual(len(unlabeled["steps"]), 3)
        self.assertEqual(unlabeled["raw"],
                         "管理员登录且当前学期已确定 → 提交无冲突教学班 → 页面提示成功")
        arrow_expected = parse_acceptance("操作：点击保存 → 预期：显示箭头 → 后续结果")
        self.assertEqual(arrow_expected["parse_status"], "structured")
        self.assertIn("显示箭头 → 后续结果", arrow_expected["expected"])

    def test_acceptance_migration_creates_new_snapshot_version(self):
        from ideaflow.snapshot import Snapshot
        from tests.test_closed_loop_baseline import baseline, requirement
        b = baseline(requirements=[requirement(acceptance=[
            "管理员登录且当前学期已确定 → 提交教学班 → 页面提示成功"])])
        b.publish()
        old = b.to_snapshot("迁移").confirm("测试负责人")
        old_payload = old.to_json()
        old_payload["hash_version"] = 3
        old_payload["acceptance_protocol_version"] = 2
        for item in old_payload["items"]:
            if item.get("type") == "requirement":
                item["acceptance_protocol_version"] = 2
        old_payload.pop("hash", None)
        loaded = Snapshot.from_json(old_payload)
        migrated = loaded.migrate_acceptance()
        self.assertEqual(migrated.version, loaded.version + 1)
        self.assertEqual(migrated.acceptance_protocol_version, 3)
        self.assertNotEqual(migrated.hash, loaded.hash)
        self.assertEqual(migrated.requirements[0]["acceptance"],
                         loaded.requirements[0]["acceptance"])
        self.assertEqual(migrated.requirements[0]["acceptance_semantics"][0]["parse_status"],
                         "needs_normalization")

    def test_shared_resource_contract_and_interface_validation(self):
        from ideaflow.spec import collect_shared_resources
        snapshot = _snapshot([requirement(
            "R-01", name="数据", text="维护数据",
            acceptance=["输入：保存 → 预期：显示已保存"])])
        mod = _module("db", ["R-01"], ["server/db.py", "data/app.db"])
        mod["interfaces"] = [{
            "name": "transaction", "operation": "事务", "caller": "调用方",
            "parameters": [{"name": "request", "type": "dict"}],
            "returns": {"type": "dict", "description": "结果"},
            "errors": [{"condition": "非法", "message": "错误"}],
        }]
        design = _design([mod])
        design["shared_resources"] = [{
            "id": "sqlite_db", "owner_module": "db", "consumers": [],
            "contract_version": "v1", "access_interface": "server/db.py: seed_if_absent()",
            "contract": {"tables": ["users"], "keys": ["id"], "constraints": ["unique"]},
        }]
        issues, trial = design_problems(snapshot, design)
        self.assertIn("SHARED_RESOURCE_INTERFACE_INVALID", {row["type"] for row in issues})
        self.assertIn("contract_definition", trial["shared_resources"][0])
        self.assertEqual(trial["shared_resources"][0]["contract_hash"],
                         __import__("ideaflow.storage", fromlist=["content_hash"]).content_hash(
                             {"tables": ["users"], "keys": ["id"], "constraints": ["unique"]}))
        resources = collect_shared_resources({"modules": trial["modules"],
                                              "delivery_contract": {"shared_resources": trial["shared_resources"]}})
        self.assertTrue(resources[0].get("contract_definition"))

    def test_score_band_requirement_detail_is_checked(self):
        snapshot = build_snapshot(
            "教师录入成绩并查看班级平均分、及格率和分数段分布。").confirm("测试负责人")
        req_ids = [row["id"] for row in snapshot.requirements]
        for row in snapshot.requirements:
            row["normal_flow"] = ["教师查看班级平均分、及格率及分数段分布"]
        rid = req_ids[0]
        mod = _module("grade", req_ids, ["grade.py"])
        mod["interfaces"] = [{
            "name": "stats", "operation": "查看班级成绩统计", "caller": "教师",
            "parameters": [{"name": "request", "type": "dict"}],
            "returns": {"type": "dict", "description": "average, pass_rate"},
            "errors": [{"condition": "非法", "message": "错误"}],
        }]
        issues, _ = design_problems(snapshot, _design([mod]))
        self.assertIn("REQUIREMENT_DETAIL_UNBOUND", {row["type"] for row in issues})
        good = copy.deepcopy(mod)
        good["interfaces"][0]["returns"] = {
            "type": "dict",
            "description": "average, pass_rate, bands(90-100,80-89,70-79,60-69,<60), 空班级/未录成绩处理",
        }
        issues_good, _ = design_problems(snapshot, _design([good]))
        self.assertNotIn("REQUIREMENT_DETAIL_UNBOUND",
                         {row["type"] for row in issues_good})


class R4SavedInputReplayTest(unittest.TestCase):
    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "r4_replay"

    def test_r4_saved_inputs_replay_reports_expected_gaps(self):
        payload = json.loads((self.FIXTURE / "snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(payload.get("hash"), "4ba8f3543ca9c9f37ee93ec9b0378176d64d65dd68124be51f9cfd4eac2bf674")
        snapshot = Snapshot.from_json(payload)
        migrated = snapshot.migrate_acceptance()
        self.assertEqual(migrated.version, snapshot.version + 1)
        self.assertEqual(migrated.acceptance_protocol_version, 3)
        raw = {row["id"]: row for row in snapshot.requirements}
        raw_acc = {rid: list(row.get("acceptance") or []) for rid, row in raw.items()}
        self.assertTrue(all(list(row.get("acceptance") or []) == raw_acc[rid]
                            for rid, row in ((r["id"], r) for r in migrated.requirements)))
        statuses = [sem.get("parse_status")
                    for row in migrated.requirements
                    for sem in row.get("acceptance_semantics") or []]
        self.assertIn("needs_normalization", statuses)
        self.assertNotIn("conversion_failed", statuses)
        features = json.loads((self.FIXTURE / "features.json").read_text(encoding="utf-8"))
        for group in ("B",):
            draft = Draft.from_json(json.loads(
                (self.FIXTURE / "drafts" / f"DRAFT-{group}.json").read_text(encoding="utf-8")))
            conv = convert_design_to_spec(
                migrated, draft.design, decisions=list(draft.decisions),
                acceptance=[], features=features, base=draft)
            self.assertTrue(any(err.get("code") == "SHARED_RESOURCE_INTERFACE_INVALID"
                                for err in conv["errors"]))
            self.assertTrue(all(row.get("contract_definition") for row in conv["shared_resources"]))
            issues, _ = design_problems(migrated, draft.design, features=features,
                                        decisions=draft.decisions, base=draft)
            types = {row["type"] for row in issues}
            self.assertIn("SHARED_RESOURCE_INTERFACE_INVALID", types)
            self.assertIn("REQUIREMENT_DETAIL_UNBOUND", types)


class SnapshotHistoricalCompatibilityTest(unittest.TestCase):
    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "r4_replay"

    def _payload(self):
        return json.loads((self.FIXTURE / "snapshot.json").read_text(encoding="utf-8"))

    def test_r4_loads_with_original_hash_and_tampering_fails(self):
        payload = self._payload()
        loaded = Snapshot.from_json(payload)
        self.assertTrue(loaded.hash == payload["hash"])
        for mutate in ("requirement", "constraint", "semantics"):
            changed = copy.deepcopy(payload)
            if mutate == "requirement":
                changed["items"][0]["text"] = "被改写的需求"
            elif mutate == "constraint":
                item = next(row for row in changed["items"] if row["type"] == "constraint")
                item["text"] = "被改写的约束"
            else:
                item = next(row for row in changed["items"] if row["type"] == "requirement")
                item["acceptance_semantics"][0]["expected"] = "被改写的预期"
            with self.assertRaises(ContractError) as caught:
                Snapshot.from_json(changed)
            self.assertEqual(caught.exception.code, "HASH_MISMATCH")

    def test_parser_swap_does_not_change_historical_validation(self):
        import ideaflow.snapshot as snapshot_module
        payload = self._payload()
        original = snapshot_module.parse_acceptance
        try:
            snapshot_module.parse_acceptance = lambda value: {"changed": True}
            loaded = Snapshot.from_json(copy.deepcopy(payload))
        finally:
            snapshot_module.parse_acceptance = original
        self.assertEqual(loaded.hash, payload["hash"])
        self.assertEqual(loaded.requirements[0]["acceptance_semantics"],
                         payload["items"][0]["acceptance_semantics"])

    def test_migration_invalidates_old_bindings(self):
        payload = self._payload()
        old = Snapshot.from_json(payload)
        new = old.migrate_acceptance()
        self.assertEqual(new.version, old.version + 1)
        self.assertEqual(new.parent_version, old.version)
        self.assertNotEqual(new.hash, old.hash)
        from ideaflow.spec import spec_binding_problems
        class FakeSpec:
            snapshot_id = old.snapshot_id
            snapshot_version = old.version
            snapshot_hash = old.hash
            source_binding = {}
            review_ref = {}
        self.assertTrue(spec_binding_problems(FakeSpec(), new))


class SnakeSingleFileReplayTest(unittest.TestCase):
    """贪吃蛇单文件静态网页：折叠模块后共享资源引用同步更新，悬空引用仍阻断。"""

    def _load(self):
        folder = Path(__file__).resolve().parent / "fixtures" / "snake_single_file_replay"
        snapshot = Snapshot.from_json(json.loads(
            (folder / "snapshot.json").read_text(encoding="utf-8")))
        features = json.loads((folder / "features.json").read_text(encoding="utf-8"))
        drafts = {
            group: Draft.from_json(json.loads(
                (folder / "drafts" / f"DRAFT-{group}.json").read_text(encoding="utf-8")))
            for group in ("A", "B")
        }
        return snapshot, features, drafts

    def test_collapsed_single_file_remaps_shared_resources_and_keeps_logical_units(self):
        snapshot, features, drafts = self._load()
        reviews = review_all(snapshot, drafts)
        spec = build_spec(snapshot, drafts, reviews, features=features)
        self.assertEqual([(m["id"], m["name"]) for m in spec.modules], [("M-01", "Web 单页")])
        self.assertEqual(len(spec.modules[0].get("logical_units") or []), 3)
        audit = audit_spec(spec, snapshot)
        self.assertTrue(audit["passed"], audit["issues"])
        self.assertEqual(audit["counts"]["blocking"], 0)
        contract_resources = {row["id"]: row for row in
                              spec.delivery_contract["shared_resources"]}
        self.assertEqual(contract_resources["match_state"]["owner_module"], "M-01")
        self.assertEqual(contract_resources["render_callback"]["owner_module"], "M-01")
        design_resources = {row["id"]: row for row in
                            spec.design_contract["shared_resources"]}
        self.assertEqual(design_resources["match_state"]["owner_module"], "M-01")
        self.assertEqual(design_resources["render_callback"]["owner_module"], "M-01")
        self.assertTrue(all(not row.get("unresolved_interfaces")
                            for row in design_resources.values()))
        with tempfile.TemporaryDirectory() as folder:
            export_spec(spec, snapshot, folder)
            verified = verify_export(folder, spec.version)
            self.assertTrue(verified["ok"], verified["checks"])
            module_handoff = json.loads(
                (Path(folder) / "handoff.modules.json").read_text(encoding="utf-8"))
            logical = module_handoff["modules"][0]["module"].get("logical_units") or []
            self.assertEqual(len(logical), 3)
            global_handoff = json.loads(
                (Path(folder) / "handoff.global.json").read_text(encoding="utf-8"))
            resources = {row["id"]: row for row in global_handoff["shared_resources"]}
            self.assertEqual(resources["match_state"]["owner_module"], "M-01")
            self.assertEqual(resources["render_callback"]["owner_module"], "M-01")

    def test_truly_dangling_resource_owner_still_blocks(self):
        snapshot, features, drafts = self._load()
        reviews = review_all(snapshot, drafts)
        broken = copy.deepcopy(drafts)
        broken["A"].design["shared_resources"][0]["owner_module"] = "不存在的维护方"
        spec = build_spec(snapshot, broken, reviews, features=features)
        audit = audit_spec(spec, snapshot)
        self.assertFalse(audit["passed"])
        self.assertIn("SHARED_RESOURCE_OWNER_MISSING",
                      {row["type"] for row in audit["issues"]})


if __name__ == "__main__":
    unittest.main()
