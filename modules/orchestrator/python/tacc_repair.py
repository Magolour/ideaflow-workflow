"""成员 3 · T-ACC 失败报告 → 集成级定向返修（阶段 C 适配层）。

职责边界：
- 只读成员 6 的 `acceptance_report.json`，按冻结的 `contracts/v2/acceptance-report.schema.json`
  校验；`passed` 不做事，`error` / `NOT_IMPLEMENTED` / 输入错误 / 哈希不匹配一律停止，
  绝不把基础设施故障送给模型改业务代码；
- 可修复的 `behavior` / `integration` 失败才进入 `repair.apply_integration_repair`，
  目标必须落在 `assembly.entry_file` 或骨架契约模块的白名单内，集成级最多 2 轮；
- 每轮前后对 `tests/` 取哈希基线，任何改测试凑绿直接拒绝；
- 修复后重跑单测/集成/AST 自检，重写 G1 清单；若提供成员 6 的 T-ACC 运行参数，
  必须用新 attempt 重跑完整门禁，非 0 一律保持“未通过”，不手工改报告。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import assembly
import repair
from scaffold_contract import validate_contract
from win_process import hidden_process_kwargs

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"
DEFAULT_POLICY = REPO_ROOT / "docs" / "testing_policy.json"
REPAIRABLE_CATEGORIES = {"behavior", "integration"}
BLOCKED_CATEGORIES = {"contract", "environment", "coverage", "runner"}


class ReportUnusable(Exception):
    """报告不可用于返修：INVALID_REPORT / NOT_IMPLEMENTED / HASH_MISMATCH 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path: str | Path, label: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReportUnusable("REPORT_UNREADABLE", f"{label}不可读：{error}") from None
    if not isinstance(data, dict):
        raise ReportUnusable("INVALID_REPORT", f"{label}必须是 JSON 对象")
    return data


def _tacc_module():
    """复用成员 6 的工程哈希算法，避免自己另算一套判定口径。"""
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    try:
        import run_t_acc  # noqa: PLC0415 - 只在需要时导入，避免普通构建依赖 scripts/
    except ImportError as error:  # pragma: no cover - 仓库结构异常时
        raise ReportUnusable("TACC_UNAVAILABLE", f"无法导入 run_t_acc：{error}") from None
    return run_t_acc


def workspace_digest(workspace: str | Path, exclude: set[Path] | None = None) -> str:
    return _tacc_module().workspace_digest(Path(workspace).resolve(), exclude or set())


def _manifest_path(workspace: Path, scaffold: dict) -> Path:
    return workspace / str(scaffold["assembly"].get("manifest_path") or "app_manifest.json")


def _check_ref(report_ref: dict | None, path: Path, *, label: str,
               id_key: str, expected_id: str, expected_version: int) -> None:
    if not isinstance(report_ref, dict):
        raise ReportUnusable("REPORT_UNBOUND", f"报告缺少 {label} 引用")
    if str(report_ref.get(id_key)) != str(expected_id):
        raise ReportUnusable(
            "REF_MISMATCH", f"{label} id 不一致：报告 {report_ref.get(id_key)!r}，当前 {expected_id!r}")
    if report_ref.get("version") != expected_version:
        raise ReportUnusable(
            "REF_MISMATCH", f"{label} 版本不一致：报告 {report_ref.get('version')!r}，当前 {expected_version!r}")
    actual_hash = sha256_file(path)
    if str(report_ref.get("hash") or "").removeprefix("sha256:") != actual_hash:
        raise ReportUnusable(
            "HASH_MISMATCH", f"{label}哈希不一致：报告 {report_ref.get('hash')}，实际 {actual_hash}")


def validate_report(report: dict, *, workspace: str | Path, spec_path: str | Path,
                    policy_path: str | Path, scaffold: dict,
                    exclude: set[Path] | None = None) -> dict:
    """校验报告可用于返修；返回状态摘要，任何不可返修情况抛 ReportUnusable。"""
    errors = validate_contract(report, "acceptance-report.schema.json")
    if errors:
        raise ReportUnusable("INVALID_REPORT", errors[0])
    status = report.get("status")
    exit_code = report.get("exit_code")
    if status == "passed" or exit_code == 0:
        return {"status": "passed", "report_id": report.get("report_id")}
    if status == "error" or exit_code in (2, 3):
        codes = {str(item.get("code")) for item in report.get("checks") or []}
        codes |= {str(item.get("code")) for item in report.get("failures") or []}
        reason = "NOT_IMPLEMENTED" if "NOT_IMPLEMENTED" in codes else "TACC_ERROR"
        raise ReportUnusable(
            reason,
            f"T-ACC 报告 status={status} exit={exit_code} 属于输入/环境/裁判故障，"
            "不能送入业务代码返修",
        )
    if status != "failed" or exit_code != 1:
        raise ReportUnusable("INVALID_STATUS", f"无法识别的报告状态：{status}/{exit_code}")
    if not report.get("failures"):
        raise ReportUnusable("INVALID_REPORT", "failed 报告必须给出失败项")

    workspace_path = Path(workspace).resolve()
    subject = report.get("subject") or {}
    actual_digest = workspace_digest(workspace_path, exclude or set())
    if str(subject.get("workspace_sha256") or "").removeprefix("sha256:") != actual_digest:
        raise ReportUnusable(
            "WORKSPACE_HASH_MISMATCH",
            f"报告对应的工程哈希与当前工程不一致（{subject.get('workspace_sha256')} != {actual_digest}）",
        )
    manifest_path = _manifest_path(workspace_path, scaffold)
    if str(subject.get("manifest_sha256") or "").removeprefix("sha256:") != sha256_file(
            manifest_path):
        raise ReportUnusable("MANIFEST_HASH_MISMATCH", "成品清单哈希与报告不一致")
    if type(subject.get("scaffold_revision")) is not int or \
            subject["scaffold_revision"] != int(scaffold.get("revision") or 0):
        raise ReportUnusable(
            "SCAFFOLD_REVISION_MISMATCH",
            f"骨架 revision {scaffold.get('revision')} 与报告 {subject.get('scaffold_revision')} 不一致",
        )
    spec_ref = report.get("spec_ref")
    if spec_ref is not None:
        spec_doc = _load_json(spec_path, "规格文件")
        if scaffold.get("spec_id") and scaffold["spec_id"] != spec_doc.get("spec_id"):
            raise ReportUnusable("SPEC_MISMATCH", "骨架契约 spec_id 与规格文件不一致")
        _check_ref(spec_ref, Path(spec_path), label="规格", id_key="spec_id",
                   expected_id=str(spec_doc.get("spec_id")),
                   expected_version=int(spec_doc.get("version") or 0))
    policy_ref = report.get("policy_ref")
    if policy_ref is not None:
        policy_doc = _load_json(policy_path, "测试考纲")
        _check_ref(policy_ref, Path(policy_path), label="考纲", id_key="policy_id",
                   expected_id=str(policy_doc.get("policy_id")),
                   expected_version=int(policy_doc.get("version") or 0))
    baseline = report.get("baseline_ref") or {}
    if baseline.get("status") != "frozen":
        raise ReportUnusable("BASELINE_NOT_FROZEN", "测试基线未冻结，返修没有可信起点")
    return {"status": "failed", "report_id": report.get("report_id")}


def classify_failures(report: dict, scaffold: dict) -> dict:
    """把失败项分成可返修 / 不可返修，并收集模块线索。"""
    modules = {item["module_id"]: item for item in scaffold.get("modules") or []}
    spec_modules = {module_id[4:]: module_id for module_id in modules}
    repairable: list[dict] = []
    blocked: list[dict] = []
    hints: list[str] = []
    for check in report.get("checks") or []:
        if check.get("status") in {"failed", "error"}:
            for module in check.get("affected_modules") or []:
                if module in modules:
                    hints.append(module)
                elif module in spec_modules:
                    hints.append(spec_modules[module])
    for failure in report.get("failures") or []:
        category = str(failure.get("category") or "")
        code = str(failure.get("code") or "")
        item = {
            "code": code,
            "category": category,
            "target": str(failure.get("target") or ""),
            "detail": str(failure.get("actual") or failure.get("expected") or ""),
        }
        if category in BLOCKED_CATEGORIES or code.startswith(("BASELINE_", "COVERAGE_")):
            item["reason"] = (
                "运行器/地址类错误不属于业务代码缺陷，需修复执行器或项目入口地址"
                if category == "runner" else
                "覆盖/基线/契约问题需要测试基线或规格变更，不能由业务代码返修"
            )
            blocked.append(item)
            continue
        if code == "NOT_IMPLEMENTED":
            blocked.append({**item, "reason": "裁判未实现"})
            continue
        if category not in REPAIRABLE_CATEGORIES:
            blocked.append({**item, "reason": f"未知失败类别：{category}"})
            continue
        repairable.append(item)
        text = f"{item['target']} {item['detail']}"
        for module_id, module in modules.items():
            if module_id in text or module["file_path"] in text:
                hints.append(module_id)
            elif module["import_path"] in text:
                hints.append(module_id)
    deduped: list[str] = []
    for hint in hints:
        if hint in modules and hint not in deduped:
            deduped.append(hint)
    return {"repairable": repairable, "blocked": blocked, "module_hints": deduped}


def plan_targets(classification: dict, scaffold: dict, *, max_rounds: int = 2) -> list[str]:
    """决定每轮修哪个目标：优先失败报告里的模块线索，其次入口，最后其余模块。"""
    modules = [item["module_id"] for item in scaffold.get("modules") or []]
    categories = {str(item.get("category")) for item in classification.get("repairable") or []}
    targets: list[str] = []
    for hint in classification.get("module_hints") or []:
        if hint in modules and hint not in targets:
            targets.append(hint)
    if not targets:
        targets = (["entry"] + modules) if "integration" in categories else (modules + ["entry"])
    elif "integration" in categories and "entry" not in targets:
        targets.insert(0, "entry")
    for module_id in modules:
        if module_id not in targets:
            targets.append(module_id)
    if "entry" not in targets:
        targets.append("entry")
    return targets[:max(1, max_rounds)]


def _tests_digest(workspace: Path, scaffold: dict) -> str:
    snapshot = repair.snapshot_tests(workspace, scaffold)
    payload = "\n".join(f"{path}\0{digest}" for path, digest in sorted(snapshot.items()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _file_hashes(workspace: Path, scaffold: dict) -> dict[str, str]:
    paths = [scaffold["assembly"]["entry_file"]]
    paths += [item["file_path"] for item in scaffold.get("modules") or []]
    return {path: sha256_file(workspace / path) for path in paths
            if (workspace / path).is_file()}


def _brief(report: dict, classification: dict) -> dict:
    return {
        "report_id": report.get("report_id"),
        "attempt_id": report.get("attempt_id"),
        "status": report.get("status"),
        "coverage": report.get("coverage"),
        "failures": report.get("failures"),
        "blocked": classification.get("blocked"),
    }


def _write_evidence(evidence_dir: Path | None, payload: dict) -> None:
    if evidence_dir is None:
        return
    evidence_dir.mkdir(parents=True, exist_ok=True)
    path = evidence_dir / "report_bridge.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")


def rerun_tacc(*, workspace: Path, spec: Path, cases: Path | None,
               baseline: Path | None, evidence_dir: Path, attempt_id: str,
               policy: Path | None = None) -> dict:
    """用新 attempt 重跑成员 6 的完整 T-ACC；返回退出码与报告摘要。"""
    out_path = evidence_dir / attempt_id / "acceptance_report.json"
    command = [sys.executable, str(SCRIPTS_DIR / "run_t_acc.py"),
               "--workspace", str(workspace), "--spec", str(spec),
               "--out", str(out_path), "--attempt-id", attempt_id]
    if policy is not None:
        command += ["--policy", str(policy)]
    if cases is not None:
        command += ["--cases", str(cases)]
    if baseline is not None:
        command += ["--baseline", str(baseline)]
    proc = subprocess.run(command, cwd=str(REPO_ROOT), capture_output=True, text=True,
                          env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),
                          encoding="utf-8", errors="replace", timeout=1800,
                          **hidden_process_kwargs())
    summary = {
        "command": command,
        "exit_code": proc.returncode,
        "report_path": str(out_path),
        "stdout_tail": (proc.stdout or "")[-1000:],
        "stderr_tail": (proc.stderr or "")[-1000:],
        "status": None,
        "checks": [],
    }
    if out_path.is_file():
        report = json.loads(out_path.read_text(encoding="utf-8"))
        summary["status"] = report.get("status")
        summary["exit_code"] = proc.returncode
        summary["checks"] = [
            {"id": item.get("id"), "status": item.get("status"), "code": item.get("code")}
            for item in report.get("checks") or []
        ]
    return summary


def _web_app_type(spec_file: Path, scaffold: dict) -> str:
    explicit = str(scaffold.get("app_type") or "").strip().lower()
    if explicit:
        return explicit
    try:
        spec = json.loads(spec_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "cli"
    return str(spec.get("app_type") or "cli").strip().lower()


def _web_targets(classification: dict, scaffold: dict, profile: dict,
                 max_rounds: int) -> list[str]:
    from web_project import _web_asset_modules

    web = (profile or {}).get("web") or {}
    backend = web.get("backend") or {}
    modules = [item["module_id"] for item in scaffold.get("modules") or []]
    assets_js = [m["module_id"] for m in _web_asset_modules(scaffold)
                 if m.get("language") == "javascript"]
    assets_html = [m["module_id"] for m in _web_asset_modules(scaffold)
                   if m.get("language") == "html"]
    targets: list[str] = []
    for failure in classification.get("repairable") or []:
        target = str(failure.get("target") or "")
        candidates: list[str] = []
        if target == "web/backend" and backend.get("module"):
            candidates = [f"MOD-{backend['module']}"]
        elif target == "web/frontend":
            detail = str(failure.get("detail") or "")
            if "缺少" in detail or "selector" in detail.lower():
                candidates = assets_html + assets_js
            else:
                candidates = assets_js + assets_html
        elif target in {"web/entry", "entry"}:
            candidates = ["entry"]
        for item in candidates:
            if item in modules or item == "entry":
                if item not in targets:
                    targets.append(item)
    for hint in classification.get("module_hints") or []:
        if hint in modules and hint not in targets:
            targets.append(hint)
    for module_id in modules:
        if module_id not in targets:
            targets.append(module_id)
    if "entry" not in targets:
        targets.append("entry")
    return targets[:max(1, max_rounds)]


def repair_from_report(*, workspace: str | Path, report_path: str | Path,
                       spec_path: str | Path, scaffold: dict, profile: dict,
                       provider, max_rounds: int = 2,
                       evidence_dir: str | Path | None = None,
                       policy_path: str | Path | None = None,
                       cases_path: str | Path | None = None,
                       baseline_path: str | Path | None = None,
                       rerun_tacc_gate: bool = False) -> dict:
    """读取 T-ACC 失败报告并做定向返修；返回结构化结论（不伪造通过）。"""
    started = time.perf_counter()
    root = Path(workspace).resolve()
    report_file = Path(report_path).resolve()
    spec_file = Path(spec_path).resolve()
    policy_file = Path(policy_path or DEFAULT_POLICY).resolve()
    app_type = _web_app_type(spec_file, scaffold)
    evidence = Path(evidence_dir).resolve() if evidence_dir else None
    bridge: dict = {
        "schema_version": "1.0",
        "workspace": root.name,
        "report": {
            "path": report_file.name,
            "sha256": sha256_file(report_file) if report_file.is_file() else "",
        },
        "classification": None,
        "targets": [],
        "rounds": [],
        "final": None,
        "started_at": _now(),
        "finished_at": None,
    }

    def finish(status: str, detail: str = "", **extra) -> dict:
        bridge["final"] = {"status": status, "detail": detail, **extra}
        bridge["finished_at"] = _now()
        bridge["duration_ms"] = int((time.perf_counter() - started) * 1000)
        _write_evidence(evidence, bridge)
        return {"status": status, "detail": detail, "bridge": bridge}

    report = _load_json(report_file, "验收报告")
    bridge["report"].update({
        "report_id": report.get("report_id"),
        "attempt_id": report.get("attempt_id"),
        "status": report.get("status"),
        "exit_code": report.get("exit_code"),
    })
    try:
        verdict = validate_report(
            report, workspace=root, spec_path=spec_file, policy_path=policy_file,
            scaffold=scaffold, exclude={report_file})
    except ReportUnusable as error:
        return finish("blocked", f"{error.reason}: {error.detail}",
                      reason=error.reason)
    if verdict["status"] == "passed":
        return finish("no_action", "报告已 passed，不需要返修")

    classification = classify_failures(report, scaffold)
    bridge["classification"] = classification
    if not classification["repairable"]:
        return finish("blocked", "所有失败项都属于不可返修类别（契约/环境/覆盖/基线）",
                      blocked=classification["blocked"])
    if app_type == "web":
        targets = _web_targets(classification, scaffold, profile, max_rounds)
    else:
        targets = plan_targets(classification, scaffold, max_rounds=max_rounds)
    bridge["targets"] = targets
    failure_brief = _brief(report, classification)
    manifest_path = _manifest_path(root, scaffold)

    checks: dict | None = None
    max_provider_calls = max(2, max_rounds * 2)
    provider_calls = 0
    for round_no in range(1, max_rounds + 1):
        target = targets[(round_no - 1) % len(targets)]
        tests_before = _tests_digest(root, scaffold)
        hashes_before = _file_hashes(root, scaffold)
        request_id = f"repair:integration:{round_no}"

        def chat(system: str, user: str, _rid: str = request_id):
            nonlocal provider_calls
            prompt = user
            while True:
                if provider_calls >= max_provider_calls:
                    raise RuntimeError("PROVIDER_BUDGET_EXHAUSTED: 返修模型调用预算已耗尽")
                provider_calls += 1
                try:
                    return provider(system, prompt, request_id=_rid)
                except Exception as exc:  # noqa: BLE001 - 仅 JSON 格式故障做局部重试
                    if (getattr(exc, "code", "") == "CLI_BAD_JSON"
                            and provider_calls < max_provider_calls):
                        prompt = (
                            user
                            + "\n\n上次模型输出不是合法 JSON 对象；请只返回一个 JSON 对象，"
                            "不要代码围栏、解释或额外文本，并保留 target/code/notes 字段。"
                        )
                        continue
                    raise

        round_record: dict = {
            "round": round_no,
            "target": target,
            "tests_sha256_before": tests_before,
            "files_before": hashes_before,
        }
        try:
            if app_type == "web":
                import web_project
                outcome = web_project.repair_target(
                    root, json.loads(spec_file.read_text(encoding="utf-8")),
                    scaffold, profile, target, failure_brief, chat, round_no=round_no)
            else:
                outcome = repair.apply_integration_repair(
                    root, scaffold, failure_brief, chat, round_no=round_no,
                    preferred_target=target,
                    spec=_load_json(spec_file, "设计规格"), profile=profile)
        except repair.RepairError as error:
            round_record.update({"result": "rejected", "reason": error.reason,
                                 "detail": error.detail})
            bridge["rounds"].append(round_record)
            if error.reason in {"TEST_MUTATION", "BAD_TARGET", "SHELL_ENTRY", "ENTRY_MISSING"}:
                return finish("failed", f"第 {round_no} 轮返修被拒绝：{error.reason}")
            continue
        except Exception as error:  # noqa: BLE001 - provider/网络故障必须留证据并停止
            if app_type == "web" and getattr(error, "reason", ""):
                round_record.update({"result": "rejected",
                                     "reason": getattr(error, "reason", ""),
                                     "detail": str(error)[:500]})
                bridge["rounds"].append(round_record)
                if getattr(error, "reason", "") in {"BAD_TARGET", "ASSET_CONTRACT", "TEST_MUTATION"}:
                    return finish("failed",
                                  f"第 {round_no} 轮 Web 返修被拒绝：{getattr(error, 'reason', '')}")
                continue
            raw_output = str(getattr(error, "raw_output", "") or "")
            evidence_file = None
            if evidence is not None and raw_output:
                evidence.mkdir(parents=True, exist_ok=True)
                raw_path = evidence / f"repair-round-{round_no}-invalid-output.txt"
                raw_path.write_text(raw_output, encoding="utf-8")
                evidence_file = str(raw_path)
            round_record.update({"result": "provider_error",
                                 "reason": type(error).__name__,
                                 "detail": str(error)[:500],
                                 "raw_output_excerpt": raw_output[:500],
                                 "raw_output_file": evidence_file})
            bridge["rounds"].append(round_record)
            return finish("failed", f"第 {round_no} 轮返修执行失败：{type(error).__name__}")
        if outcome.get("proposal"):
            round_record.update({"result": "needs_contract_change",
                                 "proposal": outcome["proposal"]})
            bridge["rounds"].append(round_record)
            return finish("needs_contract_change",
                          "返修模型认为骨架契约不合理；需走 revision+1 审批，不能改测试")
        round_record.update({
            "result": "patched",
            "path": outcome["path"],
            "content_hash": outcome["content_hash"],
            "notes": outcome.get("notes", ""),
            "tests_sha256_after": _tests_digest(root, scaffold),
            "files_after": _file_hashes(root, scaffold),
        })
        round_record["tests_unchanged"] = (
            round_record["tests_sha256_before"] == round_record["tests_sha256_after"])
        if not round_record["tests_unchanged"]:
            bridge["rounds"].append(round_record)
            return finish("failed", f"第 {round_no} 轮测试基线被改动，拒绝提交")
        manifest = _load_json(manifest_path, "成品清单")
        if app_type == "web":
            import project_adapters
            checks = project_adapters.adapter_for(
                json.loads(spec_file.read_text(encoding="utf-8")), profile,
                require_explicit=True).run_checks(root, manifest, scaffold, profile)
        else:
            checks = assembly.run_checks(root, manifest, scaffold, profile)
        round_record["checks_problems"] = checks["problems"]
        bridge["rounds"].append(round_record)
        if not checks["problems"]:
            break

    if checks is None or checks["problems"]:
        return finish("failed", "达到最大返修轮次仍未通过工程自检",
                      checks_problems=(checks or {}).get("problems"))

    manifest = _load_json(manifest_path, "成品清单")
    assembly.write_g1_manifest(root, manifest)
    file_problems = assembly.verify_g1_manifest(root)
    if file_problems:
        return finish("failed", "返修后 G1 清单哈希不一致", file_problems=file_problems)

    tacc_summary = None
    if rerun_tacc_gate:
        if baseline_path is None:
            return finish("failed", "要求重跑 T-ACC 但未提供基线文件")
        tacc_summary = rerun_tacc(
            workspace=root, spec=spec_file,
            cases=Path(cases_path).resolve() if cases_path else None,
            baseline=Path(baseline_path).resolve(),
            evidence_dir=evidence or (root.parent / "tacc-repair"),
            attempt_id=f"TACC-REPAIR-{int(time.time())}",
            policy=policy_file)
        bridge["tacc"] = tacc_summary
        if tacc_summary.get("exit_code") == 0 and tacc_summary.get("status") == "passed":
            return finish("passed", "返修后 T-ACC 通过", tacc=tacc_summary)
        if tacc_summary.get("exit_code") in (2, 3):
            return finish("pending_tacc",
                          "返修后自检通过，但 T-ACC 仍为输入/环境/裁判未完成状态",
                          tacc=tacc_summary)
        return finish("failed", "返修后 T-ACC 仍判失败", tacc=tacc_summary)

    return finish("repaired", "返修后工程自检通过；等待成员 6 重跑完整 T-ACC")


def main(argv: list[str] | None = None) -> int:
    import argparse

    import build_project

    parser = argparse.ArgumentParser(
        prog="tacc_repair.py",
        description="读取 T-ACC 失败报告，做白名单内集成级定向返修（最多 2 轮）",
    )
    parser.add_argument("--workspace", required=True, help="待返修的工程目录")
    parser.add_argument("--report", required=True, help="acceptance_report.json")
    parser.add_argument("--spec", required=True, help="设计规格 spec.json")
    parser.add_argument("--profile", required=True, help="产品画像 JSON")
    parser.add_argument("--policy", default=str(DEFAULT_POLICY), help="测试考纲 JSON")
    parser.add_argument("--provider", default="transcript", choices=("transcript", "live", "cli"))
    parser.add_argument("--cli-config", type=Path, help="共享 CLI 角色配置，默认 IDEAFLOW_CLI_CONFIG")
    parser.add_argument("--transcript", default=None, help="--provider transcript 的回放记录")
    parser.add_argument("--max-rounds", type=int, default=2)
    parser.add_argument("--evidence-dir", default=None, help="返修证据目录")
    parser.add_argument("--cases", default=None, help="重跑 T-ACC 时的 case 映射")
    parser.add_argument("--baseline", default=None, help="重跑 T-ACC 时的已批准基线")
    parser.add_argument("--rerun-tacc", action="store_true", help="返修后重跑完整 T-ACC")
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
        provider = build_project.TranscriptProvider(args.transcript)
    else:
        provider = build_project.live_provider()

    root = Path(args.workspace).resolve()
    scaffold = json.loads((root / "scaffold_contract.json").read_text(encoding="utf-8"))
    profile = json.loads(Path(args.profile).read_text(encoding="utf-8"))
    result = repair_from_report(
        workspace=root, report_path=args.report, spec_path=args.spec,
        scaffold=scaffold, profile=profile, provider=provider,
        max_rounds=args.max_rounds, evidence_dir=args.evidence_dir,
        policy_path=args.policy, cases_path=args.cases,
        baseline_path=args.baseline, rerun_tacc_gate=args.rerun_tacc)
    final = result["bridge"]["final"]
    print(f"status={result['status']}")
    if result.get("detail"):
        print(f"detail={result['detail']}")
    if args.evidence_dir:
        print(f"evidence={Path(args.evidence_dir) / 'report_bridge.json'}")
    if final.get("tacc"):
        print(f"tacc_exit={final['tacc'].get('exit_code')} tacc_status={final['tacc'].get('status')}")
    return {
        "passed": 0,
        "repaired": 0,
        "no_action": 0,
        "failed": 1,
        "blocked": 2,
        "needs_contract_change": 2,
        "pending_tacc": 3,
    }.get(result["status"], 3)


if __name__ == "__main__":
    sys.exit(main())
