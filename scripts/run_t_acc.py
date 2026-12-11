"""T-ACC 唯一验货入口（v2.6 接口桩）。

本周先冻结调用契约、报告格式与输入校验：

    python scripts/run_t_acc.py --workspace <工程沙箱> --spec <spec.json> --out <报告路径>

真正的 functional_check / G1 / 覆盖率 / AST / 防放水检查在后续提交实现。
当前版本只做输入校验、生成结构化报告并返回 3（裁判内部未实现），
让成员 4 的执行管道可以先接起来，不把“未实现”误判成产物失败。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from tacc import (CaseError, compare as compare_baseline, evaluate as evaluate_coverage,
                  is_complete, load_baseline, load_cases, run_cases)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = ROOT / "docs" / "testing_policy.json"

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_INPUT = 2
EXIT_INTERNAL = 3

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules"}
ATTEMPT_LOCK = ".tacc-attempt.lock"
ACCEPTANCE_ID = re.compile(r"^ACC-[A-Za-z0-9_-]+$")
REQUIRED_CHECK_IDS = ("functional_check", "g1_engineering", "coverage",
                      "anti_shell", "baseline")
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
        if not isinstance(module["test_file"], str) or not module["test_file"].strip():
            raise TaccInputError(f"骨架契约 modules[{index}].test_file 不能为空")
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
        if any(part in SKIP_DIRS for part in relative.parts):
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
    """可选 JSON Schema 校验：安装了 jsonschema 就严格校验，未安装时退回手工检查。"""
    try:
        from jsonschema import Draft202012Validator
    except ImportError:  # pragma: no cover - 运行环境可能不带开发依赖
        return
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
                 baseline_path: Path | None = None) -> dict[str, Any]:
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
    if cases_path is not None:
        try:
            cases = load_cases(cases_path)
        except CaseError as error:
            raise TaccInputError(f"case 映射无效：{error.message}") from None
        baseline_issues: list[dict[str, Any]] = []
        baseline: dict[str, Any] | None = None
        baseline_ok = False
        if baseline_path is not None:
            resolved_baseline = baseline_path.resolve()
            if resolved_baseline == workspace or workspace in resolved_baseline.parents:
                raise TaccInputError("基线必须放在工程目录之外，工程内副本不能作为批准凭据")
            try:
                baseline = load_baseline(baseline_path)
            except (OSError, ValueError) as error:
                raise TaccInputError(f"基线不可读：{error}") from None
            baseline_issues = compare_baseline(
                baseline, workspace, cases_path=cases_path,
                spec_path=spec_path, policy_path=policy_path)
            baseline_ok = not baseline_issues
            report["baseline_ref"] = {
                "baseline_id": str(baseline.get("baseline_id") or "BASELINE-UNKNOWN"),
                "version": int(baseline.get("version") or 0),
                "hash": sha256_file(baseline_path),
                "status": "frozen",
            }
        else:
            baseline_issues = [{"kind": "baseline_missing", "path": ""}]

        ran = baseline_ok
        results = run_cases(cases, workspace) if ran else []
        if ran:
            after_issues = compare_baseline(
                baseline, workspace, cases_path=cases_path,
                spec_path=spec_path, policy_path=policy_path)
            if after_issues:
                baseline_issues.extend(after_issues)
                baseline_ok = False
        coverage = evaluate_coverage(cases, results, required=required, core=core)
        failed = [row for row in results if row.get("status") != "passed"]
        if not ran:
            case_status, case_code = "error", "BASELINE_BLOCKED"
            case_message = "基线未通过，未执行 case"
        elif failed:
            case_status, case_code = "failed", "CASE_FAILED"
            case_message = f"{len(results) - len(failed)}/{len(results)} 用例通过"
        else:
            case_status, case_code = "passed", "OK"
            case_message = f"{len(results)}/{len(results)} 用例通过"

        checks = [{
            "id": "case_execution",
            "status": case_status,
            "code": case_code,
            "message": case_message,
            "affected_acceptance_ids": required,
            "affected_modules": [],
        }, {
            "id": "coverage",
            "status": "passed" if is_complete(coverage) else "failed",
            "code": "OK" if is_complete(coverage) else "COVERAGE_INCOMPLETE",
            "message": ("覆盖完整" if is_complete(coverage) else
                        "缺失场景：" + "、".join(coverage.get("missing_scenarios") or [])),
            "affected_acceptance_ids": coverage.get("missing_acceptance_ids") or [],
            "affected_modules": [],
        }, {
            "id": "baseline",
            "status": "passed" if baseline_ok else ("error" if baseline is None else "failed"),
            "code": "OK" if baseline_ok else ("BASELINE_MISSING" if baseline is None else "BASELINE_DRIFT"),
            "message": ("基线一致" if baseline_ok else
                        "未提供基线" if baseline is None else
                        "基线差异：" + "、".join(row["kind"] for row in baseline_issues)),
            "affected_acceptance_ids": [],
            "affected_modules": [],
        }, {
            "id": "t_acc_complete",
            "status": "error",
            "code": "NOT_IMPLEMENTED",
            "message": "G1、AST 与 functional_check 尚未接入，不能放行。",
            "affected_acceptance_ids": core,
            "affected_modules": [],
        }]
        failures = [{
            "code": str(row.get("code") or "CASE_FAILED"),
            "category": _case_failure_category(str(row.get("code") or "CASE_FAILED")),
            "target": row["case_id"],
            "expected": "case 通过",
            "actual": str(row.get("detail") or row.get("status")),
            "retryable": True,
        } for row in failed]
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
                "code": "BASELINE_MISSING" if issue["kind"] == "baseline_missing" else "BASELINE_DRIFT",
                "category": "contract",
                "target": issue.get("path") or "baseline",
                "expected": "基线一致",
                "actual": issue["kind"],
                "retryable": False,
            })
        evidence: list[dict[str, str]] = []
        if ran:
            case_evidence = out_path.parent / "acceptance_cases.json"
            atomic_write_json(case_evidence, {"schema_version": "1.0", "cases": results})
            evidence.append({
                "kind": "case_results",
                "path": str(case_evidence),
                "sha256": sha256_file(case_evidence),
            })
        report.update({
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
        })
    else:
        report["checks"] = [{
            "id": "t_acc_implementation",
            "status": "error",
            "code": "NOT_IMPLEMENTED",
            "message": "T-ACC 检查器尚未实现；接口、考纲与报告格式已冻结，等待执行层接入。",
            "affected_acceptance_ids": core,
            "affected_modules": [],
        }]
        report["failures"] = [{
            "code": "NOT_IMPLEMENTED",
            "category": "environment",
            "target": "run_t_acc",
            "expected": "functional_check + G1 + 覆盖率/AST/防放水检查",
            "actual": "当前为接口桩",
            "retryable": False,
        }]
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
    if code in {"CASE_TIMEOUT", "CASE_EXEC_ERROR"}:
        return "environment"
    if code in {"ASSERTION_UNSUPPORTED", "TEST_NOT_EXECUTED"}:
        return "contract"
    if code == "TEST_SKIPPED":
        return "coverage"
    return "behavior"


def validate_report_semantics(report: dict[str, Any]) -> None:
    """Schema 之外的一致性判据：passed 必须有可验证条件。"""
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
        cases: str | Path | None = None, baseline: str | Path | None = None) -> int:
    workspace_path = Path(workspace).resolve()
    spec_path = Path(spec).resolve()
    out_path = Path(out).resolve()
    policy_path = Path(policy).resolve() if policy else DEFAULT_POLICY.resolve()
    attempt = attempt_id or out_path.parent.name or f"attempt-{int(time.time())}"
    with claim_attempt(out_path):
        try:
            report = build_report(workspace=workspace_path, spec_path=spec_path,
                                  policy_path=policy_path, out_path=out_path,
                                  attempt_id=attempt,
                                  cases_path=Path(cases).resolve() if cases else None,
                                  baseline_path=Path(baseline).resolve() if baseline else None)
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
        return EXIT_INTERNAL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IdeaFlow T-ACC 唯一验货入口（接口桩）")
    parser.add_argument("--workspace", required=True, help="成员 4 建好的工程沙箱目录")
    parser.add_argument("--spec", required=True, help="本次对应的 spec.json")
    parser.add_argument("--out", required=True, help="acceptance_report.json 输出路径")
    parser.add_argument("--policy", default=str(DEFAULT_POLICY), help="测试考纲 JSON")
    parser.add_argument("--attempt-id", default=None, help="本次尝试编号，默认取输出目录名")
    parser.add_argument("--cases", default=None, help="case 映射，默认不使用")
    parser.add_argument("--baseline", default=None, help="已批准基线文件")
    args = parser.parse_args(argv)
    try:
        code = run(workspace=args.workspace, spec=args.spec, out=args.out,
                   policy=args.policy, attempt_id=args.attempt_id,
                   cases=args.cases, baseline=args.baseline)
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
    print(f"status=error exit={code} code=NOT_IMPLEMENTED")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
