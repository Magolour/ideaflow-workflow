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
from .contracts import ContractError
from .gate_ledger import GateLedger
from .human_gate import (apply_gate_answers, gate_cover_from_answers,
                         gate_failure_message, prepare_human_gate)
from .pipeline import (AnswerGate, RunResult, _pending_items, _technical_errors,
                       require_resolved_blockers, save_checkpoint)
from .proposal import render_proposal
from .triage import triage_questions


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
                      answer_gate: AnswerGate | None = None,
                      gate_ledger_path: str | Path | None = None,
                      progress: Callable[[str], None] | None = None) -> RunResult:
    """加载最终门检查点，只重跑分诊、人工门、收敛和 Proposal。"""
    source = Path(path)
    data = load_checkpoint(source)
    target = source.parent
    board = Blackboard.from_snapshot(data["board"])
    board.stage = "guard"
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
    apply_gate_answers(board, merged_answers)
    gate_cover_from_answers(board, gate)
    prepare_human_gate(board, agent, events, final=True, ledger=gate)
    apply_gate_answers(board, merged_answers)
    if await_answers and answer_gate:
        pending = _pending_items(board, merged_answers)
        if pending:
            received = answer_gate(pending) or {}
            merged_answers.update({item["id"]: received[item["id"]] for item in pending
                                   if received.get(item["id"])})
            apply_gate_answers(board, merged_answers)
    gate_cover_from_answers(board, gate)
    save_checkpoint(target, board, events, idea=board.idea, constraints=board.constraints,
                    answers=merged_answers, options=board.options, max_rounds=data.get("max_rounds"),
                    threshold=data.get("threshold"), created_at=data.get("created_at", ""),
                    agent_name=agent.name, warnings=data.get("warnings") or [],
                    resolutions=data.get("resolutions"))
    failures = gate.failures()
    if failures:
        raise ContractError("TECHNICAL_ERROR", gate_failure_message(failures), "discussion")
    technical = _technical_errors(board)
    if technical:
        raise ContractError("TECHNICAL_ERROR",
                            "内部整理失败：" + "、".join(row["id"] for row in technical),
                            "discussion")
    triage_questions(board, out_dir=target, events=events)
    if await_answers:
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
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": data.get("idea"), "constraints": board.constraints,
                    "created_at": data.get("created_at"), "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return RunResult(run_id=target.name, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)
