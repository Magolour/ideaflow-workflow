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

from .agents import Agent, MockAgent
from .blackboard import Blackboard, EventLog
from .convergence import (consensus_from, divergence_map, evaluate_termination,
                          key_opinions, option_support)
from .contracts import ContractError, has_confirmed_answer
from .gate_ledger import GateLedger
from .human_gate import (_review_evidence, apply_gate_answers, gate_cover_from_answers,
                         gate_failure_message, prepare_human_gate)
from .pipeline import (AnswerGate, RunResult, _pending_items, _technical_errors,
                       require_resolved_blockers, save_checkpoint)
from .proposal import render_proposal
from .snapshot import reconcile_discussion_answers
from .triage import triage_questions
from .question_gate import audit_human_gate
from .storage import now_iso


def _resume_with_baseline(target: Path, data: dict[str, Any], board: Blackboard,
                          events: EventLog, *, agent: Agent,
                          progress: Callable[[str], None] | None = None,
                          on_progress_event: Callable[[dict[str, Any]], None] | None = None) -> RunResult:
    """恢复路径继续未完成的基线审查/修订/复核，并同样经过发布门禁。"""
    import hashlib
    from .baseline import (Baseline, POLICY_TEXT, normalize_constraint_review_output,
                           normalize_diagnosis_output, normalize_review_output,
                           normalize_revision_output, normalize_verify_output)
    from .roles import ALL_ROLES, DISCUSSION_ROLES, SYNTHESIZER, role_card, role_doc_versions

    say = progress or (lambda message: None)

    def emit(event: dict[str, Any]) -> None:
        if on_progress_event is not None:
            on_progress_event(event)

    baseline = Baseline.from_json(board.baseline)
    recovery: dict[str, Any] = {}
    if baseline.status != "published":
        source_checkpoint = target / "checkpoint.json"
        archive_path = ""
        if source_checkpoint.is_file():
            original = source_checkpoint.read_bytes()
            digest = hashlib.sha256(original).hexdigest()[:12]
            archive_dir = target / "failed_checkpoints"
            archive_dir.mkdir(parents=True, exist_ok=True)
            archived = archive_dir / (
                f"{source_checkpoint.stem}.v{baseline.version}.{digest}.json")
            if not archived.exists():
                archived.write_bytes(original)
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
        baseline.begin_attempt(now=time.time(), reason="resume")
        if baseline.budget.get("exhausted"):
            baseline.stop_reason = "budget_exhausted"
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
                            max_rounds=int(data.get("max_rounds") or 2),
                            threshold=float(data.get("threshold") if data.get("threshold") is not None else 0.7),
                            created_at=str(data.get("created_at") or ""),
                            agent_name=str(data.get("agent_name") or getattr(agent, "name", "")),
                            warnings=list(data.get("warnings") or []),
                            resolutions=data.get("resolutions"), cache_path=cache_path)

        def call_model(stage: str, role_obj: Any, context: dict[str, Any]) -> Any:
            payload = {"stage": stage, "role": role_obj.id, "round": board.round,
                       "context": context}
            key = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
            if key in cache:
                baseline.budget["cache_hits"] = int(baseline.budget.get("cache_hits") or 0) + 1
                return cache[key]
            params = dict(context)
            params["_retry_owner"] = "pipeline"
            raw = agent.respond(stage, role_obj, params)
            cache[key] = raw
            save_cache()
            baseline.budget["total_calls"] = int(baseline.budget.get("total_calls") or 0) + 1
            baseline.budget.setdefault("calls_by_stage", {})
            baseline.budget["calls_by_stage"][stage] = int(
                baseline.budget["calls_by_stage"].get(stage, 0)) + 1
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
            draft = baseline.to_agent_json()
            grouped: dict[str, list[dict[str, Any]]] = {}
            for issue in pending:
                vid = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
                grouped.setdefault(vid, []).append(issue)
            say(f"  · 复核：{len(pending)} 项待独立复核，按角色合并为 {len(grouped)} 批")
            for vid, rows in grouped.items():
                verifier = role_card(vid)
                for index in range(0, len(rows), 4):
                    chunk = rows[index:index + 4]
                    say(f"  · 复核中：{verifier.name}（{len(chunk)} 项）")
                    cases = []
                    for issue in chunk:
                        agent_issue = next((r for r in draft["issues"] if r.get("id") == issue["id"]), None)
                        agent_rev = next((r for r in draft["revisions"]
                                          if r.get("id") == issue.get("revision_id")), None)
                        cases.append({"issue": agent_issue, "revision": agent_rev,
                                      "requirement_before": (agent_rev or {}).get("before"),
                                      "requirement_after": (agent_rev or {}).get("after")})
                    context = {"idea": board.idea, "cases": cases,
                               "issue_ids": [row["id"] for row in chunk],
                               "requirement_draft": draft}
                    emit({"type": "role_start", "phase": "discussion",
                          "substage": "respond", "role": verifier.id,
                          "round": board.round})
                    try:
                        raw = call_model("verify_fix", verifier, context)
                        checks = normalize_verify_output(raw, role_id=verifier.id, context=context)["checks"]
                    except ContractError as error:
                        emit({"type": "role_failed", "phase": "discussion",
                              "substage": "respond", "role": verifier.id,
                              "round": board.round})
                        say(f"复核批次失败：{error.message}")
                        continue
                    emit({"type": "role_done", "phase": "discussion",
                          "substage": "respond", "role": verifier.id,
                          "round": board.round})
                    say(f"  · 复核完成：{verifier.name}（{len(chunk)} 项）")
                    baseline.apply_verifications(checks, role_id=verifier.id)
                    returned = {row.get("issue_id") for row in checks}
                    missing = [row["id"] for row in chunk if row["id"] not in returned]
                    if missing:
                        baseline.apply_verifications(
                            [{"issue_id": iid, "verified": False, "note": "复核未返回该项结果"}
                             for iid in missing], role_id=verifier.id)
                    baseline.budget["verification_calls"] = int(
                        baseline.budget.get("verification_calls") or 0) + 1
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
                context = {
                    "idea": board.idea, "constraints": baseline.constraints,
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                    "review_task": "root_cause_diagnosis",
                    "round": cycle_no,
                    "issue": issue,
                    "issue_ids": [issue["id"]],
                    "diagnosis_issues": [row for row in baseline.issues
                                         if row.get("id") == issue["id"]],
                    "requirement_draft": baseline.to_agent_json(),
                    "failure_history": list(issue.get("failed_fixes") or []),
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
            draft = baseline.to_agent_json()
            agent_open = [row for row in draft["issues"]
                          if row.get("status") in {"open", "pending_verification"}]
            issue_targets = {}
            for issue_row in open_issues:
                target_path = baseline.issue_target_path(issue_row)
                issue_targets[str(issue_row.get("id"))] = {
                    "target_path": target_path,
                    "target_value": baseline.issue_target_value(issue_row),
                    "counterexample": issue_row.get("counterexample", ""),
                    "fix_attempts": int(issue_row.get("fix_attempts") or 0),
                }
            for agent_row in agent_open:
                extra = issue_targets.get(str(agent_row.get("id")))
                if extra:
                    agent_row.update(extra)
            context = {"baseline_version": baseline.version,
                       "baseline_hash": baseline.hash,
                       "requirement_draft": draft, "issues": agent_open,
                       "issue_targets": issue_targets,
                       "constraints": baseline.constraints, "policy": POLICY_TEXT,
                       "round": cycle,
                       "requirement_ids": [row["id"] for row in baseline.requirements],
                       "issue_ids": [row["id"] for row in open_issues]}
            revisions: list[dict[str, Any]] = []
            last_error = ""
            last_raw = None
            for attempt in range(2):
                attempt_context = deepcopy(context)
                if attempt:
                    attempt_context["previous_raw_output"] = last_raw
                    attempt_context["repair_error"] = f"上次修订输出格式不合格：{last_error}"
                try:
                    raw = call_model("revise_draft", SYNTHESIZER, attempt_context)
                    last_raw = raw
                    revisions = normalize_revision_output(raw, context=attempt_context)["revisions"]
                    last_error = ""
                    break
                except ContractError as error:
                    last_error = error.message
                    last_raw = getattr(error, "raw_output", last_raw)
                    say(f"协调者修订失败：{error.message}")
                    revisions = []
            baseline.budget["revision_calls"] = int(baseline.budget.get("revision_calls") or 0) + 1
            emit({"type": "role_done", "phase": "discussion",
                  "substage": "respond", "role": SYNTHESIZER.id, "round": cycle})
            if last_error and not revisions:
                emit({"type": "substage_end", "phase": "discussion",
                      "substage": "respond", "round": cycle})
                return False
            applied = baseline.apply_revisions(revisions, round_no=cycle)
            say(f"  · 修订应用：接受 {len(applied.get('applied') or [])} 项，"
                f"拒绝 {len(applied.get('rejected') or [])} 项")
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
            review_context = deepcopy({
                "idea": board.idea, "constraints": baseline.constraints,
                "baseline_version": fixed_version,
                "baseline_hash": fixed_hash,
                "requirement_draft": baseline.to_agent_json(),
                "requirement_ids": [row["id"] for row in baseline.requirements],
                "existing_issues": [
                    {"id": row["id"], "requirement_id": row["requirement_id"],
                     "field": row.get("field"), "text": row.get("text"),
                     "status": row.get("status")} for row in baseline.issues],
                "claims": [{"id": row["id"], "role": row["role"], "text": row["text"],
                            "evidence": row["evidence"]} for row in board.claims],
            })
            valid_roles = {
                str(row.get("role")) for row in baseline.reviews
                if row.get("baseline_version") == fixed_version
                and row.get("baseline_hash") == fixed_hash}
            missing_roles = [role for role in DISCUSSION_ROLES
                             if role.id not in valid_roles]
            if not missing_roles:
                return
            say(f"第 {cycle} 轮审查当前需求稿 v{fixed_version}：确定性检查 + 6 角色找缺陷"
                f"（缺失审查：{'、'.join(role.name for role in missing_roles)}）")
            emit({"type": "substage_start", "phase": "discussion",
                  "substage": "critique", "round": cycle})
            cache_hits: dict[str, Any] = {}
            to_call: list[tuple[Any, str, dict[str, Any]]] = []
            for role in missing_roles:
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
                    retry_roles.append((role, key, deepcopy(review_context), raw, error.payload()))
                    continue
                if raw is None:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    say(f"{role.name} 审查未返回有效结果")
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
                    retry_roles.append((role, key, deepcopy(review_context), raw,
                                        exc.payload()))
                    continue
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    say("需求稿在并发审查期间发生变化，丢弃旧版本审查结果，稍后重新审查")
                    break
                baseline.add_reviews(role.id, normalized["issues"], round_no=cycle)
                say(f"  · {role.name} 审查完成")
                emit({"type": "role_done", "phase": "discussion",
                      "substage": "critique", "role": role.id, "round": cycle})

            # 单个角色失败/格式错误只定向修复该角色，不重跑全部角色。
            for role, key, role_context, previous_raw, error_detail in retry_roles:
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    break
                repair_context = deepcopy(role_context)
                if previous_raw is not None:
                    repair_context["previous_raw_output"] = previous_raw
                    repair_context["previous_parse_result"] = previous_raw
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
                    continue
                try:
                    normalized = normalize_review_output(
                        raw, role_id=role.id, context=role_context)
                except ContractError as exc:
                    emit({"type": "role_failed", "phase": "discussion",
                          "substage": "critique", "role": role.id, "round": cycle})
                    say(f"{role.name} 单角色修复输出仍无效：{exc.message}")
                    continue
                if baseline.version != fixed_version or baseline.hash != fixed_hash:
                    say("需求稿在并发审查期间发生变化，丢弃旧版本审查结果，稍后重新审查")
                    break
                if key:
                    cache[key] = raw
                    save_cache()
                baseline.add_reviews(role.id, normalized["issues"], round_no=cycle)
                emit({"type": "role_done", "phase": "discussion",
                      "substage": "critique", "role": role.id, "round": cycle})
            baseline.budget["review_rounds"] = int(baseline.budget.get("review_rounds") or 0) + 1
            emit({"type": "substage_end", "phase": "discussion",
                  "substage": "critique", "round": cycle})
            save_cp()

        max_cycles = int(baseline.budget.get("limit") or 6)
        say(f"恢复需求基线：当前 v{baseline.version}，继续未完成的审查/修订/复核")
        verify_pending()
        baseline.refresh_decision_issues()
        baseline.sync_constraint_candidates()
        baseline.sync_behavior_candidates()
        baseline.ensure_issue_targets()
        gate = baseline.evaluate_gate()
        cycle = int(baseline.budget.get("review_rounds") or 0)
        repair_steps = 0
        max_repairs = max(2, max_cycles * 2)
        while not gate["passed"]:
            if budget_out():
                break
            if baseline.drain_issue_backlog(limit=2):
                gate = baseline.evaluate_gate()
                if gate["passed"]:
                    break
            action = baseline.next_discussion_action(
                cycle=cycle, max_cycles=max_cycles,
                repair_steps=repair_steps, max_repairs=max_repairs, gate=gate)
            if action == "publish":
                break
            if action == "stop_budget":
                baseline.budget["exhausted"] = True
                baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
                break
            if action == "stop_round":
                baseline.budget["limit_reached"] = True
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
                review_candidates_resume(cycle)
                gate = baseline.evaluate_gate()
                continue
            if action == "verify":
                verify_pending()
                gate = baseline.evaluate_gate()
                continue
            if action == "diagnose":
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
                revise_and_verify(cycle)
                gate = baseline.evaluate_gate()
                continue
            if action == "review":
                if cycle >= max_cycles:
                    baseline.budget["limit_reached"] = True
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                    break
                cycle += 1
                review_cycle(cycle)
                gate = baseline.evaluate_gate()
                continue
            baseline.stop_reason = baseline.stop_reason or "no_progress"
            break

    gate = baseline.evaluate_gate()
    say("门禁检查：" + ("通过" if gate.get("passed") else "；".join(gate.get("reasons", [])[:2])))
    if not gate["passed"] and not baseline.stop_reason:
        classes = set((gate.get("failure_classes") or {}).values())
        if "internal_error" in classes:
            baseline.stop_reason = "internal_error"
        elif "budget_exhausted" in classes:
            baseline.budget["exhausted"] = True
            baseline.stop_reason = "budget_exhausted"
        elif "external_blocked" in classes:
            baseline.stop_reason = "external_blocked"
        elif "candidate_pending" in classes or "repair_required" in classes:
            baseline.stop_reason = "verification_failed"
        elif "review_pending" in classes:
            baseline.stop_reason = "round_limit"
        else:
            baseline.stop_reason = "no_progress"
    if recovery:
        save_recovery(gate)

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
        raise ContractError("REQUIREMENT_GATE_FAILED",
                            "需求基线未通过发布门禁：" + "；".join(gate.get("reasons", [])[:3]),
                            "discussion")
    if baseline.status != "published":
        baseline.publish(by="agent_consensus")
        baseline.gate = baseline.evaluate_gate()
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
                      on_progress_event: Callable[[dict[str, Any]], None] | None = None) -> RunResult:
    """加载最终门检查点，只重跑分诊、人工门、收敛和 Proposal。"""
    source = Path(path)
    data = load_checkpoint(source)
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
            result = _resume_with_baseline(target, data, board, events, agent=agent,
                                           progress=progress, on_progress_event=on_progress_event)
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
                        answers=merged_answers, options=board.options, max_rounds=data.get("max_rounds", 2),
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
        board, max_rounds=int(data["max_rounds"] if data.get("max_rounds") is not None else 2),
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
