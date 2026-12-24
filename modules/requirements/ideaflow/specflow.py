"""规格流程编排：快照 → 两组草案 → 评审 → 规格 → 自审查 → 修订 → 升级 → 导出。

Web 工作台和命令行都调用这里，保证两条入口产出同一套文件与同一份结论。
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .agents import CLI_NON_RETRYABLE_ERRORS, MockAgent
from .artifacts import deliver
from .audit import audit_spec, save_audit
from .contracts import CONSENSUS_LABEL, ContractError, error_failure_category, failure_category
from .convergence import key_opinions
from .features import (claim_requirements, features_fingerprint,
                       inherit_features_for_derived_snapshot,
                       load_existing_features, read_features_state, synthesize)
from .blackboard import Blackboard, EventLog
from .call_ledger import dedupe_call_log, merge_call_log, unique_call_count
from .pipeline import RunResult, run as run_discussion
from .proposal import render_proposal
from .prd import prd_ref, render_prd, save_prd, validate_prd
from .pipeline import slugify
from .race import (inherit_race_for_derived_snapshot, load_drafts, load_race,
                   race_binding_problems, retry_failed, run_race, save_race)
from .resume import resume_final_gate
from .reviews import review_all, reviews_binding_problems
from .replay import append as append_replay, record_spec
from .roles import DISCUSSION_ROLES
from .baseline import normalize_constraint_review_output
from .revisions import (auto_repair_spec, classify_audit_issue, save_revisions,
                        scope_revision, upstream_compliance_problems)
from .roles import role_card
from .triage import is_blocking
from .snapshot import build, covered_discussion_ids, load, save
from .spec import build_spec, load_spec, save_spec
from .spec_doc import export_spec, verify_export
from .spec_review import finalize_review, save_reviewed_spec
from .render_html import render_markdown
from .storage import now_iso, read_json, write_json
from .tradeoffs import build_tradeoffs

CASES_DIR = Path(__file__).resolve().parents[1] / "cases"
CASE_NAMES = ("campus-books", "campus-books-tight", "device-booking")

Progress = Callable[[str], None]


@dataclass
class SpecFlowResult:
    run_id: str
    out_dir: Path
    snapshot: Any
    race: Any
    reviews: dict[str, Any]
    spec: Any
    audits: list[dict[str, Any]]
    question: dict[str, Any] | None
    files: dict[str, str]
    payload: dict[str, Any] = field(default_factory=dict)


DESIGN_AUDIT_TYPES = {
    "DESIGN_CONTRACT_MISSING", "DESIGN_GAP_UNRESOLVED",
    "INTERFACE_PLACEHOLDER", "INTERFACE_CONTRACT_INCOMPLETE",
    "SHARED_RESOURCE_CONFLICT", "SHARED_RESOURCE_CONTRACT_CONFLICT",
    "SHARED_RESOURCE_OWNER_MISSING", "SHARED_RESOURCE_INTERFACE_MISSING",
    "DELIVERABLE_PATH_MISSING", "DELIVERABLE_UNMAPPED", "DELIVERABLE_OWNER_MISSING",
    "DELIVERABLE_PATH_MISMATCH", "DELIVERABLE_ENTRY_MISMATCH",
    "DELIVERABLE_RUNTIME_MECHANISM_MISSING", "MODULE_DEPENDENCY_MISSING",
    "MODULE_DEPENDENCY_INVALID", "DESIGN_CONVERSION_ERROR",
    "DESIGN_REFERENCE_INVALID", "DESIGN_MODULE_INCOMPLETE",
    "MULTIPAGE_NOT_DESIGNED", "DESIGN_CAPABILITY_GAP",
    "REQUIREMENT_DESIGN_UNBOUND", "REQUIREMENT_DETAIL_UNBOUND",
    "STARTUP_AUTO_OPEN_MISSING",
}
ACCEPTANCE_AUDIT_TYPES = {
    "ACCEPTANCE_NOT_MEASURABLE", "ACCEPTANCE_SOURCE_INVALID",
    "ACCEPTANCE_CONFLICT", "ACCEPTANCE_DUPLICATE", "MAPPING_INCONSISTENT",
    "ACCEPTANCE_NEEDS_NORMALIZATION",
}

NEXT_ACTIONS = {
    "draft_output_invalid": "定向修复草案输出协议或缺失字段后，只重试失败组，不重新运行需求讨论。",
    "design_pending": "按 design_repair_tasks 定向补齐接口、共享资源、依赖或交付路径后重试失败组。",
    "acceptance_conversion_failed": "补齐或核对冻结验收原文与结构化字段，保留已发布快照和上游产物。",
    "source_invalid": "重新确认来源版本、哈希与内容绑定后再继续，不能沿用失效下游产物。",
    "export_corrupt": "重新从同版规格导出交接文件并核对正文指纹。",
    "awaiting_confirmation": "等待人工确认当前需求快照后再继续生成方案与规格。",
    "features_invalid": "按合法需求目录修复功能来源字段后恢复 features 阶段，不重跑需求讨论。",
    "provider_error": "检查模型/CLI 配置或余额后从已保存检查点恢复。",
    "verification_failed": "查看具体审查问题后定向修订或人工确认。",
    "internal_error": "检查内部堆栈与运行环境后重试。",
}


def classify_stop(code: str, detail: dict[str, Any] | None = None) -> dict[str, str]:
    """把异常映射为可恢复状态；不同停止点不再统一显示 verification_failed。"""
    detail = detail if isinstance(detail, dict) else {}
    stage = str(detail.get("stage") or "")
    tasks = detail.get("design_repair_tasks")
    failed_rows = [row for row in (detail.get("failed_groups") or [])
                   if isinstance(row, dict)]
    failed_categories = [
        str(row.get("failure_class") or "") or failure_category(
            str(row.get("code") or ""), message=str(row.get("message") or ""),
            detail=row.get("detail"), cause=row.get("cause"))
        for row in failed_rows]
    provider_failed = "provider" in failed_categories
    if provider_failed:
        status = "provider_error"
    elif code == "GROUP_FAILED" and failed_rows:
        if "format" in failed_categories:
            status = "draft_output_invalid"
        elif "design" in failed_categories or tasks:
            status = "design_pending"
        else:
            status = "draft_output_invalid"
    elif stage == "design_pending" or code in {"DRAFT_DESIGN_MISSING", "DRAFT_DESIGN_INCOMPLETE"}:
        status = "design_pending"
    elif code == "GROUP_FAILED" and tasks:
        status = "design_pending"
    elif code == "GROUP_FAILED":
        status = "draft_output_invalid"
    elif code in {"DRAFT_COVERAGE", "EMPTY_DRAFT", "INVALID_DRAFT", "DRAFT_FIELD_MISSING",
                  "UNKNOWN_GROUP", "NO_REQUIREMENT", "EMPTY_REF", "INVALID_FIELD",
                  "INVALID_ENUM"}:
        status = "draft_output_invalid"
    elif code in {"FROZEN_ACCEPTANCE_MISSING", "ACCEPTANCE_NOT_MEASURABLE",
                  "ACCEPTANCE_CONFLICT", "ACCEPTANCE_SOURCE_INVALID"}:
        status = "acceptance_conversion_failed"
    elif code in {"SOURCE_BINDING_MISMATCH", "STALE_SNAPSHOT", "SNAPSHOT_MISMATCH",
                  "STALE_VERSION", "STALE_STATE", "STALE_CHECKPOINT", "HASH_MISMATCH",
                  "STALE_PRD"}:
        status = "source_invalid"
    elif code in {"EXPORT_NOT_FOUND", "EXPORT_CORRUPT", "EXPORT_HASH_MISMATCH"}:
        status = "export_corrupt"
    elif code in {"AWAITING_CONFIRMATION", "AWAITING_SNAPSHOT_CONFIRMATION"}:
        status = "awaiting_confirmation"
    elif code.startswith("FEATURE_"):
        status = "features_invalid"
    elif code in {"CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_TIMEOUT",
                  "CLI_START_FAILED", "CLI_EXIT_FAILED", "MODEL_AUTH_REQUIRED",
                  "MODEL_AUTH_FAILED", "MODEL_QUOTA", "LLM_NOT_CONFIGURED",
                  "LLM_UNAVAILABLE", "LLM_REQUEST_FAILED"}:
        status = "provider_error"
    elif code in {"INTERNAL_ERROR", "RESULT_ERROR"}:
        status = "internal_error"
    else:
        fallback = failure_category(code, message=str(detail.get("message") or ""),
                                    detail=detail)
        if fallback == "provider":
            status = "provider_error"
        elif fallback == "format":
            status = "draft_output_invalid"
        elif fallback == "design":
            status = "design_pending"
        else:
            status = "verification_failed"
    next_action = NEXT_ACTIONS.get(status, "")
    if code == "STALE_PRD":
        next_action = ("保留已签核 PRD，复用已确认快照并从失败阶段继续；"
                       "不要覆盖同版本 PRD 或重新构建旧快照。")
    return {
        "failure_class": status,
        "stop_reason": status,
        "stop_status": status,
        "next_action": next_action,
    }


def audit_stop_status(audit: dict[str, Any]) -> str:
    types = {
        str(row.get("type") or "") for row in (audit.get("issues") or [])
        if row.get("severity") == "blocking"
        or row.get("type") == "CONSTRAINT_UNCERTAIN"
    }
    if "ACCEPTANCE_CONVERSION_FAILED" in types:
        return "internal_error"
    if types & DESIGN_AUDIT_TYPES:
        return "design_pending"
    if types & ACCEPTANCE_AUDIT_TYPES:
        return "acceptance_conversion_failed"
    return "verification_failed"


def design_tasks_from_audit(audit: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "issue_id": row.get("id"),
        "type": row.get("type"),
        "message": row.get("message"),
        "requirement_ids": list(row.get("requirement_ids") or []),
        "fix_hint": row.get("fix_hint") or "",
    } for row in (audit.get("issues") or [])
        if row.get("type") in DESIGN_AUDIT_TYPES
        and (row.get("severity") == "blocking" or row.get("blocking"))]


def _record_flow_stop(target: Path, run_id: str, *, stop_status: str,
                      failed_stage: str, code: str, message: str,
                      valid_upstream: list[str] | None = None,
                      details: dict[str, Any] | None = None,
                      status: str = "error") -> None:
    payload = {
        "run_id": run_id, "flow": "spec", "status": status,
        "stop_reason": stop_status, "stop_status": stop_status,
        "failure_class": stop_status, "failed_stage": failed_stage,
        "error": {"code": code, "message": message},
        "next_action": NEXT_ACTIONS.get(stop_status, ""),
        "valid_upstream": list(valid_upstream or []),
        "recoverable": True,
        "details": deepcopy(details or {}),
        "created_at": now_iso(),
    }
    for key in ("failed_groups", "design_repair_tasks"):
        if isinstance(details, dict) and details.get(key):
            payload[key] = deepcopy(details[key])
    write_json(target / "flow.json", payload)


def _failed_group_summary(race: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    failed: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    for group in race.failed_groups:
        error = race.groups[group].error or {}
        category = str(error.get("failure_class") or "") or failure_category(
            str(error.get("code") or ""), message=str(error.get("message") or ""),
            detail=error.get("detail"), cause=error.get("cause"))
        row = {"group": group, "code": error.get("code"),
               "message": error.get("message"),
               "path": error.get("path"),
               "failure_class": category}
        if error.get("cause") is not None:
            row["cause"] = deepcopy(error.get("cause"))
        if error.get("detail") is not None:
            row["detail"] = deepcopy(error.get("detail"))
        failed.append(row)
        detail = error.get("detail") if isinstance(error.get("detail"), dict) else {}
        for task in detail.get("design_repair_tasks") or []:
            if isinstance(task, dict):
                tasks.append({**deepcopy(task), "group": group})
    return failed, tasks


def _record_group_failure(target: Path, run_id: str, race: Any) -> ContractError | None:
    if not race.failed_groups:
        return None
    failed, design_tasks = _failed_group_summary(race)
    messages = [f"{row['group']} {row['code'] or ''} {row['message'] or ''}".strip()
                for row in failed]
    categories = {str(row.get("failure_class") or "") for row in failed}
    if "provider" in categories:
        stop_status, stage = "provider_error", "provider"
    elif "format" in categories:
        stop_status, stage = "draft_output_invalid", "draft"
    elif design_tasks or "design" in categories:
        stop_status, stage = "design_pending", "design_pending"
    else:
        stop_status, stage = "draft_output_invalid", "draft"
    detail = {
        "failed_groups": failed,
        "design_repair_tasks": design_tasks,
        "recoverable": True,
        "stage": stage,
    }
    if design_tasks:
        write_json(target / "design_repair_tasks.json", design_tasks)
    _record_flow_stop(
        target, run_id, stop_status=stop_status, failed_stage="draft",
        code="GROUP_FAILED", message="；".join(messages),
        valid_upstream=["discussion", "snapshot", "features"], details=detail)
    return ContractError(
        "GROUP_FAILED", "方案组未能完成：" + "；".join(messages), "groups",
        detail=detail)


def _merge_ai_calls(source: Path, destination: Path) -> None:
    log = source / "ai_calls.jsonl"
    if not log.exists():
        return
    merge_call_log(log, destination)


def load_case(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9-]+", name or ""):
        raise ContractError("INVALID_CASE", f"非法的案例名 {name}", "case")
    path = CASES_DIR / f"{name}.md"
    if not path.exists():
        raise ContractError("CASE_NOT_FOUND", f"找不到案例 {name}", "case")
    return path.read_text(encoding="utf-8")


SNAPSHOT_CONFIRM_FILENAME = "snapshot_confirmation.json"


ACCEPTANCE_NORMALIZATION_RECORD = "acceptance_normalization.json"


def _pending_acceptance_normalizations(snapshot: Any) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for req in getattr(snapshot, "requirements", []) or []:
        acc_ids = req.get("acceptance_ids") or []
        for index, (raw, sem) in enumerate(zip(req.get("acceptance") or [],
                                                req.get("acceptance_semantics") or [])):
            if str((sem or {}).get("parse_status") or "") != "needs_normalization":
                continue
            acc_id = str(acc_ids[index] if index < len(acc_ids) else f"ACC-{req['id']}-{index+1:02d}")
            pending.append({"acceptance_id": acc_id, "requirement_id": req["id"],
                            "raw": raw, "steps": list((sem or {}).get("steps") or [])})
    return pending


def _review_normalized_acceptance(snapshot: Any, pending: list[dict[str, Any]],
                                  normalized: dict[str, dict[str, Any]], agent: Any,
                                  *, source_version: int) -> list[dict[str, Any]]:
    """独立复核归一化结果与原文等价；不通过则不得写入新快照版本。"""
    items = []
    for row in pending:
        candidate = normalized[row["acceptance_id"]]
        items.append({
            "acceptance_id": row["acceptance_id"], "requirement_id": row["requirement_id"],
            "raw": row["raw"], "original_steps": row.get("steps") or [],
            "preconditions": str(candidate.get("preconditions") or ""),
            "action": str(candidate.get("action") or ""),
            "expected": str(candidate.get("expected") or ""),
            "steps": list(candidate.get("steps") or []),
        })
    role = role_card("ba")
    response = agent.respond("acceptance_review", role, {
        "snapshot_id": snapshot.snapshot_id, "source_snapshot_version": source_version,
        "items": items,
    })
    rows = response.get("items") if isinstance(response, dict) else None
    if not isinstance(rows, list):
        raise ContractError("ACCEPTANCE_REVIEW_FAILED",
                            "验收归一化复核未返回 items", "acceptance")
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        acc_id = str(row.get("acceptance_id") or row.get("id") or "")
        if acc_id and acc_id not in by_id:
            by_id[acc_id] = row
    missing = [row["acceptance_id"] for row in pending if row["acceptance_id"] not in by_id]
    if missing:
        raise ContractError("ACCEPTANCE_REVIEW_FAILED",
                            "验收归一化复核未覆盖：" + "、".join(missing), "acceptance")
    review: list[dict[str, Any]] = []
    inconsistent: list[str] = []
    for row in pending:
        acc_id = row["acceptance_id"]
        verdict = str(by_id[acc_id].get("verdict") or "").strip().lower()
        reason = str(by_id[acc_id].get("reason") or "").strip()
        review.append({"acceptance_id": acc_id, "verdict": verdict, "reason": reason,
                       "reviewer": role.id})
        if verdict != "consistent":
            inconsistent.append(acc_id)
    if inconsistent:
        raise ContractError("ACCEPTANCE_REVIEW_FAILED",
                            "验收归一化复核未通过：" + "、".join(inconsistent), "acceptance",
                            detail={"acceptance_ids": inconsistent, "review": review})
    return review


def _normalize_snapshot_acceptance(snapshot: Any, agent: Any, *,
                                   reason: str = "",
                                   source_protocol_version: int | None = None,
                                   parent_hash: str | None = None) -> Any:
    pending = _pending_acceptance_normalizations(snapshot)
    if not pending or agent is None:
        return snapshot
    role = role_card("synthesizer")
    response = agent.respond("acceptance_normalize", role, {
        "snapshot_id": snapshot.snapshot_id, "snapshot_version": snapshot.version,
        "items": pending,
    })
    rows = response.get("items") if isinstance(response, dict) else None
    if not isinstance(rows, list):
        raise ContractError("ACCEPTANCE_NORMALIZE_FAILED",
                            "验收归一化未返回 items", "acceptance")
    expected_ids = {row["acceptance_id"] for row in pending}
    normalized: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        acc_id = str(row.get("acceptance_id") or row.get("id") or "")
        if acc_id not in expected_ids or acc_id in normalized:
            continue
        raw_candidate = str(row.get("raw") or row.get("original") or "").strip()
        source_raw = next(item["raw"] for item in pending if item["acceptance_id"] == acc_id)
        if raw_candidate and raw_candidate != str(source_raw).strip():
            raise ContractError("ACCEPTANCE_NORMALIZE_FAILED",
                                f"验收归一化改写了原文：{acc_id}", "acceptance")
        if not str(row.get("action") or "").strip() or not str(row.get("expected") or "").strip():
            continue
        normalized[acc_id] = row
    missing = [row["acceptance_id"] for row in pending if row["acceptance_id"] not in normalized]
    if missing:
        raise ContractError("ACCEPTANCE_NORMALIZE_FAILED",
                            "验收归一化未覆盖：" + "、".join(missing), "acceptance")
    review = _review_normalized_acceptance(snapshot, pending, normalized, agent,
                                           source_version=snapshot.version)
    return snapshot.with_normalized_acceptance(
        normalized, reason=reason or "验收定向归一化：生成新快照版本", review=review,
        source_protocol_version=source_protocol_version, parent_hash=parent_hash)


def _reexport_derived_snapshot(target: Path, snapshot: Any, original: Any,
                               baseline_data: dict[str, Any] | None, *,
                               confirm: str | None, discuss: bool) -> Any:
    """派生快照必须重新通过确认/发布门禁，不能沿用旧 confirmed 状态。"""
    if snapshot.status == "confirmed":
        return snapshot
    gate = (baseline_data or {}).get("gate") or {}
    baseline_published = bool(
        baseline_data and baseline_data.get("status") == "published" and gate.get("passed"))
    same_baseline = bool(
        baseline_data and (original.publication or {}).get("baseline_hash") == baseline_data.get("hash"))
    human = str(confirm or "").strip()
    if human:
        confirmed = snapshot.confirm(human)
    elif discuss and baseline_published and same_baseline and original.status == "confirmed":
        confirmed = snapshot.confirm("agent_consensus")
    else:
        return snapshot
    if baseline_data:
        confirmed.publication = {
            "source": "agent_plus_human" if human else "agent_consensus",
            "baseline_id": baseline_data.get("baseline_id"),
            "baseline_version": baseline_data.get("version"),
            "baseline_hash": baseline_data.get("hash"),
            "gate": gate,
            "reviews": [
                {"role": row.get("role"), "baseline_version": row.get("baseline_version"),
                 "baseline_hash": row.get("baseline_hash")}
                for row in baseline_data.get("reviews") or []
            ],
            "derived_from": {"snapshot_version": original.version,
                             "snapshot_hash": original.hash,
                             "reason": "acceptance_protocol_derivation"},
        }
    else:
        confirmed.publication = {"source": "human_confirmation" if human else "manual",
                                 "derived_from": {"snapshot_version": original.version,
                                                  "snapshot_hash": original.hash}}
    prd_candidate = render_prd(confirmed)
    validate_prd(confirmed, prd_candidate)
    save_prd(confirmed, target)
    return confirmed


def _recover_snapshot(target: Path, snapshot: Any, agent: Any, *,
                      baseline_data: dict[str, Any] | None, discuss: bool,
                      confirm: str | None, say: Callable[[str], None] | None = None) -> tuple[Any, Any]:
    """快照恢复统一入口：加载 → 必要迁移 → 待归一化 → 合批归一化/复核 → 保存派生版本。"""
    say = say or (lambda message: None)
    original = snapshot
    derived = False
    migration_needed = bool(
        int(getattr(snapshot, "hash_version", 0) or 0) < 3
        or int(getattr(snapshot, "acceptance_protocol_version", 0) or 0) < 3)
    collapsed_migration = False
    if migration_needed:
        migrated = snapshot.migrate_acceptance()
        migrated_pending = _pending_acceptance_normalizations(migrated)
        if migrated_pending and agent is not None and not isinstance(agent, MockAgent):
            # 协议迁移与验收归一化合并为一个派生版本，保留原父版本与历史链。
            migrated.version = snapshot.version
            migrated.parent_version = snapshot.parent_version
            migrated.history = list(snapshot.history)
            snapshot = migrated
            collapsed_migration = True
        else:
            snapshot = migrated
            derived = True
            append_replay(target, "snapshot", "snapshot_migrated",
                          f"快照 {snapshot.snapshot_id} 验收协议迁移到 v{snapshot.acceptance_protocol_version}",
                          source_version=original.version, source_hash=original.hash,
                          version=snapshot.version, hash=snapshot.hash)
            say(f"快照验收协议迁移：v{original.version} → v{snapshot.version}")
    pending = _pending_acceptance_normalizations(snapshot)
    if pending and agent is not None and not isinstance(agent, MockAgent):
        record_path = target / ACCEPTANCE_NORMALIZATION_RECORD
        reuse = None
        if record_path.is_file():
            try:
                record = read_json(record_path) or {}
            except (OSError, ValueError, TypeError):
                record = {}
            if str(record.get("source_snapshot_hash") or "") == snapshot.hash:
                result_version = record.get("result_version")
                candidate = target / f"snapshot.v{result_version}.json"
                if isinstance(result_version, int) and candidate.is_file():
                    try:
                        loaded = load(candidate)
                    except (ContractError, OSError, ValueError, TypeError):
                        loaded = None
                    if (loaded is not None
                            and loaded.hash == record.get("result_hash")
                            and loaded.inherits_from(snapshot)):
                        reuse = loaded
        if reuse is not None:
            snapshot = reuse
            say(f"复用已完成的验收归一化快照 v{snapshot.version}")
        else:
            source_version = original.version
            source_hash = original.hash
            normalized = _normalize_snapshot_acceptance(
                snapshot, agent,
                reason=f"验收定向归一化：v{source_version} → 派生新版本",
                source_protocol_version=original.acceptance_protocol_version,
                parent_hash=original.hash)
            snapshot = normalized
            record = {
                "source_snapshot_ref": {"snapshot_id": original.snapshot_id,
                                        "version": source_version, "hash": source_hash},
                "result_snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                                        "version": snapshot.version, "hash": snapshot.hash},
                "source_snapshot_hash": source_hash, "source_version": source_version,
                "result_version": snapshot.version, "result_hash": snapshot.hash,
                "acceptance_protocol_version": snapshot.acceptance_protocol_version,
                "normalized_acceptance_ids": [row["acceptance_id"] for row in pending],
                "review": deepcopy(snapshot.history[-1].get("review") or []),
                "created_at": now_iso(),
            }
            write_json(record_path, record)
            append_replay(target, "snapshot", "snapshot_acceptance_normalized",
                          f"验收定向归一化 {len(pending)} 条并复核通过",
                          source_version=source_version, source_hash=source_hash,
                          version=snapshot.version, hash=snapshot.hash,
                          acceptance_ids=record["normalized_acceptance_ids"])
            say(f"验收定向归一化 {len(pending)} 条：快照 v{snapshot.version}")
        derived = True
    elif pending and (agent is None or isinstance(agent, MockAgent)):
        say(f"验收待归一化 {len(pending)} 条，当前为离线模式未调用模型")
    if not derived:
        return snapshot, None
    snapshot = _reexport_derived_snapshot(target, snapshot, original, baseline_data,
                                          confirm=confirm, discuss=discuss)
    archive = target / f"snapshot.v{original.version}.json"
    if not archive.exists():
        write_json(archive, original.to_json())
    save(snapshot, target)
    if baseline_data:
        write_json(target / "baseline.json", baseline_data)
        write_json(target / f"baseline.v{baseline_data.get('version', 1)}.json", baseline_data)
    append_replay(target, "snapshot", "snapshot_derived_saved",
                  f"快照派生版本 v{snapshot.version} 已保存",
                  parent_version=original.version, parent_hash=original.hash,
                  version=snapshot.version, hash=snapshot.hash, status=snapshot.status)
    return snapshot, original


def snapshot_confirmation(target: str | Path, snapshot: Any | None = None) -> dict[str, Any] | None:
    """Return the persisted human confirmation when it still matches the snapshot version/hash."""
    path = Path(target) / SNAPSHOT_CONFIRM_FILENAME
    if not path.is_file():
        return None
    try:
        data = read_json(path)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("confirmed") is not True:
        return None
    if snapshot is not None:
        version = int(getattr(snapshot, "version", 0) or 0)
        digest = str(getattr(snapshot, "hash", "") or "")
        if int(data.get("snapshot_version") or 0) != version:
            return None
        if str(data.get("snapshot_hash") or "") != digest:
            return None
    return data


def confirm_snapshot(target: str | Path, *, actor: str, reason: str = "",
                     version: Any = None, hash_value: Any = None) -> dict[str, Any]:
    directory = Path(target)
    snapshot_path = directory / "snapshot.json"
    if not snapshot_path.is_file():
        raise ContractError("NO_SNAPSHOT", "需求快照尚未生成，不能确认", "snapshot")
    raw = read_json(snapshot_path)
    current_version = int((raw or {}).get("version") or 0)
    current_hash = str((raw or {}).get("hash") or "")
    if version is not None and str(version).strip() != "" and int(version) != current_version:
        raise ContractError("STALE_SNAPSHOT", "需求快照版本已变化，请刷新后重新确认", "version")
    if hash_value and str(hash_value) != current_hash:
        raise ContractError("STALE_SNAPSHOT", "需求快照内容已变化，请刷新后重新确认", "hash")
    clean_actor = str(actor or "").strip()
    if not clean_actor:
        raise ContractError("INVALID_FIELD", "请填写确认人", "actor")
    snapshot_obj = load(directory)
    if snapshot_obj.status != "confirmed":
        snapshot_obj = snapshot_obj.confirm(clean_actor)
        baseline = read_json(directory / "baseline.json") or {}
        if isinstance(baseline, dict) and baseline:
            snapshot_obj.publication = {
                "source": "human_confirmation",
                "baseline_id": baseline.get("baseline_id"),
                "baseline_version": baseline.get("version"),
                "baseline_hash": baseline.get("hash"),
                "gate": baseline.get("gate") or {},
                "reviews": [
                    {"role": row.get("role"),
                     "baseline_version": row.get("baseline_version"),
                     "baseline_hash": row.get("baseline_hash")}
                    for row in baseline.get("reviews") or []
                ],
            }
        else:
            snapshot_obj.publication = {"source": "human_confirmation"}
        prd_candidate = render_prd(snapshot_obj)
        validate_prd(snapshot_obj, prd_candidate)
        save_prd(snapshot_obj, directory)
        save(snapshot_obj, directory)
    current_version = int(snapshot_obj.version or current_version)
    current_hash = str(snapshot_obj.hash or current_hash)
    record = {
        "confirmed": True,
        "actor": clean_actor,
        "reason": str(reason or "").strip(),
        "snapshot_id": (raw or {}).get("snapshot_id") or "",
        "snapshot_version": current_version,
        "snapshot_hash": current_hash,
        "confirmed_at": snapshot_obj.confirmed_at or now_iso(),
    }
    write_json(directory / SNAPSHOT_CONFIRM_FILENAME, record)
    append_replay(directory, "snapshot", "snapshot_confirmed", "人工确认需求快照",
                  actor=clean_actor, snapshot_version=current_version,
                  snapshot_hash=current_hash)
    return record


def _completed_discussion(target):
    reports = sorted(target.glob("discussion/*/run.json"), key=lambda path: path.stat().st_mtime_ns,
                     reverse=True)
    for report in reports:
        folder = report.parent
        if not (folder / "blackboard.json").is_file():
            continue
        data = read_json(report)
        if not (data.get("gate") or {}).get("passed"):
            return None
        board = Blackboard.from_snapshot(read_json(folder / "blackboard.json"))
        events = EventLog()
        path = folder / "events.jsonl"
        if path.exists():
            events.events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                             if line.strip()]
        return RunResult(folder.name, folder, board, events, folder / "proposal.md", data)


def run(raw_text: str, constraints: list[str] | None = None, *,
        out_dir: str | Path = "runs", confirm: str | None = None,
        case_name: str | None = None, progress: Progress | None = None,
        agent: Any | None = None, discuss: bool = False,
        discuss_rounds: int = 6, answers: dict[str, str] | None = None,
        on_progress_event: Callable[[dict[str, Any]], None] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
        await_answers: bool = False,
        confirm_inputs: bool = False,
        answer_gate: Callable[[list[dict[str, Any]]], dict[str, str]] | None = None,
        on_run_dir: Callable[[Path], None] | None = None,
        cache_path: str | Path | None = None,
        target_dir: str | Path | None = None,
        on_checkpoint: Callable[[str, str], None] | None = None,
        resume_artifacts: bool = False,
        checkpoint: Path | None = None,
        gate_ledger_path: str | Path | None = None,
        require_snapshot_confirmation: bool = False,
        feedback: dict[str, Any] | None = None) -> SpecFlowResult:
    say = progress or (lambda message: None)
    def emit_progress(event):
        if wait_if_paused and event["type"] == "spec_step_start":
            wait_if_paused()
        if on_progress_event:
            on_progress_event(event)

    class PausableAgent:
        def __init__(self, delegate):
            self.delegate = delegate

        def respond(self, *args):
            wait_if_paused()
            return self.delegate.respond(*args)

    def pausable(delegate):
        return PausableAgent(delegate) if wait_if_paused and delegate is not None else delegate

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    slug = slugify(raw_text, limit=16)
    if target_dir is not None:
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        run_id = target.name
    else:
        run_id = f"{stamp}-spec-{slug}"
        target = Path(out_dir) / run_id
        suffix = 2
        while target.exists():
            target = Path(out_dir) / f"{run_id}-{suffix}"
            suffix += 1
        run_id = target.name
        target.mkdir(parents=True, exist_ok=False)
    if on_run_dir is not None:
        on_run_dir(target)
    if (target / "ai_calls.jsonl").is_file():
        dedupe_call_log(target / "ai_calls.jsonl")
    if not (target / "replay.jsonl").exists():
        append_replay(target, "discussion", "run_created", "收到原始需求",
                      idea=raw_text, constraints=list(constraints or []))
    emit_progress({"type": "replay_available", "run_id": run_id})
    if cache_path is None:
        cache_path = target / "model_cache.json"
    if gate_ledger_path is None:
        gate_ledger_path = target / "gate_ledger.json"
    if agent is not None and hasattr(agent, "bind_run"):
        agent.bind_run(target)

    existing_feature_state = read_features_state(target)
    features_recovery = bool(
        existing_feature_state
        and str(existing_feature_state.get("stage") or "") == "features"
        and str(existing_feature_state.get("status") or "") in {
            "failed", "generating", "repairing", "raw_saved"}
        and (target / "snapshot.json").is_file()
        and (target / "discussion").is_dir())
    if features_recovery:
        resume_artifacts = True

    board = None
    discussion = None
    proposal_markdown: str | None = None
    if discuss:
        emit_progress({"type": "spec_step_start", "phase": "discussion", "spec_step": "discussion"})
        # 离线模板保留原有演示习惯；真实规格必须裁决所有阻断后才能收敛。
        needs_resolution = await_answers or (agent is not None and not isinstance(agent, MockAgent))
        human_gate = answer_gate if await_answers and confirm_inputs else None
        if resume_artifacts:
            discussion = _completed_discussion(target)
            if not discussion and checkpoint is None:
                checkpoint = max(target.glob("discussion/*/checkpoint.json"),
                                 key=lambda path: path.stat().st_mtime_ns, default=None)
        reused = discussion is not None
        if reused:
            say("复用已完成的讨论")
        elif checkpoint is not None:
            say("从最终门检查点恢复，复用已完成的讨论和答复")
            discussion = resume_final_gate(checkpoint, agent=agent, progress=progress,
                                           on_checkpoint=on_checkpoint,
                                           on_progress_event=on_progress_event,
                                           answers=answers, await_answers=needs_resolution,
                                           answer_gate=human_gate,
                                           gate_ledger_path=gate_ledger_path,
                                           handoff_to_spec=True, change_request_root=target,
                                           max_rounds=discuss_rounds)
        else:
            say("先跑需求讨论：澄清 → 独立发散 → 需求初稿 → 多角色审查 → 自动修订与复核 → 发布门禁")
            discussion = run_discussion(raw_text, constraints=constraints,
                                        out_dir=target / "discussion", agent=agent,
                                        max_rounds=discuss_rounds, progress=progress,
                                        on_checkpoint=on_checkpoint,
                                        answers=answers, on_progress_event=on_progress_event,
                                        wait_if_paused=wait_if_paused,
                                        await_answers=needs_resolution,
                                        confirm_inputs=confirm_inputs and await_answers,
                                        answer_gate=human_gate,
                                        replay_root=target, cache_path=cache_path,
                                        gate_ledger_path=gate_ledger_path, handoff_to_spec=True,
                                        change_request_root=target)
        board = discussion.board
        report = discussion.report or {}
        baseline_obj = board.baseline if isinstance(getattr(board, "baseline", None), dict) else {}
        discussion_stop = str(report.get("stop_reason") or baseline_obj.get("stop_reason") or "")
        if (report.get("awaiting_human_input")
                or discussion_stop == "awaiting_human_input"):
            if not reused:
                _merge_ai_calls(discussion.out_dir, target / "ai_calls.jsonl")
            if on_checkpoint:
                on_checkpoint("req_change_preview", "修改预览已生成，请确认、补充或撤回。")
            emit_progress({"type": "spec_waiting", "phase": "discussion",
                           "reason": "change_preview",
                           "message": "修改预览已生成，请确认、补充或撤回。"})
            payload = _waiting_payload(
                run_id, target, board, discussion, case_name, raw_text, constraints)
            return SpecFlowResult(
                run_id=run_id, out_dir=target, snapshot=None, race=None,
                reviews={}, spec=None, audits=[], question=None, files={},
                payload=payload)
        gate_result = report.get("gate") or {}
        if not gate_result.get("passed"):
            if on_checkpoint and human_gate and not reused:
                on_checkpoint("req_discussion_gate", "需求发布门禁未通过")
            reasons = "；".join(gate_result.get("reasons") or []) or "需求基线未通过发布门禁"
            raise ContractError("REQUIREMENT_GATE_FAILED",
                                "需求基线未通过发布门禁：" + reasons, "discussion")
        if not reused:
            _merge_ai_calls(discussion.out_dir, target / "ai_calls.jsonl")
        if agent is not None and hasattr(agent, "bind_run"):
            agent.bind_run(target)
        say("整理需求快照：合并已完成的讨论与人工答复，人工答复优先于候选方案")
        if reused and (target / "proposal.md").is_file():
            proposal_markdown = (target / "proposal.md").read_text(encoding="utf-8")
        else:
            proposal_markdown = render_proposal(
                board, run_id=run_id, created_at=now_iso(),
                agent_name=getattr(agent, "name", "mock") if agent else "mock")
            (target / "proposal.md").write_text(proposal_markdown, encoding="utf-8")
            if on_checkpoint:
                on_checkpoint("req_discussion_done", "讨论完成")
        emit_progress({"type": "spec_step_end", "phase": "discussion", "spec_step": "discussion"})

    emit_progress({"type": "spec_step_start", "phase": "snapshot", "spec_step": "snapshot"})
    baseline_data = None
    if board is not None and getattr(board, "baseline", None):
        baseline_data = board.baseline
    if discuss:
        gate_result = (baseline_data or {}).get("gate") or {}
        if not gate_result.get("passed") or baseline_data.get("status") != "published":
            raise ContractError("REQUIREMENT_GATE_FAILED",
                                "需求基线未发布，不能生成需求快照", "discussion")
    all_change_traces = list(((baseline_data or {}).get("budget") or {}).get("applied_change_requests") or [])
    baseline_changes = [row for row in all_change_traces
                        if row.get("applied_version") == (baseline_data or {}).get("version")]
    existing_snapshot = (load(target / "snapshot.json")
                         if (target / "snapshot.json").is_file() else None)
    change_rederive = False
    if existing_snapshot is not None and baseline_data and all_change_traces:
        publication = existing_snapshot.publication or {}
        old_version = int(publication.get("baseline_version") or 0)
        if (publication.get("baseline_hash") != baseline_data.get("hash")
                and int(baseline_data.get("version") or 0) > old_version):
            change_rederive = True
            all_change_traces = [row for row in all_change_traces
                                 if int(row.get("applied_version") or 0) > old_version]
            baseline_changes = [row for row in all_change_traces
                                if row.get("applied_version") == baseline_data.get("version")]
    # 复用快照与复用 features 分开判断：features 缺失/失效时只重做 features。
    reuse_snapshot = (resume_artifacts and existing_snapshot is not None
                      and not change_rederive)
    recovered_from = None
    if reuse_snapshot:
        snapshot = load(target / "snapshot.json")
        if baseline_data and snapshot.status == "draft" and require_snapshot_confirmation:
            fresh = build(raw_text, constraints=constraints, board=board)
            if fresh.hash != snapshot.hash:
                raise ContractError("SOURCE_BINDING_MISMATCH",
                                    "待确认快照与当前需求基线不一致，不能复用", "snapshot")
        elif baseline_data and (
                snapshot.status != "confirmed" or not baseline_data.get("hash")
                or (snapshot.publication or {}).get("baseline_hash") != baseline_data["hash"]):
            raise ContractError("SOURCE_BINDING_MISMATCH", "快照与已发布需求基线不一致，不能复用", "snapshot")
        counts = snapshot.counts()
    else:
        if feedback:
            from .feedback import next_version, validate_baseline_feedback

            validate_baseline_feedback(target, baseline_data, feedback)
        snapshot = build(raw_text, constraints=constraints, board=board)
        if change_rederive and existing_snapshot is not None:
            from .feedback import next_version

            snapshot.version = next_version(target, "snapshot", existing_snapshot.version)
            snapshot.parent_version = existing_snapshot.version
            snapshot.history = [*existing_snapshot.history, *[{
                "version": snapshot.version, "hash": snapshot.hash,
                "change_request_id": row.get("id"), "reason": row.get("reason"),
                "actor": row.get("actor"), "at": now_iso(),
            } for row in all_change_traces]]
        elif feedback:
            from .feedback import next_version

            previous = load(target / f"snapshot.v{feedback['snapshot']['version']}.json")
            snapshot.version = next_version(target, "snapshot", previous.version)
            snapshot.parent_version = previous.version
            snapshot.history = [*previous.history, {
                "version": snapshot.version, "hash": snapshot.hash, "feedback_id": feedback["id"],
                "reason": feedback["reason"], "actor": feedback["actor"], "at": now_iso(),
            }]
        elif baseline_changes:
            snapshot.history = [*snapshot.history, *[{
                "version": snapshot.version, "hash": snapshot.hash,
                "change_request_id": row.get("id"), "reason": row.get("reason"),
                "actor": row.get("actor"), "at": now_iso(),
            } for row in baseline_changes]]
        pending_snapshot_review = bool(
            require_snapshot_confirmation and snapshot_confirmation(target, snapshot) is None)
        human_confirmed = bool(confirm and confirm.strip()) and not pending_snapshot_review
        if human_confirmed:
            snapshot = snapshot.confirm(confirm.strip())
        elif discuss and baseline_data and not pending_snapshot_review:
            snapshot = snapshot.confirm("agent_consensus")
        if snapshot.status == "confirmed":
            if baseline_data:
                snapshot.publication = {
                    "source": "agent_plus_human" if human_confirmed else "agent_consensus",
                    "baseline_id": baseline_data.get("baseline_id"),
                    "baseline_version": baseline_data.get("version"),
                    "baseline_hash": baseline_data.get("hash"),
                    "gate": gate_result,
                    "reviews": [
                        {"role": row.get("role"), "baseline_version": row.get("baseline_version"),
                         "baseline_hash": row.get("baseline_hash")}
                        for row in baseline_data.get("reviews") or []
                    ],
                }
            else:
                snapshot.publication = {"source": "human_confirmation" if human_confirmed else "manual"}
            previous = target / f"snapshot.v{snapshot.version}.json"
            if previous.is_file() and (target / f"prd.v{snapshot.version}.md").is_file():
                signed = load(previous)
                if (signed.status == "confirmed" and signed.confirmed_by == snapshot.confirmed_by
                        and signed.snapshot_id == snapshot.snapshot_id and signed.version == snapshot.version
                        and signed.hash == snapshot.hash):
                    snapshot.confirmed_at = signed.confirmed_at
                    snapshot.history = signed.history
                    snapshot.created_at = signed.created_at
            prd_candidate = render_prd(snapshot)
            validate_prd(snapshot, prd_candidate)
            prd_text = save_prd(snapshot, target)
        save(snapshot, target)
        if baseline_data:
            write_json(target / "baseline.json", baseline_data)
            write_json(target / f"baseline.v{baseline_data.get('version', 1)}.json", baseline_data)
        counts = snapshot.counts()
        append_replay(target, "snapshot", "snapshot_created", f"快照 {snapshot.snapshot_id} v{snapshot.version}",
                      snapshot={**snapshot.to_json(), "id": snapshot.snapshot_id, "counts": counts})
    snapshot, recovered_from = _recover_snapshot(
        target, snapshot, agent, baseline_data=baseline_data, discuss=discuss,
        confirm=confirm, say=say)
    counts = snapshot.counts()
    say(f"快照 {snapshot.snapshot_id} v{snapshot.version}："
        f"{counts['requirement']} 条要求、{counts['constraint']} 条约束、"
        f"{counts['open']} 个待澄清")
    emit_progress({"type": "spec_step_end", "phase": "snapshot", "spec_step": "snapshot"})

    feature_payload = None
    claim_refs: dict[str, list[str]] = {}
    features_reused = False
    if discuss:
        emit_progress({"type": "spec_step_start", "phase": "snapshot", "spec_step": "features"})
        feature_agent = agent or MockAgent()
        feature_payload = (load_existing_features(target, snapshot, board)
                           if reuse_snapshot else None)
        if feature_payload is not None:
            features_reused = True
            say("复用已生成的功能清单")
        elif reuse_snapshot and recovered_from is not None:
            feature_payload = inherit_features_for_derived_snapshot(
                target, recovered_from, snapshot, board,
                reason="验收归一化/协议迁移派生快照，业务正文与交付契约未变")
            if feature_payload is not None:
                features_reused = True
                say("继承已生成的功能清单（验收归一化派生，不重调模型）")
                append_replay(target, "features", "features_inherited",
                              "功能清单按派生快照继承", snapshot_version=snapshot.version,
                              snapshot_hash=snapshot.hash)
        if feature_payload is None:
            try:
                feature_payload = synthesize(raw_text, snapshot, board,
                                             pausable(feature_agent), target)
            except ContractError as error:
                state = read_features_state(target) or {}
                details = {"raw_output": state.get("last_raw_output") or state.get("raw_output"),
                           "phase_state": state}
                _record_flow_stop(
                    target, run_id, stop_status="features_invalid",
                    failed_stage="features", code=error.code, message=error.message,
                    valid_upstream=(["discussion"] + (["snapshot"]
                                                      if (target / "snapshot.json").is_file()
                                                      else [])),
                    details=details)
                original_detail = dict(error.detail) if isinstance(error.detail, dict) else {}
                error.with_context(detail={**original_detail, "stage": "features",
                                           "recoverable": True})
                raise
        claim_refs = claim_requirements(snapshot, board)
        say(f"功能清单：{len(feature_payload['features'])} 条功能")
        emit_progress({"type": "spec_step_end", "phase": "snapshot", "spec_step": "features"})

    if on_checkpoint and not reuse_snapshot:
        on_checkpoint("req_snapshot_ready", "需求快照已生成")

    if require_snapshot_confirmation and snapshot_confirmation(target, snapshot) is None:
        message = "需求快照已生成，请确认后继续生成方案与规格。"
        if on_checkpoint:
            on_checkpoint("req_snapshot_confirm", "等待人工确认需求快照")
        emit_progress({"type": "spec_waiting", "phase": "snapshot",
                       "reason": "snapshot_confirmation", "message": message})
        _record_flow_stop(
            target, run_id, stop_status="awaiting_confirmation",
            failed_stage="snapshot_confirmation", code="AWAITING_CONFIRMATION",
            message=message, valid_upstream=["discussion", "snapshot", "features"],
            details={"snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                                      "version": snapshot.version, "hash": snapshot.hash}},
            status="awaiting_human")
        files = {"snapshot": "snapshot.json"}
        if (target / "prd.md").is_file():
            files["prd"] = "prd.md"
        if (target / "proposal.md").is_file():
            files["proposal"] = "proposal.md"
        log = target / "ai_calls.jsonl"
        ai_calls = unique_call_count(log)
        prd_preview_markdown = (
            render_prd(snapshot, draft=True) if not (target / "prd.md").is_file()
            else (target / "prd.md").read_text(encoding="utf-8"))
        payload = _snapshot_waiting_payload(
            run_id, target, snapshot, feature_payload, board, discussion,
            case_name, raw_text, constraints, ai_calls=ai_calls, files=files,
            prd_preview_markdown=prd_preview_markdown)
        return SpecFlowResult(run_id=run_id, out_dir=target, snapshot=snapshot, race=None,
                              reviews={}, spec=None, audits=[], question=None,
                              files=files, payload=payload)

    draft_agent = pausable(None if isinstance(agent, MockAgent) else agent)

    def draft_notify(message: str) -> None:
        say(message)
        emit_progress({"type": "stage_progress", "phase": "draft",
                       "spec_step": "drafts", "message": message})

    race = None
    reviews = None
    reuse_drafts = False
    if reuse_snapshot and features_reused and (target / "race.json").is_file():
        try:
            existing_race = load_race(target)
            load_drafts(existing_race, target)
        except (ContractError, OSError, ValueError, TypeError):
            existing_race = None
        if existing_race is not None:
            race_level = race_binding_problems(
                existing_race, snapshot, feature_payload, include_drafts=False)
            if not race_level:
                emit_progress({"type": "spec_step_start", "phase": "draft",
                               "spec_step": "drafts",
                               "message": "从检查点续跑失败草案组：只重跑未完成的 A/B 组"})
                say("从检查点续跑失败草案组：只重跑未完成的 A/B 组")
                try:
                    race = retry_failed(
                        target, max_attempts=2, agent=draft_agent,
                        features=feature_payload, notify=draft_notify)
                except ContractError as error:
                    if error.code != "SOURCE_BINDING_MISMATCH":
                        raise
                    race = None
                if race is not None:
                    reuse_drafts = True
                    if not race.failed_groups:
                        emit_progress({"type": "spec_step_end", "phase": "draft",
                                       "spec_step": "drafts"})
                        append_replay(target, "draft", "draft_recovered",
                                      "从检查点续跑并补齐失败草案组")
            elif recovered_from is not None:
                inherited_race = inherit_race_for_derived_snapshot(
                    target, recovered_from, snapshot, features=feature_payload,
                    reason="验收归一化/协议迁移派生快照，业务正文与交付契约未变")
                if inherited_race is not None:
                    emit_progress({"type": "spec_step_start", "phase": "draft",
                                   "spec_step": "drafts",
                                   "message": "继承旧快照草案并按需定向补齐"})
                    say("继承已生成的两组草案（验收归一化派生，不重调模型）")
                    race = inherited_race
                    if race.failed_groups:
                        race = retry_failed(
                            target, max_attempts=2, agent=draft_agent,
                            features=feature_payload, notify=draft_notify)
                    reuse_drafts = True
                    append_replay(target, "draft", "draft_inherited",
                                  "A/B 草案按派生快照继承", snapshot_version=snapshot.version,
                                  snapshot_hash=snapshot.hash,
                                  drafts={group: draft.hash
                                          for group, draft in sorted(race.drafts.items())})
                    if not race.failed_groups:
                        emit_progress({"type": "spec_step_end", "phase": "draft",
                                       "spec_step": "drafts"})
    if race is None:
        emit_progress({"type": "spec_step_start", "phase": "draft", "spec_step": "drafts",
                       "message": "生成 A/B 两组方案草案"})
        say("生成 A/B 两组方案草案")
        race = run_race(snapshot, max_attempts=2, agent=draft_agent,
                        features=feature_payload, directory=target, notify=draft_notify)
        save_race(race, target)
        failure = _record_group_failure(target, run_id, race)
        if failure is not None:
            raise failure
        if not reuse_drafts:
            append_replay(target, "draft", "draft_created", f"{len(race.drafts)} 组草案已生成",
                          drafts=[{**draft.to_json(), "attempts": race.groups[group].attempts}
                                  for group, draft in sorted(race.drafts.items())],
                          tradeoffs=build_tradeoffs(snapshot, race.drafts),
                          features=feature_payload)
            say("两组草案：" + " ｜ ".join(
                f"{group} {draft.commit_days} 天"
                for group, draft in sorted(race.drafts.items())))
        emit_progress({"type": "spec_step_end", "phase": "draft", "spec_step": "drafts"})

    failure = _record_group_failure(target, run_id, race) if race is not None else None
    if failure is not None:
        raise failure

    if race is not None and draft_agent is not None:
        from .drafts import (GROUPS, _repair_draft_design, design_contract_problems,
                             group_context, validate_draft)

        repaired = False
        for group, draft in sorted(race.drafts.items()):
            if not design_contract_problems(draft, snapshot):
                continue
            view = group_context(snapshot, GROUPS[group], features=feature_payload)
            try:
                _repair_draft_design(draft, snapshot, draft_agent, view, group, feature_payload)
                validate_draft(draft, snapshot)
            except ContractError as repair_error:
                race.groups[group].state = "failed"
                race.groups[group].error = {
                    "code": repair_error.code, "message": repair_error.message,
                    "path": repair_error.path, "detail": deepcopy(repair_error.detail or {}),
                }
                continue
            state = race.groups[group]
            state.state = "done"
            state.error = None
            state.draft_hash = draft.hash
            repaired = True
        if repaired:
            save_race(race, target)
            failure = _record_group_failure(target, run_id, race)
            if failure is not None:
                raise failure

    if reuse_drafts and (target / "review.json").is_file():
        try:
            candidate = read_json(target / "review.json")
        except (OSError, ValueError, TypeError):
            candidate = None
        if isinstance(candidate, dict) and not reviews_binding_problems(
                candidate, race, snapshot):
            reviews = candidate
    if reviews is None:
        emit_progress({"type": "spec_step_start", "phase": "review", "spec_step": "review",
                       "message": "评审 A/B 草案并整合推荐基线"})
        say("评审 A/B 草案并整合推荐基线")
        reviews = review_all(snapshot, race.drafts)
        append_replay(target, "review", "review_completed", "多角色评审已完成", reviews=reviews)
        emit_progress({"type": "spec_step_end", "phase": "review", "spec_step": "review"})
        write_json(target / "review.json", reviews)
        if on_checkpoint:
            on_checkpoint("req_drafts_ready", "草案评审完成")

    emit_progress({"type": "spec_step_start", "phase": "spec", "spec_step": "spec",
                   "message": "转换并生成设计规格"})
    say("转换并生成设计规格")
    if feedback:
        from .feedback import apply_spec_feedback
        spec = apply_spec_feedback(target, snapshot, race.drafts, reviews, feature_payload,
                                   claim_refs, feedback)
    else:
        spec = build_spec(snapshot, race.drafts, reviews, features=feature_payload,
                          claim_refs=claim_refs)
        if all_change_traces and (target / "spec.json").is_file():
            from .feedback import next_version

            previous_spec = load_spec(target)
            spec.version = next_version(target, "spec", previous_spec.version)
            spec.created_at = now_iso()
            spec.status, spec.review, spec.escalation = "draft", None, None
            spec.revisions = [*(previous_spec.revisions or []), *[{
                "id": row.get("id"), "version": spec.version, "action": "change_request",
                "actor": row.get("actor"), "reason": row.get("reason"), "at": now_iso(),
                "changed_fields": row.get("changed_fields") or [],
                "source_run_id": run_id,
                "before": {"version": previous_spec.version, "hash": previous_spec.hash},
                "after": {"version": spec.version, "hash": spec.hash},
            } for row in all_change_traces]]
        elif all_change_traces:
            spec.revisions = [*(spec.revisions or []), *[{
                "id": row.get("id"), "version": spec.version, "action": "change_request",
                "actor": row.get("actor"), "reason": row.get("reason"), "at": now_iso(),
                "changed_fields": row.get("changed_fields") or [],
                "source_run_id": run_id,
                "after": {"version": spec.version, "hash": spec.hash},
            } for row in all_change_traces]]
    if discussion is not None and discussion.report.get("direct_spec_handoff"):
        covered = covered_discussion_ids(board)
        for row in board.open_questions + board.unresolved_blocking():
            if (not is_blocking(row) or row.get("resolution") or row.get("duplicate_of")
                    or row.get("gate_children") or row["id"] in covered):
                continue
            spec.open_items.append({
                "id": f"OPEN-{len(spec.open_items) + 1:02d}",
                "question": f"讨论未决（{row['id']}）：{row['text']}",
                "impact": [], "blocking": True, "candidates": [],
                "origin": "discussion", "resolution": None,
            })
        if spec.blocking_open_items:
            spec.status = "blocked"
    if recovered_from is not None and (target / "spec.json").is_file():
        try:
            previous_spec = load_spec(target)
        except (ContractError, OSError, ValueError, TypeError):
            previous_spec = None
        if previous_spec is not None and int(spec.version) <= int(previous_spec.version):
            from .feedback import next_version

            spec.version = next_version(target, "spec", previous_spec.version)
            spec.created_at = now_iso()
            spec.status, spec.review, spec.escalation = "draft", None, None
            spec.revisions = [*(previous_spec.revisions or []), {
                "id": f"DERIVE-{spec.version:02d}", "version": spec.version,
                "action": "acceptance_normalization_rederive",
                "actor": "system",
                "reason": "快照验收归一化/协议派生后重新评审并生成规格",
                "at": now_iso(),
                "changed_fields": ["snapshot_ref", "acceptance", "design_contract"],
                "source_run_id": run_id,
                "before": {"version": previous_spec.version, "hash": previous_spec.hash},
                "after": {"version": spec.version, "hash": spec.hash},
            }]
    save_spec(spec, target)
    if feedback or all_change_traces:
        save_revisions(spec, target)
    say(f"评审整合：以 {spec.base_draft} 为基线，{len(spec.decisions)} 条决策、"
        f"{len(spec.modules)} 个模块")
    emit_progress({"type": "spec_step_end", "phase": "spec", "spec_step": "spec"})

    emit_progress({"type": "spec_step_start", "phase": "spec", "spec_step": "audit",
                   "message": "执行规格自审查与门禁检查"})
    say("执行规格自审查与门禁检查")
    audit = audit_spec(spec, snapshot)
    audit["spec_version"] = spec.version
    save_audit(audit, target, spec.version)
    export_spec(spec, snapshot, target)
    audits = [audit]
    say(f"自审查 v{spec.version}：" +
        ("通过" if audit["passed"] else f"{audit['counts']['blocking']} 条阻断"))

    def semantic_review_candidates(spec: Any, snapshot: Any, audit: dict[str, Any],
                                   agent_obj: Any) -> dict[str, Any]:
        """对审计中的自然语言候选冲突调用现有角色定向复核，不直接由关键词定论。"""
        candidate_issues = [
            row for row in audit.get("issues") or []
            if row.get("review_required")
            and row.get("type") in {"CONSTRAINT_VIOLATION", "CONSTRAINT_UNCERTAIN"}
            and not row.get("semantic_verdict")]
        if not candidate_issues:
            return {"status": "none", "calls": 0}
        decision_by_id = {row["id"]: row for row in spec.decisions}
        candidates = []
        for issue in candidate_issues:
            evidence = issue.get("evidence") or {}
            decision_id = str(evidence.get("decision_id") or "")
            decision = decision_by_id.get(decision_id) or {}
            target_ref = evidence.get("target_ref") or decision_id or ",".join(issue.get("requirement_ids") or [])
            candidates.append({
                "id": issue["id"],
                "constraint": str(evidence.get("constraint") or issue.get("message") or ""),
                "target_ref": target_ref,
                "candidate_text": str(evidence.get("candidate") or decision.get("choice") or ""),
                "evidence": str(evidence.get("snippet") or ""),
                "assessment": str(issue.get("type") or ""),
                "suggested_target": target_ref,
            })
        semantic_agent = agent_obj or MockAgent()
        verdicts: dict[str, list[dict[str, Any]]] = {}
        calls = 0
        errors: list[str] = []
        context_base = {
            "idea": raw_text, "review_task": "constraint_candidates",
            "constraint_candidates": candidates,
            "requirements": frozen_context if isinstance(frozen_context, dict) else {},
            "spec_decisions": [{"id": row.get("id"), "choice": row.get("choice"),
                                "requirement_ids": row.get("requirement_ids")}
                               for row in spec.decisions],
            "previous_results": [],
        }
        for role_id in ("ba", "tech"):
            role = role_card(role_id)
            for attempt in range(2):
                context = deepcopy(context_base)
                if attempt:
                    context["repair_error"] = (
                        "上次输出格式不合格或缺少候选 ID；请逐条返回 candidate_id、"
                        "verdict、evidence 与 suggested_target。")
                try:
                    raw = semantic_agent.respond("critique", role, context)
                    calls += 1
                    checks = normalize_constraint_review_output(
                        raw, role_id=role_id, context=context)["checks"]
                except ContractError as error:
                    if error.code in CLI_NON_RETRYABLE_ERRORS:
                        errors.append(f"{role_id}:{error.code}:{error.message}")
                        break
                    errors.append(f"{role_id}:{error.code}:{error.message}")
                    continue
                except Exception as error:  # noqa: BLE001
                    errors.append(f"{role_id}:{type(error).__name__}:{error}")
                    continue
                for check in checks:
                    verdicts.setdefault(check["candidate_id"], []).append(
                        {**check, "role": role_id})
                returned = {check["candidate_id"] for check in checks}
                if all(row["id"] in returned for row in candidate_issues):
                    break
        for issue in candidate_issues:
            reviews = verdicts.get(issue["id"], [])
            conflict = next((row for row in reviews if row["verdict"] == "conflict"), None)
            consistent = next((row for row in reviews if row["verdict"] == "consistent"), None)
            uncertain = next((row for row in reviews if row["verdict"] == "uncertain"), None)
            if conflict:
                issue["semantic_verdict"] = "conflict"
                issue["severity"] = "blocking"
                issue["blocking"] = True
                issue["semantic_reviews"] = reviews
                issue["review_required"] = False
            elif consistent and not conflict:
                issue["semantic_verdict"] = "consistent"
                issue["semantic_reviews"] = reviews
                issue["resolution"] = {
                    "verified_by": consistent.get("role"),
                    "note": "定向复核一致：" + consistent.get("evidence", ""),
                    "suggested_target": consistent.get("suggested_target", ""),
                }
            elif uncertain or not reviews:
                issue["semantic_verdict"] = "uncertain"
                issue["semantic_reviews"] = reviews
                issue["review_required"] = True
                note = (uncertain or {}).get("evidence") if uncertain else (
                    "；".join(errors[:2]) or "复核未返回有效结论")
                issue["resolution"] = {
                    "verified_by": "targeted_review",
                    "note": "无法确定：" + str(note or ""),
                }
        kept = [row for row in audit["issues"]
                if row.get("semantic_verdict") != "consistent"]
        audit["issues"] = kept
        counts = {"blocking": 0, "major": 0, "minor": 0}
        for row in kept:
            counts[row.get("severity", "major")] = counts.get(row.get("severity", "major"), 0) + 1
        counts["total"] = len(kept)
        audit["counts"] = counts
        audit["passed"] = counts["blocking"] == 0 and not any(
            row.get("type") == "CONSTRAINT_UNCERTAIN"
            and row.get("semantic_verdict") != "consistent" for row in kept)
        audit["semantic_reviews"] = [
            {"issue_id": row["id"], "verdict": row.get("semantic_verdict"),
             "reviews": row.get("semantic_reviews") or []}
            for row in audit["issues"] + candidate_issues
            if row.get("semantic_verdict")
        ]
        return {"status": "reviewed", "calls": calls, "errors": errors[-4:],
                "verdicts": {row["id"]: row.get("semantic_verdict")
                             for row in candidate_issues}}

    frozen_context = {
        "requirements": [{"id": row["id"], "text": row["text"],
                          "acceptance": row.get("acceptance") or []}
                         for row in snapshot.requirements],
        "constraints": list(snapshot.constraints),
        "selected_design_decisions": list(spec.decisions),
        "frozen_acceptance": list(spec.acceptance),
        "delivery_contract": spec.delivery_contract,
        "design_contract": spec.design_contract,
    }
    repair_log: list[dict[str, Any]] = []
    semantic = semantic_review_candidates(spec, snapshot, audit, agent)
    if semantic["status"] == "reviewed":
        repair_log.append({"round": 0, "what": "semantic_review",
                           "classification": "review_required",
                           "calls": semantic["calls"],
                           "errors": semantic.get("errors") or [],
                           "verdicts": semantic.get("verdicts") or {},
                           "reused": ["snapshot", "drafts", "reviews"]})
        save_audit(audit, target, spec.version)
    if not audit["passed"] and feedback and feedback["impact"]["stage"] == "spec":
        repair_log.append({"round": 0, "status": "stopped",
                           "reason": "定向建议需要保留其他规格内容，请按审查问题另提修订"})
    elif not audit["passed"]:
        seen_fingerprints: set[tuple] = set()
        for repair_round in range(1, 4):
            if audit["passed"]:
                break
            relevant = [row for row in audit["issues"]
                        if row.get("severity") == "blocking"
                        or row.get("type") == "CONSTRAINT_UNCERTAIN"]
            fingerprint = tuple(sorted((row["id"], row["type"], row["message"])
                                       for row in relevant))
            if fingerprint in seen_fingerprints:
                repair_log.append({"round": repair_round, "status": "no_progress"})
                break
            seen_fingerprints.add(fingerprint)
            classification = sorted({classify_audit_issue(row) for row in relevant})
            try:
                repaired = auto_repair_spec(spec, snapshot, audit)
            except ContractError as error:
                if error.code != "NO_AUTO_FIX":
                    raise
                repaired = None
            if repaired is None:
                design_tasks = design_tasks_from_audit(audit)
                acceptance_issues = [
                    row.get("id") for row in audit.get("issues") or []
                    if row.get("type") in ACCEPTANCE_AUDIT_TYPES
                    and (row.get("severity") == "blocking" or row.get("blocking"))
                ]
                if design_tasks:
                    write_json(target / "design_repair_tasks.json", design_tasks)
                repair_log.append({
                    "round": repair_round, "status": "stopped",
                    "classification": classification,
                    "reason": "存在无法安全自动修复的阻断问题，保留有效上游并记录定向恢复任务",
                    "design_repair_tasks": design_tasks,
                    "acceptance_issues": acceptance_issues,
                    "valid_upstream": ["discussion", "snapshot", "features", "drafts", "review"],
                })
                break
            revised, record, kind = repaired
            problems = upstream_compliance_problems(revised, snapshot, before=spec)
            if problems:
                repair_log.append({
                    "round": repair_round, "classification": kind,
                    "status": "rejected", "revision_id": record.get("id"),
                    "problems": problems,
                })
                break
            save_spec(revised, target)
            save_revisions(revised, target)
            audit = audit_spec(revised, snapshot)
            audit["spec_version"] = revised.version
            save_audit(audit, target, revised.version)
            export_spec(revised, snapshot, target)
            spec = revised
            audits.append(audit)
            repair_log.append({
                "round": repair_round, "classification": kind,
                "status": "applied", "revision_id": record.get("id"),
                "what": kind,
                "why": record.get("issue_ids") or [],
                "reused": ["snapshot", "drafts", "reviews"],
                "resolved": record["recheck"].get("resolved", []),
                "remaining": [row["type"] for row in audit["issues"]
                              if row.get("severity") == "blocking"
                              or row.get("type") == "CONSTRAINT_UNCERTAIN"],
            })
            say(f"自动修订 {record['id']}（{kind}）：承诺 {record['before']['commit_days']} → "
                f"{record['after']['commit_days']} 天")
            if kind == "schedule_conflict":
                # 工期裁剪一次后仍超出期限时转人工取舍，不继续压低范围。
                break

    spec = finalize_review(spec, snapshot, audit, run_id)
    question = spec.escalation
    saved = save_reviewed_spec(spec, snapshot, target)
    verified_export = verify_export(target, spec.version)
    append_replay(target, "spec", "spec_export_verified",
                  f"规格 v{spec.version} 导出与交接校验通过",
                  version=spec.version, hash=spec.hash,
                  handoff_global_sha256=verified_export.get("handoff_global_sha256"),
                  handoff_modules_sha256=verified_export.get("handoff_modules_sha256"))
    if question:
        say(f"人工问题 {question['id']}：{question['question']}")

    prd_path = target / "prd.md"
    prd_markdown = prd_path.read_text(encoding="utf-8") if snapshot.status == "confirmed" else None
    files = {
        "json": f"spec.v{spec.version}.json",
        "markdown": f"spec.v{spec.version}.md",
        "question": "human_question.json" if question else "",
        "manifest": "manifest.json",
        "prd": "prd.md" if prd_markdown else "",
        "proposal": "proposal.md" if proposal_markdown else "",
    }
    markdown = saved["markdown_text"]
    log = target / "ai_calls.jsonl"
    ai_calls = unique_call_count(log)
    payload = _payload(run_id, snapshot, race, reviews, spec, audits, question, files,
                       markdown, case_name, ai_calls=ai_calls, board=board,
                       discussion=discussion, prd_markdown=prd_markdown)
    payload["repair_log"] = repair_log
    write_json(target / "repair_log.json", {"rounds": repair_log})
    audit_status = ("" if spec.status == "confirmed" else
                    ("awaiting_confirmation" if spec.status == "awaiting_human"
                     else audit_stop_status(audit)))
    design_tasks = design_tasks_from_audit(audit)
    if design_tasks:
        write_json(target / "design_repair_tasks.json", design_tasks)
    write_json(target / "flow.json", {
        "run_id": run_id, "flow": "spec", "case": case_name,
        "status": spec.status,
        "stop_reason": ("" if spec.status == "confirmed" else
                        ("awaiting_approval" if spec.status == "awaiting_human"
                         else audit_status)),
        "stop_status": audit_status,
        "failure_class": audit_status,
        "failed_stage": "" if spec.status == "confirmed" else (
            "human_confirmation" if spec.status == "awaiting_human" else "audit"),
        "next_action": ("" if spec.status == "confirmed"
                        else NEXT_ACTIONS.get(audit_status, "")),
        "valid_upstream": (["discussion", "snapshot", "features", "drafts", "review"]
                           if snapshot.status == "confirmed" else []),
        "design_repair_tasks": design_tasks,
        "ai_calls": ai_calls, "spec": {"id": spec.spec_id, "version": spec.version,
                                        "hash": spec.hash},
        "question": question["id"] if question else None,
        "repair_log": repair_log,
        "artifacts": {key: files[key] for key in ("prd", "proposal") if files[key]},
        "files": [name for name in files.values() if name],
        "prd": prd_ref(snapshot) if prd_markdown else None,
        "created_at": now_iso(),
        **({"feedback": {"id": feedback["id"], "source_run_id": feedback["run_id"],
                         "stage": feedback["impact"]["stage"]}} if feedback else {}),
    })

    extras: dict[str, Any] = {"race.json": race.to_json(), "review.json": reviews,
                              "flow.json": read_json(target / "flow.json"),
                              "repair_log.json": read_json(target / "repair_log.json")}
    for handoff_name in ("handoff.global.json", "handoff.modules.json"):
        if (target / handoff_name).is_file():
            extras[handoff_name] = read_json(target / handoff_name)
    acceptance_merges = ((snapshot.product or {}).get("acceptance_merges")
                         if isinstance(snapshot.product, dict) else None) or []
    extras["acceptance_merges.json"] = {
        "snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                         "version": snapshot.version, "hash": snapshot.hash},
        "merges": acceptance_merges,
    }
    for row in audits:
        name = f"audit.v{row['spec_version']}.json"
        if (target / name).exists():
            extras[name] = read_json(target / name)
    if (target / "revisions.json").exists():
        extras["revisions.json"] = read_json(target / "revisions.json")
        extras[f"revision.v{spec.version}.json"] = read_json(
            target / f"revision.v{spec.version}.json")
    if question:
        extras["human_question.json"] = question
        extras[f"human_question.v{spec.version}.json"] = question
    texts = {files["markdown"]: markdown, "spec.md": markdown}
    if proposal_markdown:
        texts["proposal.md"] = proposal_markdown
    if prd_markdown:
        texts["prd.md"] = prd_markdown
        if snapshot.status == "confirmed":
            texts[f"prd.v{snapshot.version}.md"] = prd_markdown
    deliver(target, snapshot, race.drafts, extras=extras, texts=texts)
    record_spec(target, "spec_generated")
    if on_checkpoint:
        on_checkpoint("req_spec_ready", f"规格已生成 v{spec.version}")
    emit_progress({"type": "spec_step_end", "phase": "spec", "spec_step": "audit"})
    emit_progress({"type": "spec_step_start", "phase": "done", "spec_step": "done"})
    emit_progress({"type": "spec_step_end", "phase": "done", "spec_step": "done"})

    say(f"导出 {files['markdown']} ｜ 状态 {spec.status}")
    return SpecFlowResult(run_id=run_id, out_dir=target, snapshot=snapshot, race=race,
                          reviews=reviews, spec=spec, audits=audits,
                          question=question, files=files, payload=payload)



DISCUSSION_STAGES = (
    ("clarify", "需求澄清"), ("diverge", "独立发散"), ("baseline", "需求初稿"),
    ("critique", "审查需求稿"), ("respond", "修订与复核"), ("gate", "门禁与发布"),
)


def _discussion_payload(board: Any, discussion: Any) -> dict[str, Any] | None:
    if board is None:
        return None
    events = list(getattr(getattr(discussion, "events", None), "events", []) or [])
    seen = {row.get("stage") for row in events if row.get("stage")}
    role_rows = []
    for role in DISCUSSION_ROLES:
        claims = [row for row in board.claims if row.get("role") == role.id]
        objections = [row for row in board.objections if row.get("role") == role.id]
        stance = board.stances.get(role.id, {})
        role_rows.append({
            "id": role.id, "name": role.name, "focus": role.focus,
            "claims": len(claims), "objections": len(objections),
            "stances": len(stance), "participated": bool(claims),
        })
    baseline_obj = getattr(board, "baseline", None)
    published = bool(
        (isinstance(baseline_obj, dict)
         and (baseline_obj.get("status") == "published" or baseline_obj.get("published_at")))
        or board.consensus_state() == "consensus")

    def stage_done(key: str) -> bool:
        if published or key in seen:
            return True
        if key == "baseline":
            return bool(baseline_obj)
        if key == "critique":
            return bool(getattr(board, "reviews", None))
        if key == "respond":
            return bool(baseline_obj or getattr(board, "issues", None))
        return False

    return {
        "stage": board.stage,
        "round": board.round,
        "baseline": getattr(board, "baseline", None),
        "stages": [{"key": key, "label": label, "done": stage_done(key)}
                   for key, label in DISCUSSION_STAGES],
        "roles": role_rows,
        "claims": board.claims,
        "assumptions": board.assumptions,
        "objections": board.objections,
        "responses": getattr(board, "responses", []),
        "options": board.options,
        "stances": board.stances,
        "decisions": board.decisions,
        "open_questions": board.open_questions,
        "reviews": (getattr(board, "reviews", None)
                    or (baseline_obj.get("reviews") if isinstance(baseline_obj, dict) else None)
                    or []),
        "issues": (baseline_obj.get("issues") if isinstance(baseline_obj, dict) else None) or [],
        "revisions": (baseline_obj.get("revisions") if isinstance(baseline_obj, dict) else None) or [],
        "divergence": board.divergence,
        "key_opinions": key_opinions(board),
        "termination": board.termination,
        "consensus": {"state": board.consensus_state(),
                      "label": CONSENSUS_LABEL.get(board.consensus_state(),
                                                   board.consensus_state()),
                      "reason": board.consensus_reason()},
        "events": events,
    }

def _waiting_payload(run_id: str, target: Path, board: Any, discussion: Any,
                     case_name: str | None, raw_text: str,
                     constraints: list[str] | None = None) -> dict[str, Any]:
    report = getattr(discussion, "report", None) or {}
    disc = _discussion_payload(board, discussion) or {}
    human_inputs: list[dict[str, Any]] = []
    queue_path = target / "change_requests.json"
    if queue_path.is_file():
        try:
            data = read_json(queue_path)
            rows = data.get("requests") if isinstance(data, dict) else data
            if isinstance(rows, list):
                human_inputs = sorted(
                    [row for row in rows if isinstance(row, dict)],
                    key=lambda row: (int(row.get("sequence") or 0),
                                     str(row.get("created_at") or "")))
        except (OSError, ValueError, TypeError):
            human_inputs = []
    disc["human_inputs"] = human_inputs
    baseline = board.baseline if isinstance(getattr(board, "baseline", None), dict) else {}
    proposal = target / "proposal.md"
    message = "修改预览已生成，请确认、补充或撤回。"
    return {
        "flow": "spec",
        "run_id": run_id,
        "case": case_name,
        "title": (raw_text or "")[:60],
        "status": "awaiting_human",
        "status_label": "等待人工确认",
        "awaiting_human_input": True,
        "waiting_type": "change_preview",
        "waiting_message": message,
        "stop_reason": "awaiting_human_input",
        "snapshot": None,
        "spec": None,
        "drafts": [],
        "reviews": {},
        "audits": [],
        "question": None,
        "files": {},
        "ai_calls": 0,
        "board": board.snapshot() if hasattr(board, "snapshot") else {},
        "discussion": disc,
        "baseline": baseline,
        "gate": report.get("gate") or baseline.get("gate") or {},
        "counts": report.get("counts") or {},
        "support": report.get("support") or [],
        "termination": report.get("termination") or {},
        "consensus": (board.snapshot().get("consensus") if hasattr(board, "snapshot") else {}),
        "warnings": report.get("warnings") or [],
        "constraints": list(constraints or getattr(board, "constraints", []) or []),
        "idea": getattr(board, "idea", raw_text),
        "human_inputs": human_inputs,
        "proposal_path": str(proposal),
    }


def _snapshot_waiting_payload(run_id: str, target: Path, snapshot: Any,
                              feature_payload: Any, board: Any, discussion: Any,
                              case_name: str | None, raw_text: str,
                              constraints: list[str] | None = None, *,
                              ai_calls: int = 0,
                              files: dict[str, str] | None = None,
                              prd_preview_markdown: str = "") -> dict[str, Any]:
    items = [{
        "id": item["id"], "type": item["type"],
        "label": {"requirement": "明确要求", "constraint": "约束", "open": "待澄清"}[item["type"]],
        "text": item["text"], "priority": item["priority"],
        "source": item["source"],
    } for item in snapshot.items]
    prd_path = target / "prd.md"
    prd_markdown = prd_path.read_text(encoding="utf-8") if prd_path.is_file() else ""
    baseline_obj = getattr(board, "baseline", None) if board is not None else None
    return {
        "flow": "spec",
        "run_id": run_id,
        "case": case_name,
        "title": _title(snapshot),
        "status": "awaiting_human",
        "status_label": "待确认需求快照",
        "awaiting_human_input": True,
        "waiting_type": "snapshot_confirmation",
        "waiting_message": "需求快照已生成，请确认后继续生成方案与规格。",
        "stop_reason": "awaiting_snapshot_confirmation",
        "snapshot": {"id": snapshot.snapshot_id, "version": snapshot.version,
                     "hash": snapshot.hash, "status": snapshot.status,
                     "confirmed_by": snapshot.confirmed_by,
                     "confirmed_at": snapshot.confirmed_at,
                     "counts": snapshot.counts(), "items": items},
        "features": feature_payload,
        "drafts": [],
        "tradeoffs": None,
        "reviews": {},
        "spec": None,
        "audits": [],
        "revisions": [],
        "question": None,
        "discussion": _discussion_payload(board, discussion),
        "baseline": baseline_obj,
        "gate": (baseline_obj or {}).get("gate") if isinstance(baseline_obj, dict) else None,
        "files": files or {},
        "markdown": "",
        "html": "",
        "prd": ({"markdown": prd_markdown, "html": render_markdown(prd_markdown)}
                if prd_markdown else None),
        "prd_preview": ({"markdown": prd_preview_markdown,
                         "html": render_markdown(prd_preview_markdown)}
                        if prd_preview_markdown else None),
        "prd_preview_markdown": prd_preview_markdown,
        "ai_calls": ai_calls,
        "constraints": list(constraints or getattr(board, "constraints", []) or []),
        "idea": getattr(board, "idea", raw_text),
    }


def _payload(run_id: str, snapshot: Any, race: Any, reviews: dict[str, Any], spec: Any,
             audits: list[dict[str, Any]], question: dict[str, Any] | None,
             files: dict[str, str], markdown: str,
             case_name: str | None, *, ai_calls: int = 0,
             board: Any | None = None, discussion: Any | None = None,
             prd_markdown: str | None = None) -> dict[str, Any]:
    items = [{
        "id": item["id"], "type": item["type"],
        "label": {"requirement": "明确要求", "constraint": "约束", "open": "待澄清"}[item["type"]],
        "text": item["text"], "priority": item["priority"],
        "source": item["source"],
    } for item in snapshot.items]

    drafts = []
    for group in sorted(race.drafts):
        draft = race.drafts[group]
        drafts.append({
            "draft_id": draft.draft_id,
            "group": draft.group,
            "group_name": draft.group_name,
            "objective": draft.objective,
            "summary": draft.summary,
            "commit_days": draft.commit_days,
            "hash": draft.hash,
            "declined": draft.declined,
            "decisions": draft.decisions,
            "claims": draft.claims,
            "constraints_checked": draft.constraints_checked,
            "attempts": race.groups[group].attempts,
        })

    tradeoffs = build_tradeoffs(snapshot, race.drafts)
    review_rows = {key: {
        "scores": value["scores"], "weighted": value["weighted"],
        "criteria": value["criteria"], "disagreements": value["disagreements"],
        "open_items": value["open_items"], "summary": value["summary"],
    } for key, value in reviews["drafts"].items()}

    return {
        "flow": "spec",
        "run_id": run_id,
        "case": case_name,
        "title": _title(snapshot),
        "status": spec.status,
        "ai_calls": ai_calls,
        "status_label": {"draft": "草稿", "awaiting_human": "待人工决策",
                         "confirmed": "审查通过", "blocked": "有阻断"}.get(spec.status, spec.status),
        "snapshot": {"id": snapshot.snapshot_id, "version": snapshot.version,
                     "hash": snapshot.hash, "counts": snapshot.counts(), "items": items},
        "drafts": drafts,
        "tradeoffs": tradeoffs,
        "reviews": {"drafts": review_rows, "verdict": reviews["verdict"],
                    "ranking": reviews["ranking"]},
        "spec": {
            "id": spec.spec_id, "version": spec.version, "hash": spec.hash,
            "status": spec.status,
        "ai_calls": ai_calls, "base_draft": spec.base_draft,
            "architecture": spec.architecture,
            "decisions": spec.decisions, "modules": spec.modules,
            "mapping": spec.mapping, "acceptance": spec.acceptance,
            "open_items": spec.open_items, "not_adopted": spec.not_adopted,
            "non_goals": spec.non_goals, "effort": spec.effort,
        },
        "audits": audits,
        "revisions": spec.revisions,
        "question": question,
        "discussion": _discussion_payload(board, discussion),
        "baseline": getattr(board, "baseline", None) if board is not None else None,
        "gate": (getattr(board, "baseline", None) or {}).get("gate") if board is not None else None,
        "files": files,
        "markdown": markdown,
        "html": render_markdown(markdown),
        "prd": ({
            "markdown": prd_markdown,
            "html": render_markdown(prd_markdown),
        } if prd_markdown else None),
    }


def _title(snapshot: Any) -> str:
    for line in snapshot.raw_text.splitlines():
        text = line.strip().lstrip("#").strip()
        if text and len(text) > 3:
            return text[:40]
    return "设计规格"
