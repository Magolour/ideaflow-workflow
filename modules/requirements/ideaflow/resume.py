"""从最终门检查点恢复，不重跑已完成阶段。"""

from __future__ import annotations

import json
from collections import Counter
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
                      progress: Callable[[str], None] | None = None) -> RunResult:
    """加载最终门检查点，只重跑分诊、人工门、收敛和 Proposal。"""
    source = Path(path)
    data = load_checkpoint(source)
    target = source.parent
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
                if on_checkpoint:
                    persist()
                    on_checkpoint("req_discussion_gate", "收尾澄清")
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
