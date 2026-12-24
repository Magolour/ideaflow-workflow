"""从最终门检查点恢复，不重跑已完成阶段。"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from .agents import CLI_NON_RETRYABLE_ERRORS, Agent, MockAgent
from .blackboard import Blackboard, EventLog
from .convergence import (consensus_from, divergence_map, evaluate_termination,
                          key_opinions, option_support)
from .contracts import ContractError, has_confirmed_answer
from .gate_ledger import GateLedger
from .human_gate import (_review_evidence, apply_gate_answers, gate_cover_from_answers,
                         gate_failure_message, prepare_human_gate)
from .pipeline import (AnswerGate, RunResult, _pending_items, _technical_errors,
                       load_initial_batch_state, recover_incomplete_draft_batches,
                       require_resolved_blockers, resolve_coverage_todos,
                       role_error_detail, role_repair_context, save_checkpoint)
from .proposal import render_proposal
from .req_checkpoints import _fs_path
from .snapshot import reconcile_discussion_answers
from .triage import triage_questions
from .question_gate import audit_human_gate
from .call_ledger import call_log_paths, reconcile_call_ledger
from .storage import now_iso

_PROVIDER_NONRETRYABLE = set(CLI_NON_RETRYABLE_ERRORS)


def _resume_with_baseline(target: Path, data: dict[str, Any], board: Blackboard,
                          events: EventLog, *, agent: Agent,
                          progress: Callable[[str], None] | None = None,
                          on_progress_event: Callable[[dict[str, Any]], None] | None = None,
                          change_request_root: Path | None = None,
                          max_rounds: int | None = None) -> RunResult:
    """恢复路径继续未完成的基线审查/修订/复核，并同样经过发布门禁。"""
    import hashlib
    from .baseline import (Baseline, POLICY_TEXT, REVIEW_PROTOCOL_VERSION,
                           allowed_references,
                           is_valid_acceptance, requirement_draft_missing_fields,
                           requirement_is_batch_origin,
                           normalize_constraint_review_output,
                           normalize_diagnosis_output, normalize_review_output,
                           normalize_revision_output_partial,
                           normalize_verify_output, reusable_issue_revision_candidate,
                           store_issue_revision_candidate)
    from .roles import ALL_ROLES, DISCUSSION_ROLES, SYNTHESIZER, role_card, role_doc_versions

    say = progress or (lambda message: None)
    baseline = Baseline.from_json(board.baseline)
    if max_rounds is not None:
        current_limit = int(baseline.budget.get("limit") or 6)
        wanted_limit = int(max_rounds)
        if wanted_limit > current_limit:
            baseline.budget["limit"] = wanted_limit
            baseline.budget["round_limit_extended"] = {
                "from": current_limit, "to": wanted_limit, "at": now_iso()}
            data["max_rounds"] = wanted_limit
    feedback_scope = baseline.budget.get("human_feedback_scope") or {}
    completed_substages = set() if feedback_scope else {
        row["stage"] for row in events.events if row.get("stage") and row["stage"] != "gate"}

    def publish_discussion() -> None:
        if on_progress_event is not None:
            feed = board.discussion_feed(events, completed_substages)
            if feedback_scope:
                feed.update(reviews=deepcopy(baseline.reviews), issues=deepcopy(baseline.issues),
                            revisions=deepcopy(baseline.revisions))
            on_progress_event({"type": "discussion_updated", "discussion": feed})

    def emit(event: dict[str, Any]) -> None:
        if on_progress_event is not None:
            on_progress_event(event)
            if event.get("type") == "substage_end":
                completed_substages.add(event["substage"])
                publish_discussion()
            elif feedback_scope:
                if event.get("type") == "substage_start":
                    completed_substages.discard(event["substage"])
                elif event.get("type") == "role_done":
                    publish_discussion()

    baseline.role_docs = role_doc_versions(
        [*[role.id for role in DISCUSSION_ROLES], SYNTHESIZER.id])
    if baseline.stop_reason == "initial_draft_invalid" and not baseline.requirements:
        from .pipeline import recover_initial_draft_with_contract_patch
        old_budget = deepcopy(baseline.budget or {})
        old_version = baseline.version
        candidate = recover_initial_draft_with_contract_patch(
            baseline, agent, idea=board.idea,
            constraints=list(board.constraints), say=say, target=target)
        candidate.budget = old_budget
        candidate.budget.pop("failure_reason", None)
        candidate.budget["recovered_initial_draft_from_version"] = old_version
        candidate.budget["initial_draft_recovery_attempts"] = deepcopy(
            baseline.budget.get("initial_draft_recovery_attempts") or [])
        baseline = candidate
        baseline.status = "draft"
        baseline.stop_reason = ""
        baseline.gate = None
        board.baseline = baseline.to_json()
        recovery_attempts = list(old_budget.get("initial_draft_attempts") or []) + [
            row for row in baseline.budget.get("initial_draft_recovery_attempts") or []]
        for path in (target / "initial_draft_attempts.json",
                     target.parent / "initial_draft_attempts.json"):
            if path.is_file():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    attempts = list(existing.get("attempts") or [])
                    attempts.extend(row for row in baseline.budget.get(
                        "initial_draft_recovery_attempts") or [])
                    path.write_text(json.dumps({"attempts": attempts},
                                               ensure_ascii=False, indent=2, default=str),
                                    encoding="utf-8")
                except (OSError, ValueError):
                    pass
                break
    baseline.role_docs = role_doc_versions(
        [*[role.id for role in DISCUSSION_ROLES], SYNTHESIZER.id])
    change_root = (change_request_root if change_request_root is not None else
                   (target.parent.parent if target.parent.name == "discussion"
                    else target.parent.parent if target.name == "discussion" else target))
    from .change_requests import (has_pending_change_requests,
                                  process_pending_change_requests)
    recovery: dict[str, Any] = {}
    if baseline.status != "published" or has_pending_change_requests(change_root):
        source_checkpoint = target / "checkpoint.json"
        archive_path = ""
        if Path(_fs_path(source_checkpoint)).is_file():
            original = Path(_fs_path(source_checkpoint)).read_bytes()
            digest = hashlib.sha256(original).hexdigest()[:12]
            archive_dir = target / "failed_checkpoints"
            archive_root = Path(_fs_path(archive_dir))
            archive_root.mkdir(parents=True, exist_ok=True)
            archived = archive_dir / (
                f"{source_checkpoint.stem}.v{baseline.version}.{digest}.json")
            archived_fs = Path(_fs_path(archived))
            if not archived_fs.exists():
                archived_fs.write_bytes(original)
            archive_path = str(archived.relative_to(target)).replace("\\", "/")
        rule_file = Path(__file__).with_name("baseline.py")
        rule_hash = (hashlib.sha256(rule_file.read_bytes()).hexdigest()
                     if rule_file.is_file() else "")
        old_gate = baseline.gate or {}
        recovery = {
            "source_checkpoint": str(source_checkpoint),
            "archived_failed_checkpoint": archive_path,
            "recovered_at": now_iso(),
            "old_version": baseline.version,
            "old_status": baseline.status,
            "old_stop_reason": baseline.stop_reason,
            "old_gate_passed": old_gate.get("passed"),
            "old_gate_version": old_gate.get("baseline_version"),
            "old_failed_checks": [
                row.get("key") for row in old_gate.get("checks") or []
                if not row.get("passed")],
            "rule_version": {"baseline_py_hash": rule_hash},
            "role_doc_versions": role_doc_versions(),
        }
        baseline.status = "draft"
        baseline.stop_reason = ""
        # 恢复是新的 attempt：保留首次开始时间、累计调用/耗时、失败次数和 exhausted；
        # 只有显式 extend_budget 才能追加上限，不能每次重试自动续期。
        baseline.budget["cumulative_active_seconds"] = max(
            float(baseline.budget.get("cumulative_active_seconds") or 0.0),
            float(baseline.budget.get("persisted_active_seconds") or 0.0))
        baseline.budget.setdefault("max_seconds", float(
            os.getenv("IDEAFLOW_DISCUSSION_MAX_SECONDS", "3600") or 3600))
        baseline.budget.setdefault("max_total_calls", int(
            os.getenv("IDEAFLOW_DISCUSSION_MAX_CALLS", "120") or 120))
        if not baseline.budget.get("limit"):
            baseline.budget["limit"] = int(
                os.getenv("IDEAFLOW_DISCUSSION_MAX_CYCLES", "6") or 6)
        baseline.budget.setdefault("total_calls", 0)
        baseline.budget.setdefault("review_rounds", 0)
        baseline.budget.setdefault("revision_calls", 0)
        baseline.budget.setdefault("verification_calls", 0)
        # 旧版本把本地重放/循环也算进 revision_calls；恢复时按真实模型调用对齐并保留旧值。
        actual_revision_calls = int(
            (baseline.budget.get("calls_by_stage") or {}).get("revise_draft") or 0)
        legacy_revision_calls = int(baseline.budget.get("revision_calls") or 0)
        if legacy_revision_calls != actual_revision_calls:
            baseline.budget.setdefault("legacy_counters", {})["revision_calls"] = legacy_revision_calls
            baseline.budget["revision_calls"] = actual_revision_calls
        baseline.begin_attempt(now=time.time(), reason="resume")
        if baseline.budget.get("exhausted"):
            baseline.stop_reason = "budget_exhausted"
        baseline.budget["recovery"] = recovery
        old_stop_reason = str(recovery.get("old_stop_reason") or "")
        reevaluated_issues: list[str] = []
        controlled_reviews: list[dict[str, Any]] = []
        rule_version = {"baseline_py_hash": rule_hash}
        for issue in baseline.issues:
            task = issue.get("controlled_review_task")
            resolution = issue.get("resolution")
            if (isinstance(task, dict) and task.get("status") == "pending"
                    and issue.get("status") == "resolved"
                    and isinstance(resolution, dict)
                    and str(resolution.get("verified_by") or "") != "rule_reevaluation"):
                task.update({
                    "status": "verified",
                    "verified_by": resolution.get("verified_by"),
                    "verified_at": resolution.get("at"),
                    "note": resolution.get("note", ""),
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                })
        # 旧版规则重新评估曾把角色提出的业务冲突按“验收文字可判定”自动关闭；
        # 保留原关闭记录，转成受控复核任务，按当前版本实际字段核对后再关闭。
        for issue in baseline.issues:
            resolution = issue.get("resolution")
            if not isinstance(resolution, dict):
                continue
            if str(resolution.get("verified_by") or "") != "rule_reevaluation":
                continue
            prior = deepcopy(resolution)
            issue.setdefault("resolution_history", []).append(prior)
            issue["legacy_rule_reevaluation"] = prior
            issue["resolution"] = None
            issue["closed_version"] = None
            issue["closed_hash"] = None
            latest = None
            for revision in baseline.revisions:
                if isinstance(revision, dict) and (
                        str(revision.get("issue_id") or "") == str(issue.get("id") or "")
                        or str(issue.get("id") or "") in {
                            str(item) for item in (revision.get("covered_issue_ids") or [])}):
                    latest = revision
            if not issue.get("revision_id") and latest is not None:
                issue["revision_id"] = latest.get("id")
            issue["status"] = "pending_verification" if issue.get("revision_id") else "open"
            task = {
                "task_id": f"controlled_review:{issue.get('id')}",
                "issue_id": issue.get("id"),
                "kind": "controlled_review",
                "reason": "旧版 rule_reevaluation 自动关闭的角色业务冲突需按当前字段受控复核",
                "status": "pending",
                "created_at": now_iso(),
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
            }
            issue["controlled_review_task"] = task
            controlled_reviews.append(task)
        if controlled_reviews:
            baseline.budget.setdefault("controlled_review_tasks", []).extend(controlled_reviews)

        def _is_system_acceptance_format_issue(issue: dict[str, Any]) -> bool:
            """仅系统结构检查生成的验收格式问题允许按验收检查器重评；角色业务冲突不在此列。"""
            if issue.get("system") is not True:
                return False
            if issue.get("field") != "acceptance" or issue.get("kind") != "acceptance":
                return False
            rid = str(issue.get("requirement_id") or "")
            if not rid.startswith("R-") or rid == "product":
                return False
            refs = [str(ref) for ref in (issue.get("target_refs") or []) if str(ref).strip()]
            if not refs or any(ref.split(".", 1)[0] != rid for ref in refs):
                return False
            return True

        for issue in baseline.issues:
            if issue.get("status") != "open":
                continue
            if not _is_system_acceptance_format_issue(issue):
                continue
            rid = str(issue.get("requirement_id") or "")
            req = next((row for row in baseline.requirements
                        if str(row.get("id") or "") == rid), None)
            if not isinstance(req, dict) or not req.get("acceptance"):
                continue
            if all(is_valid_acceptance(item) for item in req.get("acceptance") or []):
                issue["status"] = "resolved"
                issue["closed_version"] = baseline.version
                issue["closed_hash"] = baseline.hash
                issue["resolution"] = {
                    "verified_by": "rule_reevaluation",
                    "rule_version": rule_version,
                    "note": "系统验收格式检查按当前检查器重新评估：验收已具备可观察动作与预期，原格式误报关闭",
                    "at": now_iso(),
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                }
                reevaluated_issues.append(str(issue.get("id")))
        if reevaluated_issues:
            baseline.budget.setdefault("rule_reevaluations", []).append({
                "at": now_iso(), "rule_version": rule_version,
                "issue_ids": reevaluated_issues,
                "basis": "仅系统验收格式检查按当前验收检查器重评通过，角色业务冲突不自动关闭",
            })
        gate_for_recovery = baseline.evaluate_gate()
        if baseline.budget.get("exhausted") or baseline.budget_exceeded():
            recovery_task, recovery_reason = (
                "budget_exhausted", "累计调用或时间预算已耗尽，需显式追加预算后恢复")
            recovery_executable = False
        elif any(row.get("status") == "pending_verification" for row in baseline.issues):
            recovery_task, recovery_reason = (
                "missing_verification", "存在待独立复核的问题，先处理核心问题再补发布审查")
            recovery_executable = True
        elif (baseline.open_issues() or old_stop_reason == "patch_rejected"
              or (gate_for_recovery.get("failure_classes") or {}).get("acceptance_decidable") == "repair_required"):
            recovery_task, recovery_reason = (
                "patch_repair", "存在未关闭问题或上次补丁被拒绝，先处理核心问题")
            recovery_executable = True
        elif old_stop_reason in {"verification_output_blocked", "protocol_recovery_failed"} \
                or baseline.budget.get("output_protocol_blocks") \
                or baseline.budget.get("format_failure"):
            recovery_task, recovery_reason = (
                "protocol_repair", "上次停在输出协议恢复失败，先修复协议输出")
            recovery_executable = True
        elif baseline.missing_review_roles():
            recovery_task, recovery_reason = (
                "protocol_repair", "缺少当前版本的必需角色审查")
            recovery_executable = True
        elif reevaluated_issues:
            recovery_task, recovery_reason = (
                "rule_reevaluation", "按当前检查器重新评估系统验收格式误报")
            recovery_executable = True
        else:
            classes = set((gate_for_recovery.get("failure_classes") or {}).values())
            if "review_pending" in classes:
                recovery_task, recovery_reason = (
                    "missing_review", "缺少有效角色审查")
                recovery_executable = True
            else:
                recovery_task, recovery_reason = (
                    "rule_reevaluation", "重新按当前规则评估门禁失败项")
                recovery_executable = True
        recovery.update({
            "recovery_task": recovery_task,
            "recovery_reason": recovery_reason,
            "rule_reevaluated_issues": reevaluated_issues,
            "executed": False,
            "blocked_reason": "",
        })
        baseline.budget["recovery"] = recovery
        cache_path = Path(data["cache_path"]) if data.get("cache_path") else target.parent / "model_cache.json"
        cache: dict[str, Any] = {}
        if cache_path.is_file():
            try:
                cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cache = {}

        def save_cache() -> None:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass

        def save_recovery(gate: dict[str, Any] | None = None) -> None:
            payload = dict(recovery)
            if gate is not None:
                payload["rechecked_gate"] = {
                    "passed": gate.get("passed"),
                    "baseline_version": gate.get("baseline_version"),
                    "baseline_hash": gate.get("baseline_hash"),
                    "failure_classes": gate.get("failure_classes") or {},
                    "reasons": list(gate.get("reasons") or []),
                }
            baseline.budget["recovery"] = payload
            try:
                (target / "recovery.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass

        def save_cp() -> None:
            baseline.budget["persisted_active_seconds"] = round(
                baseline.budget_active_seconds(), 3)
            board.baseline = baseline.to_json()
            save_checkpoint(target, board, events, idea=board.idea, constraints=board.constraints,
                            answers=data.get("answers") or {}, options=board.options,
                            max_rounds=int(data.get("max_rounds") or 6),
                            threshold=float(data.get("threshold") if data.get("threshold") is not None else 0.7),
                            created_at=str(data.get("created_at") or ""),
                            agent_name=str(data.get("agent_name") or getattr(agent, "name", "")),
                            warnings=list(data.get("warnings") or []),
                            resolutions=data.get("resolutions"), cache_path=cache_path)

        def apply_pending_change_requests(round_no: int) -> list[dict[str, Any]]:
            from .change_requests import sync_human_inputs
            if not (change_root / "change_requests.json").is_file():
                return []
            if baseline.budget.get("exhausted"):
                return []
            rows = process_pending_change_requests(
                change_root, baseline, round_no=round_no, events=events, say=say,
                call_model=lambda context, kind, stage="revise_draft", role=None: call_model(
                    stage, role or SYNTHESIZER, context))
            sync_human_inputs(change_root, baseline)
            board.baseline = baseline.to_json()
            save_cp()
            publish_discussion()
            return rows

        last_call_cache_hit = False

        def call_model(stage: str, role_obj: Any, context: dict[str, Any]) -> Any:
            nonlocal last_call_cache_hit
            payload = {"stage": stage, "role": role_obj.id, "round": board.round,
                       "context": context}
            key = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
            if key in cache:
                last_call_cache_hit = True
                baseline.budget["cache_hits"] = int(baseline.budget.get("cache_hits") or 0) + 1
                if stage == "revise_draft":
                    baseline.budget["local_recovery_calls"] = int(
                        baseline.budget.get("local_recovery_calls") or 0) + 1
                return cache[key]
            last_call_cache_hit = False
            params = dict(context)
            params["_retry_owner"] = "pipeline"
            baseline.budget["total_calls"] = int(baseline.budget.get("total_calls") or 0) + 1
            baseline.budget.setdefault("calls_by_stage", {})
            baseline.budget["calls_by_stage"][stage] = int(
                baseline.budget["calls_by_stage"].get(stage, 0)) + 1
            if stage == "revise_draft":
                baseline.budget["revision_calls"] = int(
                    baseline.budget.get("revision_calls") or 0) + 1
            repair_task = str(params.get("repair_task") or "")
            if repair_task in {"field_patch", "contract_update_patch", "delivery_contract_patch"}:
                baseline.budget["field_repairs"] = int(
                    baseline.budget.get("field_repairs") or 0) + 1
            elif params.get("protocol_retry") or params.get("previous_raw_output") is not None:
                baseline.budget["protocol_retries"] = int(
                    baseline.budget.get("protocol_retries") or 0) + 1
            try:
                raw = agent.respond(stage, role_obj, params)
                raw_text = getattr(agent, "last_raw_text", None)
                if not isinstance(raw_text, str) or not raw_text.strip():
                    try:
                        raw_text = json.dumps(raw, ensure_ascii=False)
                    except (TypeError, ValueError):
                        raw_text = ""
                if isinstance(raw_text, str) and raw_text.strip():
                    from .agents import output_length_observation
                    observation = output_length_observation(stage, role_obj.id, context, raw_text)
                    observation.update({
                        "task_id": (context.get("batch_id") or context.get("task_id")
                                    or context.get("draft_task") or context.get("repair_task")
                                    or stage),
                        "source_version": baseline.version, "at": now_iso(),
                    })
                    observations = list(baseline.budget.get("output_length_observations") or [])
                    observations.append(observation)
                    baseline.budget["output_length_observations"] = observations
                    if observation.get("overlong"):
                        overlong = list(baseline.budget.get("overlong_outputs") or [])
                        overlong.append(observation)
                        baseline.budget["overlong_outputs"] = overlong
                        baseline.budget["overlong_output_count"] = len(overlong)
                        say(f"  · {stage}/{role_obj.id} 完整 JSON {observation['output_chars']} 字符，"
                            f"超过任务调整上限 {observation['adjust_above']}，已保存并记录超长原因")
            except ContractError as error:
                if error.code == "REVISION_PROTOCOL_INVALID":
                    # 协议示例在调用模型前即被真实校验拒绝，不是真实模型调用。
                    baseline.budget["total_calls"] = max(
                        0, int(baseline.budget.get("total_calls") or 0) - 1)
                    stages = baseline.budget.get("calls_by_stage") or {}
                    if stage in stages:
                        stages[stage] = max(0, int(stages.get(stage) or 0) - 1)
                        if not stages[stage]:
                            stages.pop(stage, None)
                    if stage == "revise_draft":
                        baseline.budget["revision_calls"] = max(
                            0, int(baseline.budget.get("revision_calls") or 0) - 1)
                    if repair_task in {"field_patch", "contract_update_patch",
                                       "delivery_contract_patch"}:
                        baseline.budget["field_repairs"] = max(
                            0, int(baseline.budget.get("field_repairs") or 0) - 1)
                    elif (params.get("protocol_retry")
                          or params.get("previous_raw_output") is not None):
                        baseline.budget["protocol_retries"] = max(
                            0, int(baseline.budget.get("protocol_retries") or 0) - 1)
                    raise
                blocks = baseline.budget.setdefault("failed_calls", [])
                blocks.append({
                    "stage": stage, "role": role_obj.id, "code": error.code,
                    "message": error.message, "source_version": baseline.version,
                    "task_id": (params.get("batch_id") or params.get("draft_task")
                                or params.get("repair_task") or stage),
                    "at": now_iso(),
                })
                if error.code in {"CLI_TIMEOUT", "CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED",
                                  "CLI_CLEANUP_FAILED", "CLI_START_FAILED",
                                  "MODEL_AUTH_FAILED", "MODEL_QUOTA", "LLM_NOT_CONFIGURED"}:
                    baseline.budget["failed_calls"][-1]["non_retryable"] = True
                raise
            cache[key] = raw
            save_cache()
            return raw

        def budget_out() -> bool:
            if baseline.budget.get("exhausted"):
                return True
            if baseline.budget_exceeded():
                baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
                return True
            return False

        def verify_pending() -> None:
            pending = [row for row in baseline.issues if row.get("status") == "pending_verification"]
            if not pending:
                return
            grouped: dict[str, list[dict[str, Any]]] = {}
            for issue in pending:
                vid = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
                grouped.setdefault(vid, []).append(issue)
            say(f"  · 复核：{len(pending)} 项待独立复核，按角色合并为 {len(grouped)} 批")
            planned_verify_batches = sum(
                (len(rows) + 3) // 4 for rows in grouped.values())
            actual_verify_calls = 0
            for vid, rows in grouped.items():
                verifier = role_card(vid)
                for index in range(0, len(rows), 4):
                    chunk = rows[index:index + 4]
                    say(f"  · 复核中：{verifier.name}（{len(chunk)} 项）")
                    context = deepcopy(baseline.task_view_verification(chunk, idea=board.idea))
                    if feedback_scope.get("issue_id") in context["issue_ids"]:
                        context["human_feedback_scope"] = deepcopy(feedback_scope)
                    context["allowed_references"] = allowed_references(context)
                    checks = None
                    current_raw = None
                    current_error = None
                    last_detail: dict[str, Any] = {}
                    for attempt in range(2):
                        emit({"type": "role_start", "phase": "discussion",
                              "substage": "respond", "role": verifier.id,
                              "round": board.round})
                        try:
                            actual_verify_calls += 1
                            current_raw = call_model("verify_fix", verifier, context)
                            current_error = None
                            checks = normalize_verify_output(
                                current_raw, role_id=verifier.id, context=context)["checks"]
                            break
                        except ContractError as error:
                            if getattr(error, "raw_output", None) is None and current_raw is not None:
                                error.raw_output = current_raw
                            current_error = error
                            emit({"type": "role_failed", "phase": "discussion",
                                  "substage": "respond", "role": verifier.id,
                                  "round": board.round})
                            if (attempt == 0 and error.code not in _PROVIDER_NONRETRYABLE):
                                context, detail = role_repair_context(
                                    context, error, stage="verify_fix",
                                    source_version=baseline.version,
                                    task_hint=f"上次 {verifier.name} 复核输出不合格，只修复该复核任务")
                                baseline.budget["verification_retries"] = int(
                                    baseline.budget.get("verification_retries") or 0) + 1
                                say(f"  · 复核：{verifier.name} 输出无效，按原输出和字段错误局部修复")
                            else:
                                last_detail = role_error_detail(
                                    error, stage="verify_fix", source_version=baseline.version)
                                if error.code in _PROVIDER_NONRETRYABLE:
                                    break
                    if checks is None:
                        detail = last_detail or role_error_detail(
                            current_error, stage="verify_fix", source_version=baseline.version)
                        baseline.budget.setdefault("output_protocol_blocks", []).append({
                            "stage": "verify_fix", "role": verifier.id,
                            "issue_ids": [row["id"] for row in chunk],
                            "error": deepcopy(detail),
                            "baseline_version": baseline.version,
                            "baseline_hash": baseline.hash,
                            "at": now_iso()})
                        baseline.budget["output_blocked"] = True
                        blocked_code = str((current_error.code if current_error else "")
                                           or "OUTPUT_BLOCKED")
                        baseline.stop_reason = (
                            "provider_error" if blocked_code in _PROVIDER_NONRETRYABLE
                            else "verification_output_blocked")
                        say(f"  · 复核输出仍不合格，保留 pending_verification 不推进业务修订："
                            f"{detail.get('message') or detail.get('code')}")
                        save_cp()
                        continue
                    say(f"  · 复核完成：{verifier.name}（{len(chunk)} 项）")
                    baseline.apply_verifications(checks, role_id=verifier.id)
                    baseline.budget["verification_calls"] = int(
                        baseline.budget.get("verification_calls") or 0) + 1
                    from .change_requests import sync_human_inputs
                    if (change_root / "change_requests.json").is_file():
                        sync_human_inputs(change_root, baseline)
                    save_cp()
                    emit({"type": "role_done", "phase": "discussion",
                          "substage": "respond", "role": verifier.id,
                          "round": board.round})
            if planned_verify_batches:
                baseline.record_call_metric(
                    "verification", planned=planned_verify_batches,
                    actual=actual_verify_calls, context="resume",
                    version=baseline.version, hash=baseline.hash)
            if (not any(row.get("status") == "pending_verification"
                        for row in baseline.issues)
                    and baseline.stop_reason == "verification_output_blocked"):
                baseline.stop_reason = ""
                baseline.budget["output_blocked"] = False
                save_cp()

        def review_candidates_resume(cycle_no: int) -> None:
            from .baseline import normalize_constraint_review_output
            baseline.sync_constraint_candidates()
            baseline.sync_behavior_candidates()
            roles = [role_card("ba"), role_card("tech")]
            for attempt in range(2):
                pending = (baseline.pending_constraint_candidates()
                           + baseline.pending_behavior_candidates())
                if not pending:
                    break
                say(f"候选复核（第 {attempt + 1} 轮）：{len(pending)} 条候选，"
                    f"角色 {'、'.join(role.name for role in roles)}")
                for role_obj in roles:
                    context = {
                        "idea": board.idea, "constraints": baseline.constraints,
                        "baseline_version": baseline.version,
                        "baseline_hash": baseline.hash,
                        "review_task": "constraint_candidates",
                        "round": cycle_no,
                        "constraint_candidates": [{
                            "id": row.get("id"), "kind": row.get("kind", "constraint"),
                            "constraint": row.get("constraint"),
                            "target_ref": row.get("target_ref"),
                            "candidate_text": row.get("candidate_text"),
                            "left_ref": row.get("left_ref"), "left_text": row.get("left_text"),
                            "right_ref": row.get("right_ref"), "right_text": row.get("right_text"),
                            "question": row.get("question", ""), "evidence": row.get("evidence"),
                            "assessment": row.get("assessment"),
                            "suggested_target": row.get("suggested_target"),
                            "previous_reviews": row.get("reviews") or [],
                        } for row in pending],
                    }
                    if attempt:
                        context["repair_error"] = (
                            "上一轮复核仍无法确定或缺少有效结论；请逐条补齐原文证据；"
                            "仍不能确定时约束候选写 uncertain、行为候选写 insufficient。")
                    emit({"type": "role_start", "phase": "discussion",
                          "substage": "critique", "role": role_obj.id,
                          "round": cycle_no})
                    try:
                        raw = call_model("critique", role_obj, context)
                        checks = normalize_constraint_review_output(
                            raw, role_id=role_obj.id, context=context)["checks"]
                        baseline.apply_constraint_reviews(role_obj.id, checks)
                        say(f"  · 候选复核完成：{role_obj.name}")
                    except ContractError as error:
                        emit({"type": "role_failed", "phase": "discussion",
                              "substage": "critique", "role": role_obj.id,
                              "round": cycle_no})
                        say(f"候选复核失败：{error.message}")
                        continue
                    emit({"type": "role_done", "phase": "discussion",
                          "substage": "critique", "role": role_obj.id,
                          "round": cycle_no})
                baseline.sync_constraint_candidates()
                baseline.sync_behavior_candidates()
                if not (baseline.pending_constraint_candidates()
                        + baseline.pending_behavior_candidates()):
                    break
                if budget_out():
                    break

        def run_diagnosis_resume(cycle_no: int) -> bool:
            targets = [row for row in baseline.issues
                       if row.get("status") == "open"
                       and int(row.get("fix_attempts") or 0) >= 2
                       and not row.get("diagnosis")]
            for issue in targets:
                role_id = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
                role_obj = role_card(role_id)
                say(f"  · 根因诊断：{issue.get('id')}（{role_obj.name}）")
                focus_draft = baseline.task_view_draft(
                    focus_requirement_ids=baseline.focused_requirement_ids([issue]))
                context = {
                    "idea": board.idea, "constraints": baseline.constraints,
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                    "review_task": "root_cause_diagnosis",
                    "round": cycle_no,
                    "issue": baseline.task_view_issue(issue, include_closure=True),
                    "issue_ids": [issue["id"]],
                    "diagnosis_issues": [baseline.task_view_issue(issue, include_closure=True)],
                    "requirement_draft": focus_draft,
                    "failure_history": list(issue.get("failed_fixes") or [])[-4:],
                    "target_audit": {
                        "issue_id": issue.get("id"),
                        "target_path": baseline.issue_target_path(issue),
                        "target_value": baseline.issue_target_value(issue),
                        "target_refs": list(issue.get("target_refs") or []),
                        "failed_changed_fields": [
                            list(row.get("changed_fields") or [])
                            for row in (issue.get("failed_fixes") or [])[-4:]],
                        "allowed_patch_targets": allowed_references(
                            {**focus_draft, "requirement_draft": focus_draft}).get("target_refs") or [],
                        "patch_permissions": {
                            "allowed_containers": [
                                "requirement_changes", "product_changes", "decision_updates",
                                "assumption_updates", "decision_table", "acceptance_changes",
                                "acceptance_mapping"],
                            "source_entities": ["decisions", "assumptions", "decision_table",
                                                "requirements", "product"],
                        },
                    },
                }
                last_error = ""
                raw = None
                normalized = None
                for attempt in range(2):
                    attempt_context = deepcopy(context)
                    if attempt:
                        attempt_context["repair_error"] = f"上次根因诊断输出不合格：{last_error}"
                    emit({"type": "role_start", "phase": "discussion",
                          "substage": "critique", "role": role_obj.id,
                          "round": cycle_no})
                    try:
                        raw = call_model("critique", role_obj, attempt_context)
                        normalized = normalize_diagnosis_output(
                            raw, role_id=role_obj.id, context=attempt_context)
                        emit({"type": "role_done", "phase": "discussion",
                              "substage": "critique", "role": role_obj.id,
                              "round": cycle_no})
                        break
                    except ContractError as error:
                        emit({"type": "role_failed", "phase": "discussion",
                              "substage": "critique", "role": role_obj.id,
                              "round": cycle_no})
                        last_error = error.message
                        normalized = None
                if normalized is None:
                    baseline.budget["internal_error"] = {
                        "stage": "root_cause_diagnosis", "issue_id": issue["id"],
                        "message": last_error or "诊断未返回有效结果"}
                    baseline.stop_reason = "internal_error"
                    return True
                baseline.record_diagnosis(issue["id"], normalized, role_id=role_obj.id)
                if baseline.stop_reason in {"internal_error", "external_blocked",
                                            "verification_failed"}:
                    return True
            return False

        def revise_and_verify(cycle: int) -> bool:
            open_issues = baseline.open_issues()
            if not open_issues or budget_out():
                return False
            board.round = cycle
            say(f"第 {cycle} 轮协调者自动裁决并修订 {len(open_issues)} 项问题")
            emit({"type": "substage_start", "phase": "discussion",
                  "substage": "respond", "round": cycle})
            emit({"type": "role_start", "phase": "discussion",
                  "substage": "respond", "role": SYNTHESIZER.id, "round": cycle})
            baseline.ensure_issue_targets()
            baseline.sync_issue_groups(open_issues)
            active_ids = {str(row.get("id")) for row in open_issues}
            active_groups = [g for g in baseline.issue_groups
                             if set(str(i) for i in (g.get("issue_ids") or [])) & active_ids
                             and g.get("status") != "resolved"]
            covered = {str(i) for g in active_groups for i in (g.get("issue_ids") or [])}
            full_draft = baseline.task_view_draft()
            focus_req_ids = baseline.focused_requirement_ids(open_issues, active_groups)
            draft = baseline.task_view_draft(focus_requirement_ids=focus_req_ids)
            agent_open = [{
                **baseline.task_view_issue(row, include_closure=False),
            } for row in baseline.issues
                if row.get("status") in {"open", "pending_verification"}]
            issue_targets = {}
            for issue_row in open_issues:
                target_path = baseline.issue_target_path(issue_row)
                issue_targets[str(issue_row.get("id"))] = {
                    "target_path": target_path,
                    "target_value": baseline.issue_target_value(issue_row),
                    "counterexample": issue_row.get("counterexample", ""),
                    "fix_attempts": int(issue_row.get("fix_attempts") or 0),
                    "must_preserve": baseline.revision_must_preserve(issue_row),
                }
            for agent_row in agent_open:
                extra = issue_targets.get(str(agent_row.get("id")))
                if extra:
                    agent_row.update(extra)
            by_id = {str(row.get("id")): row for row in agent_open}
            reps = []
            for group in active_groups:
                members = [str(i) for i in (group.get("issue_ids") or [])
                           if str(i) in active_ids and str(i) in by_id]
                if not members:
                    continue
                primary = members[0]
                group["primary_issue_id"] = primary
                row = deepcopy(by_id[primary])
                row.update({
                    "group_id": group.get("id"),
                    "group_issue_ids": [str(i) for i in (group.get("issue_ids") or [])],
                    "group_root_rule": group.get("root_rule", ""),
                })
                reps.append(row)
            for row in agent_open:
                if str(row.get("id")) not in covered:
                    reps.append(row)
            agent_open = reps
            compact_groups = [{
                "id": group.get("id"),
                "issue_ids": list(group.get("issue_ids") or []),
                "primary_issue_id": group.get("primary_issue_id"),
                "root_rule": group.get("root_rule", ""),
                "roles": list(group.get("roles") or []),
                "counterexamples": list(group.get("counterexamples") or []),
                "reports": [
                    {key: deepcopy(item.get(key)) for key in
                     ("id", "role", "requirement_id", "field", "text", "counterexample")
                     if key in item}
                    for item in (group.get("reports") or []) if isinstance(item, dict)
                ],
            } for group in active_groups]
            base_context = {
                "task_view": "revision_group", "coordinator_protocol": True,
                "group_id": ",".join(str(row.get("group_id") or row.get("id") or "")
                                     for row in agent_open),
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
                "requirement_draft": draft, "_full_requirement_draft": full_draft,
                "issues": agent_open,
                "acceptance_catalog": baseline.acceptance_catalog(agent_open),
                "issue_groups": compact_groups,
                "issue_targets": issue_targets,
                "constraints": baseline.constraints, "policy": POLICY_TEXT,
                "round": cycle,
                "requirement_ids": [row["id"] for row in baseline.requirements],
                "issue_ids": [str(row["id"]) for row in agent_open],
            }

            def _context_for_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
                ctx = deepcopy(base_context)
                ctx["issues"] = deepcopy(rows)
                ctx["issue_ids"] = [str(row["id"]) for row in rows]
                group_ids = {str(row.get("group_id")) for row in rows if row.get("group_id")}
                ctx["group_id"] = ",".join(sorted(group_ids)) or ",".join(
                    str(row.get("id") or "") for row in rows)
                ctx["issue_groups"] = [deepcopy(group) for group in compact_groups
                                       if str(group.get("id")) in group_ids]
                keep_ids = {str(row["id"]) for row in rows}
                for row in rows:
                    keep_ids.update(str(item) for item in (row.get("group_issue_ids") or []))
                ctx["issue_targets"] = {
                    key: deepcopy(value) for key, value in issue_targets.items()
                    if key in keep_ids}
                row_focus = baseline.focused_requirement_ids(rows, ctx["issue_groups"])
                ctx["requirement_draft"] = baseline.task_view_draft(
                    focus_requirement_ids=row_focus)
                ctx["acceptance_catalog"] = baseline.acceptance_catalog(rows)
                ctx["allowed_references"] = allowed_references(
                    {**ctx, "requirement_draft": full_draft})
                return ctx

            base_context["allowed_references"] = allowed_references(
                {**base_context, "requirement_draft": full_draft})
            revisions: list[dict[str, Any]] = []
            last_error = ""
            last_raw = None
            candidate_log = baseline.budget.setdefault("revision_candidates", [])
            source_version = baseline.version
            source_hash = baseline.hash
            cached_candidates: dict[tuple[str, ...], dict[str, Any]] = {}
            for row in candidate_log:
                if (isinstance(row, dict) and row.get("status") == "valid"
                        and row.get("source_version") == source_version
                        and row.get("source_hash") == source_hash):
                    key = tuple(str(item) for item in (row.get("issue_ids") or []))
                    if key:
                        cached_candidates[key] = row

            def _candidate_key(rows: list[dict[str, Any]]) -> tuple[str, ...]:
                members: list[str] = []
                for row in rows:
                    ids = row.get("group_issue_ids") or [row.get("id")]
                    for item in ids:
                        if str(item) and str(item) not in members:
                            members.append(str(item))
                return tuple(sorted(members))

            def _store_candidate(key: tuple[str, ...], record: dict[str, Any]) -> None:
                candidate_log[:] = [
                    row for row in candidate_log
                    if not (isinstance(row, dict)
                            and tuple(str(item) for item in (row.get("issue_ids") or [])) == key
                            and row.get("source_version") == source_version
                            and row.get("source_hash") == source_hash)]
                candidate_log.append(record)

            # 大修订按根因组/问题批拆成有限的小请求；同一根因组的全部问题随请求一并给出，
            # 避免模型只看到主问题却按组报告补出未授权的 issue_id。
            batches: list[list[dict[str, Any]]] = []
            seen_groups: set[tuple[str, ...]] = set()
            for row in agent_open:
                member_ids = row.get("group_issue_ids")
                if member_ids:
                    key_ids = tuple(str(item) for item in member_ids)
                    if key_ids in seen_groups:
                        continue
                    seen_groups.add(key_ids)
                    group_rows: list[dict[str, Any]] = []
                    for issue_id in key_ids:
                        member = deepcopy(by_id.get(issue_id) or row)
                        if row.get("group_id"):
                            member["group_id"] = row.get("group_id")
                        if row.get("group_root_rule"):
                            member["group_root_rule"] = row.get("group_root_rule")
                        member["group_issue_ids"] = list(key_ids)
                        group_rows.append(member)
                    batches.append(group_rows)
                else:
                    batches.append([row])
            protocol_internal_error: ContractError | None = None
            revision_actual_calls = 0
            revision_retry_calls = 0
            for batch_rows in batches:
                group_key = _candidate_key(batch_rows)
                cached = cached_candidates.get(group_key)
                if cached is not None:
                    cached_revisions = (cached.get("candidate_revisions")
                                        or cached.get("revisions") or [])
                    revisions.extend(deepcopy(cached_revisions))
                    say(f"  · 复用已校验的修订候选：{'、'.join(group_key)}")
                    continue
                reusable: dict[str, dict[str, Any]] = {}
                requested_rows: list[dict[str, Any]] = []
                for row in batch_rows:
                    issue_obj = next((item for item in baseline.issues
                                      if str(item.get("id") or "") == str(row.get("id") or "")), None)
                    candidate_row = (reusable_issue_revision_candidate(baseline, issue_obj)
                                     if issue_obj is not None else None)
                    if candidate_row is not None:
                        reusable[str(row.get("id"))] = candidate_row
                    else:
                        requested_rows.append(row)
                if reusable:
                    revisions.extend(deepcopy(list(reusable.values())))
                    say(f"  · 复用已校验的逐问题修订候选：{'、'.join(reusable)}")
                if not requested_rows:
                    continue
                batch_rows = requested_rows
                group_key = _candidate_key(batch_rows)
                group_context = _context_for_rows(batch_rows)
                attempt_context = deepcopy(group_context)
                batch_issue_map: dict[str, dict[str, Any]] = {rid: deepcopy(rev)
                                                               for rid, rev in reusable.items()}
                batch_ok = False
                batch_raw: Any = None
                batch_errors: list[dict[str, Any]] = []
                for attempt in range(3):
                    try:
                        revision_actual_calls += 1
                        raw = call_model("revise_draft", SYNTHESIZER, attempt_context)
                        batch_raw = raw
                        last_raw = raw
                        partial = normalize_revision_output_partial(
                            raw, context=attempt_context)
                        for revision in partial["revisions"]:
                            rid = str(revision.get("issue_id") or "")
                            if not rid or rid in batch_issue_map:
                                continue
                            batch_issue_map[rid] = revision
                            issue_obj = next((item for item in baseline.issues
                                              if str(item.get("id") or "") == rid), None)
                            if issue_obj is not None:
                                store_issue_revision_candidate(baseline, issue_obj, revision)
                        missing_ids = [str(row.get("id")) for row in batch_rows
                                       if str(row.get("id")) not in batch_issue_map]
                        if partial["row_errors"]:
                            batch_errors = list(partial["row_errors"])
                            last_error = "；".join(
                                f"{item.get('issue_id') or '?'} {item.get('code')}: {item.get('message')}"
                                for item in batch_errors[:3])
                        else:
                            batch_errors = []
                            last_error = ""
                        if not missing_ids:
                            batch_ok = True
                            break
                        if partial["revisions"]:
                            save_cp()
                        pending_rows = [row for row in batch_rows
                                        if str(row.get("id")) in missing_ids]
                        next_context = _context_for_rows(pending_rows)
                        next_context["accepted_issue_ids"] = sorted(batch_issue_map)
                        next_context["previous_raw_output"] = raw
                        next_context["repair_error"] = (
                            "上一次只完成/通过了部分问题；已保留合法候选："
                            + ("、".join(sorted(batch_issue_map)) or "无")
                            + "。本次只补缺失或格式错误的问题："
                            + "、".join(missing_ids) + "，不要重复提交已完成项。")
                        if batch_errors:
                            next_context["validation_error"] = {
                                "errors": deepcopy(batch_errors)}
                        attempt_context = next_context
                        if batch_issue_map and attempt == 2:
                            batch_ok = True
                            break
                        continue
                    except ContractError as error:
                        detail = role_error_detail(
                            error, stage="revise_draft", source_version=source_version)
                        if getattr(error, "raw_output", None) is None and last_raw is not None:
                            error.raw_output = last_raw
                        last_error = error.message
                        batch_errors = list(detail.get("errors") or [{
                            "code": detail.get("underlying_code") or detail.get("code"),
                            "message": detail.get("message"), "field_path": detail.get("field_path"),
                        }])
                        last_raw = getattr(error, "raw_output", last_raw)
                        batch_raw = last_raw
                        say(f"协调者修订失败（{'、'.join(group_key)}）：{error.message}")
                        if error.code == "REVISION_PROTOCOL_INVALID":
                            protocol_internal_error = error
                            baseline.budget["internal_error"] = {
                                "stage": "revise_draft",
                                "kind": "internal_protocol_error",
                                "code": error.code,
                                "message": error.message,
                                "detail": deepcopy(detail),
                                "source_version": source_version,
                                "at": now_iso(),
                            }
                            baseline.stop_reason = "internal_error"
                            break
                        if error.code in _PROVIDER_NONRETRYABLE:
                            baseline.stop_reason = "provider_error"
                            break
                        if attempt < 2:
                            missing_ids = [str(row.get("id")) for row in batch_rows
                                           if str(row.get("id")) not in batch_issue_map]
                            ctx_rows = [row for row in batch_rows
                                        if str(row.get("id")) in missing_ids] or batch_rows
                            attempt_context, _detail = role_repair_context(
                                _context_for_rows(ctx_rows), error, stage="revise_draft",
                                source_version=source_version,
                                task_hint="协调者修订输出格式不合格，只修正本批缺失/错误问题")
                        else:
                            if batch_issue_map:
                                batch_ok = True
                            break
                batch_revisions = [batch_issue_map[str(row.get("id"))]
                                   for row in batch_rows
                                   if str(row.get("id")) in batch_issue_map]
                record = {
                    "task_id": "revise_draft",
                    "group_id": batch_rows[0].get("group_id") or "",
                    "issue_ids": sorted(batch_issue_map),
                    "requested_issue_ids": list(group_key),
                    "source_version": source_version,
                    "source_hash": source_hash,
                    "raw_output": deepcopy(batch_raw),
                    "parsed_result": deepcopy(batch_raw) if isinstance(batch_raw, dict) else None,
                    "candidate_revisions": deepcopy(batch_revisions),
                    "errors": deepcopy(batch_errors),
                    "validation": {"status": "valid" if batch_ok else "invalid",
                                   "errors": deepcopy(batch_errors)},
                    "review_status": "pending" if batch_ok else "not_submitted",
                    "status": "valid" if batch_ok else "invalid",
                    "at": now_iso(),
                }
                if batch_revisions:
                    _store_candidate(tuple(sorted(batch_issue_map)), record)
                baseline.budget["revision_candidates"] = candidate_log
                if not batch_ok:
                    baseline.budget["failed_stage"] = "revise_draft"
                    baseline.budget["output_protocol_blocks"] = list(
                        baseline.budget.get("output_protocol_blocks") or [])
                    revisions = []
                    break
                revisions.extend(batch_revisions)
                save_cp()
            emit({"type": "role_done", "phase": "discussion",
                  "substage": "respond", "role": SYNTHESIZER.id, "round": cycle})
            if last_error and not revisions:
                baseline.budget["failed_stage"] = "revise_draft"
                if protocol_internal_error is None:
                    baseline.budget.setdefault("output_protocol_blocks", []).append({
                        "stage": "revise_draft", "failed_stage": "revise_draft",
                        "role": SYNTHESIZER.id,
                        "issue_ids": [str(row.get("id")) for row in agent_open],
                        "error": {"code": "REVISION_OUTPUT_INVALID", "message": last_error},
                        "baseline_version": baseline.version,
                        "baseline_hash": baseline.hash,
                        "at": now_iso(),
                    })
                    baseline.stop_reason = baseline.stop_reason or "protocol_recovery_failed"
                save_cp()
                emit({"type": "substage_end", "phase": "discussion",
                      "substage": "respond", "round": cycle})
                return False
            applied = baseline.apply_revisions(revisions, round_no=cycle)
            if applied["rejected"]:
                baseline.budget.setdefault("revision_rejections", []).append({
                    "round": cycle, "attempt": 1,
                    "applied": list(applied.get("applied") or []),
                    "rejected": deepcopy(applied["rejected"]),
                })
            staged_revisions = list(revisions)
            for local_attempt in range(2, 4):
                if applied["applied"] or not applied["rejected"] or budget_out():
                    break
                feedback = [{
                    "issue_id": row.get("issue_id"), "code": row.get("code"),
                    "field": row.get("field"), "path": row.get("path"),
                    "reason": row.get("reason"), "allowed": row.get("allowed"),
                    "baseline_version": row.get("baseline_version"),
                    "current_version": baseline.version,
                    **({"diff": row["diff"]} if row.get("code") == "ACCEPTANCE_COVERAGE_LOST" and row.get("diff") else {}),
                } for row in applied["rejected"]]
                rejected_ids = {str(row.get("issue_id") or "")
                                for row in applied["rejected"]}
                retry_rows: list[dict[str, Any]] = []
                for batch in batches:
                    if any(str(row.get("id")) in rejected_ids for row in batch):
                        retry_rows.extend(deepcopy(row) for row in batch)
                retry_context = (_context_for_rows(retry_rows)
                                 if retry_rows else deepcopy(base_context))
                retry_ids = ({str(row.get("id")) for row in retry_rows}
                             if retry_rows else rejected_ids)
                retry_context["rejection_feedback"] = feedback
                retry_context["repair_error"] = (
                    "上次修订被业务校验拒绝（仍未应用）："
                    + "；".join(f"{item['issue_id']} {item['reason']}"
                                for item in feedback[:4])
                    + "。请只修正被拒绝项的字段、动作或取值，保持其他有效内容；"
                      "如验收异议与现有验收和引用修订不符，可提交 refute 供独立复核；无需改写已覆盖的条目。"
                      "未修改的 target_refs 用 unchanged_refs 说明依据；"
                      "不得改写硬约束、删除原有验收，也不要改动未涉及的需求。")
                baseline.budget["local_recovery_calls"] = int(
                    baseline.budget.get("local_recovery_calls") or 0) + 1
                raw_retry = None
                reject_format = ""
                revision_retry_calls += 1
                try:
                    raw_retry = call_model("revise_draft", SYNTHESIZER, retry_context)
                except ContractError as error:
                    reject_format = error.message
                    say(f"协调者修订被拒后重试失败：{error.message}")
                    if error.code == "REVISION_PROTOCOL_INVALID":
                        detail = role_error_detail(
                            error, stage="revise_draft", source_version=source_version)
                        baseline.budget["internal_error"] = {
                            "stage": "revise_draft",
                            "kind": "internal_protocol_error",
                            "code": error.code,
                            "message": error.message,
                            "detail": deepcopy(detail),
                            "source_version": source_version,
                            "at": now_iso(),
                        }
                        baseline.stop_reason = "internal_error"
                        break
                if raw_retry is None:
                    break
                try:
                    retry_partial = normalize_revision_output_partial(
                        raw_retry, context=retry_context)
                    retry_revisions = retry_partial["revisions"]
                    if not retry_revisions:
                        reject_format = "；".join(
                            f"{item.get('issue_id') or '?'} {item.get('code')}: {item.get('message')}"
                            for item in retry_partial["row_errors"][:3]) or "未返回可用的修订"
                        break
                except ContractError as error:
                    reject_format = error.message
                    break
                staged_revisions = [
                    row for row in staged_revisions
                    if str(row.get("issue_id")) not in retry_ids] + retry_revisions
                applied = baseline.apply_revisions(staged_revisions, round_no=cycle)
                baseline.budget.setdefault("revision_rejections", []).append({
                    "round": cycle, "attempt": local_attempt,
                    "applied": list(applied.get("applied") or []),
                    "rejected": deepcopy(applied["rejected"]),
                    "reason": reject_format,
                })
                baseline.budget.setdefault("retry_log", []).append({
                    "what": "patch", "why": [row.get("reason") for row in feedback],
                    "reused": ["review_results", "baseline_requirements",
                               "unrejected_decisions"],
                    "attempt": local_attempt,
                })
            if baseline.stop_reason == "internal_error":
                save_cp()
                return False
            rejected_ids = {str(row.get("issue_id") or "") for row in applied["rejected"]}
            applied_ids = {str(item) for item in (applied.get("applied") or [])}
            for record in candidate_log:
                if not isinstance(record, dict):
                    continue
                if (record.get("source_version") != source_version
                        or record.get("source_hash") != source_hash):
                    continue
                record_ids = {str(item) for item in (record.get("issue_ids") or [])}
                if record_ids & rejected_ids:
                    record["status"] = "invalid"
                    record["apply_status"] = "rejected"
                    record["apply_errors"] = deepcopy(applied["rejected"])
                elif record_ids and record_ids <= applied_ids:
                    record["apply_status"] = "applied"
            baseline.budget["revision_candidates"] = candidate_log
            baseline.record_call_metric(
                "revision", planned=len(batches), actual=revision_actual_calls,
                context="resume", version=source_version, hash=source_hash,
                issues=[str(row.get("id")) for row in agent_open],
                retry_calls=revision_retry_calls)
            if revision_retry_calls:
                baseline.record_call_metric(
                    "protocol_repair", planned=0, actual=revision_retry_calls,
                    context="resume", version=source_version, hash=source_hash)
            say(f"  · 修订应用：接受 {len(applied.get('applied') or [])} 项，"
                f"拒绝 {len(applied.get('rejected') or [])} 项")
            if not applied["applied"] and applied["rejected"]:
                baseline.stop_reason = baseline.stop_reason or "patch_rejected"
            save_cp()
            verify_pending()
            emit({"type": "substage_end", "phase": "discussion",
                  "substage": "respond", "round": cycle})
            return True

        def review_cycle(cycle: int) -> None:
            board.stage = "critique"
            events.stage = "critique"
            board.round = cycle
            fixed_version = baseline.version
            fixed_hash = baseline.hash
            baseline.ensure_structural_issues(round_no=cycle, role_id="system")
            review_candidates_resume(cycle)
            review_phase = ("final_review" if int(baseline.budget.get("review_rounds") or 0) > 0
                            else "first_review")
            review_context = deepcopy({
                "idea": board.idea, "constraints": baseline.constraints,
                "baseline_version": fixed_version,
                "baseline_hash": fixed_hash,
                "review_protocol_version": REVIEW_PROTOCOL_VERSION,
                "review_phase": review_phase,
                "task_view": "review",
                "requirement_draft": baseline.task_view_draft(),
                "requirement_ids": [row["id"] for row in baseline.requirements],
                "existing_issues": [
                    {"id": row["id"], "requirement_id": row["requirement_id"],
                     "field": row.get("field"), "text": row.get("text"),
                     "counterexample": row.get("counterexample", ""),
                     "status": row.get("status")}
                    for row in baseline.issues
                    if row.get("status") in {"open", "pending_verification"}],
                "revision_impact_summary": [
                    {key: row.get(key) for key in
                     ("id", "issue_id", "requirement_id", "action", "changed_fields", "reason")}
                    for row in baseline.revisions[-20:]
                ] if review_phase == "final_review" else [],
                "claims": [{"id": row["id"], "role": row["role"], "text": row["text"],
                            "evidence": row["evidence"]} for row in board.claims],
            })
            if feedback_scope := baseline.budget.get("human_feedback_scope"):
                review_context["human_feedback_scope"] = deepcopy(feedback_scope)
            review_context["allowed_references"] = allowed_references(review_context)
            missing_roles = [role for role in DISCUSSION_ROLES
                             if role.id in baseline.missing_review_roles()
                             and not baseline.review_task_exhausted(role.id)]
            baseline.budget.setdefault("review_schedule_log", []).append({
                "cycle": cycle, "version": baseline.version, "hash": baseline.hash,
                "context": "resume", "full": True,
                "missing_roles": [role.id for role in missing_roles],
                "deferred_roles": [], "at": now_iso(),
            })
            if not missing_roles:
                return
            review_context["review_task_ids"] = {
                role.id: baseline.review_task_key(role.id) for role in missing_roles}
            say(f"第 {cycle} 轮审查当前需求稿 v{fixed_version}：确定性检查 + 6 角色找缺陷"
                f"（缺失审查：{'、'.join(role.name for role in missing_roles)}）")
            emit({"type": "substage_start", "phase": "discussion",
                  "substage": "critique", "round": cycle})
            cache_hits: dict[str, Any] = {}
            to_call: list[tuple[Any, str, dict[str, Any]]] = []
            for role in missing_roles:
                baseline.note_review_task_attempt(role.id)
                emit({"type": "role_start", "phase": "discussion",
                      "substage": "critique", "role": role.id, "round": cycle})
                payload = {"stage": "critique", "role": role.id,
                           "round": board.round, "context": review_context}
                key = hashlib.sha256(json.dumps(
                    payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
                if key in cache:
                    cache_hits[role.id] = cache[key]
                    baseline.budget["cache_hits"] = int(
                        baseline.budget.get("cache_hits") or 0) + 1
                else:
                    to_call.append((role, key, deepcopy(review_context)))

            def invoke(role_obj: Any, role_context: dict[str, Any]):
                params = dict(role_context)
                params["_retry_owner"] = "pipeline"
                try:
                    return role_obj, agent.respond("critique", role_obj, params), None
                except ContractError as exc:
                    return role_obj, None, exc

            called_results: dict[str, tuple[Any, str, Any, ContractError | None]] = {}
            workers = max(1, int(os.getenv("IDEAFLOW_ROLE_WORKERS", "3") or "3"))
            if to_call:
                if workers > 1 and len(to_call) > 1:
                    with ThreadPoolExecutor(max_workers=min(workers, len(to_call))) as pool:
                        futures = {
                            pool.submit(invoke, role, context): (role, key)
                            for role, key, context in to_call}
                        for future, (role, key) in futures.items():
                            _role, raw, error = future.result()
                            called_results[role.id] = (role, key, raw, error)
                else:
                    for role, key, context in to_call:
                        _role, raw, error = invoke(role, context)
                        called_results[role.id] = (role, key, raw, error)
                baseline.budget["total_calls"] = int(
                    baseline.budget.get("total_calls") or 0) + len(to_call)
                baseline.budget.setdefault("calls_by_stage", {})
                baseline.budget["calls_by_stage"]["critique"] = int(
                    baseline.budget["calls_by_stage"].get("critique", 0)) + len(to_call)

            retry_roles: list[tuple[Any, str, dict[str, Any], Any, dict[str, Any]]] = []
            for role in missing_roles:
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    say("需求稿在并发审查期间发生变化，丢弃旧版本审查结果，稍后重新审查")
                    break
                raw = None
                error = None
                key = ""
                if role.id in cache_hits:
                    raw = cache_hits[role.id]
                elif role.id in called_results:
                    _role, key, raw, error = called_results[role.id]
                if error is not None:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    say(f"  · {role.name} 审查失败：{error.message}")
                    if getattr(error, "raw_output", None) is None and raw is not None:
                        error.raw_output = raw
                    retry_roles.append((role, key, deepcopy(review_context), raw, error))
                    continue
                if raw is None:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    say(f"{role.name} 审查未返回有效结果")
                    baseline.fail_review_task(role.id, code="NO_REVIEW_OUTPUT",
                                              message="审查未返回有效结果")
                    save_cp()
                    continue
                if key and key not in cache:
                    cache[key] = raw
                    save_cache()
                try:
                    normalized = normalize_review_output(
                        raw, role_id=role.id, context=review_context)
                except ContractError as exc:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    say(f"{role.name} 审查输出无效，将只修复该角色：{exc.message}")
                    if getattr(exc, "raw_output", None) is None and raw is not None:
                        exc.raw_output = raw
                    retry_roles.append((role, key, deepcopy(review_context), raw, exc))
                    continue
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    say("需求稿在并发审查期间发生变化，丢弃旧版本审查结果，稍后重新审查")
                    break
                baseline.add_reviews(role.id, normalized["issues"], round_no=cycle)
                say(f"  · {role.name} 审查完成")
                save_cp()
                emit({"type": "role_done", "phase": "discussion",
                      "substage": "critique", "role": role.id, "round": cycle})

            # 单个角色失败/格式错误只定向修复该角色，不重跑全部角色。
            for role, key, role_context, previous_raw, error_obj in retry_roles:
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    break
                if isinstance(error_obj, ContractError):
                    if getattr(error_obj, "raw_output", None) is None and previous_raw is not None:
                        error_obj.raw_output = previous_raw
                    repair_context, _detail = role_repair_context(
                        role_context, error_obj, stage="critique",
                        source_version=fixed_version,
                        task_hint=f"仅修复 {role.name} 的审查输出")
                else:
                    error_detail = error_obj if isinstance(error_obj, dict) else {}
                    repair_context = deepcopy(role_context)
                    if previous_raw is not None:
                        repair_context["previous_raw_output"] = previous_raw
                    repair_context["validation_error"] = error_detail
                    repair_context["repair_error"] = (
                        f"仅修复 {role.name} 的审查输出：{error_detail.get('message', '')}；"
                        "保持其他内容不变，按契约只返回 JSON。")
                emit({"type": "role_start", "phase": "discussion",
                      "substage": "critique", "role": role.id, "round": cycle})
                _role, raw, error = invoke(role, repair_context)
                baseline.budget["total_calls"] = int(
                    baseline.budget.get("total_calls") or 0) + 1
                baseline.budget["calls_by_stage"]["critique"] = int(
                    baseline.budget["calls_by_stage"].get("critique", 0)) + 1
                if error is not None or raw is None:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    if error is not None:
                        say(f"{role.name} 单角色修复失败：{error.message}")
                        baseline.fail_review_task(role.id, code=error.code,
                                                  message=error.message)
                    else:
                        say(f"{role.name} 单角色修复未返回有效结果")
                        baseline.fail_review_task(role.id, code="NO_REVIEW_OUTPUT",
                                                  message="单角色修复未返回有效结果")
                    save_cp()
                    continue
                try:
                    normalized = normalize_review_output(
                        raw, role_id=role.id, context=role_context)
                except ContractError as exc:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    say(f"{role.name} 单角色修复输出仍无效：{exc.message}")
                    baseline.fail_review_task(role.id, code=exc.code, message=exc.message)
                    save_cp()
                    continue
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    say("需求稿在并发审查期间发生变化，丢弃旧版本审查结果，稍后重新审查")
                    break
                if key:
                    cache[key] = raw
                    save_cache()
                baseline.add_reviews(role.id, normalized["issues"], round_no=cycle)
                save_cp()
                emit({"type": "role_done", "phase": "discussion",
                      "substage": "critique", "role": role.id, "round": cycle})
            baseline.record_call_metric(
                "review", planned=len(missing_roles),
                actual=len(to_call) + len(retry_roles),
                context="resume", version=fixed_version, hash=fixed_hash,
                full=True, roles=[role.id for role in missing_roles],
                cache_hits=len(cache_hits), repair_calls=len(retry_roles))
            baseline.budget["review_rounds"] = int(baseline.budget.get("review_rounds") or 0) + 1
            emit({"type": "substage_end", "phase": "discussion",
                  "substage": "critique", "round": cycle})
            save_cp()

        max_cycles = int(baseline.budget.get("limit") or 6)
        say(f"恢复需求基线：当前 v{baseline.version}，继续未完成的审查/修订/复核")
        apply_pending_change_requests(0)
        if baseline.stop_reason not in {"human_input_blocked", "awaiting_human_input"}:
            incomplete_rows = [row for row in baseline.requirements
                               if requirement_draft_missing_fields(row)]
            batch_state = load_initial_batch_state(target)
            batch_rows = [row for row in incomplete_rows
                          if isinstance(batch_state, dict)
                          and requirement_is_batch_origin(row, None)]
            other_rows = [row for row in incomplete_rows if row not in batch_rows]
            if batch_rows:
                batch_ids = [str(row.get("id")) for row in batch_rows]
                say(f"  · 发现原始批次初稿不完整需求：{'、'.join(batch_ids)}；只重生成对应批次")
                draft_recovered = recover_incomplete_draft_batches(
                    target, baseline, board, agent, say=say)
                recovery["draft_batches_regenerated"] = draft_recovered
                calls = int(draft_recovered.get("calls") or 0)
                baseline.budget["total_calls"] = int(
                    baseline.budget.get("total_calls") or 0) + calls
                baseline.budget.setdefault("calls_by_stage", {})
                baseline.budget["calls_by_stage"]["baseline"] = int(
                    baseline.budget["calls_by_stage"].get("baseline", 0)) + calls
                baseline.budget["draft_batch_recovery_calls"] = int(
                    baseline.budget.get("draft_batch_recovery_calls") or 0) + calls
                board.baseline = baseline.to_json()
                old_stop_reason = "incomplete_initial_draft_regenerated"
            if other_rows:
                todos = baseline.budget.setdefault("explicit_coverage_todos", [])
                known_req_ids = {str(todo.get("requirement_id"))
                                 for todo in todos
                                 if isinstance(todo, dict) and todo.get("requirement_id")}
                for row in other_rows:
                    rid = str(row.get("id") or "")
                    if rid and rid in known_req_ids:
                        continue
                    todo = {
                        "id": f"COV-{rid}" if rid else f"COV-LEGACY-{len(todos) + 1:03d}",
                        "text": str(row.get("text") or row.get("name") or "").strip(),
                        "source": "requirement",
                        "requirement_id": rid,
                        "original_sources": list(row.get("sources") or []),
                        "status": "pending",
                        "requirement_ids": [],
                        "resolution": None,
                        "created_at": now_iso(),
                    }
                    todos.append(todo)
                    if rid:
                        known_req_ids.add(rid)
            pending_todos = [todo for todo in (baseline.budget.get("explicit_coverage_todos") or [])
                             if isinstance(todo, dict) and todo.get("status") != "resolved"]
            if pending_todos:
                coverage = resolve_coverage_todos(
                    baseline, idea=board.idea, constraints=baseline.constraints, say=say,
                    bump_version=True,
                    call_model=lambda context: call_model("coverage", SYNTHESIZER, context))
                recovery["coverage_resolution"] = {
                    key: value for key, value in coverage.items() if key != "errors"}
                recovery["coverage_resolution_errors"] = coverage.get("errors") or []
                baseline.budget["recovery"] = recovery
                board.baseline = baseline.to_json()
                save_cp()
        initial_feedback_review = bool(feedback_scope and any(
            row["status"] == "pending_verification" for row in baseline.issues))
        if initial_feedback_review:
            board.stage = events.stage = "respond"
            board.round = events.round = 1
            emit({"type": "substage_start", "phase": "discussion", "substage": "respond", "round": board.round})
        publish_discussion()
        if baseline.stop_reason not in {"human_input_blocked", "awaiting_human_input"} or any(
                row.get("status") == "pending_verification" for row in baseline.issues):
            verify_pending()
        if initial_feedback_review:
            emit({"type": "substage_end", "phase": "discussion", "substage": "respond", "round": board.round})
        baseline.refresh_decision_issues()
        baseline.sync_constraint_candidates()
        baseline.sync_behavior_candidates()
        baseline.ensure_issue_targets()
        gate = baseline.evaluate_gate()
        cycle = int(baseline.budget.get("review_rounds") or 0)
        repair_steps = 0
        max_repairs = max(2, max_cycles * 2)
        recovery_work_done = bool(reevaluated_issues)
        acceptance_repair_at_limit = False
        while True:
            if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                break
            if gate["passed"]:
                if not apply_pending_change_requests(cycle):
                    break
                if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                    break
                gate = baseline.evaluate_gate()
            elif apply_pending_change_requests(cycle):
                if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                    break
                gate = baseline.evaluate_gate()
            rejected_feedback = next((row for row in baseline.open_issues()
                                      if row["id"] == feedback_scope.get("issue_id")
                                      and row["status"] == "open" and row.get("failed_fixes")), None)
            if rejected_feedback:
                baseline.stop_reason = "feedback_verification_failed"
                break
            if budget_out():
                break
            if baseline.drain_issue_backlog(limit=2):
                gate = baseline.evaluate_gate()
                if gate["passed"]:
                    break
            action = baseline.next_discussion_action(
                cycle=cycle, max_cycles=max_cycles,
                repair_steps=repair_steps, max_repairs=max_repairs, gate=gate)
            if feedback_scope.get("acceptance_id") and action in {"repair", "diagnose"}:
                target_ref = feedback_scope["target_ref"]
                outside_scope = [issue for issue in baseline.open_issues()
                                 if set(issue.get("target_refs") or [baseline.issue_target_path(issue)])
                                 - {target_ref}]
                if outside_scope:
                    baseline.stop_reason = "feedback_scope_changed"
                    baseline.budget["feedback_scope_issues"] = [issue["id"] for issue in outside_scope]
                    say("验收建议的复核发现其他需求或规则需要修订，已保留审查问题")
                    break
            if action == "stop_round" and cycle >= max_cycles and not acceptance_repair_at_limit:
                open_issues = baseline.open_issues()
                if (open_issues and repair_steps < max_repairs
                        and all(row.get("status") == "open" and row.get("gate_check") == "acceptance_decidable"
                                for row in open_issues)):
                    acceptance_repair_at_limit = True
                    action = "repair"
                    say("按稳定编号修复仍无法判定的验收条目")
            if action == "publish":
                if apply_pending_change_requests(cycle):
                    if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                        break
                    gate = baseline.evaluate_gate()
                    continue
                break
            if action == "stop_budget":
                baseline.budget["exhausted"] = True
                baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
                break
            if action == "stop_round":
                baseline.budget["limit_reached"] = True
                if baseline.open_issues():
                    baseline.budget["pending_review_defects"] = [
                        row.get("id") for row in baseline.open_issues()]
                    baseline.stop_reason = baseline.stop_reason or "review_defects_pending"
                else:
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                break
            if action == "stop_candidate":
                baseline.budget["candidate_uncertain"] = [
                    row.get("id") for row in baseline.constraint_review_candidates
                    if row.get("status") in {"open", "uncertain"}]
                baseline.stop_reason = baseline.stop_reason or "verification_failed"
                break
            if action == "stop_internal":
                baseline.budget["internal_error"] = {
                    "stage": "gate", "checks": [
                        row for row in gate.get("failures") or []
                        if row.get("class") == "internal_error"]}
                baseline.stop_reason = baseline.stop_reason or "internal_error"
                break
            if action == "stop_external":
                baseline.stop_reason = baseline.stop_reason or "external_blocked"
                break
            if action == "gate_repair":
                added = baseline.ensure_structural_issues(round_no=cycle, role_id="system")
                added = added + baseline.ensure_gate_repair_issues(gate, round_no=cycle)
                gate = baseline.evaluate_gate()
                if added:
                    recovery_work_done = True
                    continue
                baseline.budget["internal_error"] = {
                    "stage": "gate", "reason": "门禁失败但没有可修复字段问题"}
                baseline.stop_reason = baseline.stop_reason or "internal_error"
                break
            if action == "candidate_review":
                if repair_steps >= max_repairs:
                    baseline.budget["limit_reached"] = True
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                    break
                repair_steps += 1
                recovery_work_done = True
                review_candidates_resume(cycle)
                gate = baseline.evaluate_gate()
                continue
            if action == "verify":
                recovery_work_done = True
                verify_pending()
                gate = baseline.evaluate_gate()
                continue
            if action == "stop_verification":
                break
            if action == "diagnose":
                recovery_work_done = True
                if run_diagnosis_resume(cycle):
                    gate = baseline.evaluate_gate()
                    break
                gate = baseline.evaluate_gate()
                continue
            if action == "repair":
                if repair_steps >= max_repairs:
                    baseline.budget["limit_reached"] = True
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                    break
                repair_steps += 1
                recovery_work_done = True
                revise_and_verify(cycle)
                gate = baseline.evaluate_gate()
                if baseline.stop_reason:
                    break
                continue
            if action == "review":
                missing_before = baseline.missing_review_roles()
                if not missing_before:
                    if cycle >= max_cycles:
                        baseline.budget["limit_reached"] = True
                        baseline.stop_reason = baseline.stop_reason or "round_limit"
                    else:
                        cycle += 1
                    break
                if cycle < max_cycles:
                    cycle += 1
                recovery_work_done = True
                review_cycle(cycle)
                gate = baseline.evaluate_gate()
                if gate["passed"]:
                    continue
                if baseline.open_issues():
                    if cycle >= max_cycles:
                        baseline.budget["limit_reached"] = True
                        baseline.budget["pending_review_defects"] = [
                            row.get("id") for row in baseline.open_issues()]
                        baseline.stop_reason = baseline.stop_reason or "review_defects_pending"
                        break
                    continue
                if baseline.missing_review_roles():
                    remaining_reviews = baseline.missing_review_roles()
                    if (cycle >= max_cycles
                            or all(baseline.review_task_exhausted(role)
                                   for role in remaining_reviews)):
                        baseline.stop_reason = baseline.stop_reason or "protocol_recovery_failed"
                        break
                continue
            baseline.stop_reason = baseline.stop_reason or "no_progress"
            break

    if recovery:
        recovery["executed"] = bool(recovery_work_done)
        if not recovery["executed"]:
            if recovery.get("recovery_task") == "budget_exhausted" or baseline.budget.get("exhausted"):
                recovery["blocked_reason"] = "累计调用或时间预算已耗尽，未发起新的模型请求；需显式追加预算"
            else:
                recovery["blocked_reason"] = "当前没有可执行的恢复任务或恢复条件未满足"
        baseline.budget["recovery"] = recovery
    from .change_requests import (change_queue_lock, _sync_human_inputs_locked,
                                  sync_human_inputs)
    if (change_root / "change_requests.json").is_file():
        sync_human_inputs(change_root, baseline)
    gate = baseline.evaluate_gate()
    say("门禁检查：" + ("通过" if gate.get("passed") else "；".join(gate.get("reasons", [])[:2])))
    if not gate["passed"] and not baseline.stop_reason:
        classes = set((gate.get("failure_classes") or {}).values())
        if "human_input_blocked" in classes:
            baseline.stop_reason = "human_input_blocked"
        elif "internal_error" in classes:
            baseline.stop_reason = "internal_error"
        elif "budget_exhausted" in classes:
            baseline.budget["exhausted"] = True
            baseline.stop_reason = "budget_exhausted"
        elif "external_blocked" in classes:
            baseline.stop_reason = "external_blocked"
        elif "candidate_pending" in classes or "repair_required" in classes:
            baseline.stop_reason = "verification_failed"
        elif "review_pending" in classes:
            baseline.stop_reason = ("protocol_recovery_failed"
                                    if baseline.stop_reason in {"", "verification_output_blocked"}
                                    else baseline.stop_reason)
        else:
            baseline.stop_reason = "no_progress"
    if recovery:
        reconcile_call_ledger(call_log_paths(target), baseline.budget,
                             index_path=target / "calls_index.json")
        save_recovery(gate)

    published_now = False
    with change_queue_lock(change_root):
        _sync_human_inputs_locked(change_root, baseline, save=True)
        gate = baseline.evaluate_gate()
        if not gate["passed"] and not baseline.stop_reason:
            classes = set((gate.get("failure_classes") or {}).values())
            if "human_input_blocked" in classes:
                baseline.stop_reason = "human_input_blocked"
        if gate["passed"] and not baseline.stop_reason and baseline.status != "published":
            baseline.publish(by="agent_consensus")
            baseline.gate = baseline.evaluate_gate()
            published_now = True

    if baseline.stop_reason == "awaiting_human_input":
        baseline.status = "awaiting_human"
        baseline.gate = gate
        board.baseline = baseline.to_json()
        board.set_consensus("no_consensus", "修改预览已生成，请确认、补充或撤回。")
        board.set_termination({
            "reason": "awaiting_human_input", "label": "修改预览已生成，请确认、补充或撤回。",
            "support": 0.0, "round": baseline.budget.get("review_rounds", 0),
            "blocking": len(baseline.open_issues()), "baseline": gate,
        })
        (target / "baseline.json").write_text(
            json.dumps(baseline.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "blackboard.json").write_text(
            json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
        save_cp()
        if feedback_scope:
            publish_discussion()
        opinions = key_opinions(board)
        report = {
            "run_id": target.name, "out_dir": str(target),
            "proposal": str(target / "proposal.md"),
            "counts": {
                "claims": len(board.claims), "assumptions": len(board.assumptions),
                "objections": len(board.objections), "blocking": len(board.unresolved_blocking()),
                "options": len(board.options),
                "open_questions": len([row for row in board.open_questions
                                       if not row.get("resolution")]),
                "rounds": baseline.budget.get("review_rounds", 0),
            },
            "termination": {"reason": "awaiting_human_input",
                            "label": "修改预览已生成，请确认、补充或撤回。",
                            "support": 0.0},
            "support": option_support(board),
            "consensus": board.snapshot()["consensus"],
            "opinions": dict(Counter(row["status"] for row in opinions)),
            "warnings": list(data.get("warnings") or []),
            "direct_spec_handoff": False,
            "status": baseline.status,
            "stop_reason": baseline.stop_reason,
            "awaiting_human_input": True,
            "waiting_type": "change_preview",
            "waiting_message": "修改预览已生成，请确认、补充或撤回。",
            "gate": gate,
            "baseline": baseline.to_json(),
        }
        (target / "run.json").write_text(
            json.dumps({**report, "idea": data.get("idea"), "constraints": board.constraints,
                        "created_at": data.get("created_at"), "agent": agent.name},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        return RunResult(run_id=target.name, out_dir=target, board=board, events=events,
                         proposal_path=target / "proposal.md", report=report)

    if not gate["passed"]:
        baseline.status = "stopped"
        baseline.gate = gate
        board.baseline = baseline.to_json()
        board.set_consensus("no_consensus", "；".join(gate.get("reasons", [])[:3]) or "需求基线未通过门禁")
        board.set_termination({
            "reason": "gate_stopped", "label": board.consensus_reason(),
            "support": 0.0, "round": baseline.budget.get("review_rounds", 0),
            "blocking": len(baseline.open_issues()), "baseline": gate,
        })
        (target / "baseline.json").write_text(
            json.dumps(baseline.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "blackboard.json").write_text(
            json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
        save_cp()
        if feedback_scope:
            publish_discussion()
        if baseline.stop_reason == "feedback_verification_failed":
            issue = baseline.issue(feedback_scope["issue_id"])
            note = issue["failed_fixes"][-1].get("note") or issue["text"]
            raise ContractError("FEEDBACK_VERIFICATION_FAILED", f"建议未通过独立复核：{note}", "discussion")
        if baseline.stop_reason == "feedback_scope_changed":
            details = [f"{issue['id']} {issue['text']}" for issue in baseline.open_issues()
                       if issue["id"] in baseline.budget["feedback_scope_issues"]]
            raise ContractError("FEEDBACK_SCOPE_CHANGED",
                                "复核发现需要修订所选验收项之外的业务规则：" + "；".join(details[:3]),
                                "discussion")
        raise ContractError("REQUIREMENT_GATE_FAILED",
                            "需求基线未通过发布门禁：" + "；".join(gate.get("reasons", [])[:3]),
                            "discussion")
    if published_now:
        save_cp()
        say(f"需求基线发布：{baseline.baseline_id} v{baseline.version}")
    board.baseline = baseline.to_json()
    board.narrative = board.narrative or {
        "background": f"用户提出「{board.idea[:60]}」。需求基线已通过质量门禁并自动发布。",
        "users": "、".join(baseline.product.get("target_users") or []) or "见需求基线",
        "value": "本版范围已冻结", "tech": "以需求基线及后续规格为准",
        "ops": "", "metrics": "",
    }
    board.options = []
    board.stances = {}
    board.work_packages = []
    board.set_consensus("consensus", "需求基线通过发布门禁，自动发布")
    board.set_termination({
        "reason": "consensus", "label": "需求基线通过发布门禁，自动发布",
        "support": 0.0, "round": baseline.budget.get("review_rounds", 0),
        "blocking": len(baseline.open_issues()), "baseline": baseline.gate,
    })
    board.stage = "proposal"
    if feedback_scope:
        events.stage = "gate"
    events.emit("host", "baseline_published",
                f"需求基线 {baseline.baseline_id} v{baseline.version} 通过质量门禁并自动发布",
                object_type="baseline", object_id=baseline.baseline_id, version=board.version)
    proposal = render_proposal(board, run_id=target.name,
                               created_at=str(data.get("created_at") or ""),
                               agent_name=getattr(agent, "name", data.get("agent_name", "")))
    proposal_path = target / "proposal.md"
    proposal_path.write_text(proposal, encoding="utf-8")
    (target / "baseline.json").write_text(
        json.dumps(baseline.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")
    (target / "blackboard.json").write_text(
        json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
    (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
    opinions = key_opinions(board)
    report = {
        "run_id": target.name, "out_dir": str(target), "proposal": str(proposal_path),
        "counts": {
            "claims": len(board.claims), "assumptions": len(board.assumptions),
            "objections": len(board.objections), "blocking": len(board.unresolved_blocking()),
            "options": len(board.options),
            "open_questions": len([row for row in board.open_questions if not row.get("resolution")]),
            "rounds": baseline.budget.get("review_rounds", 0),
        },
        "termination": {"reason": board.termination["reason"], "label": board.termination["label"],
                        "support": 0.0},
        "support": option_support(board),
        "consensus": board.snapshot()["consensus"],
        "opinions": dict(Counter(row["status"] for row in opinions)),
        "warnings": list(data.get("warnings") or []),
        "direct_spec_handoff": False,
        "status": baseline.status,
        "gate": baseline.gate,
        "baseline": baseline.to_json(),
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": data.get("idea"), "constraints": board.constraints,
                    "created_at": data.get("created_at"), "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if feedback_scope:
        emit({"type": "substage_end", "phase": "discussion", "substage": "gate", "round": board.round})
    return RunResult(run_id=target.name, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)


def load_checkpoint(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError("CHECKPOINT_UNREADABLE", f"检查点不可读：{exc}", "checkpoint") from exc
    if data.get("schema_version") != 1 or not isinstance(data.get("board"), dict):
        raise ContractError("CHECKPOINT_VERSION", "检查点版本或结构不兼容", "checkpoint")
    return data


def resume_final_gate(path: str | Path, *, agent: Agent | None = None,
                      answers: dict[str, str] | None = None,
                      await_answers: bool = False,
                      on_checkpoint: Callable[[str, str], None] | None = None,
                      answer_gate: AnswerGate | None = None,
                      gate_ledger_path: str | Path | None = None,
                      handoff_to_spec: bool = False,
                      progress: Callable[[str], None] | None = None,
                      on_progress_event: Callable[[dict[str, Any]], None] | None = None,
                      change_request_root: str | Path | None = None,
                      max_rounds: int | None = None) -> RunResult:
    """加载最终门检查点，只重跑分诊、人工门、收敛和 Proposal。"""
    source = Path(path)
    data = load_checkpoint(source)
    if max_rounds is not None and int(max_rounds) > int(data.get("max_rounds") or 6):
        data["max_rounds"] = int(max_rounds)
    target = source.parent
    checkpoint_stage = str(data.get("stage") or "")
    board = Blackboard.from_snapshot(data["board"])
    # 旧闭环在重新签署前清除了原来的立场。失败恢复时使用同一检查点存下的原讨论方案。
    previous_plan = board.clarification_loop.get("revision_work", {}).get("previous_plan", {})
    for key in ("options", "narrative", "work_packages", "non_goals", "not_adopted", "stances", "reviews", "pseudo_check"):
        if key in previous_plan:
            setattr(board, key, previous_plan[key])
    board.clarification_loop = {}
    direct_handoff = handoff_to_spec and data.get("stage") in {"clarification_followup", "clarified"}
    board.stage = "clarified" if direct_handoff else "guard"
    events = EventLog()
    events.events = list(data.get("events") or [])
    events.stage = board.stage
    events.round = board.round
    agent = agent or MockAgent()
    say = progress or (lambda message: None)
    if isinstance(board.baseline, dict):
        board.stage = checkpoint_stage or board.stage
        events.stage = board.stage
        try:
            change_root = (Path(change_request_root) if change_request_root is not None else
                           (target.parent.parent if target.parent.name == "discussion" else target))
            result = _resume_with_baseline(target, data, board, events, agent=agent,
                                           progress=progress, on_progress_event=on_progress_event,
                                           change_request_root=change_root,
                                           max_rounds=max_rounds)
        except ContractError as error:
            if on_checkpoint and await_answers and answer_gate and error.code == "REQUIREMENT_GATE_FAILED":
                on_checkpoint("req_discussion_gate", "需求发布门禁未通过")
            raise
        if on_checkpoint and not handoff_to_spec:
            on_checkpoint("req_discussion_done", "讨论完成")
        return result
    merged_answers = dict(data.get("answers") or {})
    merged_answers.update(answers or {})
    for objection_id, decision in (data.get("resolutions") or {}).items():
        board.resolve_objection(objection_id, decision)

    gate = GateLedger.load(gate_ledger_path or target / "gate_ledger.json")
    checkpoint_evidence = _review_evidence(board)
    checkpoint_version = board.version
    apply_gate_answers(board, merged_answers)
    gate_cover_from_answers(board, gate)
    def persist():
        save_checkpoint(target, board, events, idea=board.idea, constraints=board.constraints,
                        answers=merged_answers, options=board.options, max_rounds=data.get("max_rounds", 6),
                        threshold=data.get("threshold", 0.7), created_at=data.get("created_at", ""),
                        agent_name=getattr(agent, "name", ""), warnings=data.get("warnings", []),
                        resolutions=data.get("resolutions"))
        (target / "blackboard.json").write_text(json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
        gate.save()

    def review_gate():
        prepare_human_gate(board, agent, events, final=True, ledger=gate, progress=say)
        apply_gate_answers(board, merged_answers)
        apply_confirmed_discussion_answers()
        gate_cover_from_answers(board, gate)
        audit_human_gate(board, agent, events, ledger=gate, progress=say,
                         reuse_approved=(board.version == checkpoint_version
                                         and _review_evidence(board) == checkpoint_evidence))
        if gate.failures() or _technical_errors(board):
            say("部分条目还需内部处理，已通过复核的人工问题可以先回答。")

    def ask():
        pending = _pending_items(board, merged_answers, reviewed=True)
        if pending:
            if on_checkpoint:
                persist()
                on_checkpoint("req_discussion_gate", "收尾澄清")
            say(f"等待人工处理：收尾澄清 {len(pending)} 项")
            received = answer_gate(pending) or {}
            merged_answers.update({item["id"]: received[item["id"]] for item in pending
                                   if has_confirmed_answer(received.get(item["id"]))})
            apply_gate_answers(board, merged_answers)
            apply_confirmed_discussion_answers()
            gate_cover_from_answers(board, gate)
            persist()
            unanswered = [item["id"] for item in pending if item["blocking"]
                          and not has_confirmed_answer(received.get(item["id"]))]
            if unanswered:
                raise ContractError("UNRESOLVED_BLOCKING", "仍需人工答复：" + "、".join(unanswered), "discussion")
            return any(has_confirmed_answer(received.get(item["id"])) for item in pending)
        return False

    def apply_confirmed_discussion_answers():
        closed = reconcile_discussion_answers(board) if handoff_to_spec else {}
        for item_id in closed:
            gate.mark(item_id, "resolved")
        if closed:
            events.emit("host", "discussion_answers_applied",
                        f"已用人工答复关闭 {len(closed)} 项讨论事项", version=board.version)

    try:
        if not direct_handoff:
            review_gate()
            apply_confirmed_discussion_answers()
            if await_answers and answer_gate:
                direct_handoff = ask() and handoff_to_spec
                if direct_handoff:
                    board.stage = "clarified"
                    persist()
    except ContractError:
        persist()
        raise
    apply_confirmed_discussion_answers()
    gate_cover_from_answers(board, gate)
    save_checkpoint(target, board, events, idea=board.idea, constraints=board.constraints,
                    answers=merged_answers, options=board.options, max_rounds=data.get("max_rounds"),
                    threshold=data.get("threshold"), created_at=data.get("created_at", ""),
                    agent_name=agent.name, warnings=data.get("warnings") or [],
                    resolutions=data.get("resolutions"))
    failures = gate.failures()
    if failures and not direct_handoff:
        raise ContractError("TECHNICAL_ERROR", gate_failure_message(failures), "discussion")
    technical = _technical_errors(board)
    if technical and not direct_handoff:
        raise ContractError("TECHNICAL_ERROR",
                            "内部整理失败：" + "、".join(row["id"] for row in technical),
                            "discussion")
    triage_questions(board, out_dir=target, events=events)
    if await_answers and not direct_handoff:
        require_resolved_blockers(board)
    board.divergence = divergence_map(board)
    termination = evaluate_termination(
        board, max_rounds=int(data["max_rounds"] if data.get("max_rounds") is not None else 6),
        threshold=float(data["threshold"] if data.get("threshold") is not None else 0.7),
        rounds_without_new=0)
    board.set_termination(termination)
    consensus = consensus_from(board, termination)
    board.set_consensus(consensus["state"], consensus["reason"])
    board.stage = "proposal"
    say(f"恢复完成：{consensus['state']} —— {consensus['reason']}")

    proposal = render_proposal(board, run_id=target.name,
                               created_at=str(data.get("created_at") or ""),
                               agent_name=getattr(agent, "name", data.get("agent_name", "")))
    proposal_path = target / "proposal.md"
    proposal_path.write_text(proposal, encoding="utf-8")
    (target / "blackboard.json").write_text(
        json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
    (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
    opinions = key_opinions(board)
    report = {
        "run_id": target.name,
        "out_dir": str(target),
        "proposal": str(proposal_path),
        "counts": {
            "claims": len(board.claims), "assumptions": len(board.assumptions),
            "objections": len(board.objections),
            "blocking": len(board.unresolved_blocking()),
            "options": len(board.options),
            "open_questions": len([row for row in board.open_questions
                                   if not row["resolution"]]),
            "rounds": termination.get("round", board.round - 1),
        },
        "termination": {"reason": termination["reason"], "label": termination["label"],
                        "support": termination["support"]},
        "support": option_support(board),
        "consensus": board.snapshot()["consensus"],
        "opinions": dict(Counter(row["status"] for row in opinions)),
        "warnings": list(data.get("warnings") or []),
        "direct_spec_handoff": direct_handoff,
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": data.get("idea"), "constraints": board.constraints,
                    "created_at": data.get("created_at"), "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if on_checkpoint and not handoff_to_spec:
        on_checkpoint("req_discussion_done", "讨论完成")
    return RunResult(run_id=target.name, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)
