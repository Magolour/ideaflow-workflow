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
from .contracts import CONSENSUS_LABEL, ContractError
from .convergence import key_opinions
from .features import claim_requirements, synthesize
from .blackboard import Blackboard, EventLog
from .pipeline import RunResult, run as run_discussion
from .proposal import render_proposal
from .prd import prd_ref, render_prd, save_prd, validate_prd
from .pipeline import slugify
from .race import load_drafts, load_race, run_race, save_race
from .resume import resume_final_gate
from .reviews import review_all
from .replay import append as append_replay, record_spec
from .roles import DISCUSSION_ROLES
from .baseline import normalize_constraint_review_output
from .revisions import (auto_repair_spec, classify_audit_issue, save_revisions,
                        scope_revision, upstream_compliance_problems)
from .roles import role_card
from .triage import is_blocking
from .snapshot import build, covered_discussion_ids, load, save
from .spec import build_spec, save_spec
from .spec_doc import export_spec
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


def _merge_ai_calls(source: Path, destination: Path) -> None:
    log = source / "ai_calls.jsonl"
    if not log.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("a", encoding="utf-8") as target:
        target.write(log.read_text(encoding="utf-8"))


def load_case(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9-]+", name or ""):
        raise ContractError("INVALID_CASE", f"非法的案例名 {name}", "case")
    path = CASES_DIR / f"{name}.md"
    if not path.exists():
        raise ContractError("CASE_NOT_FOUND", f"找不到案例 {name}", "case")
    return path.read_text(encoding="utf-8")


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
        discuss_rounds: int = 2, answers: dict[str, str] | None = None,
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
                                           gate_ledger_path=gate_ledger_path, handoff_to_spec=True)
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
                                        gate_ledger_path=gate_ledger_path, handoff_to_spec=True)
        board = discussion.board
        gate_result = (discussion.report or {}).get("gate") or {}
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
    reuse_snapshot = (resume_artifacts and (target / "snapshot.json").is_file()
                      and (not discuss or (target / "features.json").is_file()))
    if reuse_snapshot:
        snapshot = load(target / "snapshot.json")
        if baseline_data and (snapshot.status != "confirmed" or not baseline_data.get("hash")
                              or (snapshot.publication or {}).get("baseline_hash") != baseline_data["hash"]):
            raise ContractError("SOURCE_BINDING_MISMATCH", "快照与已发布需求基线不一致，不能复用", "snapshot")
        counts = snapshot.counts()
    else:
        if feedback:
            from .feedback import next_version, validate_baseline_feedback

            validate_baseline_feedback(target, baseline_data, feedback)
        snapshot = build(raw_text, constraints=constraints, board=board)
        if feedback:
            previous = load(target / f"snapshot.v{feedback['snapshot']['version']}.json")
            snapshot.version = next_version(target, "snapshot", previous.version)
            snapshot.parent_version = previous.version
            snapshot.history = [*previous.history, {
                "version": snapshot.version, "hash": snapshot.hash, "feedback_id": feedback["id"],
                "reason": feedback["reason"], "actor": feedback["actor"], "at": now_iso(),
            }]
        human_confirmed = bool(confirm and confirm.strip())
        if human_confirmed:
            snapshot = snapshot.confirm(confirm.strip())
        elif discuss and baseline_data:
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
    say(f"快照 {snapshot.snapshot_id} v{snapshot.version}："
        f"{counts['requirement']} 条要求、{counts['constraint']} 条约束、"
        f"{counts['open']} 个待澄清")
    emit_progress({"type": "spec_step_end", "phase": "snapshot", "spec_step": "snapshot"})

    feature_payload = None
    claim_refs: dict[str, list[str]] = {}
    if discuss:
        emit_progress({"type": "spec_step_start", "phase": "snapshot", "spec_step": "features"})
        feature_agent = agent or MockAgent()
        feature_payload = (read_json(target / "features.json") if reuse_snapshot else
                           synthesize(raw_text, snapshot, board, pausable(feature_agent), target))
        claim_refs = claim_requirements(snapshot, board)
        say(f"功能清单：{len(feature_payload['features'])} 条功能")
        emit_progress({"type": "spec_step_end", "phase": "snapshot", "spec_step": "features"})

    if on_checkpoint and not reuse_snapshot:
        on_checkpoint("req_snapshot_ready", "需求快照已生成")

    reuse_drafts = reuse_snapshot and all((target / name).is_file() for name in
                                          ("race.json", "review.json", "drafts/DRAFT-A.json", "drafts/DRAFT-B.json"))
    if reuse_drafts:
        race = load_race(target)
        load_drafts(race, target)
        reviews = read_json(target / "review.json")
    else:
        emit_progress({"type": "spec_step_start", "phase": "draft", "spec_step": "drafts"})
        draft_agent = None if isinstance(agent, MockAgent) else agent
        race = run_race(snapshot, max_attempts=2, agent=pausable(draft_agent))
        if race.failed_groups:
            details = []
            for group in race.failed_groups:
                error = race.groups[group].error or {}
                details.append(f"{group} {error.get('code', '')} {error.get('message', '')}".strip())
            raise ContractError("GROUP_FAILED",
                                "方案组未能完成：" + "；".join(details), "groups")
        save_race(race, target)
        append_replay(target, "draft", "draft_created", f"{len(race.drafts)} 组草案已生成",
                      drafts=[{**draft.to_json(), "attempts": race.groups[group].attempts}
                              for group, draft in sorted(race.drafts.items())],
                      tradeoffs=build_tradeoffs(snapshot, race.drafts), features=feature_payload)
        say("两组草案：" + " ｜ ".join(
            f"{group} {draft.commit_days} 天" for group, draft in sorted(race.drafts.items())))
        emit_progress({"type": "spec_step_end", "phase": "draft", "spec_step": "drafts"})

        emit_progress({"type": "spec_step_start", "phase": "review", "spec_step": "review"})
        reviews = review_all(snapshot, race.drafts)
        append_replay(target, "review", "review_completed", "多角色评审已完成", reviews=reviews)
        emit_progress({"type": "spec_step_end", "phase": "review", "spec_step": "review"})
        write_json(target / "review.json", reviews)
        if on_checkpoint:
            on_checkpoint("req_drafts_ready", "草案评审完成")

    emit_progress({"type": "spec_step_start", "phase": "spec", "spec_step": "spec"})
    if feedback:
        from .feedback import apply_spec_feedback
        spec = apply_spec_feedback(target, snapshot, race.drafts, reviews, feature_payload,
                                   claim_refs, feedback)
    else:
        spec = build_spec(snapshot, race.drafts, reviews, features=feature_payload,
                          claim_refs=claim_refs)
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
    save_spec(spec, target)
    if feedback:
        save_revisions(spec, target)
    say(f"评审整合：以 {spec.base_draft} 为基线，{len(spec.decisions)} 条决策、"
        f"{len(spec.modules)} 个模块")
    emit_progress({"type": "spec_step_end", "phase": "spec", "spec_step": "spec"})

    emit_progress({"type": "spec_step_start", "phase": "spec", "spec_step": "audit"})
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
                repair_log.append({
                    "round": repair_round, "status": "stopped",
                    "classification": classification,
                    "reason": "存在无法安全自动修复的阻断问题，转人工确认或停止",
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
    ai_calls = 0
    if log.exists():
        ai_calls = len([line for line in log.read_text(encoding="utf-8").splitlines()
                        if line.strip()])
    payload = _payload(run_id, snapshot, race, reviews, spec, audits, question, files,
                       markdown, case_name, ai_calls=ai_calls, board=board,
                       discussion=discussion, prd_markdown=prd_markdown)
    payload["repair_log"] = repair_log
    write_json(target / "repair_log.json", {"rounds": repair_log})
    write_json(target / "flow.json", {
        "run_id": run_id, "flow": "spec", "case": case_name,
        "status": spec.status,
        "stop_reason": ("" if spec.status == "confirmed" else
                        ("awaiting_approval" if spec.status == "awaiting_human"
                         else "verification_failed")),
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
