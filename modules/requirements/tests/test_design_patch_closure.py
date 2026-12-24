"""草案设计补丁、固定引用目录、分批恢复与错误分类回归。"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from ideaflow.contracts import ContractError, failure_category
from ideaflow.drafts import (
    Draft,
    _draft_design_in_modules,
    apply_design_patch,
    apply_design_response,
    build_draft,
)
from ideaflow.race import (Race, GroupState, _preserved_resume_draft,
                           _terminal_group_error, run_race)
from ideaflow.roles import Role
from ideaflow.snapshot import build as build_snapshot
from ideaflow.spec import (convert_design_to_spec, design_problems,
                           normalize_design_interface)
from ideaflow.specflow import classify_stop
from ideaflow.storage import content_hash


def _snapshot():
    return build_snapshot("做一个本地 Web 教务系统。").confirm("测试负责人")


def _interface(name="backend_api"):
    return {
        "name": name, "operation": "处理业务操作", "caller": "用户入口",
        "parameters": [{"name": "payload", "type": "dict", "description": "业务输入"}],
        "returns": {"type": "dict", "description": "处理结果"},
        "errors": [{"condition": "输入非法", "message": "返回明确错误"}],
    }


def _handle_request_interface():
    return {
        "name": "handle_request", "operation": "处理 HTTP 请求", "caller": "Web 入口",
        "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
        "parameters": [{"name": "method", "type": "str"},
                       {"name": "path", "type": "str"},
                       {"name": "payload", "type": "dict"}],
        "returns": {"type": "tuple[int, dict]", "description": "响应结果"},
        "errors": [{"condition": "请求非法", "message": "返回错误"}],
    }


def _base_design(snapshot):
    req_ids = [row["id"] for row in snapshot.requirements]
    module = {
        "module_key": "backend", "name": "后端", "kind": "business",
        "responsibility": "处理 HTTP 请求并返回结果", "requirement_ids": req_ids,
        "interfaces": [_interface()], "write_paths": ["main.py", "web_backend.py"],
    }
    return {
        "source": "test_design", "modules": [module],
        "deliverables": {
            "entry": "main.py",
            "required": [{"category": "用户启动入口", "kind": "entry", "path": "main.py"}],
            "startup": {"entry_module": "backend", "backend_module": "backend",
                        "connection": "main.py 启动后端"},
        },
        "shared_resources": [], "design_gaps": [],
    }


def _decisions(snapshot):
    req_ids = [row["id"] for row in snapshot.requirements]
    return {
        "decisions": [{
            "requirement_ids": [rid], "choice": "实现需求", "reason": "最小实现",
            "cost_days": 2.0, "satisfies": "full", "risk": "低",
        } for rid in req_ids],
        "claims": [{"text": "主张", "requirement_ids": req_ids[:1], "evidence": "rule"}],
        "assumptions": [], "risks": [],
    }


class DesignPatchClosureTest(unittest.TestCase):
    def test_shared_resources_patch_preserves_modules(self):
        current = _base_design(_snapshot())
        current["shared_resources"] = [{
            "id": "app_db", "owner_module": "backend",
            "consumers": ["backend"], "contract_version": "v1",
            "contract": {"table": "users"}, "access_interface": "connect()",
        }]
        modules_before = copy.deepcopy(current["modules"])
        patched = apply_design_patch(
            current,
            {"shared_resources": [{"id": "app_db", "access_interface": "open_db()"}]},
            allowed_paths=["design.shared_resources"])
        self.assertEqual(patched["modules"], modules_before)
        resource = patched["shared_resources"][0]
        self.assertEqual(resource["access_interface"], "open_db()")
        self.assertEqual(resource["owner_module"], "backend")
        self.assertEqual(resource["contract"]["table"], "users")

    def test_invalid_patch_keeps_previous_design_and_records_candidate(self):
        snapshot = _snapshot()
        bad_design = _base_design(snapshot)

        class BadPatchAgent:
            name = "bad-patch"

            def respond(self, stage, role, context):
                if stage == "draft" and context.get("draft_task") == "design_repair":
                    return {"design_patch": {"modules": [{
                        "module_key": "store", "interfaces": [_handle_request_interface()],
                    }]}}
                return {**_decisions(snapshot), "design": copy.deepcopy(bad_design)}

        with self.assertRaises(ContractError) as caught:
            build_draft(snapshot, "A", agent=BadPatchAgent())
        self.assertEqual(caught.exception.code, "DRAFT_DESIGN_INCOMPLETE")
        detail = caught.exception.detail or {}
        self.assertEqual(detail["preserved"]["design"], bad_design)
        self.assertTrue(detail["attempts"])
        self.assertTrue(all("candidate" in row for row in detail["attempts"]))
        self.assertTrue(detail.get("rejected_candidates"))

    def test_valid_patch_updates_only_target_fields(self):
        snapshot = _snapshot()
        initial = _base_design(snapshot)

        class GoodPatchAgent:
            name = "good-patch"

            def respond(self, stage, role, context):
                if stage == "draft" and context.get("draft_task") == "design_repair":
                    return {"design_patch": {"modules": [{
                        "module_key": "backend",
                        "interfaces": [_interface(), _handle_request_interface()],
                    }]}}
                return {**_decisions(snapshot), "design": copy.deepcopy(initial)}

        draft = build_draft(snapshot, "A", agent=GoodPatchAgent())
        module = draft.design["modules"][0]
        self.assertEqual(module["module_key"], "backend")
        self.assertEqual(module["responsibility"], initial["modules"][0]["responsibility"])
        self.assertEqual(module["write_paths"], initial["modules"][0]["write_paths"])
        self.assertTrue(any(item.get("name") == "handle_request" for item in module["interfaces"]))

    def test_full_replacement_requires_complete_modules(self):
        current = _base_design(_snapshot())
        with self.assertRaises(ContractError) as missing:
            apply_design_response(current, {"replace_design": True, "design": {
                "modules": [{"module_key": "backend", "name": "后端"}]}})
        self.assertEqual(missing.exception.code, "INVALID_FIELD")
        with self.assertRaises(ContractError) as dropped:
            apply_design_response(current, {"replace_design": True, "design": {
                "modules": [], "shared_resources": []}})
        self.assertEqual(dropped.exception.code, "INVALID_FIELD")
        renamed = copy.deepcopy(current)
        renamed["modules"][0]["module_key"] = "api"
        with self.assertRaises(ContractError) as undeclared:
            apply_design_response(current, {"replace_design": True, "design": renamed})
        self.assertEqual(undeclared.exception.code, "MODULE_CHANGE_UNDECLARED")


class DesignBatchRecoveryTest(unittest.TestCase):
    def _skeleton(self):
        return {
            "modules": [
                {"module_key": f"m{i}", "name": f"模块{i}", "kind": "business",
                 "responsibility": f"职责{i}", "requirement_ids": ["R-01"],
                 "write_paths": ["app.py"], "interfaces": []}
                for i in range(1, 6)
            ],
            "shared_resources": [], "design_gaps": [],
            "deliverables": {"entry": "app.py", "required": [
                {"category": "用户启动入口", "kind": "entry", "path": "app.py"}]},
        }

    def test_third_batch_failure_preserves_and_resumes_only_third_batch(self):
        snapshot = _snapshot()
        role = Role(id="group-A", name="A 组", focus="交付", must_answer=(), forbidden="")
        view = {"snapshot": {"id": snapshot.snapshot_id, "version": snapshot.version,
                             "hash": snapshot.hash, "items": snapshot.items}}

        class FailingAgent:
            name = "failing-batch"

            def __init__(self):
                self.calls = []
                self.batch = 0

            def respond(self, stage, role, context):
                task = context.get("draft_task")
                self.calls.append((task, [row.get("module_key") for row in
                                          context.get("design_module_targets") or []]))
                if task == "draft_plan":
                    return {"decisions": []}
                if task == "design_skeleton":
                    return {"design": self_outer._skeleton()}
                if task == "design_module_batch":
                    self.batch += 1
                    if self.batch >= 3:
                        error = ContractError(
                            "LLM_BAD_JSON",
                            "JSON 解析失败：Expecting ',' delimiter: line 1 column 42",
                            "content")
                        error.raw_output = '{"modules": [broken'
                        raise error
                    keys = [row["module_key"] for row in context["design_module_targets"]]
                    return {"modules": [{"module_key": key, "interfaces": [_interface()]}
                                        for key in keys]}
                raise AssertionError(task)

        self_outer = self
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            agent = FailingAgent()
            with self.assertRaises(ContractError) as caught:
                _draft_design_in_modules(snapshot, agent, role, view,
                                         directory=root, group="A")
            self.assertEqual(caught.exception.code, "LLM_BAD_JSON")
            detail = caught.exception.detail or {}
            self.assertEqual(detail.get("batch"), 3)
            self.assertEqual(detail.get("parse_position"), {"line": 1, "column": 42})
            self.assertTrue(detail.get("raw_output"))
            self.assertEqual(detail.get("preserved_batches"), [1, 2])
            work = root / "draft_work" / "DRAFT-A"
            self.assertTrue((work / "plan.json").is_file())
            self.assertTrue((work / "skeleton.json").is_file())
            self.assertTrue((work / "batches" / "batch-01.json").is_file())
            self.assertTrue((work / "batches" / "batch-02.json").is_file())
            failed = __import__("json").loads(
                (work / "batches" / "batch-03.json").read_text(encoding="utf-8"))
            self.assertEqual(failed["status"], "failed")
            self.assertIn("broken", failed["raw_output"])

            class GoodResumeAgent:
                name = "resume"

                def __init__(self):
                    self.calls = []

                def respond(self, stage, role, context):
                    task = context.get("draft_task")
                    self.calls.append((task, [row.get("module_key") for row in
                                              context.get("design_module_targets") or []]))
                    if task != "design_module_batch":
                        raise AssertionError(f"不应重跑已完成阶段：{task}")
                    keys = [row["module_key"] for row in context["design_module_targets"]]
                    return {"modules": [{"module_key": key, "interfaces": [_interface()]}
                                        for key in keys]}

            resumed = GoodResumeAgent()
            raw = _draft_design_in_modules(snapshot, resumed, role, view,
                                           directory=root, group="A")
            self.assertEqual(len(resumed.calls), 1)
            self.assertEqual(resumed.calls[0][0], "design_module_batch")
            self.assertEqual(resumed.calls[0][1], ["m5"])
            self.assertEqual(len(raw["design"]["modules"]), 5)
            self.assertTrue(all(module.get("interfaces") for module in raw["design"]["modules"]))

    def test_module_reference_is_strict_not_substring(self):
        current = _base_design(_snapshot())
        with self.assertRaises(ContractError) as caught:
            apply_design_patch(current, {"modules": [{
                "module_key": "back", "interfaces": [_handle_request_interface()]}]},
                allowed_paths=["design.modules"])
        self.assertEqual(caught.exception.code, "UNKNOWN_MODULE_REF")

    def test_llm_bad_json_is_format_not_provider(self):
        self.assertEqual(failure_category("LLM_BAD_OUTPUT",
                                          cause={"code": "LLM_BAD_JSON"}), "format")
        self.assertEqual(classify_stop("GROUP_FAILED", {"failed_groups": [
            {"code": "LLM_BAD_OUTPUT", "message": "JSON 解析失败：Expecting ',' delimiter"}]}
        )["stop_status"], "draft_output_invalid")
        self.assertNotEqual(classify_stop("LLM_BAD_JSON")["stop_status"], "provider_error")

    def test_real_auth_or_quota_failure_stops_immediately(self):
        race = Race(snapshot_id="REQSET-001", snapshot_version=1, snapshot_hash="x",
                    groups={"A": GroupState(group="A", state="failed", error={
                        "code": "CLI_AUTH_REQUIRED", "message": "认证失败",
                        "failure_class": "provider"})})
        self.assertTrue(_terminal_group_error(race, "A"))
        race.groups["A"].error = {"code": "MODEL_QUOTA", "message": "额度不足",
                                  "failure_class": "provider"}
        self.assertTrue(_terminal_group_error(race, "A"))
        self.assertEqual(classify_stop("MODEL_QUOTA")["stop_status"], "provider_error")

    def test_auth_failure_does_not_retry_second_attempt(self):
        snapshot = _snapshot()
        calls = []

        class AuthAgent:
            name = "auth"

            def respond(self, stage, role, context):
                calls.append(stage)
                raise ContractError("CLI_AUTH_REQUIRED", "认证失败", "transport")

        with tempfile.TemporaryDirectory() as folder:
            race = run_race(snapshot, max_attempts=2, agent=AuthAgent(),
                            directory=folder)
        self.assertEqual(set(race.failed_groups), {"A", "B"})
        self.assertTrue(all(race.groups[group].attempts == 1 for group in ("A", "B")))
        self.assertEqual(len(calls), 2)




class SpecReferenceClosureTest(unittest.TestCase):
    def test_explicit_empty_parameters_are_valid_and_missing_declared_rejected(self):
        snapshot = _snapshot()
        design = _base_design(snapshot)
        module = design["modules"][0]
        module["interfaces"] = [_handle_request_interface(), {
            "name": "bootstrap", "operation": "初始化运行环境", "caller": "启动入口",
            "parameters": [], "returns": {"type": "dict", "description": "初始化结果"},
            "errors": [{"condition": "初始化失败", "message": "返回错误"}],
        }]
        issues, trial = design_problems(snapshot, design)
        self.assertEqual([row for row in issues if row.get("severity") == "blocking"], [])
        interfaces = {item["name"]: item for item in trial["modules"][0]["interfaces"]}
        self.assertTrue(interfaces["bootstrap"]["parameters_declared"])
        self.assertEqual(interfaces["bootstrap"]["parameters"], [])
        self.assertTrue(interfaces["bootstrap"]["signature"].startswith("bootstrap()"))
        self.assertEqual(interfaces["bootstrap"]["input"], "无参数")

        missing = _base_design(snapshot)
        missing["modules"][0]["interfaces"] = [_handle_request_interface(), {
            "name": "bootstrap", "operation": "初始化运行环境", "caller": "启动入口",
            "returns": {"type": "dict", "description": "初始化结果"},
            "errors": [{"condition": "初始化失败", "message": "返回错误"}],
        }]
        issues, _trial = design_problems(snapshot, missing)
        types = {row.get("type") for row in issues}
        self.assertIn("INTERFACE_CONTRACT_INCOMPLETE", types)
        normalized = normalize_design_interface({
            "name": "bootstrap", "operation": "初始化", "caller": "入口",
            "returns": {"type": "dict"}, "errors": []}, module={"requirement_ids": ["R-01"]})
        self.assertFalse(normalized["parameters_declared"])

    def test_requirement_and_constraint_refs_are_separated_with_migration(self):
        snapshot = build_snapshot("做一个本地 Web 教务系统。", constraints=["必须离线运行"]).confirm("测试负责人")
        req_id = snapshot.requirements[0]["id"]
        constraint_id = snapshot.constraints[0]["id"]
        design = _base_design(snapshot)
        design["modules"][0]["requirement_ids"] = [req_id, constraint_id]
        converted = convert_design_to_spec(snapshot, design)
        module = converted["modules"][0]
        self.assertEqual(module["requirement_ids"], [req_id])
        self.assertEqual(module["constraint_refs"], [constraint_id])
        self.assertTrue(any(row.get("ref") == constraint_id and row.get("to") == "constraint_refs"
                            for row in converted["reference_migrations"]))
        unknown = _base_design(snapshot)
        unknown["modules"][0]["requirement_ids"] = [req_id, "C-999"]
        converted_bad = convert_design_to_spec(snapshot, unknown)
        self.assertTrue(any(row.get("code") == "DESIGN_UNRESOLVED_REQUIREMENT_REF"
                            for row in converted_bad["errors"]))

    def test_shared_interface_resolves_catalog_dotted_and_blocks_cross_owner(self):
        snapshot = _snapshot()
        design = _base_design(snapshot)
        backend = design["modules"][0]
        backend["module_key"] = "db"
        backend["name"] = "数据库"
        backend["interfaces"] = [
            _handle_request_interface(),
            {"name": "connect", "operation": "连接数据库", "caller": "调用方",
             "parameters": [{"name": "path", "type": "str"}],
             "returns": {"type": "dict", "description": "连接"},
             "errors": [{"condition": "失败", "message": "返回错误"}]},
            {"name": "transaction", "operation": "事务", "caller": "调用方",
             "parameters": [{"name": "work", "type": "callable"}],
             "returns": {"type": "dict", "description": "结果"},
             "errors": [{"condition": "失败", "message": "回滚"}]},
        ]
        design["shared_resources"] = [{
            "id": "app_db", "owner_module": "db", "consumers": ["db"],
            "access_interface": "db.connect() / db.transaction()",
        }]
        design["reference_catalog"] = {"modules": [{
            "module_key": "db", "name": "数据库", "kind": "business",
            "public_interfaces": [{"name": "connect", "interface_id": "db:connect"},
                                  {"name": "transaction", "interface_id": "db:transaction"}],
        }], "module_keys": ["db"]}
        converted = convert_design_to_spec(snapshot, design)
        resource = converted["shared_resources"][0]
        self.assertEqual(resource["unresolved_interfaces"], [])
        self.assertEqual(len(resource["interface_ids"]), 2)
        self.assertFalse(any(row.get("code") == "SHARED_RESOURCE_INTERFACE_INVALID"
                             for row in converted["errors"]))

        for bad_ref in ("db.missing()", "other.connect()"):
            broken = copy.deepcopy(design)
            broken["shared_resources"][0]["access_interface"] = bad_ref
            converted_bad = convert_design_to_spec(snapshot, broken)
            self.assertTrue(any(row.get("code") == "SHARED_RESOURCE_INTERFACE_INVALID"
                                for row in converted_bad["errors"]), bad_ref)
        cross = copy.deepcopy(design)
        cross["modules"].append({
            "module_key": "auth", "name": "认证", "kind": "business",
            "responsibility": "认证",
            "requirement_ids": design["modules"][0]["requirement_ids"],
            "interfaces": [{"name": "connect", "operation": "认证连接", "caller": "调用方",
                            "parameters": [], "returns": {"type": "dict", "description": "x"},
                            "errors": []}],
            "write_paths": ["main.py", "web_backend.py"],
        })
        cross["shared_resources"][0]["access_interface"] = "auth.connect()"
        converted_cross = convert_design_to_spec(snapshot, cross)
        self.assertTrue(any(row.get("code") == "SHARED_RESOURCE_INTERFACE_INVALID"
                            for row in converted_cross["errors"]))


class RepairAccumulationTest(unittest.TestCase):
    def test_candidate_accumulates_and_bad_patch_does_not_pollute(self):
        snapshot = _snapshot()
        initial = _base_design(snapshot)
        initial["design_gaps"] = [{"question": "待补设计缺口", "blocking": True,
                                   "requirement_ids": [snapshot.requirements[0]["id"]]}]
        contexts = []

        class AccumulatingAgent:
            name = "accumulating"

            def respond(self, stage, role, context):
                if stage == "draft" and context.get("draft_task") == "design_repair":
                    repair = context["design_repair"]
                    contexts.append(copy.deepcopy(repair))
                    if repair["attempt"] == 1:
                        return {"design_patch": {"modules": [{
                            "module_key": "backend",
                            "interfaces": [_interface(), _handle_request_interface()],
                        }]}}
                    return {"design_patch": {"modules": [{"module_key": "no_such_module"}]}}
                return {**_decisions(snapshot), "design": copy.deepcopy(initial)}

        with self.assertRaises(ContractError) as caught:
            build_draft(snapshot, "A", agent=AccumulatingAgent())
        self.assertEqual(caught.exception.code, "DRAFT_DESIGN_INCOMPLETE")
        self.assertEqual(len(contexts), 2)
        self.assertEqual(contexts[1]["previous_design_hash"],
                         content_hash(contexts[1]["previous_design"]))
        self.assertTrue(any(i.get("name") == "handle_request"
                            for i in contexts[1]["previous_design"]["modules"][0]["interfaces"]))
        self.assertEqual(contexts[0]["previous_design"], initial)
        self.assertTrue(any(row.get("kind") == "invalid_patch"
                            for row in caught.exception.detail["attempts"]))
        working = caught.exception.detail["working_candidate"]
        self.assertEqual(working["hash"], content_hash(working["design"]))
        self.assertTrue(any(i.get("name") == "handle_request"
                            for i in working["design"]["modules"][0]["interfaces"]))

    def test_resume_prefers_valid_working_candidate_with_version_binding(self):
        snapshot = _snapshot()
        initial = _base_design(snapshot)
        candidate = copy.deepcopy(initial)
        candidate["modules"][0]["interfaces"].append(_handle_request_interface())
        candidate["reference_catalog"] = {"modules": [{"module_key": "backend",
                                                       "public_interfaces": []}],
                                          "module_keys": ["backend"]}
        ref = {"snapshot_id": snapshot.snapshot_id, "version": snapshot.version,
               "hash": snapshot.hash}
        decisions_payload = _decisions(snapshot)
        preserved = {
            "draft": {"draft_id": "DRAFT-A", "group": "A", "group_name": "A",
                      "objective": "x", "summary": "x", "snapshot_ref": ref,
                      "decisions": decisions_payload["decisions"],
                      "claims": decisions_payload["claims"], "assumptions": [],
                      "risks": [], "constraints_checked": [], "packages": [],
                      "estimate": {"commit_days": 1.0, "optimistic": 1.0,
                                   "likely": 1.0, "pessimistic": 1.0},
                      "design": initial, "hash": ""},
        }
        state = GroupState(group="A", state="failed", error={
            "code": "DRAFT_DESIGN_INCOMPLETE", "message": "x",
            "failure_class": "design",
            "detail": {"working_candidate": {
                "design": candidate, "hash": content_hash(candidate),
                "snapshot_ref": ref},
                "preserved": preserved}})
        draft = _preserved_resume_draft(state, snapshot)
        self.assertIsNotNone(draft)
        self.assertEqual(draft.design, candidate)
        bad_ref = dict(ref, hash="wrong-hash")
        state.error["detail"]["working_candidate"] = {
            "design": candidate, "hash": content_hash(candidate), "snapshot_ref": bad_ref}
        draft_bad = _preserved_resume_draft(state, snapshot)
        self.assertIsNotNone(draft_bad)
        self.assertEqual(draft_bad.design, initial)

    def test_resume_recovers_working_candidate_from_earlier_attempt(self):
        snapshot = _snapshot()
        initial = _base_design(snapshot)
        candidate = copy.deepcopy(initial)
        candidate["modules"][0]["interfaces"].append(_handle_request_interface())
        candidate["reference_catalog"] = {"modules": [{"module_key": "backend",
                                                       "public_interfaces": []}],
                                          "module_keys": ["backend"]}
        ref = {"snapshot_id": snapshot.snapshot_id, "version": snapshot.version,
               "hash": snapshot.hash}
        decisions_payload = _decisions(snapshot)
        preserved = {
            "draft": {"draft_id": "DRAFT-A", "group": "A", "group_name": "A",
                      "objective": "x", "summary": "x", "snapshot_ref": ref,
                      "decisions": decisions_payload["decisions"],
                      "claims": decisions_payload["claims"], "assumptions": [],
                      "risks": [], "constraints_checked": [], "packages": [],
                      "estimate": {"commit_days": 1.0, "optimistic": 1.0,
                                   "likely": 1.0, "pessimistic": 1.0},
                      "design": initial, "hash": ""},
        }
        earlier = {
            "code": "DRAFT_DESIGN_INCOMPLETE", "message": "x", "failure_class": "design",
            "detail": {"working_candidate": {
                "design": candidate, "hash": content_hash(candidate), "snapshot_ref": ref},
                "preserved": preserved}}
        state = GroupState(group="A", state="failed", error={
            "code": "LLM_BAD_OUTPUT", "message": "CLI 没有返回模型答复",
            "failure_class": "format"})
        race = Race(snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
                    snapshot_hash=snapshot.hash, groups={"A": state}, attempts=[
                        {"group": "A", "attempt": 1, "state": "failed", "error": earlier},
                        {"group": "A", "attempt": 2, "state": "failed", "error": state.error},
                    ])
        draft = _preserved_resume_draft(state, snapshot, race=race)
        self.assertIsNotNone(draft)
        self.assertEqual(draft.design, candidate)


if __name__ == "__main__":
    unittest.main()
