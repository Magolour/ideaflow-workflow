"""T-ACC 唯一验货入口（v2.6）。

    python scripts/run_t_acc.py --workspace <工程沙箱> --spec <spec.json> --out <报告路径>

一次 attempt 内依次完成：可信基线校验、工程快照与 venv、case 执行、
functional_check、G1、AST 防套壳、覆盖统计与清理，并输出唯一验收报告。
退出码：0 通过 / 1 判据失败 / 2 输入错误 / 3 环境或裁判故障。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from tacc import (CaseError, anti_shell, compare as compare_baseline,
                  evaluate as evaluate_coverage, is_complete, load_baseline,
                  load_cases, run_cases)
from tacc.runner import StaticHTTPAdapter, allowed_expected, execution_mode
from tacc.g1_adapter import adapt
from tacc.runtime import RuntimeFailure, cleanup, prepare, run_command
from delivery_files import excluded as excluded_from_snapshot

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = ROOT / "docs" / "testing_policy.json"
ORCHESTRATOR_PY = ROOT / "modules" / "orchestrator" / "python"
if str(ORCHESTRATOR_PY) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_PY))

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_INPUT = 2
EXIT_INTERNAL = 3
TOTAL_TIMEOUT = 600.0

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules"}
ATTEMPT_LOCK = ".tacc-attempt.lock"
ACCEPTANCE_ID = re.compile(r"^ACC-[A-Za-z0-9_-]+$")
from acceptance_report import REQUIRED_CHECK_IDS, validate_acceptance_report
from web_quality_probes import redact_data, redact_sensitive_text
REPORT_SCHEMA = ROOT / "contracts" / "v2" / "acceptance-report.schema.json"


class TaccInputError(Exception):
    """契约、输入或验收定义不足（退出码 2）。"""


class TaccInternalError(Exception):
    """裁判内部不一致或执行故障（退出码 3）。"""


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path, label: str) -> Any:
    if not path.is_file():
        raise TaccInputError(f"缺少{label}：{path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise TaccInputError(f"{label}不可读：{error}") from None


def safe_read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _int_field(value: Any, label: str, *, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise TaccInputError(f"{label}必须是 >= {minimum} 的整数")
    return value


def _require_fields(payload: dict[str, Any], fields: tuple[str, ...], label: str) -> None:
    missing = [field for field in fields if field not in payload]
    if missing:
        raise TaccInputError(f"{label}缺少字段：" + "、".join(missing))


def _validate_scaffold_contract(scaffold: dict[str, Any]) -> None:
    _require_fields(scaffold, (
        "schema_version", "scaffold_id", "spec_id", "revision", "root_package",
        "directories", "testing", "modules", "assembly", "created_at",
    ), "骨架契约")
    if type(scaffold.get("revision")) is not int or scaffold["revision"] < 1:
        raise TaccInputError("骨架契约 revision 必须是从 1 开始的整数")
    testing = scaffold.get("testing")
    if not isinstance(testing, dict):
        raise TaccInputError("骨架契约 testing 必须是对象")
    _require_fields(testing, ("test_dir", "framework", "unit_command",
                             "integration_command"), "骨架契约 testing")
    if testing.get("framework") not in ("unittest", "pytest"):
        raise TaccInputError(f"骨架契约 testing.framework 非法：{testing.get('framework')!r}")
    if testing.get("allow_test_mutation_in_heal") not in (None, False):
        raise TaccInputError("骨架契约必须禁止一级自修修改测试")
    modules = scaffold.get("modules")
    if not isinstance(modules, list) or not modules:
        raise TaccInputError("骨架契约 modules 不能为空")
    for index, module in enumerate(modules):
        if not isinstance(module, dict):
            raise TaccInputError(f"骨架契约 modules[{index}] 必须是对象")
        _require_fields(module, ("module_id", "file_path", "import_path", "test_file",
                                 "responsibility", "exports", "allowed_imports"),
                        f"骨架契约 modules[{index}]")
        if not str(module["module_id"]).startswith("MOD-"):
            raise TaccInputError(f"骨架契约 modules[{index}].module_id 必须以 MOD- 开头")
        language = str(module.get("language") or "python")
        if language == "python" and (not isinstance(module["test_file"], str)
                                     or not module["test_file"].strip()):
            raise TaccInputError(f"骨架契约 modules[{index}].test_file 不能为空")
        if language != "python" and module.get("exports"):
            raise TaccInputError(f"骨架契约 modules[{index}] 资源模块不应导出 Python 接口")
    assembly = scaffold.get("assembly")
    if not isinstance(assembly, dict):
        raise TaccInputError("骨架契约 assembly 必须是对象")
    _require_fields(assembly, ("entry_file", "integration_test_file",
                              "must_import_modules", "manifest_path"), "骨架契约 assembly")
    if not isinstance(assembly["must_import_modules"], list) or not assembly["must_import_modules"]:
        raise TaccInputError("骨架契约 assembly.must_import_modules 不能为空")


def _validate_app_manifest(manifest: dict[str, Any]) -> None:
    _require_fields(manifest, (
        "schema_version", "manifest_id", "spec_id", "stage", "app_name", "app_type",
        "summary", "entrypoint", "health_check", "functional_check", "user_journeys",
        "created_at",
    ), "成品清单")
    if manifest.get("stage") not in ("draft", "verified"):
        raise TaccInputError(f"成品清单 stage 非法：{manifest.get('stage')!r}")
    if manifest.get("app_type") not in ("cli", "web", "gui", "service", "library"):
        raise TaccInputError(f"成品清单 app_type 非法：{manifest.get('app_type')!r}")
    entry = manifest.get("entrypoint")
    if not isinstance(entry, dict):
        raise TaccInputError("成品清单 entrypoint 必须是对象")
    _require_fields(entry, ("path", "start_command", "readme_path", "usage_examples"),
                    "成品清单 entrypoint")
    health = manifest.get("health_check")
    if not isinstance(health, dict):
        raise TaccInputError("成品清单 health_check 必须是对象")
    _require_fields(health, ("mode", "expected_exit_codes"), "成品清单 health_check")
    if health.get("mode") not in ("cli_smoke", "http_get", "import_check"):
        raise TaccInputError(f"成品清单 health_check.mode 非法：{health.get('mode')!r}")
    functional = manifest.get("functional_check")
    if not isinstance(functional, dict):
        raise TaccInputError("成品清单 functional_check 必须是对象")
    _require_fields(functional, ("command", "expected_exit_codes",
                                "covers_acceptance_ids"), "成品清单 functional_check")
    journeys = manifest.get("user_journeys")
    if not isinstance(journeys, list) or not journeys:
        raise TaccInputError("成品清单 user_journeys 不能为空")
    for index, journey in enumerate(journeys):
        if not isinstance(journey, dict):
            raise TaccInputError(f"成品清单 user_journeys[{index}] 必须是对象")
        _require_fields(journey, ("journey_id", "title", "steps", "expected_outcome"),
                        f"成品清单 user_journeys[{index}]")


def _spec_acceptance_ids(spec: dict[str, Any]) -> list[str]:
    rows = spec.get("acceptance")
    if not isinstance(rows, list) or not rows:
        raise TaccInputError("规格缺少 acceptance 验收项")
    ids: list[str] = []
    for index, row in enumerate(rows):
        identifier = row.get("id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or not ACCEPTANCE_ID.fullmatch(identifier):
            raise TaccInputError(f"acceptance[{index}].id 非法：{identifier!r}")
        if identifier not in ids:
            ids.append(identifier)
    return ids


def _core_acceptance_ids(policy: dict[str, Any], required: list[str]) -> list[str]:
    selection = policy.get("core_selection") or "all"
    if selection == "all":
        return list(required)
    if selection != "explicit":
        raise TaccInputError(f"core_selection 非法：{selection!r}")
    core = policy.get("core_acceptance_ids")
    if not isinstance(core, list) or not core:
        raise TaccInputError("core_selection=explicit 时必须提供 core_acceptance_ids")
    missing = [item for item in core if item not in required]
    if missing:
        raise TaccInputError("核心 ACC 不在规格里：" + "、".join(str(item) for item in missing))
    return list(core)


def workspace_digest(workspace: Path, exclude: set[Path] | None = None) -> str:
    """对工程内容取稳定哈希，排除环境、缓存、attempt 锁和本次报告。"""
    excluded = {path.resolve() for path in (exclude or set())}
    digest = hashlib.sha256()
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        if path.resolve() in excluded:
            continue
        relative = path.relative_to(workspace)
        if excluded_from_snapshot(relative):
            continue
        if path.name == ATTEMPT_LOCK:
            continue
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def claim_attempt(out_path: Path):
    """一次尝试独占一个输出目录，禁止覆盖旧证据。"""
    if out_path.exists():
        raise TaccInputError(f"报告已存在，拒绝覆盖：{out_path}（重试请使用新目录）")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out_path.parent / ATTEMPT_LOCK
    try:
        handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise TaccInputError(f"attempt 正在执行或残留锁：{lock_path}") from None
    try:
        os.write(handle, str(os.getpid()).encode("ascii"))
        os.close(handle)
        if out_path.exists():
            raise TaccInputError(f"报告已存在，拒绝覆盖：{out_path}（重试请使用新目录）")
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _report_id(attempt_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", attempt_id).strip("-") or "ATTEMPT"
    return f"TACC-{cleaned}"[:120]


def _manifest_path(workspace: Path, scaffold: dict[str, Any]) -> Path:
    assembly = scaffold.get("assembly")
    if not isinstance(assembly, dict):
        raise TaccInputError("scaffold_contract 缺少 assembly 段")
    relative = assembly.get("manifest_path") or "app_manifest.json"
    if not isinstance(relative, str):
        raise TaccInputError("assembly.manifest_path 必须是字符串")
    target = (workspace / relative).resolve()
    if target != workspace.resolve() and workspace.resolve() not in target.parents:
        raise TaccInputError("assembly.manifest_path 越出工程目录")
    return target


def _safe_manifest_path(workspace: Path, scaffold: dict[str, Any]) -> Path | None:
    try:
        return _manifest_path(workspace, scaffold)
    except TaccInputError:
        return None


def _environment(workspace: Path) -> dict[str, str]:
    lock_path = workspace / "requirements.lock"
    return {
        "platform": sys.platform,
        "python_version": ".".join(str(part) for part in sys.version_info[:3]),
        "dependency_lock_sha256": sha256_file(lock_path) if lock_path.is_file() else "",
    }


def _base_report(*, spec_path: Path, policy_path: Path, workspace: Path,
                 out_path: Path, attempt_id: str) -> dict[str, Any]:
    spec = safe_read_json(spec_path) or {}
    policy = safe_read_json(policy_path) or {}
    workspace_ok = workspace.is_dir()
    scaffold = safe_read_json(workspace / "scaffold_contract.json") if workspace_ok else {}
    if not isinstance(scaffold, dict):
        scaffold = {}
    manifest_path = _safe_manifest_path(workspace, scaffold) if workspace_ok else None
    report: dict[str, Any] = {
        "schema_version": "1.0",
        "report_id": _report_id(attempt_id),
        "attempt_id": attempt_id,
        "status": "error",
        "exit_code": EXIT_INTERNAL,
        "subject": {
            "workspace_sha256": workspace_digest(workspace, {out_path}) if workspace_ok else "",
            "scaffold_revision": (scaffold.get("revision")
                                  if type(scaffold.get("revision")) is int
                                  and scaffold["revision"] >= 0 else 0),
            "manifest_sha256": sha256_file(manifest_path) if manifest_path and manifest_path.is_file() else "",
        },
        "baseline_ref": {
            "baseline_id": "BASELINE-UNFROZEN",
            "version": 0,
            "hash": "",
            "status": "not_frozen",
        },
        "environment": _environment(workspace) if workspace_ok else {
            "platform": sys.platform,
            "python_version": ".".join(str(part) for part in sys.version_info[:3]),
            "dependency_lock_sha256": "",
        },
        "checks": [],
        "coverage": {
            "required_acceptance_ids": [],
            "core_acceptance_ids": [],
            "covered_acceptance_ids": [],
            "missing_acceptance_ids": [],
            "missing_scenarios": [],
            "required_cases": 0,
            "executed_cases": 0,
        },
        "failures": [],
        "evidence": [],
        "started_at": _now(),
        "finished_at": _now(),
    }
    if isinstance(spec, dict) and spec.get("spec_id"):
        version = spec.get("version")
        report["spec_ref"] = {
            "spec_id": str(spec["spec_id"]),
            "version": version if type(version) is int and version >= 0 else 0,
            "hash": sha256_file(spec_path),
        }
    if isinstance(policy, dict) and policy.get("policy_id"):
        version = policy.get("version")
        report["policy_ref"] = {
            "policy_id": str(policy["policy_id"]),
            "version": version if type(version) is int and version >= 0 else 0,
            "hash": sha256_file(policy_path),
        }
    return report


def _validate_schema(payload: dict[str, Any], schema_path: Path, label: str) -> None:
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise TaccInternalError("SCHEMA_VALIDATOR_MISSING") from exc
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise TaccInputError(f"{label}的 Schema 不可读：{error}") from None
    errors = sorted(Draft202012Validator(schema).iter_errors(payload), key=str)
    if errors:
        raise TaccInputError(f"{label}不符合 Schema：{errors[0].message}")


def build_report(*, workspace: Path, spec_path: Path, policy_path: Path,
                 out_path: Path, attempt_id: str,
                 cases_path: Path | None = None,
                 baseline_path: Path | None = None, expected_policy_version=None,
                 expected_capability=None) -> dict[str, Any]:
    if not workspace.is_dir():
        raise TaccInputError(f"工程目录不存在：{workspace}")
    spec = read_json(spec_path, "规格文件")
    if not isinstance(spec, dict):
        raise TaccInputError("规格文件必须是对象")
    spec_id = spec.get("spec_id")
    if not isinstance(spec_id, str) or not spec_id.strip():
        raise TaccInputError("规格文件缺少 spec_id")
    spec_version = _int_field(spec.get("version"), "spec.version", minimum=1)
    required = _spec_acceptance_ids(spec)

    scaffold_path = workspace / "scaffold_contract.json"
    scaffold = read_json(scaffold_path, "骨架契约")
    if not isinstance(scaffold, dict):
        raise TaccInputError("骨架契约必须是对象")
    _validate_scaffold_contract(scaffold)
    if scaffold.get("spec_id") not in (None, spec_id):
        raise TaccInputError("骨架契约 spec_id 与规格不一致")
    revision = _int_field(scaffold.get("revision"), "scaffold.revision", minimum=1)

    manifest_path = _manifest_path(workspace, scaffold)
    manifest = read_json(manifest_path, "成品清单")
    if not isinstance(manifest, dict):
        raise TaccInputError("成品清单必须是对象")
    _validate_app_manifest(manifest)
    if manifest.get("spec_id") not in (None, spec_id):
        raise TaccInputError("成品清单 spec_id 与规格不一致")
    if manifest.get("stage") not in (None, "draft", "verified"):
        raise TaccInputError(f"成品清单 stage 非法：{manifest.get('stage')!r}")

    policy = read_json(policy_path, "测试考纲")
    if not isinstance(policy, dict):
        raise TaccInputError("测试考纲必须是对象")
    _validate_schema(policy, ROOT / "contracts" / "v2" / "testing-policy.schema.json",
                     "测试考纲")
    if policy.get("schema_version") != "1.0":
        raise TaccInputError("测试考纲版本不兼容")
    if not isinstance(policy.get("policy_id"), str):
        raise TaccInputError("测试考纲缺少 policy_id")
    policy_version = _int_field(policy.get("version"), "policy.version", minimum=1)
    core = _core_acceptance_ids(policy, required)
    try:
        from testgen import acceptance_categories_map
        categories_by_acceptance = acceptance_categories_map(
            spec, list(required))
    except ValueError as error:
        raise TaccInputError(f"验收类别适用性定义无效：{error}") from None

    report = _base_report(spec_path=spec_path, policy_path=policy_path,
                          workspace=workspace, out_path=out_path,
                          attempt_id=attempt_id)
    report.update({
        "status": "error",
        "exit_code": EXIT_INTERNAL,
        "spec_ref": {"spec_id": spec_id, "version": spec_version,
                     "hash": sha256_file(spec_path)},
        "policy_ref": {"policy_id": policy["policy_id"], "version": policy_version,
                       "hash": sha256_file(policy_path)},
        "subject": {
            "workspace_sha256": workspace_digest(workspace, {out_path}),
            "scaffold_revision": revision,
            "manifest_sha256": sha256_file(manifest_path),
        },
        "coverage": {
            "required_acceptance_ids": required,
            "core_acceptance_ids": core,
            "covered_acceptance_ids": [],
            "missing_acceptance_ids": list(required),
            "missing_scenarios": [],
            "required_cases": 0,
            "executed_cases": 0,
        },
    })
    cases_path = _resolve_cases(workspace, cases_path)
    if cases_path is None:
        raise TaccInputError(
            "缺少 case 映射：未传 --cases，工程内也没有 tests/t_acc_cases.json")
    try:
        cases = load_cases(cases_path)
    except CaseError as error:
        raise TaccInputError(f"case 映射无效：{error.message}") from None
    unknown_cases = sorted({acc for case in cases
                            for acc in case["acceptance_ids"]} - set(required))
    if unknown_cases:
        raise TaccInputError("case 引用规格外 ACC：" + "、".join(unknown_cases))
    for case in cases:
        expected = case["expected"]
        allowed = allowed_expected(case)
        unsupported = sorted(set(expected) - allowed)
        if unsupported:
            raise TaccInputError(
                f"{case['case_id']} 有不支持的断言字段：" + "、".join(unsupported))
        if case["level"] == "external" and not case.get("executor") and not (
                {"stdout", "stderr", "stdout_contains", "stderr_contains",
                 "stderr_nonempty"} & set(expected)) \
                and execution_mode(case) != "stdin_session":
            # stdin_session 的输出断言在 stdin_steps 的逐步断言里
            raise TaccInputError(
                f"{case['case_id']} 是 external case，必须断言 stdout 或 stderr")

    functional = manifest["functional_check"]
    functional_ids = functional.get("covers_acceptance_ids") or []
    unknown_functional = [str(item) for item in functional_ids if item not in required]
    if unknown_functional:
        raise TaccInputError("成品清单 functional_check 引用规格外 ACC："
                             + "、".join(unknown_functional))
    command = functional.get("command")
    if (not isinstance(command, list) or not command
            or not all(isinstance(part, str) and part for part in command)):
        raise TaccInputError("成品清单 functional_check.command 必须是非空字符串数组")
    expected_codes = functional.get("expected_exit_codes")
    if (not isinstance(expected_codes, list) or not expected_codes
            or not all(type(code) is int for code in expected_codes)):
        raise TaccInputError("成品清单 functional_check.expected_exit_codes 必须是整数数组")

    if baseline_path is None:
        raise TaccInputError(
            "缺少可信基线：请用 --baseline 传入工程目录之外的基线文件")
    baseline_resolved = baseline_path.resolve()
    if baseline_resolved == workspace or workspace in baseline_resolved.parents:
        raise TaccInputError("基线必须放在工程目录之外，工程内副本不能作为批准凭据")
    try:
        baseline = load_baseline(baseline_path)
    except (OSError, ValueError) as error:
        raise TaccInputError(f"基线不可读：{error}") from None
    version = baseline.get("policy_version", "legacy")
    capability = baseline.get("capability")
    if (version not in ("legacy", "v2")
            or (expected_policy_version and version != expected_policy_version)
            or (expected_capability and capability != expected_capability)):
        raise TaccInputError("WEB_POLICY_DOWNGRADE")
    if version == "v2" or capability:
        if capability not in ("web_service", "static_web", "cli"):
            raise TaccInputError("missing trusted capability")
        for document in (spec, manifest, scaffold):
            delivery = document.get("delivery_contract") or {}
            if (delivery.get("capability", capability) != capability
                    or (capability == "web_service" and delivery.get("allows_backend") is False)
                    or (document.get("app_type") and document["app_type"] !=
                        ("cli" if capability == "cli" else "web"))):
                raise TaccInputError("WEB_CAPABILITY_DOWNGRADE")
        report["checks_profile"] = f"{version}:{capability}"
    quality_required = version == "v2" and capability == "web_service"
    if quality_required and (out_path.is_relative_to(workspace) or manifest.get("app_type") != "web"):
        raise TaccInputError("WEB_QUALITY_UNTRUSTED_OUTPUT_OR_CAPABILITY")
    report["baseline_ref"] = {
        "baseline_id": str(baseline.get("baseline_id") or "BASELINE-UNKNOWN"),
        "version": int(baseline.get("version") or 0),
        "hash": sha256_file(baseline_path),
        "status": "frozen",
    }
    baseline_issues = compare_baseline(
        baseline, workspace, cases_path=cases_path,
        spec_path=spec_path, policy_path=policy_path)
    if baseline_issues:
        return _baseline_blocked(report, baseline_issues, core)

    deadline = time.monotonic() + TOTAL_TIMEOUT
    work_root = Path(tempfile.mkdtemp(prefix="tacc-attempt-"))
    context = None
    cleanup_info: dict[str, Any] | None = None
    checks: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    evidence: list[dict[str, str]] = []
    web_info: dict[str, Any] = {"adapter": None, "session": None}
    try:
        try:
            context = prepare(
                workspace, attempt_id=attempt_id, work_root=work_root,
                evidence_dir=out_path.parent / "environment",
                deadline=deadline,
                required_python=(manifest.get("dependencies") or {}).get("runtime"))
        except RuntimeFailure as error:
            return _environment_error(report, error, core)

        manifest_relative = manifest_path.relative_to(workspace).as_posix()
        integrity_before = _protected_hashes(context.project_root, manifest_relative)
        report["subject"] = {
            "workspace_sha256": context.project_sha256,
            "scaffold_revision": revision,
            "manifest_sha256": sha256_file(context.project_root / manifest_relative),
        }
        report["environment"] = {
            "platform": sys.platform,
            "python_version": context.python_version,
            "dependency_lock_sha256": context.lock_sha256,
        }
        for name in ("runtime.json", "install.log", "pip-check.log"):
            item = context.evidence_dir / name
            if item.is_file():
                evidence.append(_evidence_entry(item))

        if str(manifest.get("app_type") or "") == "web":
            runtime = manifest.get("web_runtime")
            if not isinstance(runtime, dict):
                raise TaccInputError("Web 成品清单缺少 web_runtime 运行契约")
            import project_adapters
            delivery_contract = manifest.get("delivery_contract") \
                if isinstance(manifest.get("delivery_contract"), dict) else {}
            static_mode = (
                str(delivery_contract.get("capability") or "") == "static_web"
                or (delivery_contract.get("app_type") == "web"
                    and delivery_contract.get("allows_backend") is False)
                or (not runtime.get("start_command") and not runtime.get("health_path")
                    and str(runtime.get("entry") or manifest.get("entrypoint", {}).get("path") or "")
                    .lower().endswith(".html")))
            web_adapter = (StaticHTTPAdapter() if static_mode
                           else project_adapters.WebAdapter())
            try:
                start_contract = dict(runtime)
                if static_mode:
                    if delivery_contract:
                        start_contract.setdefault("delivery_contract", delivery_contract)
                    start_contract.setdefault(
                        "entry", str(delivery_contract.get("entry")
                                     or manifest.get("entrypoint", {}).get("path")
                                     or "index.html"))
                    web_session = web_adapter.start(context.project_root,
                                                    contract=start_contract)
                    web_info.update(adapter=web_adapter, session=web_session)
                    health = web_adapter.health_check(web_session)
                    if health.get("status") != "passed":
                        raise RuntimeError(health.get("detail") or "静态 Web 入口检查未通过")
                else:
                    web_session = web_adapter.start(
                        context.project_root, contract=start_contract,
                        python_executable=str(context.python_executable),
                        env=context.environment,
                        timeout=min(float(runtime.get("ready_timeout") or 15),
                                    max(context.remaining(), 5.0)))
                web_info = {"adapter": web_adapter, "session": web_session,
                            "runtime": runtime, "static": static_mode,
                            "delivery_contract": delivery_contract}
            except Exception as error:  # noqa: BLE001 - 启动失败必须留证据
                if web_info.get("session") is not None:
                    web_adapter.stop(web_info["session"])
                web_info = {"adapter": web_adapter, "session": None,
                            "runtime": runtime, "static": static_mode,
                            "delivery_contract": delivery_contract,
                            "error": redact_sensitive_text(f"Web 服务启动失败：{type(error).__name__}: {error}")}
        if quality_required:
            if web_info.get("static"):
                raise TaccInputError("WEB_CAPABILITY_DOWNGRADE")
            web_info["require_real_browser"] = True
        results = run_cases(cases, context.project_root,
                            python=str(context.python_executable),
                            env=context.environment, deadline=context.deadline,
                            web=web_info if web_info.get("adapter") else None)
        if quality_required:
            from scaffold_contract import derive_http_contract
            from web_quality_probes import evaluate_service
            contract = derive_http_contract(spec, workspace=context.project_root)
            quality = evaluate_service(context.project_root, scaffold["assembly"]["entry_file"],
                                       web_info.get("session"), contract, results, context.deadline)
            quality.update(attempt_id=attempt_id, baseline_hash=report["baseline_ref"]["hash"])
            quality_path = out_path.parent / "web_quality.json"
            atomic_write_json(quality_path, quality)
            evidence.append(_evidence_entry(quality_path))
            status = "error" if quality["status"] in ("blocked", "inconclusive") else quality["status"]
            code = "OK" if status == "passed" else "WEB_QUALITY_" + quality["status"].upper()
            checks.append(_check_row("web_quality", status, code, "Web service quality"))
            if status != "passed":
                failures.append(dict(code=code, category="environment" if status == "error" else "behavior",
                                     target="web_quality", expected="passed", actual=quality["status"],
                                     retryable=status == "error"))
        web_evidence_path = None
        if web_info.get("adapter") is not None:
            web_dir = out_path.parent / "web"
            web_dir.mkdir(parents=True, exist_ok=True)
            web_evidence = {
                "attempt_id": attempt_id,
                "app_type": "web",
                "capability": ("static_web" if web_info.get("static") else "web_service"),
                "started": web_info.get("session") is not None,
                "error": web_info.get("error") or "",
                "runtime_keys": sorted((web_info.get("runtime") or {}).keys()),
                "screenshots": [],
                "console_errors": [],
            }
            shots_dir = web_dir / "screenshots"
            for row in results:
                evidence_row = row.get("web_evidence")
                if not isinstance(evidence_row, dict):
                    continue
                web_row = evidence_row.get("web")
                if not isinstance(web_row, dict):
                    continue
                saved: list[str] = []
                for shot in web_row.get("screenshots") or []:
                    source = Path(str(shot))
                    if not source.is_file():
                        continue
                    shots_dir.mkdir(parents=True, exist_ok=True)
                    target = shots_dir / source.name
                    if target.exists():
                        target = shots_dir / f"{row['case_id']}-{source.name}"
                    shutil.copyfile(source, target)
                    saved.append(str(target))
                    web_evidence["screenshots"].append(str(target))
                    evidence.append(_evidence_entry(target))
                if saved:
                    web_row["screenshots"] = saved
                    evidence_row["web"] = web_row
                    row["web_evidence"] = evidence_row
                for message in web_row.get("console_errors" if static_mode else "console_fatal_errors") or []:
                    if str(message) not in web_evidence["console_errors"]:
                        web_evidence["console_errors"].append(str(message))
            if web_info.get("session") is not None:
                collected = web_info["adapter"].collect_evidence(
                    web_info["session"], {"cases": results})
                web_evidence["runtime"] = {
                    "url": collected.get("url"),
                    "port": collected.get("port"),
                    "log_path": collected.get("log_path"),
                    "startup_logs": collected.get("startup_logs"),
                }
                log_path = collected.get("log_path")
                if log_path and Path(log_path).is_file():
                    shutil.copyfile(log_path, web_dir / "server.log")
                web_info["adapter"].stop(web_info["session"])
                web_info["session"] = None
            web_evidence_path = web_dir / "web_evidence.json"
            atomic_write_json(web_evidence_path, redact_data(web_evidence))
            evidence.append(_evidence_entry(web_evidence_path))
        case_evidence = out_path.parent / "acceptance_cases.json"
        atomic_write_json(case_evidence, {"schema_version": "1.0", "cases": results})
        evidence.append(_evidence_entry(case_evidence))
        if web_info.get("error"):
            checks.append({
                "id": "web_server", "status": "error", "code": "WEB_START_FAILED",
                "message": str(web_info["error"])[:400],
                "affected_acceptance_ids": [], "affected_modules": [],
            })
            failures.append({
                "code": "WEB_START_FAILED", "category": "environment",
                "target": "web_server", "expected": "Web 服务成功启动并就绪",
                "actual": str(web_info["error"])[:300], "retryable": True,
            })

        after_issues = compare_baseline(
            baseline, context.project_root, cases_path=cases_path,
            spec_path=spec_path, policy_path=policy_path)
        baseline_issues.extend(after_issues)
        coverage = evaluate_coverage(
            cases, results, required=required, core=core,
            required_sources=(baseline.get("diff_summary") or {}).get("test_source_diff", [])
                if scaffold.get("contract_hash_version") == 2 else (),
            asset_bundles=[m for m in scaffold["modules"] if m.get("scope_kind") == "asset_bundle"],
            asset_bundle_rules=policy.get("asset_bundle_rules"),
            categories_by_acceptance=categories_by_acceptance)
        failed_cases = [row for row in results if row.get("status") != "passed"]
        entry_ok, entry_detail = _entry_behavior_covered(
            cases, results, manifest, scaffold, context.project_root)

        functional_dir = out_path.parent / "functional"
        functional_dir.mkdir(parents=True, exist_ok=True)
        functional_argv = [
            str(context.python_executable) if part in {"python", "python3", "{python}"}
            else part for part in command
        ]
        functional_timeout = context.command_timeout(
            float(functional.get("timeout_seconds") or 60))
        functional_result = run_command(
            functional_argv, context.project_root, context.environment,
            functional_timeout, output_limit=context.limits.output_bytes)
        functional_ok = (functional_result["exec_status"] == "ok"
                         and functional_result["exit_code"] in expected_codes)
        functional_report = {
            "schema_version": "1.0",
            "attempt_id": attempt_id,
            "argv": functional_argv,
            "expected_exit_codes": expected_codes,
            "exit_code": functional_result["exit_code"],
            "exec_status": functional_result["exec_status"],
            "stdout_tail": functional_result["stdout"][-4000:],
            "stderr_tail": functional_result["stderr"][-4000:],
            "duration_ms": functional_result["duration_ms"],
            "covers_acceptance_ids": functional_ids,
            "status": "passed" if functional_ok else "failed",
        }
        functional_report_path = functional_dir / "functional_report.json"
        atomic_write_json(functional_report_path, functional_report)
        evidence.append(_evidence_entry(functional_report_path))
        functional_status = ("passed" if functional_ok else
                             ("error" if functional_result["exec_status"] != "ok" else "failed"))
        checks.append({
            "id": "functional_check",
            "status": functional_status,
            "code": "OK" if functional_ok else "FUNCTIONAL_FAILED",
            "message": (f"functional_check 通过（{len(functional_ids)} 条 ACC）"
                        if functional_ok else
                        f"functional_check 失败：exit={functional_result['exit_code']}"
                        f" status={functional_result['exec_status']}"),
            "affected_acceptance_ids": list(functional_ids),
            "affected_modules": [],
            "evidence": str(functional_report_path),
        })
        if not functional_ok:
            failures.append({
                "code": "FUNCTIONAL_FAILED",
                "category": ("environment" if functional_result["exec_status"] != "ok"
                             else "behavior"),
                "target": "functional_check",
                "expected": f"退出码属于 {expected_codes}",
                "actual": f"exit={functional_result['exit_code']} "
                          f"status={functional_result['exec_status']}",
                "retryable": functional_result["exec_status"] != "ok",
            })

        g1_status, g1_message = "error", "G1 未执行"
        try:
            gate_module = _gate_module()
            adapter_manifest = adapt(manifest, context.project_root,
                                     actual_python=context.python_version)
            g1_report = gate_module.run_g1(
                context.project_root, run_id=attempt_id, attempt_id=attempt_id,
                evidence_root=out_path.parent / "g1",
                timeout=min(60.0, max(context.remaining(), 1.0)),
                manifest=adapter_manifest,
                runtime={"python": str(context.python_executable),
                         "env": context.environment,
                         "python_version": context.python_version})
            g1_status = "passed" if g1_report.get("status") == "passed" else "failed"
            failed_checks = [row for row in g1_report.get("checks") or []
                             if row.get("status") == "failed"]
            g1_message = ("G1 工程层通过" if g1_status == "passed" else
                          "G1 失败：" + "、".join(
                              f"{row.get('id')}({str(row.get('detail') or '')[:60]})"
                              for row in failed_checks[:4]))
            gate_path = out_path.parent / "g1" / attempt_id / "gate_report.json"
            if gate_path.is_file():
                evidence.append(_evidence_entry(gate_path))
            if g1_status != "passed":
                for row in failed_checks:
                    failures.append({
                        "code": "G1_FAILED",
                        "category": "integration",
                        "target": str(row.get("id")),
                        "expected": "G1 检查通过",
                        "actual": str(row.get("detail") or "")[:300],
                        "retryable": False,
                    })
        except Exception as error:  # noqa: BLE001 - G1 故障不能被当作业务失败
            g1_status = "error"
            g1_message = f"G1 执行故障：{type(error).__name__}: {error}"
            failures.append({
                "code": "G1_EXEC_ERROR",
                "category": "environment",
                "target": "g1_engineering",
                "expected": "G1 完整执行",
                "actual": str(error)[:300],
                "retryable": True,
            })
        checks.append({
            "id": "g1_engineering",
            "status": g1_status,
            "code": "OK" if g1_status == "passed" else "G1_FAILED",
            "message": g1_message,
            "affected_acceptance_ids": [],
            "affected_modules": [],
        })

        contract_for_mode = manifest.get("delivery_contract") \
            if isinstance(manifest.get("delivery_contract"), dict) else {}
        static_web_manifest = (
            str(manifest.get("app_type") or "") == "web"
            and (str(contract_for_mode.get("capability") or "") == "static_web"
                 or contract_for_mode.get("allows_backend") is False))
        if static_web_manifest:
            anti = anti_shell.check_static(scaffold, cases, results)
        else:
            case_by_id = {str(case.get("case_id")): case for case in cases}
            runtime_routes = []
            for row in results:
                if row.get("status") != "passed":
                    continue
                case = case_by_id.get(str(row.get("case_id")))
                if not case or str(case.get("executor") or "cli") not in {
                        "http", "page", "browser"}:
                    continue
                execution = case.get("execution")
                if not isinstance(execution, dict):
                    continue
                path = execution.get("path")
                if isinstance(path, str) and path:
                    runtime_routes.append({
                        "method": str(execution.get("method") or "GET"),
                        "path": path})
            anti = anti_shell.check(context.project_root, scaffold,
                                    str(scaffold["assembly"]["entry_file"]),
                                    runtime_evidence=runtime_routes)
        anti_path = out_path.parent / "anti_shell.json"
        atomic_write_json(anti_path, anti)
        evidence.append(_evidence_entry(anti_path))
        checks.append({
            "id": "anti_shell",
            "status": anti["status"],
            "code": anti["code"],
            "message": anti["message"],
            "affected_acceptance_ids": [],
            "affected_modules": [],
            "evidence": str(anti_path),
        })
        if anti["status"] != "passed":
            for issue in anti.get("issues") or []:
                failures.append({
                    "code": str(issue.get("code") or "ANTI_SHELL_FAILED"),
                    "category": "integration",
                    "target": str(issue.get("module_id") or issue.get("module") or "entry"),
                    "expected": "静态入口浏览器断言通过" if static_web_manifest else "入口导入并调用上游模块",
                    "actual": str(issue.get("detail") or issue.get("module") or ""),
                    "retryable": False,
                })

        execution_faults = [row for row in results
                            if row.get("code") in {"CASE_TIMEOUT", "CASE_EXEC_ERROR",
                                                   "DEADLINE_EXCEEDED",
                                                   "WEB_SESSION_UNAVAILABLE",
                                                   "WEB_EXEC_ERROR", "CHECK_BLOCKED",
                                                   "RUNNER_TIMEOUT", "RUNNER_START_FAILED",
                                                   "RUNNER_UNAVAILABLE", "RUNNER_BAD_OUTPUT",
                                                   "RUNNER_URL_INVALID", "RUNNER_ERROR"}]
        case_status = ("error" if execution_faults else
                       ("failed" if failed_cases else "passed"))
        final_baseline = compare_baseline(
            baseline, context.project_root, cases_path=cases_path,
            spec_path=spec_path, policy_path=policy_path)
        for issue in final_baseline:
            if issue not in baseline_issues:
                baseline_issues.append(issue)
        integrity_issues = _integrity_issues(
            integrity_before,
            _protected_hashes(context.project_root, manifest_relative))
        checks.append({
            "id": "entry_behavior",
            "status": "passed" if entry_ok else "failed",
            "code": "OK" if entry_ok else "ENTRY_BEHAVIOR_MISSING",
            "message": ("入口行为有集成或外部用例覆盖" if entry_ok else entry_detail),
            "affected_acceptance_ids": core,
            "affected_modules": [],
        })
        checks.append({
            "id": "integrity",
            "status": "passed" if not integrity_issues else "failed",
            "code": "OK" if not integrity_issues else "INTEGRITY_VIOLATION",
            "message": ("受保护文件未被修改" if not integrity_issues else
                        "受保护文件被修改：" + "、".join(
                            f"{row['path']}({row['kind']})" for row in integrity_issues)),
            "affected_acceptance_ids": [],
            "affected_modules": [],
        })
        if not entry_ok:
            failures.append({
                "code": "ENTRY_BEHAVIOR_MISSING",
                "category": "coverage",
                "target": "entry_behavior",
                "expected": "至少一条经过真实入口的集成或外部行为用例通过",
                "actual": entry_detail,
                "retryable": False,
            })
        for issue in integrity_issues:
            failures.append({
                "code": "INTEGRITY_VIOLATION",
                "category": "contract",
                "target": issue["path"],
                "expected": "受保护文件保持不变",
                "actual": issue["kind"],
                "retryable": False,
            })
        checks.append({
            "id": "case_execution",
            "status": case_status,
            "code": "OK" if not failed_cases else "CASE_FAILED",
            "message": (f"{len(results)}/{len(results)} 用例通过" if not failed_cases
                        else f"{len(results) - len(failed_cases)}/{len(results)} 用例通过"),
            "affected_acceptance_ids": required,
            "affected_modules": [],
        })
        checks.append({
            "id": "coverage",
            "status": "passed" if is_complete(coverage) else "failed",
            "code": "OK" if is_complete(coverage) else "COVERAGE_INCOMPLETE",
            "message": ("覆盖完整" if is_complete(coverage) else
                        "缺失场景：" + "、".join(coverage.get("missing_scenarios") or [])),
            "affected_acceptance_ids": coverage.get("missing_acceptance_ids") or [],
            "affected_modules": [],
        })
        checks.append({
            "id": "baseline",
            "status": "passed" if not baseline_issues else "failed",
            "code": "OK" if not baseline_issues else "BASELINE_DRIFT",
            "message": ("基线一致" if not baseline_issues else
                        "基线差异：" + "、".join(row["kind"] for row in baseline_issues)),
            "affected_acceptance_ids": [],
            "affected_modules": [],
        })

        for row in failed_cases:
            web_evidence = row.get("web_evidence") or {}
            target = str(web_evidence.get("target") or row["case_id"])
            actual = str(row.get("detail") or row.get("status"))
            if target != row["case_id"]:
                actual = f"{row['case_id']}: {actual}"
            raw_cat = _case_failure_category(str(row.get("code") or "CASE_FAILED"))
            failures.append({
                "code": str(row.get("code") or "CASE_FAILED"),
                "category": "environment" if raw_cat == "runner" else raw_cat,
                "target": target,
                "expected": "case 通过",
                "actual": actual[:400],
                "retryable": True,
            })
        if not is_complete(coverage):
            failures.append({
                "code": "COVERAGE_INCOMPLETE",
                "category": "coverage",
                "target": "coverage",
                "expected": "每条核心 ACC 覆盖 normal/boundary/error",
                "actual": "缺失：" + "、".join(coverage.get("missing_scenarios") or []),
                "retryable": True,
            })
        for issue in baseline_issues:
            failures.append({
                "code": "BASELINE_DRIFT",
                "category": "contract",
                "target": issue.get("path") or "baseline",
                "expected": "基线一致",
                "actual": issue["kind"],
                "retryable": False,
            })
    finally:
        if web_info.get("session") is not None and web_info.get("adapter") is not None:
            try:
                web_info["adapter"].stop(web_info["session"])
            except Exception:  # noqa: BLE001 - 清理失败由 cleanup 检查报告
                pass
            web_info["session"] = None
        if context is not None:
            cleanup_info = cleanup(context)
            cleanup_evidence = context.evidence_dir / "cleanup.json"
            if cleanup_evidence.is_file():
                evidence.append(_evidence_entry(cleanup_evidence))
        shutil.rmtree(work_root, ignore_errors=True)

    cleanup_bad = cleanup_info is not None and cleanup_info.get("status") != "ok"
    if cleanup_bad:
        checks.append({
            "id": "cleanup",
            "status": "error",
            "code": "CLEANUP_RESIDUAL",
            "message": "清理未完全成功：" + "；".join(cleanup_info.get("failed") or []),
            "affected_acceptance_ids": [],
            "affected_modules": [],
        })
        failures.append({
            "code": "CLEANUP_RESIDUAL",
            "category": "environment",
            "target": "cleanup",
            "expected": "本次资源清理干净",
            "actual": "；".join(cleanup_info.get("failed") or [])[:300],
            "retryable": True,
        })

    error_checks = [row for row in checks if row["status"] == "error"]
    failed_required = [row for row in checks
                       if row["id"] in (*REQUIRED_CHECK_IDS, "web_quality") and row["status"] == "failed"]
    if error_checks or cleanup_bad:
        status, exit_code = "error", EXIT_INTERNAL
    elif (failed_required or not is_complete(coverage)
          or not entry_ok or integrity_issues):
        status, exit_code = "failed", EXIT_FAILED
    else:
        status, exit_code = "passed", EXIT_PASSED

    report.update({
        "status": status,
        "exit_code": exit_code,
        "checks": checks,
        "failures": failures,
        "evidence": evidence,
        "coverage": {
            "required_acceptance_ids": coverage["required_acceptance_ids"],
            "core_acceptance_ids": coverage["core_acceptance_ids"],
            "covered_acceptance_ids": coverage["covered_acceptance_ids"],
            "missing_acceptance_ids": coverage["missing_acceptance_ids"],
            "missing_scenarios": coverage.get("missing_scenarios") or [],
            "required_cases": coverage["required_cases"],
            "executed_cases": coverage["executed_cases"],
        },
        "finished_at": _now(),
    })
    return report


def _entry_behavior_covered(cases: list[dict[str, Any]],
                            results: list[dict[str, Any]],
                            manifest: dict[str, Any],
                            scaffold: dict[str, Any],
                            project_root: Path | None = None) -> tuple[bool, str]:
    app_type = str(manifest.get("app_type") or "cli")
    if app_type == "web":
        by_case = {row.get("case_id"): row for row in results}
        for case in cases:
            row = by_case.get(case["case_id"]) or {}
            if row.get("status") != "passed":
                continue
            if str(case.get("executor") or "cli") in {"http", "page", "browser"}:
                return True, ""
        return False, "Web 项目缺少通过的真实 HTTP/页面/浏览器入口行为用例"
    if app_type != "cli":
        return True, ""
    entry = str((manifest.get("entrypoint") or {}).get("path") or "")
    entry_rel = entry.replace("\\", "/").lstrip("./")
    module = entry_rel[4:] if entry_rel.startswith("src/") else entry_rel
    if module.startswith("lib/"):
        module = module[4:]
    module = module[:-3] if module.endswith(".py") else module
    module = module.replace("/", ".")
    if module.endswith(".__init__"):
        module = module[: -len(".__init__")]
    if module.endswith(".__main__"):
        module = module[: -len(".__main__")]
    by_case = {row.get("case_id"): row for row in results}
    for case in cases:
        row = by_case.get(case["case_id"]) or {}
        if row.get("status") != "passed":
            continue
        if case["level"] != "external":
            continue
        parts = [str(part) for part in
                 (case.get("execution") or {}).get("command") or []]
        if {"--help", "-h"} & set(parts):
            continue
        if _command_launches_entry(parts, entry_rel, module, project_root):
            return True, ""
    return False, ("缺少执行真实入口并断言输出的外部用例"
                   "（integration 标签、普通参数或 -c 命令不能替代）")


def _command_launches_entry(parts: list[str], entry_rel: str, module: str,
                            project_root: Path | None) -> bool:
    if not parts:
        return False
    launcher = Path(parts[0]).name.lower()
    if launcher not in {"python", "python3", "python.exe", "py", "{python}"}:
        return False
    rest = parts[1:]
    if not rest:
        return False
    first = rest[0]
    if first == "-m":
        return len(rest) >= 2 and rest[1] == module
    if first.startswith("-"):
        return False
    if not first.lower().endswith(".py"):
        return False
    target = first.replace("\\", "/").lstrip("./")
    if target == entry_rel:
        return True
    if project_root is None:
        return False
    try:
        return ((project_root / first).resolve()
                == (project_root / entry_rel).resolve())
    except OSError:
        return False


def _protected_hashes(root: Path, manifest_relative: str) -> dict[str, str]:
    rows: dict[str, str] = {}
    for base_name in ("src", "tests"):
        base = root / base_name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if any(part in SKIP_DIRS for part in relative.parts):
                continue
            rows[relative.as_posix()] = sha256_file(path)
    for relative in ("requirements.lock", "scaffold_contract.json", manifest_relative):
        path = root / relative
        if path.is_file():
            rows[relative] = sha256_file(path)
    for path in sorted(root.glob("*.py")):
        rows[path.name] = sha256_file(path)
    return rows


def _integrity_issues(before: dict[str, str],
                      after: dict[str, str]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for path in sorted(set(before) | set(after)):
        if path not in after:
            issues.append({"kind": "deleted", "path": path})
        elif path not in before:
            issues.append({"kind": "added", "path": path})
        elif before[path] != after[path]:
            issues.append({"kind": "modified", "path": path})
    return issues


def _resolve_cases(workspace: Path, cases: str | Path | None) -> Path | None:
    if cases:
        return Path(cases).resolve()
    default = workspace / "tests" / "t_acc_cases.json"
    return default if default.is_file() else None


def _evidence_entry(path: Path) -> dict[str, str]:
    return {"kind": path.stem, "path": str(path), "sha256": sha256_file(path)}


def _gate_module():
    import importlib.util
    path = ROOT / "modules" / "orchestrator" / "python" / "release_gate.py"
    spec = importlib.util.spec_from_file_location("tacc_release_gate", path)
    if spec is None or spec.loader is None:
        raise TaccInternalError(f"无法加载 G1：{path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_row(check_id: str, status: str, code: str, message: str) -> dict[str, Any]:
    return {"id": check_id, "status": status, "code": code, "message": message,
            "affected_acceptance_ids": [], "affected_modules": []}


def _baseline_blocked(report: dict[str, Any], issues: list[dict[str, Any]],
                      core: list[str]) -> dict[str, Any]:
    checks = [_check_row(check_id, "failed" if check_id == "baseline" else "error",
                         "BASELINE_DRIFT" if check_id == "baseline" else "NOT_EXECUTED",
                         "基线漂移" if check_id == "baseline" else "基线未通过，未执行")
              for check_id in REQUIRED_CHECK_IDS]
    failures = [{
        "code": "BASELINE_DRIFT",
        "category": "contract",
        "target": str(issue.get("path") or "baseline"),
        "expected": "基线一致",
        "actual": str(issue.get("kind")),
        "retryable": False,
    } for issue in issues]
    report.update({"status": "failed", "exit_code": EXIT_FAILED, "checks": checks,
                   "failures": failures, "evidence": []})
    return report


def _environment_error(report: dict[str, Any], error: RuntimeFailure,
                       core: list[str]) -> dict[str, Any]:
    category = "contract" if error.exit_code == EXIT_INPUT else "environment"
    checks = [_check_row("environment", "failed", error.code, str(error))]
    checks.extend(_check_row(check_id, "error", "NOT_EXECUTED", "环境未就绪，未执行")
                  for check_id in REQUIRED_CHECK_IDS if check_id != "environment")
    report.update({
        "status": "error",
        "exit_code": error.exit_code,
        "checks": checks,
        "failures": [{
            "code": error.code,
            "category": category,
            "target": "environment",
            "expected": "环境准备成功",
            "actual": str(error)[:300],
            "retryable": True,
        }],
        "evidence": [],
        "finished_at": _now(),
    })
    return report

def input_error_report(*, workspace: Path, spec_path: Path, policy_path: Path,
                       out_path: Path, attempt_id: str, error: Exception) -> dict[str, Any]:
    report = _base_report(spec_path=spec_path, policy_path=policy_path,
                          workspace=workspace, out_path=out_path, attempt_id=attempt_id)
    report.update({
        "status": "error",
        "exit_code": EXIT_INPUT,
        "checks": [{
            "id": "input_contract",
            "status": "failed",
            "code": "INPUT_ERROR",
            "message": str(error)[:500],
            "affected_acceptance_ids": [],
            "affected_modules": [],
        }],
        "failures": [{
            "code": "INPUT_ERROR",
            "category": "contract",
            "target": "inputs",
            "expected": "规格/骨架/成品清单/考纲相互一致",
            "actual": str(error)[:500],
            "retryable": False,
        }],
    })
    return report


def _case_failure_category(code: str) -> str:
    if code.startswith("RUNNER_"):
        return "runner"
    if code in {"CASE_TIMEOUT", "CASE_EXEC_ERROR", "WEB_SESSION_UNAVAILABLE",
                "WEB_EXEC_ERROR", "CHECK_BLOCKED"}:
        return "environment"
    if code in {"ASSERTION_UNSUPPORTED", "TEST_NOT_EXECUTED", "CHECK_NOT_RUN"}:
        return "contract"
    if code == "TEST_SKIPPED":
        return "coverage"
    return "behavior"


def validate_report_semantics(report: dict[str, Any]) -> None:
    """Schema 之外的一致性判据：passed 必须有可验证条件。"""
    try:
        validate_acceptance_report(report)
    except (ValueError, TypeError, AttributeError) as exc:
        raise TaccInternalError(str(exc)) from exc
    status = report.get("status")
    exit_code = report.get("exit_code")
    coverage = report.get("coverage") or {}
    required = list(coverage.get("required_acceptance_ids") or [])
    core = list(coverage.get("core_acceptance_ids") or [])
    covered = list(coverage.get("covered_acceptance_ids") or [])
    missing = list(coverage.get("missing_acceptance_ids") or [])
    if status == "passed":
        if exit_code != EXIT_PASSED:
            raise TaccInternalError("passed 必须对应退出码 0")
        if report.get("failures"):
            raise TaccInternalError("passed 不能包含失败项")
        if missing:
            raise TaccInternalError("passed 不能有缺失 ACC")
        checks = report.get("checks") or []
        ids = [check.get("id") for check in checks]
        if len(ids) != len(set(ids)):
            raise TaccInternalError("passed 的检查 ID 不能重复")
        absent = [check_id for check_id in REQUIRED_CHECK_IDS if check_id not in ids]
        if absent:
            raise TaccInternalError("passed 缺少必需检查：" + "、".join(absent))
        if any(check.get("status") != "passed" for check in checks):
            raise TaccInternalError("passed 要求所有必需检查通过")
        if set(covered) != set(required):
            raise TaccInternalError("passed 要求 ACC 覆盖完整")
        baseline = report.get("baseline_ref") or {}
        if baseline.get("status") != "frozen":
            raise TaccInternalError("passed 要求测试基线已冻结")
        if type(baseline.get("version")) is not int or baseline["version"] < 1:
            raise TaccInternalError("passed 要求基线版本 >= 1")
        if not baseline.get("hash"):
            raise TaccInternalError("passed 要求基线哈希非空")
        if not report.get("spec_ref") or not report.get("policy_ref"):
            raise TaccInternalError("passed 必须引用规格和考纲")
        if int(coverage.get("required_cases") or 0) <= 0:
            raise TaccInternalError("passed 要求至少执行一个用例")
        if int(coverage.get("required_cases") or 0) != int(coverage.get("executed_cases") or 0):
            raise TaccInternalError("passed 要求用例全部执行")
        if not report.get("evidence"):
            raise TaccInternalError("passed 要求证据非空")
    elif status == "failed":
        if exit_code != EXIT_FAILED:
            raise TaccInternalError("failed 必须对应退出码 1")
        if not report.get("failures"):
            raise TaccInternalError("failed 必须给出失败项")
    elif status == "error":
        if exit_code not in (EXIT_INPUT, EXIT_INTERNAL):
            raise TaccInternalError("error 必须对应退出码 2 或 3")
    else:
        raise TaccInternalError(f"未知报告状态：{status!r}")
    if not set(core) <= set(required):
        raise TaccInternalError("核心 ACC 必须属于规格 ACC")
    if not set(covered) <= set(required):
        raise TaccInternalError("覆盖集合不能引用规格外 ACC")
    if set(missing) != set(required) - set(covered):
        raise TaccInternalError("缺失 ACC 与覆盖集合不一致")


def run(*, workspace: str | Path, spec: str | Path, out: str | Path,
        policy: str | Path | None = None, attempt_id: str | None = None,
        cases: str | Path | None = None, baseline: str | Path | None = None,
        policy_version=None, capability=None) -> int:
    workspace_path = Path(workspace).resolve()
    spec_path = Path(spec).resolve()
    out_path = Path(out).resolve()
    policy_path = Path(policy).resolve() if policy else DEFAULT_POLICY.resolve()
    attempt = attempt_id or out_path.parent.name or f"attempt-{int(time.time())}"
    with claim_attempt(out_path):
        try:
            if not policy and baseline and Path(baseline).is_file():
                from tacc.baseline import resolve_policy
                try:
                    policy_path = resolve_policy(load_baseline(baseline)["policy_ref"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise TaccInputError(str(exc)) from exc
            report = build_report(workspace=workspace_path, spec_path=spec_path,
                                  policy_path=policy_path, out_path=out_path,
                                  attempt_id=attempt,
                                  cases_path=Path(cases).resolve() if cases else None,
                                  baseline_path=Path(baseline).resolve() if baseline else None,
                                  expected_policy_version=policy_version, expected_capability=capability)
        except TaccInputError as error:
            report = input_error_report(workspace=workspace_path, spec_path=spec_path,
                                        policy_path=policy_path, out_path=out_path,
                                        attempt_id=attempt, error=error)
            validate_report_semantics(report)
            _validate_schema(report, REPORT_SCHEMA, "验收报告")
            atomic_write_json(out_path, report)
            raise
        validate_report_semantics(report)
        _validate_schema(report, REPORT_SCHEMA, "验收报告")
        atomic_write_json(out_path, report)
        return int(report["exit_code"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IdeaFlow T-ACC 唯一验货入口")
    parser.add_argument("--workspace", required=True, help="成员 4 建好的工程沙箱目录")
    parser.add_argument("--spec", required=True, help="本次对应的 spec.json")
    parser.add_argument("--out", required=True, help="acceptance_report.json 输出路径")
    parser.add_argument("--policy", default=None, help="测试考纲 JSON")
    parser.add_argument("--attempt-id", default=None, help="本次尝试编号，默认取输出目录名")
    parser.add_argument("--cases", default=None,
                        help="case 映射，默认读 workspace/tests/t_acc_cases.json")
    parser.add_argument("--baseline", default=None,
                        help="工程目录外的已批准基线（缺失判输入错误 2）")
    parser.add_argument("--policy-version", choices=("legacy", "v2"))
    parser.add_argument("--capability", choices=("cli", "static_web", "web_service"))
    args = parser.parse_args(argv)
    try:
        code = run(workspace=args.workspace, spec=args.spec, out=args.out,
                   policy=args.policy, attempt_id=args.attempt_id,
                   cases=args.cases, baseline=args.baseline,
                   policy_version=args.policy_version, capability=args.capability)
    except TaccInputError as error:
        print(f"T-ACC 输入错误：{error}", file=sys.stderr)
        return EXIT_INPUT
    except TaccInternalError as error:
        print(f"T-ACC 判据不一致：{error}", file=sys.stderr)
        return EXIT_INTERNAL
    except Exception as error:  # noqa: BLE001 - 裁判内部故障必须可定位，不能伪装成产物失败
        print(f"T-ACC 内部错误：{type(error).__name__}: {error}", file=sys.stderr)
        return EXIT_INTERNAL
    print(f"acceptance_report: {Path(args.out).resolve()}")
    print(f"T-ACC 退出码：{code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
