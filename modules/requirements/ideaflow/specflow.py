"""规格流程编排：快照 → 两组草案 → 评审 → 规格 → 自审查 → 修订 → 升级 → 导出。

Web 工作台和命令行都调用这里，保证两条入口产出同一套文件与同一份结论。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .agents import MockAgent
from .artifacts import deliver
from .audit import audit_spec, save_audit
from .contracts import CONSENSUS_LABEL, ContractError
from .convergence import key_opinions
from .features import claim_requirements, synthesize
from .pipeline import require_resolved_blockers, run as run_discussion
from .proposal import render_proposal
from .pipeline import slugify
from .race import run_race, save_race
from .reviews import review_all
from .replay import append as append_replay, record_spec
from .roles import DISCUSSION_ROLES
from .revisions import save_revisions, scope_revision
from .snapshot import build, save
from .spec import build_signed_spec, save_spec
from .prd import save_prd
from .ai_srs import case_is_concrete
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


def run(raw_text: str, constraints: list[str] | None = None, *,
        out_dir: str | Path = "runs", confirm: str | None = None,
        sign_snapshot: Callable[[Any], str] | None = None,
        case_name: str | None = None, progress: Progress | None = None,
        agent: Any | None = None, discuss: bool = False,
        discussion_mode: str = "auto", discuss_rounds: int = 2, answers: dict[str, str] | None = None,
        on_progress_event: Callable[[dict[str, Any]], None] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
        await_answers: bool = False,
        answer_gate: Callable[[list[dict[str, Any]]], dict[str, str]] | None = None,
        ai_srs: bool | None = None,
        on_run_dir: Callable[[Path], None] | None = None,
        cache_path: str | Path | None = None,
        target_dir: str | Path | None = None,
        gate_ledger_path: str | Path | None = None) -> SpecFlowResult:
    if ai_srs is None:
        ai_srs = discuss and agent is not None and not isinstance(agent, MockAgent)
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
        say("先跑讨论：澄清 → 六角色发散 → 批判/回应 → 整合 → 签署")
        if agent is None:
            agent = MockAgent()
            agent.bind_run(target)
        # 离线模板保留原有演示习惯；真实规格必须裁决所有阻断后才能收敛。
        needs_resolution = await_answers or (agent is not None and not isinstance(agent, MockAgent))
        discussion = run_discussion(raw_text, constraints=constraints,
                                    out_dir=target / "discussion", agent=agent,
                                    max_rounds=discuss_rounds, progress=progress,
                                    discussion_mode=discussion_mode,
                                    answers=answers, on_progress_event=on_progress_event,
                                    wait_if_paused=wait_if_paused,
                                    await_answers=needs_resolution,
                                    answer_gate=answer_gate if await_answers else None,
                                    replay_root=target, keep_internal_blockers=ai_srs,
                                    cache_path=cache_path,
                                    gate_ledger_path=gate_ledger_path)
        board = discussion.board
        require_resolved_blockers(board)
        _merge_ai_calls(discussion.out_dir, target / "ai_calls.jsonl")
        if agent is not None and hasattr(agent, "bind_run"):
            agent.bind_run(target)
        say(f"讨论完成：{len(board.claims)} 条主张、"
            f"{len(board.unresolved_blocking())} 条未解决阻断")
        proposal_markdown = render_proposal(
            board, run_id=run_id, created_at=now_iso(),
            agent_name=getattr(agent, "name", "mock") if agent else "mock")
        (target / "proposal.md").write_text(proposal_markdown, encoding="utf-8")
        emit_progress({"type": "spec_step_end", "phase": "discussion", "spec_step": "discussion"})

    emit_progress({"type": "spec_step_start", "phase": "snapshot", "spec_step": "snapshot"})
    snapshot = build(raw_text, constraints=constraints, board=board, ai_srs=ai_srs,
                     include_candidates=False)
    if not snapshot.requirements:
        raise ContractError("EMPTY_REQUIREMENTS", "请至少明确一条功能需求", "requirements")
    feature_payload = None
    claim_refs: dict[str, list[str]] = {}
    if discuss:
        emit_progress({"type": "spec_step_start", "phase": "snapshot", "spec_step": "features"})
        feature_agent = agent or MockAgent()
        feature_payload = synthesize(raw_text, snapshot, board, pausable(feature_agent), target,
                                     ai_srs=ai_srs)
        claim_refs = claim_requirements(snapshot, board)
        say(f"功能清单：{len(feature_payload['features'])} 条功能")
        emit_progress({"type": "spec_step_end", "phase": "snapshot", "spec_step": "features"})

    if ai_srs and feature_payload:
        # AI 提议的场景只在签字前进入清单。显式验收条件优先。
        for item in snapshot.requirements:
            if not item["acceptance"]:
                item["acceptance"] = list(dict.fromkeys(
                    f"输入：{case['input']} → 预期：{case['expected']}"
                    for feature in feature_payload["features"]
                    for case in feature.get("acceptance_cases", [])
                    if item["id"] in case["requirement_ids"] and case_is_concrete(case)))
        snapshot.history[0]["hash"] = snapshot.hash
    if target_dir and (target / "snapshot.json").is_file():
        from .snapshot import load
        saved_snapshot = load(target)
        if (saved_snapshot.hash != snapshot.hash or saved_snapshot.raw_text != raw_text
                or saved_snapshot.status != "confirmed"
                or (confirm is not None and confirm.strip() != saved_snapshot.confirmed_by)):
            raise ContractError("STALE_PRD", "重试不能变更已签核内容或确认人", "snapshot")
        snapshot = saved_snapshot
    else:
        if sign_snapshot:
            confirm = sign_snapshot(snapshot)
        snapshot = snapshot.confirm(confirm)
    prd_markdown = save_prd(snapshot, target)
    save(snapshot, target)
    counts = snapshot.counts()
    append_replay(target, "snapshot", "snapshot_created", f"快照 {snapshot.snapshot_id} v{snapshot.version}",
                  snapshot={**snapshot.to_json(), "id": snapshot.snapshot_id, "counts": counts})
    append_replay(target, "snapshot", "snapshot_confirmed", f"已确认快照 v{snapshot.version}",
                  actor=snapshot.confirmed_by, snapshot=snapshot.to_json())
    say(f"快照 {snapshot.snapshot_id} v{snapshot.version}："
        f"{counts['requirement']} 条要求、{counts['constraint']} 条约束、"
        f"{counts['open']} 个待澄清")
    emit_progress({"type": "spec_step_end", "phase": "snapshot", "spec_step": "snapshot"})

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

    emit_progress({"type": "spec_step_start", "phase": "spec", "spec_step": "spec"})
    spec = build_signed_spec(snapshot, race.drafts, reviews, features=feature_payload,
                      claim_refs=claim_refs, ai_srs=ai_srs)
    write_json(target / "review.json", reviews)
    save_spec(spec, target)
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

    if ai_srs and not audit["passed"] and any(
            row["type"].startswith(("COVERAGE_", "SRS_INTERFACE", "SRS_TRACE", "CONSTRAINT_VIOLATION"))
            for row in audit["issues"]):
        say("AI-SRS 规格未通过，按审查依据补齐接口、用例或需求引用后复审一次")
        try:
            repaired_features = synthesize(
                raw_text, snapshot, board, pausable(feature_agent), target, ai_srs=True,
                repair_issues=audit["issues"], previous_features=feature_payload["features"],
                publish=False)
            repaired = build_signed_spec(snapshot, race.drafts, reviews, features=repaired_features,
                                  claim_refs=claim_refs, ai_srs=True)
            repaired = replace(repaired, version=spec.version + 1)
            recheck = audit_spec(repaired, snapshot)
        except ContractError as error:
            say(f"AI-SRS 自动复审未完成：{error.code}")
        else:
            if recheck["passed"] or recheck["counts"]["blocking"] < audit["counts"]["blocking"]:
                spec, audit, feature_payload = repaired, recheck, repaired_features
                audit["spec_version"] = spec.version
                audits.append(audit)
                write_json(target / "features.json", feature_payload)
                save_spec(spec, target)
                save_audit(audit, target, spec.version)
            else:
                say("AI-SRS 自动修订未减少阻断，继续保留原审查结果")

    if not ai_srs and not audit["passed"]:
        try:
            revised, record, _ = scope_revision(spec, snapshot, audit)
        except ContractError as error:
            if error.code != "NO_AUTO_FIX":
                raise
        else:
            save_spec(revised, target)
            save_revisions(revised, target)
            audit = audit_spec(revised, snapshot)
            audit["spec_version"] = revised.version
            save_audit(audit, target, revised.version)
            export_spec(revised, snapshot, target)
            spec = revised
            audits.append(audit)
            say(f"自动修订 {record['id']}：承诺 {record['before']['commit_days']} → "
                f"{record['after']['commit_days']} 天")

    spec = finalize_review(spec, snapshot, audit, run_id)
    question = spec.escalation
    saved = save_reviewed_spec(spec, snapshot, target)
    if question:
        say(f"人工问题 {question['id']}：{question['question']}")

    files = {
        "json": f"spec.v{spec.version}.json",
        "markdown": f"spec.v{spec.version}.md",
        "question": "human_question.json" if question else "",
        "manifest": "manifest.json",
        "prd": "prd.md", "proposal": "proposal.md" if proposal_markdown else "",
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
    write_json(target / "flow.json", {
        "run_id": run_id, "flow": "spec", "case": case_name,
        "status": spec.status, "prd_ref": spec.prd_ref,
        "ai_calls": ai_calls, "spec": {"id": spec.spec_id, "version": spec.version,
                                        "hash": spec.hash},
        "question": question["id"] if question else None,
        "created_at": now_iso(),
    })

    extras: dict[str, Any] = {"race.json": race.to_json(), "review.json": reviews,
                              "flow.json": read_json(target / "flow.json")}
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
    texts = {files["markdown"]: markdown, "spec.md": markdown,
             "prd.md": prd_markdown, spec.prd_ref["file"]: prd_markdown}
    if proposal_markdown:
        texts["proposal.md"] = proposal_markdown
    deliver(target, snapshot, race.drafts, extras=extras, texts=texts)
    record_spec(target, "spec_generated")
    emit_progress({"type": "spec_step_end", "phase": "spec", "spec_step": "audit"})
    emit_progress({"type": "spec_step_start", "phase": "done", "spec_step": "done"})
    emit_progress({"type": "spec_step_end", "phase": "done", "spec_step": "done"})

    say(f"导出 {files['markdown']} ｜ 状态 {spec.status}")
    return SpecFlowResult(run_id=run_id, out_dir=target, snapshot=snapshot, race=race,
                          reviews=reviews, spec=spec, audits=audits,
                          question=question, files=files, payload=payload)



DISCUSSION_STAGES = (
    ("clarify", "澄清"), ("diverge", "独立发散"), ("critique", "结构化批判"),
    ("respond", "回应"), ("synthesize", "方案整合"), ("sign", "立场签署"),
    ("review", "复核与收敛"),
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
    return {
        "stage": board.stage,
        "round": board.round,
        "stages": [{"key": key, "label": label, "done": key in seen}
                   for key, label in DISCUSSION_STAGES],
        "roles": role_rows,
        "claims": board.claims,
        "assumptions": board.assumptions,
        "objections": board.objections,
        "options": board.options,
        "stances": board.stances,
        "decisions": board.decisions,
        "open_questions": board.open_questions,
        "reviews": board.reviews,
        "divergence": board.divergence,
        "key_opinions": key_opinions(board),
        "termination": board.termination,
        "consensus": {"state": board.consensus_state(),
                      "label": CONSENSUS_LABEL.get(board.consensus_state(),
                                                   board.consensus_state()),
                      "reason": board.consensus_reason()},
        "events": events,
        "performance": getattr(discussion, "report", {}).get("performance"),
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
        "acceptance_checks": value["acceptance_checks"],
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
                     "confirmed_by": snapshot.confirmed_by, "confirmed_at": snapshot.confirmed_at,
                     "hash": snapshot.hash, "counts": snapshot.counts(), "items": items},
        "drafts": drafts,
        "tradeoffs": tradeoffs,
        "reviews": {"prd_ref": spec.prd_ref, "drafts": review_rows, "verdict": reviews["verdict"],
                    "ranking": reviews["ranking"]},
        "spec": {
            "id": spec.spec_id, "version": spec.version, "hash": spec.hash,
            "status": spec.status,
        "ai_calls": ai_calls, "base_draft": spec.base_draft,
            "architecture": spec.architecture,
            "decisions": spec.decisions, "modules": spec.modules,
            "prd_ref": spec.prd_ref, "user_journeys": spec.user_journeys,
            "mapping": spec.mapping, "acceptance": spec.acceptance,
            "open_items": spec.open_items, "not_adopted": spec.not_adopted,
            "non_goals": spec.non_goals, "effort": spec.effort,
        },
        "audits": audits,
        "revisions": spec.revisions,
        "question": question,
        "discussion": _discussion_payload(board, discussion),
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
