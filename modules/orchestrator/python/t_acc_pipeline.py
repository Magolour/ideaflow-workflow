"""T-ACC 执行管道：控制区基线、独立 attempt 目录与退出码分流。

成员 6 的 scripts/run_t_acc.py 是唯一验货入口，本模块只做三件事：
1. 第一次自修前把可信基线冻结到工程目录之外的控制区；
2. 每次 attempt 用全新输出目录，门禁报告一律不覆写、不再回写字段；
3. 按退出码分流：只有 1 派二级返修，2/3 交给人工补输入或恢复环境。
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from acceptance_check import REPORT_NAME, run_acceptance
from manifest_probe import _copy_sandbox
from win_process import hidden_process_kwargs, run_managed_tree

MAX_T_ACC_REPAIR_ROUNDS = 2
EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_INPUT = 2
EXIT_INTERNAL = 3

STATUS_BY_EXIT = {
    EXIT_PASSED: "passed",
    EXIT_FAILED: "failed",
    EXIT_INPUT: "input_error",
    EXIT_INTERNAL: "internal_error",
}
CATEGORY_BY_EXIT = {
    EXIT_PASSED: "passed",
    EXIT_FAILED: "behavior",
    EXIT_INPUT: "input",
    EXIT_INTERNAL: "environment",
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def resolve_runner() -> Path | None:
    """优先用环境变量 T_ACC_RUNNER，否则找仓库 scripts/run_t_acc.py。"""
    configured = os.environ.get("T_ACC_RUNNER", "").strip()
    if configured:
        path = Path(configured)
        return path if path.is_file() else None
    candidate = _repo_root() / "scripts" / "run_t_acc.py"
    return candidate if candidate.is_file() else None


def resolve_freezer() -> Path | None:
    """基线冻结脚本，与门禁脚本同源。"""
    configured = os.environ.get("T_ACC_FREEZER", "").strip()
    if configured:
        path = Path(configured)
        return path if path.is_file() else None
    candidate = _repo_root() / "scripts" / "freeze_baseline.py"
    return candidate if candidate.is_file() else None


def control_root(out_dir) -> Path:
    """编排控制区：放基线与 attempt 证据，必须在被测工程目录之外。"""
    workspace = Path(out_dir).resolve()
    return workspace.parent / f"{workspace.name}-tacc-control"


def _has_gate_inputs(workspace: Path) -> bool:
    """有没有可验货的输入；两样都没有就说明还没到 T-ACC 阶段。"""
    return any((workspace / name).is_file()
               for name in ("scaffold_contract.json", "app_manifest.json"))


def _run_command(command: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        completed = run_managed_tree(
            command, cwd=str(cwd), capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
            timeout=timeout, env=env, **hidden_process_kwargs())
    except subprocess.TimeoutExpired:
        return EXIT_INTERNAL, "", f"TIMEOUT after {timeout}s"
    except OSError as exc:
        return EXIT_INTERNAL, "", f"START_FAILED: {exc}"
    return (int(completed.returncode),
            completed.stdout[-2000:],
            completed.stderr[-2000:])


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _load_report(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _attempt_dir(workspace: Path, attempt: int) -> Path:
    """每次 attempt 独占一个新目录，历史证据永不被覆盖。"""
    root = control_root(workspace) / "attempts"
    base = f"attempt-{max(1, int(attempt)):02d}"
    candidate = root / base
    index = 2
    while candidate.exists():
        candidate = root / f"{base}-{index}"
        index += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def _write_pipeline_meta(attempt_dir: Path, result: dict) -> None:
    """管道自身元信息落在 attempt 目录，不污染门禁报告。"""
    path = attempt_dir / "pipeline.json"
    try:
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _baseline_meta(path: Path) -> dict:
    data = _load_report(path) or {}
    version = data.get("version")
    return {"version": version if isinstance(version, int) else None,
            "baseline_id": data.get("baseline_id"),
            **{key: data[key] for key in ("policy_version", "capability") if key in data}}


def static_http_tools():
    scripts = str(_repo_root() / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from tacc.runner import StaticHTTPAdapter, run_cases
    return StaticHTTPAdapter, run_cases


def _baseline_tools():
    scripts = str(_repo_root() / 'scripts')
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from tacc import baseline
    return baseline


def approve_upgrade(workspace, state, approved_by, reason):
    tools = _baseline_tools()
    parent = Path(state['parent_path'])
    candidate = state['candidate']
    target = parent.with_name(f"baseline-v{candidate['version']}.json")
    baseline = tools.upgrade_baseline(workspace, parent_baseline_path=parent, approved_by=approved_by,
                                      reason=reason, expected_candidate=candidate,
                                      spec_path=state['spec_path'], out_path=target, resume=True,
                                      legacy_same_spec=bool(state.get('legacy_same_spec')))
    return dict(status='frozen', path=str(target), reused=False, hash=tools.sha256_file(target),
                version=baseline['version'], baseline_id=baseline['baseline_id'],
                parent_hash=baseline['parent_hash'], diff_summary=baseline['diff_summary'])



def baseline_drift(out_dir, baseline_path, spec_path=None) -> list[dict]:
    """比较已冻结基线与当前工作区，返回具体漂移项。"""
    tools = _baseline_tools()
    workspace = Path(out_dir).resolve()
    baseline = tools.load_baseline(baseline_path)
    spec = Path(spec_path) if spec_path else workspace / "spec.json"
    return tools.compare(baseline, workspace, spec_path=spec)


def ensure_baseline(out_dir, spec_path=None, *, scope=None, parent_baseline_path=None,
                    parent_hash=None, approved_by=None, reason=None, legacy_same_spec=False,
                    policy_version="legacy", capability=None) -> dict:
    """自修前冻结可信基线；已冻结就复用，绝不写进被测工程。"""
    workspace = Path(out_dir).resolve()
    if parent_baseline_path is not None:
        spec = Path(spec_path) if spec_path else workspace / 'spec.json'
        parent = Path(parent_baseline_path).resolve()
        candidate = _baseline_tools().baseline_candidate(
            workspace, parent, spec_path=spec, legacy_same_spec=legacy_same_spec)
        if parent_hash and parent_hash != candidate['parent_hash']:
            raise ValueError('父基线内容已变化')
        return dict(status='pending_approval', path=None, error='BASELINE_APPROVAL_REQUIRED',
                    http_status=422, detail='请由成员 6 审批新版测试基线', candidate=candidate,
                    candidate_hash=candidate.get('candidate_hash'),
                    legacy_same_spec=bool(legacy_same_spec),
                    spec_path=str(spec), parent_path=str(parent), diff_summary=candidate['diff_summary'])
    directory = control_root(workspace) / "baseline"
    if scope is not None:
        # A reset reuses out_dir, but each approved workbench build owns its baseline.
        if not isinstance(scope, str) or not scope.isalnum():
            raise ValueError("非法基线作用域")
        directory = directory / scope
    existing = sorted((path for path in directory.glob('baseline-v*.json') if path.stem[10:].isdigit()),
                      key=lambda path: int(path.stem[10:]))
    if existing:
        return {"status": "frozen", "path": str(existing[-1]), "reused": True,
                "hash": hashlib.sha256(existing[-1].read_bytes()).hexdigest(),
                "detail": "沿用已冻结基线", **_baseline_meta(existing[-1])}

    freezer = resolve_freezer()
    if freezer is None:
        return {"status": "missing", "path": None, "reused": False,
                "detail": "未找到 scripts/freeze_baseline.py"}
    spec = Path(spec_path) if spec_path else workspace / "spec.json"
    if not spec.is_file():
        return {"status": "missing_spec", "path": None, "reused": False,
                "detail": f"缺少规格文件：{spec}"}

    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "baseline-v1.json"
    command = [sys.executable, str(freezer),
               "--workspace", str(workspace),
               "--spec", str(spec),
               "--out", str(target),
               "--approved-by", approved_by or "policy:ideaflow-auto-freeze",
               "--reason", reason or "进入一级自修前按自动策略冻结基线"]
    if policy_version != "legacy" or capability:
        command.extend(["--policy-version", policy_version])
        if capability:
            command.extend(["--capability", capability])
    code, _, stderr = _run_command(command, workspace.parent, 300)
    if code == EXIT_PASSED and target.is_file():
        return {"status": "frozen", "path": str(target), "reused": False,
                "hash": hashlib.sha256(target.read_bytes()).hexdigest(),
                "detail": "基线已冻结", **_baseline_meta(target)}
    tail = (stderr.strip().splitlines() or [f"退出码 {code}"])[-1][:300]
    return {"status": "failed", "path": None, "reused": False,
            "exit_code": code, "detail": tail}


def _base_result(attempt: int, attempt_dir: Path) -> dict:
    return {
        "attempt": attempt,
        "attempt_dir": str(attempt_dir),
        "repair_rounds_max": MAX_T_ACC_REPAIR_ROUNDS,
    }


def run_t_acc(out_dir, spec_path=None, attempt: int = 1,
              baseline=None, timeout: int = 600, *, policy_version=None, capability=None) -> dict:
    """跑一次 T-ACC attempt；返回状态、退出码类别与证据位置。"""
    started = time.perf_counter()
    workspace = Path(out_dir).resolve()
    attempt_dir = _attempt_dir(workspace, attempt)

    runner = resolve_runner()
    if runner is None:
        report_path = attempt_dir / REPORT_NAME
        lightweight = run_acceptance(workspace, report_path=report_path)
        result = _base_result(attempt, attempt_dir)
        result.update({
            "status": "skipped",
            "exit_code": None,
            "category": "missing_runner",
            "repair_eligible": False,
            "runner": "missing",
            "baseline": None,
            "report_path": str(report_path),
            "report_status": lightweight.get("status"),
            "failures": [],
            "lightweight": lightweight,
            "detail": "未找到 scripts/run_t_acc.py，降级为内置轻量核验（不伪造通过）",
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        })
        _write_pipeline_meta(attempt_dir, result)
        return result

    spec = Path(spec_path) if spec_path else workspace / "spec.json"
    result = _base_result(attempt, attempt_dir)
    if not _has_gate_inputs(workspace):
        result.update({
            "status": "skipped",
            "exit_code": None,
            "category": "missing_inputs",
            "repair_eligible": False,
            "runner": str(runner),
            "baseline": None,
            "report_path": None,
            "failures": [],
            "detail": "工程未提供 scaffold_contract.json / app_manifest.json，T-ACC 无从验货",
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        })
        _write_pipeline_meta(attempt_dir, result)
        return result

    state = baseline if isinstance(baseline, dict) else ensure_baseline(
        workspace, spec, policy_version=policy_version or "legacy", capability=capability)
    if state.get('status') == 'pending_approval':
        result.update(status='input_error', exit_code=EXIT_INPUT, category='input', repair_eligible=False,
                      error=state['error'], http_status=422, diff_summary=state['diff_summary'],
                      detail=state['detail'])
        _write_pipeline_meta(attempt_dir, result)
        return result
    baseline_path = Path(state["path"]) if state.get("path") else None
    if baseline_path is None:
        result.update({
            "status": "input_error",
            "exit_code": EXIT_INPUT,
            "category": "input",
            "repair_eligible": False,
            "runner": str(runner),
            "baseline": state,
            "report_path": None,
            "failures": [],
            "detail": f"基线未冻结，无法调门禁：{state.get('detail')}",
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        })
        _write_pipeline_meta(attempt_dir, result)
        return result

    sandbox = _copy_sandbox(workspace, attempt_dir)
    report_path = attempt_dir / REPORT_NAME
    command = [sys.executable, str(runner),
               "--workspace", str(sandbox),
               "--spec", str(spec),
               "--out", str(report_path),
               "--baseline", str(baseline_path),
               "--attempt-id", attempt_dir.name]
    trusted = _load_report(baseline_path) or {}
    policy_version = policy_version or state.get("policy_version") or trusted.get("policy_version", "legacy")
    capability = capability or state.get("capability") or trusted.get("capability")
    if policy_version != "legacy" or capability:
        command.extend(["--policy-version", policy_version])
        if capability:
            command.extend(["--capability", capability])
    if (state.get("hash") and state["hash"] != _sha256_file(baseline_path)
            and (policy_version == "v2" or capability)):
        result.update(status="input_error", exit_code=EXIT_INPUT, category="input",
                      repair_eligible=False, detail="BASELINE_CONFLICT")
        _write_pipeline_meta(attempt_dir, result)
        return result
    if state.get("coordinator_dir"):
        import coordinator
        with coordinator.transaction(state["coordinator_dir"]) as record:
            record.update(attempt_id=attempt_dir.name, report_path=str(report_path),
                          policy_version=policy_version, capability=capability,
                          baseline_hash=_sha256_file(baseline_path), pending_generation=state["generation"],
                          transition_pin=state["transition_pin"])
            coordinator.set_state(record, "T_ACC_RUNNING")
    code, stdout_tail, stderr_tail = _run_command(command, runner.parent.parent, timeout)

    report = _load_report(report_path)
    if policy_version == "v2" and capability == "web_service":
        quality = _load_report(attempt_dir / "web_quality.json")
        result["web_quality"] = quality or {"status": "blocked"}
        if code == 0:
            from acceptance_report import validate_acceptance_report
            try:
                validate_acceptance_report(report or {}, policy_version=policy_version,
                                           capability=capability, report_path=report_path)
                if report["baseline_ref"]["hash"] != _sha256_file(baseline_path):
                    raise ValueError("BASELINE_CONFLICT")
            except (ValueError, TypeError, AttributeError, KeyError) as exc:
                code, stderr_tail = 3, str(exc)
    failures = []
    if report:
        for row in (report.get("failures") or [])[:5]:
            if isinstance(row, dict):
                failures.append({key: row.get(key) for key in
                                 ("code", "category", "target", "expected", "actual")
                                 if row.get(key) is not None})
    result.update({
        "status": STATUS_BY_EXIT.get(code, "internal_error"),
        "exit_code": code,
        "category": CATEGORY_BY_EXIT.get(code, "environment"),
        "repair_eligible": code == EXIT_FAILED,
        "runner": str(runner),
        "baseline": {"path": str(baseline_path),
                     "version": state.get("version"),
                     "baseline_id": state.get("baseline_id"),
                     "reused": bool(state.get("reused"))},
        "report_path": str(report_path) if report_path.is_file() else None,
        "report_sha256": _sha256_file(report_path) if report_path.is_file() else None,
        "report_status": (report or {}).get("status"),
        "failures": failures,
        "command": " ".join(command),
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "detail": (stderr_tail.strip().splitlines() or [""])[-1][:300],
        "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
    })
    _write_pipeline_meta(attempt_dir, result)
    return result
