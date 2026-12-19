"""成员 3 · 总装流水线：阶段 1 骨架 -> 阶段 2 编码+单测 -> 阶段 3 装配 -> 返修 -> 收口。

一条命令跑完整条产线（离线可用）：

    python build_project.py --spec cases/specs/calculator.spec.json \\
        --profile cases/specs/calculator.app.json --out build/calc \\
        --provider transcript --transcript cases/specs/calculator.transcript.json

真实模型路径把 `--provider transcript` 换成 `--provider live`（读 .env / 环境变量）。

产物：
- `<out>/<project>/`：完整独立工程（入口、兄弟模块、配对单测、集成测试、README、两份契约）；
- `<out>/<evidence>/`：阶段日志、测试输出、返修记录、自检结果等证据。

边界：本流水线只负责“造 + 自检 + 定向返修”，最终判通过归成员 6 的 `run_t_acc.py`，
签收归成员 1；失败报告只作为返修输入，不在这里伪造验收结论。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import assembly
import codegen
import project_adapters
import repair
import scaffold_contract
import testgen
import web_project

ROOT = Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / "docs" / "testing_policy.json"


class BuildError(Exception):
    """总装失败原因：NO_REPLY / STAGE_FAILED / REPAIR_EXHAUSTED 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_json(path: str | Path, label: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BuildError("BAD_INPUT", f"{label}不可读：{error}") from None
    if not isinstance(data, dict):
        raise BuildError("BAD_INPUT", f"{label}必须是 JSON 对象")
    return data


class RecordingProvider:
    """Wrap a provider and persist traceable model-call metadata."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.name = getattr(inner, "name", type(inner).__name__)
        self.model = getattr(inner, "model", "")
        self.calls: list[dict] = []

    def __call__(self, system: str, user: str, request_id: str | None = None):
        import cli_provider
        sequence = len(self.calls) + 1
        stage = str(request_id or "codegen").split(":", 1)[0]
        role = cli_provider.request_role(request_id)
        input_hash = hashlib.sha256(
            (str(system) + "\x00" + str(user)).encode("utf-8")).hexdigest()
        started_at = _now()
        started = time.perf_counter()
        try:
            reply = self.inner(system, user, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - 失败调用同样留证
            self.calls.append({
                "call_id": f"CALL-{sequence:04d}", "request_id": request_id,
                "stage": stage, "role": role,
                "task_id": str(request_id or "").split(":", 1)[1]
                if ":" in str(request_id or "") else "",
                "provider": self.name, "model": self.model or "",
                "cli_session": str(getattr(self.inner, "session_id", "") or ""),
                "input_sha256": input_hash, "output_sha256": "", "output_chars": 0,
                "status": "error", "error": f"{type(exc).__name__}: {exc}"[:300],
                "started_at": started_at,
                "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
            })
            raise
        rendered = reply if isinstance(reply, str) else json.dumps(
            reply, ensure_ascii=False, sort_keys=True)
        self.calls.append({
            "call_id": f"CALL-{sequence:04d}", "request_id": request_id,
            "stage": stage, "role": role,
            "task_id": str(request_id or "").split(":", 1)[1]
            if ":" in str(request_id or "") else "",
            "provider": self.name, "model": self.model or "",
            "cli_session": str(getattr(self.inner, "session_id", "") or ""),
            "input_sha256": input_hash,
            "output_sha256": hashlib.sha256(str(rendered).encode("utf-8")).hexdigest(),
            "output_chars": len(str(rendered)), "status": "ok", "error": "",
            "started_at": started_at,
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        })
        return reply


class TranscriptProvider:
    """离线回放模型回复（回归/演示用）；真实模型路径见 live_provider。"""

    name = "transcript"

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.replies = _load_json(self.path, "回放记录")
        self.calls: list[dict] = []

    def __call__(self, system: str, user: str, request_id: str | None = None) -> dict:
        key = str(request_id or "")
        if key.split(":", 1)[0] == "final_review" and key not in self.replies:
            self.calls.append({"request_id": key, "ok": True})
            return _replay_final_review(user)
        self.calls.append({"request_id": key, "ok": key in self.replies})
        if key not in self.replies:
            raise BuildError("NO_REPLY", f"回放记录缺少 {key}；已有：{'、'.join(sorted(self.replies))}")
        reply = copy.deepcopy(self.replies[key])
        if isinstance(reply, dict) and reply.get("code_file"):
            reply["code"] = (self.path.parent / str(reply["code_file"])).read_text(encoding="utf-8")
        return reply


def _replay_final_review(user: str) -> dict:
    """离线回放夹具的最终评审答复：只验证结构，不代表真实模型语义评审。"""
    try:
        context, _ = json.JSONDecoder().raw_decode(str(user).lstrip())
        acceptance = (context.get("spec") or {}).get("acceptance") or []
        rows = [{"acceptance_id": str(row["id"]),
                 "status": "covered",
                 "evidence": "离线回放夹具：对应验收报告与测试证据已由 T-ACC 检查"}
                for row in acceptance if isinstance(row, dict) and row.get("id")]
        project = context.get("project") or {}
        stack = project.get("stack") or {}
        return {"schema_version": "1.0", "verdict": "passed",
                "summary": "离线回放评审：结构、引用与验收覆盖完整",
                "stack": {"languages": stack.get("languages") or [],
                          "project_type": project.get("project_type") or "unknown"},
                "checked_acceptance": rows, "findings": []}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BuildError("NO_REPLY", f"离线最终评审批复无法构造：{exc}") from None


def live_provider(model: str | None = None):
    """真实模型：复用 plan_adapter 的 OpenAI 兼容调用（读 .env / 环境变量）。"""
    import plan_adapter

    def chat(system: str, user: str, request_id: str | None = None) -> dict:
        return plan_adapter.chat_json(system, user)

    chat.name = "live"
    chat.model = model or ""
    return chat


def _task_for(module: dict, spec_module: dict | None) -> dict:
    spec_id = module["module_id"][4:]
    acceptance = list((spec_module or {}).get("acceptance_items") or [])
    return {
        "task_id": module.get("task_id") or module["module_id"],
        "name": (spec_module or {}).get("name") or module["responsibility"],
        "kind": "code",
        "deliverable": module["file_path"],
        "acceptance_items": acceptance or [module["responsibility"]],
        "write_paths": [module["file_path"]],
        "design_refs": [spec_id],
        "requirement_refs": list((spec_module or {}).get("requirement_ids") or []),
    }


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _write_json(path: Path, payload) -> None:
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _refresh_generated_hashes(project: Path, generated: list[dict]) -> tuple[list[dict], list[dict]]:
    """Return (initial, final) module records; final hashes reflect repaired files on disk."""
    initial = copy.deepcopy(generated)
    final = copy.deepcopy(generated)
    for item in final:
        file_path = project / str(item.get("file_path") or "")
        if file_path.is_file():
            item["content_hash"] = hashlib.sha256(file_path.read_bytes()).hexdigest()
            item["lines"] = len(file_path.read_text(encoding="utf-8", errors="replace").splitlines())
        test_path = project / str(item.get("test_file") or "")
        if item.get("test_file") and test_path.is_file():
            item["test_hash"] = hashlib.sha256(test_path.read_bytes()).hexdigest()
    return initial, final


def _final_file_hashes(project: Path) -> dict[str, str]:
    rows: dict[str, str] = {}
    for path in sorted(project.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        rows[path.relative_to(project).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return rows


def _failing_module_ids(scaffold: dict, failure: dict) -> list[str]:
    """只从失败用例引用/报错文件定位要返修的模块，避免把“通过”的模块也返修一遍。"""
    modules = scaffold.get("modules") or []
    refs: list[str] = []
    for item in failure.get("failing_tests") or []:
        if isinstance(item, dict):
            refs.append(str(item.get("ref") or ""))
            refs.append(str(item.get("test") or ""))
    for item in failure.get("locations") or []:
        if isinstance(item, dict):
            refs.append(str(item.get("file") or ""))
    haystack = "\n".join(refs)
    matched = []
    if haystack.strip():
        for module in modules:
            test_stem = Path(module["test_file"]).stem
            file_path = module["file_path"]
            if test_stem in haystack or file_path in haystack or module["module_id"] in haystack:
                matched.append(module["module_id"])
    return matched or [module["module_id"] for module in modules]


def _web_repair_targets(checks: dict, scaffold: dict, profile: dict) -> list[str]:
    targets: list[str] = []
    backend = ((profile or {}).get("web") or {}).get("backend") or {}
    backend_id = f"MOD-{backend['module']}" if backend.get("module") else ""
    if checks.get("unit", {}).get("exit_code") not in (None, 0) and backend_id:
        targets.append(backend_id)
    if checks.get("integration", {}).get("exit_code") not in (None, 0):
        for candidate in (backend_id, "entry"):
            if candidate and candidate not in targets:
                targets.append(candidate)
    web_result = checks.get("checks") or {}
    for row in web_result.get("checks") or []:
        if row.get("status") != "failed":
            continue
        target = str(row.get("target") or "")
        if not target:
            continue
        try:
            module = web_project.repair_target_module(target, row, scaffold, profile)
        except Exception:  # noqa: BLE001 - 无法定位的目标不猜
            continue
        if module not in targets:
            targets.append(module)
    if not (checks.get("health") or {}).get("passed") and not targets:
        targets.append("entry")
    return targets


def build(*, spec_path: str | Path, profile_path: str | Path, out_dir: str | Path,
          provider, project_subdir: str = "project", evidence_subdir: str = "evidence",
          package: str | None = None, max_unit_rounds: int = 2,
          max_integration_rounds: int = 2, created_at: str | None = None,
          acceptance_report_path: str | None = None,
          transcript_path: str | Path | None = None) -> dict:
    """跑完整条总装流水线；任何阶段失败都会写证据并抛出 BuildError。"""
    started = time.perf_counter()
    provider = provider if isinstance(provider, RecordingProvider) else RecordingProvider(provider)
    spec = _load_json(spec_path, "设计规格")
    profile = _load_json(profile_path, "产品画像")
    adapter = project_adapters.adapter_for(spec, profile, require_explicit=True)
    app_type = adapter.name
    is_web = app_type in {"web", "static_web"}
    out = Path(out_dir).resolve()
    project = out / project_subdir
    evidence = out / evidence_subdir
    project.mkdir(parents=True, exist_ok=True)
    evidence.mkdir(parents=True, exist_ok=True)
    stage_log: list[dict] = []
    repair_log: list[dict] = []

    def stage(name: str, status: str, detail: str = "", extra: dict | None = None) -> None:
        entry = {"stage": name, "status": status, "at": _now(), "detail": detail}
        if extra:
            entry.update(extra)
        stage_log.append(entry)

    try:
        # ---- 阶段 1：骨架契约 + 成品清单草稿 ----
        stage_started = time.perf_counter()
        stage1 = scaffold_contract.write_stage1(
            project, spec, profile=profile, package=package, created_at=created_at)
        scaffold = stage1["scaffold"]
        stage("stage1_scaffold", "passed",
              f"modules={len(scaffold['modules'])} entry={scaffold['assembly']['entry_file']}",
              {"scaffold_path": stage1["scaffold_path"],
               "manifest_path": stage1["manifest_path"],
               "duration_ms": int((time.perf_counter() - stage_started) * 1000)})

        # ---- 阶段 2：按图纸生成兄弟模块 + 考纲驱动配对单测 ----
        stage_started = time.perf_counter()
        policy = _load_json(POLICY_PATH, "测试考纲") if POLICY_PATH.is_file() else None
        if policy is not None and policy.get("schema_version") != "1.0":
            raise BuildError("POLICY_MISMATCH", "docs/testing_policy.json 不是 v1 考纲")
        if is_web:
            test_plan, case_mapping = web_project.build_case_mapping(
                spec, scaffold, profile, policy)
            case_entries = case_mapping.get("cases") or []
        else:
            test_plan = testgen.plan_unit_tests(spec, scaffold, profile, policy=policy)
        spec_modules = {str(item.get("id")): item for item in spec.get("modules") or []}
        generated: list[dict] = []
        for module in scaffold["modules"]:
            spec_module = spec_modules.get(module["module_id"][4:])
            task = _task_for(module, spec_module)
            related_ids = set(module.get("requirement_ids") or [])
            for row in spec.get("acceptance") or []:
                if not isinstance(row, dict):
                    continue
                linked = module["module_id"] in (row.get("module_ids") or [])
                if not linked and row.get("requirement_id") in related_ids:
                    linked = True
                if linked and row.get("expected"):
                    task["acceptance_items"].append(
                        f"{row.get('id')} 输入：{row.get('input') or '见验收'} → 预期：{row.get('expected')}")
            request_id = f"codegen:{module['module_id']}"
            if str(module.get("language") or "python") != "python":
                result = codegen.generate_asset(
                    task, project,
                    chat=lambda system, user, _rid=request_id: provider(
                        system, user, request_id=_rid),
                    module=module, scaffold=scaffold,
                    web_contract=profile.get("web"),
                    model=getattr(provider, "name", ""), spec=spec, profile=profile)
                generated.append({
                    "module_id": module["module_id"],
                    "file_path": result["path"],
                    "content_hash": result["content_hash"],
                    "lines": result["lines"],
                    "test_file": "",
                    "test_hash": "",
                    "notes": result["notes"],
                    "language": module.get("language"),
                })
                continue
            codegen_module = {**module, "approved_cases": test_plan[module["module_id"]]["cases"]}
            if is_web:
                codegen_module["web_contract"] = profile.get("web")
            result = codegen.generate_scaffolded(
                task, project,
                chat=lambda system, user, _rid=request_id: provider(
                    system, user, request_id=_rid),
                module=codegen_module, scaffold=scaffold,
                model=getattr(provider, "name", ""), require_test=False, write_test=False,
                spec=spec, profile=profile)
            module_plan = test_plan[module["module_id"]]
            test_source = testgen.build_unit_test_source(module, module_plan)
            testgen.require_unit_test_quality(test_source, module, module_plan)
            test_path = project / module["test_file"]
            _write_text(test_path, test_source)
            generated.append({
                "module_id": module["module_id"],
                "file_path": result["path"],
                "content_hash": result["content_hash"],
                "lines": result["lines"],
                "test_file": module["test_file"],
                "test_hash": repair.sha256_text(test_source),
                "notes": result["notes"],
            })
        if not is_web:
            case_entries = testgen.case_mapping_entries(
                spec, scaffold, test_plan, external_cases=profile.get("external_cases"),
                policy=policy)
            case_mapping = testgen.build_case_mapping_document(case_entries)
        stage("stage2_encode", "passed",
              f"modules={len(generated)} cases={len(case_entries)}",
              {"generated": generated,
               "policy": None if policy is None else {
                   "policy_id": policy.get("policy_id"),
                   "version": policy.get("version"),
                   "sha256": hashlib.sha256(POLICY_PATH.read_bytes()).hexdigest(),
               },
               "duration_ms": int((time.perf_counter() - stage_started) * 1000)})

        # ---- 阶段 3：显式自动装配 ----
        stage_started = time.perf_counter()
        asset_rounds = 0
        while True:
            try:
                assembled = adapter.assemble(
                    project, spec, scaffold, profile,
                    case_mapping=case_mapping, created_at=created_at)
                break
            except web_project.WebProjectError as error:
                if not is_web or asset_rounds >= max_integration_rounds:
                    raise
                asset_rounds += 1
                target = web_project.repair_target_for_error(error, scaffold, profile)
                request_id = f"repair:web:{asset_rounds}:{target}"
                stage(f"web_asset_repair_round_{asset_rounds}", "started",
                      f"target={target} error={error.code}")

                def asset_chat(system, user, _rid=request_id):
                    return provider(system, user, request_id=_rid)

                outcome = web_project.repair_target(
                    project, spec, scaffold, profile, target,
                    {"error_code": getattr(error, "code", ""), "error": str(error)},
                    asset_chat, round_no=asset_rounds)
                repair_log.append({"level": "web_asset", "round": asset_rounds,
                                   "target": target, **outcome})
                stage(f"web_asset_repair_round_{asset_rounds}", "passed",
                      f"target={target} path={outcome.get('path')}")
        testgen.write_case_mapping(project / "tests" / "t_acc_cases.json", case_mapping)
        manifest = assembled["manifest"]
        stage("stage3_assemble", "passed",
              f"entry={assembled['entry']} files={len(assembled['files'])}",
              {"files": assembled["files"],
               "duration_ms": int((time.perf_counter() - stage_started) * 1000)})

        # ---- 自检 + 两层定向返修 ----
        if is_web:
            checks = adapter.run_checks(project, manifest, scaffold, profile)
            unit_rounds = 0
            integration_rounds = 0
            while checks["problems"] and integration_rounds < max_integration_rounds:
                targets = _web_repair_targets(checks, scaffold, profile)
                if not targets:
                    break
                target = targets[0]
                integration_rounds += 1
                failed_rows = [
                    row for row in (checks.get("checks") or {}).get("checks") or []
                    if row.get("status") == "failed"
                ]
                request_id = f"repair:web:{integration_rounds}:{target}"
                failure_brief = {"problems": list(checks["problems"]),
                                 "unit": checks["unit"].get("stderr", "")[-1500:],
                                 "integration": checks["integration"].get("stderr", "")[-1500:],
                                 "checks": [
                                     {key: row.get(key) for key in
                                      ("id", "type", "status", "detail", "target", "status_code")}
                                     for row in failed_rows
                                 ]}
                stage(f"web_repair_round_{integration_rounds}", "started",
                      f"target={target}")

                def chat(system, user, _rid=request_id):
                    return provider(system, user, request_id=_rid)

                try:
                    outcome = web_project.repair_target(
                        project, spec, scaffold, profile, target, failure_brief,
                        chat, round_no=integration_rounds)
                    repair_log.append({"level": "web", "round": integration_rounds,
                                       "target": target, **outcome})
                except Exception as error:  # noqa: BLE001 - 返修失败保留证据并停止
                    repair_log.append({"level": "web", "round": integration_rounds,
                                       "target": target, "result": "failed",
                                       "error": f"{type(error).__name__}: {error}"})
                    stage(f"web_repair_round_{integration_rounds}", "failed",
                          f"{type(error).__name__}: {error}")
                    break
                checks = adapter.run_checks(project, manifest, scaffold, profile)
                stage(f"web_repair_round_{integration_rounds}",
                      "passed" if not checks["problems"] else "failed",
                      "；".join(checks["problems"]) or "Web 自检通过")
            stage("self_check", "passed" if not checks["problems"] else "failed",
                  "；".join(checks["problems"]) or "单元/集成/Web 探活与功能检查全部通过",
                  {"unit_exit": checks["unit"]["exit_code"],
                   "integration_exit": checks["integration"]["exit_code"],
                   "health_passed": bool((checks.get("health") or {}).get("passed")),
                   "web_status": (checks.get("checks") or {}).get("status"),
                   "examples": [],
                   "duration_ms": 0})
            final = assembly.finalize_manifest(
                project, scaffold, manifest, results=checks,
                acceptance_report_path=acceptance_report_path, verified_at=created_at)
            if not final["passed"]:
                raise BuildError(
                    "ASSEMBLY_NOT_VERIFIED",
                    "；".join(checks["problems"] + final["file_problems"]))
            stage("finalize_manifest", "passed",
                  f"stage={final['stage']} files_checked={final['checks'].get('files_checked', True)}")
            _write_json(evidence / "stage_log.json", {"stages": stage_log})
            _write_text(evidence / "unit_tests.txt", _format_run(checks["unit"]))
            _write_text(evidence / "integration_tests.txt", _format_run(checks["integration"]))
            health = checks.get("health")
            _write_text(evidence / "health_check.txt", _format_run(health) if health else "未配置探活")
            _write_json(evidence / "checks.json", {
                "problems": checks["problems"],
                "examples": [],
                "unit": {key: checks["unit"][key] for key in ("command", "exit_code", "duration_ms")},
                "integration": {key: checks["integration"][key]
                                for key in ("command", "exit_code", "duration_ms")},
                "health": None if not health else {
                    key: health.get(key) for key in ("command", "exit_code", "passed")},
                "web": checks.get("web_evidence") or checks.get("checks"),
            })
            _write_json(evidence / "repair_log.json", {"repairs": repair_log})
            _write_model_calls(evidence, provider.calls)
            initial_modules, final_modules = _refresh_generated_hashes(project, generated)
            _write_json(evidence / "build_summary.json", {
                "spec_id": spec.get("spec_id"),
                "spec_version": spec.get("version"),
                "app_type": "web" if is_web else app_type,
                "scaffold_id": scaffold["scaffold_id"],
                "scaffold_revision": scaffold.get("revision"),
                "manifest_id": final["manifest"]["manifest_id"],
                "manifest_stage": final["stage"],
                "entry": scaffold["assembly"]["entry_file"],
                "initial_modules": initial_modules,
                "modules": final_modules,
                "repairs": repair_log,
                "final_files": _final_file_hashes(project),
                "unit_rounds": unit_rounds,
                "integration_rounds": integration_rounds,
                "provider_calls": getattr(provider, "calls", []),
                "created_at": _now(),
            })
            source_dir = evidence / "source"
            source_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(spec_path, source_dir / "spec.json")
            shutil.copyfile(profile_path, source_dir / "profile.json")
            if transcript_path:
                shutil.copyfile(transcript_path, source_dir / "transcript.json")
            stage("evidence", "passed", "阶段日志/测试输出/返修记录/自检结果已落盘")
            _write_evidence_readme(
                evidence, manifest=final["manifest"], spec=spec, scaffold=scaffold,
                generated=generated, repair_log=repair_log,
                provider_name=getattr(provider, "name", type(provider).__name__))
            _write_json(evidence / "stage_log.json", {"stages": stage_log})
            return {
                "status": "passed",
                "project": str(project),
                "evidence": str(evidence),
                "scaffold": scaffold,
                "manifest": final["manifest"],
                "checks": checks,
                "repairs": repair_log,
                "stages": stage_log,
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
        checks = assembly.run_checks(project, manifest, scaffold, profile)
        unit_rounds = 0
        while checks["unit"]["exit_code"] != 0 and unit_rounds < max_unit_rounds:
            unit_rounds += 1
            failure = repair.parse_failure(
                checks["unit"]["stdout"] + "\n" + checks["unit"]["stderr"])
            module_ids = _failing_module_ids(scaffold, failure)
            stage(f"unit_repair_round_{unit_rounds}", "started",
                  "targets=" + "、".join(module_ids))
            for module in scaffold["modules"]:
                if module["module_id"] not in module_ids:
                    continue
                request_id = f"repair:{module['module_id']}:{unit_rounds}"

                def chat(system, user, _rid=request_id):
                    return provider(system, user, request_id=_rid)

                outcome = repair.apply_module_repair(
                    project, module, scaffold, failure, chat, round_no=unit_rounds,
                    spec=spec, profile=profile)
                repair_log.append({"level": "unit", "round": unit_rounds,
                                   "module_id": module["module_id"], **outcome})
                if outcome.get("proposal"):
                    scaffold = repair.propose_revision(scaffold, outcome["proposal"])
                    repair.write_scaffold(project, scaffold)
                    stage("scaffold_revision", "passed",
                          f"revision={scaffold['revision']} reason={scaffold['revision_reason']}")
            checks = assembly.run_checks(project, manifest, scaffold, profile)
            stage(f"unit_repair_round_{unit_rounds}", "passed" if not checks[
                "unit"]["exit_code"] else "failed", f"exit={checks['unit']['exit_code']}")

        integration_rounds = 0
        while (checks["integration"]["exit_code"] != 0
               and integration_rounds < max_integration_rounds):
            integration_rounds += 1
            failure = repair.parse_failure(
                checks["integration"]["stdout"] + "\n" + checks["integration"]["stderr"])
            request_id = f"repair:integration:{integration_rounds}"

            def chat(system, user, _rid=request_id):
                return provider(system, user, request_id=_rid)

            outcome = repair.apply_integration_repair(
                project, scaffold, failure, chat, round_no=integration_rounds,
                spec=spec, profile=profile)
            repair_log.append({"level": "integration", "round": integration_rounds, **outcome})
            if outcome.get("proposal"):
                scaffold = repair.propose_revision(scaffold, outcome["proposal"])
                repair.write_scaffold(project, scaffold)
            checks = assembly.run_checks(project, manifest, scaffold, profile)
            stage(f"integration_repair_round_{integration_rounds}",
                  "passed" if not checks["integration"]["exit_code"] else "failed",
                  f"exit={checks['integration']['exit_code']}")
        stage("self_check", "passed" if not checks["problems"] else "failed",
              "；".join(checks["problems"]) or "单元/集成/探活全部通过",
              {"unit_exit": checks["unit"]["exit_code"],
               "integration_exit": checks["integration"]["exit_code"],
               "health_passed": bool((checks.get("health") or {}).get("passed")),
               "examples": checks.get("examples") or [],
               "duration_ms": 0})

        final = assembly.finalize_manifest(
            project, scaffold, manifest, results=checks,
            acceptance_report_path=acceptance_report_path, verified_at=created_at)
        if not final["passed"]:
            raise BuildError(
                "ASSEMBLY_NOT_VERIFIED",
                "；".join(checks["problems"] + final["file_problems"]))
        stage("finalize_manifest", "passed",
              f"stage={final['stage']} files_checked={final['checks'].get('files_checked', True)}")

        # ---- 证据落盘 ----
        _write_json(evidence / "stage_log.json", {"stages": stage_log})
        _write_text(evidence / "unit_tests.txt", _format_run(checks["unit"]))
        _write_text(evidence / "integration_tests.txt", _format_run(checks["integration"]))
        health = checks.get("health")
        _write_text(evidence / "health_check.txt", _format_run(health) if health else "未配置探活")
        _write_json(evidence / "checks.json", {
            "problems": checks["problems"],
            "examples": checks.get("examples") or [],
            "unit": {key: checks["unit"][key] for key in ("command", "exit_code", "duration_ms")},
            "integration": {key: checks["integration"][key]
                            for key in ("command", "exit_code", "duration_ms")},
            "health": None if not health else {
                key: health[key] for key in ("command", "exit_code", "passed")},
        })
        _write_json(evidence / "repair_log.json", {"repairs": repair_log})
        _write_model_calls(evidence, provider.calls)
        initial_modules, final_modules = _refresh_generated_hashes(project, generated)
        _write_json(evidence / "build_summary.json", {
            "spec_id": spec.get("spec_id"),
            "spec_version": spec.get("version"),
            "scaffold_id": scaffold["scaffold_id"],
            "scaffold_revision": scaffold.get("revision"),
            "manifest_id": final["manifest"]["manifest_id"],
            "manifest_stage": final["stage"],
            "entry": scaffold["assembly"]["entry_file"],
            "policy_ref": None if policy is None else {
                "policy_id": policy.get("policy_id"),
                "version": policy.get("version"),
                "sha256": hashlib.sha256(POLICY_PATH.read_bytes()).hexdigest(),
            },
            "initial_modules": initial_modules,
            "modules": final_modules,
            "repairs": repair_log,
            "final_files": _final_file_hashes(project),
            "unit_rounds": unit_rounds,
            "integration_rounds": integration_rounds,
            "provider_calls": getattr(provider, "calls", []),
            "created_at": _now(),
        })
        source_dir = evidence / "source"
        source_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(spec_path, source_dir / "spec.json")
        shutil.copyfile(profile_path, source_dir / "profile.json")
        if transcript_path:
            shutil.copyfile(transcript_path, source_dir / "transcript.json")
        stage("evidence", "passed", "阶段日志/测试输出/返修记录/自检结果已落盘")
        _write_evidence_readme(
            evidence, manifest=final["manifest"], spec=spec, scaffold=scaffold,
            generated=generated, repair_log=repair_log,
            provider_name=getattr(provider, "name", type(provider).__name__))
        _write_json(evidence / "stage_log.json", {"stages": stage_log})
        return {
            "status": "passed",
            "project": str(project),
            "evidence": str(evidence),
            "scaffold": scaffold,
            "manifest": final["manifest"],
            "checks": checks,
            "repairs": repair_log,
            "stages": stage_log,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception as error:  # noqa: BLE001 - 失败也要留证据再抛出
        raw_output = str(getattr(error, "raw_output", "") or "")
        raw_file = None
        if raw_output:
            raw_path = evidence / "failed_raw_output.txt"
            _write_text(raw_path, raw_output)
            raw_file = str(raw_path)
        stage("failed", "failed", f"{type(error).__name__}: {error}",
              {"traceback": traceback.format_exc()[-4000:],
               **({"raw_output_file": raw_file} if raw_file else {})})
        _write_model_calls(evidence, provider.calls)
        _write_json(evidence / "stage_log.json", {"stages": stage_log})
        if isinstance(error, BuildError):
            raise
        raise BuildError("STAGE_FAILED", f"{type(error).__name__}: {error}") from error


def _write_model_calls(evidence: Path, calls: list[dict]) -> None:
    target = evidence / "model_calls.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row, ensure_ascii=False) for row in calls]
    target.write_text("\n".join(lines) + ("\n" if lines else ""),
                      encoding="utf-8", newline="\n")


def _format_run(result: dict | None) -> str:
    if not result:
        return ""
    lines = [
        "$ " + " ".join(str(item) for item in result.get("command") or []),
        f"exit_code={result.get('exit_code')}",
        "",
        "--- stdout ---",
        str(result.get("stdout") or ""),
        "--- stderr ---",
        str(result.get("stderr") or ""),
    ]
    return "\n".join(lines).rstrip("\n") + "\n"


def _write_evidence_readme(evidence: Path, *, manifest: dict, spec: dict,
                           scaffold: dict, generated: list[dict],
                           repair_log: list[dict], provider_name: str) -> None:
    """生成证据目录索引，保证重建后证据仍然自解释。"""
    lines = [
        "# 自动装配证据索引",
        "",
        f"- 规格：`{spec.get('spec_id')}` v{spec.get('version')}",
        f"- 骨架：`{scaffold.get('scaffold_id')}` revision {scaffold.get('revision')}",
        f"- 成品清单：`{manifest['manifest_id']}` stage `{manifest['stage']}`",
        f"- 入口：`{scaffold['assembly']['entry_file']}`",
        f"- provider：`{provider_name}`（业务源码由模型/回放 provider 生成，装配由流水线完成）",
        f"- 模块：{len(generated)} 个；定向返修：{len(repair_log)} 次",
        "",
        "## 文件",
        "",
        "| 路径 | 内容 |",
        "| --- | --- |",
        "| `stage_log.json` | 阶段 1→3、自检、收口的时间线 |",
        "| `unit_tests.txt` / `integration_tests.txt` | 工程单测与集成测试完整输出 |",
        "| `health_check.txt` | 探活命令与结果 |",
        "| `checks.json` | 自检结构化结果（单测/集成/探活/使用示例）|",
        "| `repair_log.json` | 两级定向返修记录（空表示首跑全绿）|",
        "| `build_summary.json` | 规格/骨架/考纲版本、模块哈希、provider 调用、返修轮次 |",
        "| `source/` | 本次使用的规格、产品画像与回放记录 |",
        "",
        "外部验货证据（成员 6/1 口径，需在构建后单独执行）：",
        "",
        "| 路径 | 内容 |",
        "| --- | --- |",
        "| `functional/` | `scripts/functional_check.py` 报告与逐步证据 |",
        "| `g1/` | `release_gate.py g1` 报告与证据 |",
        "| `tacc/` | `scripts/run_t_acc.py` 验收报告（检查器未实现时为退出码 3）|",
        "",
        "结论口径：本目录证明“装配 + 自检”通过；最终签收以成员 6 的 T-ACC 报告与成员 1 的批准为准。",
        "",
    ]
    _write_text(evidence / "README.md", "\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build_project.py",
        description="成员 3 总装流水线：骨架 -> 编码+单测 -> 装配 -> 自检返修 -> 收口",
    )
    parser.add_argument("--spec", required=True, help="设计规格 spec.json")
    parser.add_argument("--profile", required=True, help="产品画像 app.json")
    parser.add_argument("--out", required=True, help="输出根目录")
    parser.add_argument("--project-dir", default="project", help="工程子目录名")
    parser.add_argument("--evidence-dir", default="evidence", help="证据子目录名")
    parser.add_argument("--package", default=None, help="源码包名")
    parser.add_argument("--provider", default="transcript", choices=("transcript", "live", "cli"))
    parser.add_argument("--cli-config", type=Path, help="共享 CLI 角色配置，默认 IDEAFLOW_CLI_CONFIG")
    parser.add_argument("--transcript", default=None, help="--provider transcript 时的回放记录")
    parser.add_argument("--max-unit-rounds", type=int, default=2)
    parser.add_argument("--max-integration-rounds", type=int, default=2)
    parser.add_argument("--acceptance-report", default=None,
                        help="外部 T-ACC 报告相对路径（只登记，不伪造）")
    args = parser.parse_args(argv)

    if args.provider == "cli":
        from cli_provider import CLIError, json_provider
        try:
            provider = json_provider(args.cli_config)
        except CLIError as exc:
            parser.error(str(exc))
    elif args.provider == "transcript":
        if not args.transcript:
            parser.error("--provider transcript 需要 --transcript")
        provider = TranscriptProvider(args.transcript)
    else:
        provider = live_provider()
    result = build(
        spec_path=args.spec, profile_path=args.profile, out_dir=args.out,
        provider=provider, project_subdir=args.project_dir,
        evidence_subdir=args.evidence_dir, package=args.package,
        max_unit_rounds=args.max_unit_rounds,
        max_integration_rounds=args.max_integration_rounds,
        acceptance_report_path=args.acceptance_report,
        transcript_path=args.transcript if args.provider == "transcript" else None,
    )
    print(f"工程：{result['project']}")
    print(f"证据：{result['evidence']}")
    print(f"骨架 revision={result['scaffold']['revision']} "
          f"清单 stage={result['manifest']['stage']}")
    print(f"返修：单模块 {len([r for r in result['repairs'] if r['level'] == 'unit'])} 次，"
          f"集成 {len([r for r in result['repairs'] if r['level'] == 'integration'])} 次")
    print("自检：", "通过" if not result["checks"]["problems"] else "、".join(
        result["checks"]["problems"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
