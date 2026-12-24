"""共享黑板：结构化状态中心。

设计依据：文档第一部分 3.1 与第四部分 2。Agent 读写的是结构化数据而不是
整段聊天记录，写入前必须通过契约校验。
"""

from __future__ import annotations

import re
import unicodedata

from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from .contracts import (CONSENSUS_LABEL, ContractError, STANCE_LABEL,
                        new_id, validate_role_output)


def now_iso() -> str:
    """UTC 时间，秒级。文档 5.1 要求事件带时间且可追溯。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class EventLog:
    """追加式事件流，一行一个事件，便于增量拉取和回放。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.stage = ""
        self.round = 0

    def emit(self, actor: str, action: str, detail: str, *, object_type: str = "blackboard",
             object_id: str = "", version: int = 0) -> dict[str, Any]:
        event = {
            "seq": len(self.events) + 1,
            "ts": now_iso(),
            "actor": actor,
            "object_type": object_type,
            "object_id": object_id,
            "action": action,
            "detail": detail,
            "version": version,
            "stage": self.stage,
            "round": self.round,
        }
        self.events.append(event)
        return event

    def to_jsonl(self) -> str:
        import json
        return "\n".join(json.dumps(item, ensure_ascii=False) for item in self.events)


def _question_key(text: str) -> str:
    """保留子问句、数值和运算符，只归一化文本形式。"""
    value = unicodedata.normalize("NFKC", str(text or "")).casefold().strip()
    return re.sub(r"\s+", " ", value).rstrip("?.。!").strip()


def _question_topic(text: str) -> str:
    """仅归并有明确对象和独立答复维度的项目事实问法。"""
    value = re.sub(r"^(?:请问[,，]?\s*)?(?:本|这个)?(?:项目|想法)?(?:的)?", "", _question_key(text))
    scope = "first_release" if value.startswith("首版") else "project"
    value = re.sub(r"^首版的?", "", value)
    if re.fullmatch(r"交付(?:日期|时间|期限)(?:(?:是|为)?(?:哪天|何时|什么时候)|尚未明确|未确定)", value):
        return f"{scope}_delivery_date"
    if re.fullmatch(r"(?:最终)?(?:由谁验收|谁来?验收|验收人是谁)", value):
        return f"{scope}_acceptor"
    if re.fullmatch(r"(?:目标用户|目标人群)(?:是(?:谁|哪些人)|有哪些)", value):
        return f"{scope}_target_users"
    return ""


class Blackboard:
    """一次讨论的全部结构化状态。编号一律由代码分配，模型只提供内容。"""

    def __init__(self, idea: str, constraints: list[str] | None = None) -> None:
        self.idea = idea.strip()
        self.constraints = [item.strip() for item in (constraints or []) if item.strip()]
        self.assumptions: list[dict[str, Any]] = []
        self.claims: list[dict[str, Any]] = []
        self.objections: list[dict[str, Any]] = []
        self.options: list[dict[str, Any]] = []
        self.stances: dict[str, dict[str, str]] = {}
        self.decisions: list[dict[str, Any]] = []
        self.non_goals: list[dict[str, str]] = []
        self.not_adopted: list[dict[str, str]] = []
        self.open_questions: list[dict[str, Any]] = []
        self.work_packages: list[dict[str, Any]] = []
        self.narrative: dict[str, str] = {}
        self.stance_changes: list[dict[str, Any]] = []
        self.divergence: dict[str, str] = {}
        self.responses: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.termination: dict[str, Any] | None = None
        self.pseudo_check: dict[str, Any] | None = None
        self.consensus_override: dict[str, str] | None = None
        self.stage = "intake"
        self.round = 0
        self.version = 1
        self.decision_serial = 0
        self.clarification_loop: dict[str, Any] = {}
        self.history: list[dict[str, Any]] = []
        self.baseline: dict[str, Any] | None = None

    # ---------- 写入 ----------

    def add_role_output(self, raw: Any, *, role_id: str, stage: str) -> dict[str, Any]:
        """校验并写入一个角色的输出，返回归一化结果与新增编号。"""
        known = {claim["id"] for claim in self.claims}
        output = validate_role_output(
            raw, role_id=role_id, stage=stage, known_claims=known,
            known_objections={row["id"] for row in self.objections})

        assumption_ids: list[str] = []
        for row in output["assumptions"]:
            assumption = {
                "id": new_id("ASM", self.assumptions),
                "text": row["text"],
                "verify_by": row["verify_by"],
                "status": "unverified",
                "role": role_id,
                "round": self.round,
                "created_at": now_iso(),
            }
            self.assumptions.append(assumption)
            assumption_ids.append(assumption["id"])

        claim_ids: list[str] = []
        for row in output["claims"]:
            assumed = []
            for index in row["assumes"]:
                if not 0 <= index < len(assumption_ids):
                    raise ContractError(
                        "UNKNOWN_ASSUMPTION",
                        f"主张引用了本轮不存在的假设序号 {index}",
                        f"claims[{len(claim_ids)}].assumes")
                assumed.append(assumption_ids[index])
            claim = {
                "id": new_id("CLM", self.claims),
                "role": role_id,
                "stage": stage,
                "round": self.round,
                "text": row["text"],
                "reason": row["reason"],
                "evidence": row["evidence"],
                "assumes": assumed,
                "created_at": now_iso(),
            }
            if row.get("requirement_ids"):
                claim["requirement_ids"] = list(row["requirement_ids"])
            self.claims.append(claim)
            claim_ids.append(claim["id"])

        for row in output["objections"]:
            self.objections.append({
                "id": new_id("OBJ", self.objections),
                "role": role_id,
                "round": self.round,
                "target": row["target"],
                "text": row["text"],
                "consequence": row["consequence"],
                "severity": row["severity"],
                "status": "open",
                "created_at": now_iso(),
            })

        question_ids = []
        for question in output["questions"]:
            fields = question if isinstance(question, dict) else {"text": question}
            row = self.add_question(fields["text"], source=stage,
                                    blocking=fields.get("blocking", stage == "clarify"))
            if "blocking" in fields:
                row["blocking_declared"] = fields["blocking"]
            row["role"] = role_id
            row["round"] = self.round
            question_ids.append(row["id"])

        if output["position_changed"]:
            self.stance_changes.append({
                "role": role_id,
                "round": self.round,
                **output["position_changed"],
            })

        return {**output, "assumption_ids": assumption_ids, "claim_ids": claim_ids,
                "question_ids": question_ids}

    def add_question(self, text: str, *, source: str, blocking: bool = False,
                     owner: str = "human", question_id: str | None = None) -> dict[str, Any]:
        identifier = question_id or new_id("Q", self.open_questions)
        if any(row["id"] == identifier for row in self.open_questions):
            identifier = new_id("Q", self.open_questions)
        row = {
            "id": identifier,
            "text": text,
            "source": source,
            "blocking": blocking,
            "owner": owner,
            "resolution": None,
            "created_at": now_iso(),
        }
        self.open_questions.append(row)
        return row

    def resolve_question(self, question_id: str, resolution: str, *, owner: str = "human") -> None:
        for row in self.open_questions:
            if row["id"] == question_id:
                row["resolution"] = resolution
                row["owner"] = owner
                return
        raise ContractError("UNKNOWN_QUESTION", f"不存在的问题 {question_id}", "question_id")

    def resolve_objection(self, objection_id: str, resolution: str, *,
                          decider: str = "human") -> None:
        """人工裁决未解决异议。模型不能替人关闭异议。"""
        for row in self.objections:
            if row["id"] == objection_id:
                row["status"] = "resolved"
                row["resolution"] = resolution
                row["decided_by"] = decider
                row["outcome"] = "human"
                return
        raise ContractError("UNKNOWN_OBJECTION", f"不存在的异议 {objection_id}", "objection_id")

    def apply_responses(self, role_id: str, responses: list[dict[str, Any]]) -> None:
        """写入角色对异议的回应。

        接受或反驳都会关闭异议：反驳必须给出理由，不允许静默忽略；
        有条件接受保持 open，等证据或条件落地。
        """
        for row in responses:
            target = self.objection_by_id(row["objection"])
            if target["status"] != "open":
                raise ContractError("OBJECTION_CLOSED",
                                    f"异议 {target['id']} 已关闭，不能重复回应",
                                    "objection")
            target["response"] = {"role": role_id, "position": row["position"],
                                  "argument": row["argument"],
                                  "evidence": row["evidence"]}
            if row["position"] in ("accept", "refute"):
                # 接受或反驳不等于已落实修改或已复核：进入待复核，不直接关闭。
                target["status"] = "pending_verification"
                target["outcome"] = row["position"]
                target["resolution"] = row["argument"]
            self.responses.append({
                "role": role_id,
                "objection": target["id"],
                "position": row["position"],
                "argument": row["argument"],
                "evidence": row["evidence"],
                "round": self.round,
                "created_at": now_iso(),
            })

    def apply_reviews(self, role_id: str, reviews: list[dict[str, str]]) -> None:
        """写入整合复核结论。原角色没有否决权，但失真会作为阻断项上报。"""
        own = {claim["id"] for claim in self.claims if claim["role"] == role_id}
        for row in reviews:
            if row["claim"] not in own:
                raise ContractError("NOT_OWN_CLAIM",
                                    f"角色只能复核自己的论点：{row['claim']}", "claim")
            self.reviews.append({"role": role_id, **row, "round": self.round,
                                 "created_at": now_iso()})

    def objection_by_id(self, objection_id: str) -> dict[str, Any]:
        for row in self.objections:
            if row["id"] == objection_id:
                return row
        raise ContractError("UNKNOWN_OBJECTION", f"不存在异议 {objection_id}", "objection_id")

    def set_termination(self, termination: dict[str, Any]) -> None:
        self.termination = termination

    def set_pseudo_check(self, check: dict[str, Any]) -> None:
        self.pseudo_check = check

    def set_consensus(self, state: str, reason: str) -> None:
        self.consensus_override = {"state": state, "reason": reason}

    def add_option(self, *, key: str, name: str, scope: list[str], cost_days: str,
                   risk: str, tradeoffs: str, based_on: list[str]) -> dict[str, Any]:
        option = {
            "id": f"OPT-{key}",
            "key": key,
            "name": name,
            "scope": list(scope),
            "cost_days": cost_days,
            "risk": risk,
            "tradeoffs": tradeoffs,
            "based_on": list(based_on),
            "created_at": now_iso(),
        }
        self.options.append(option)
        return option

    def record_stance(self, role_id: str, option_id: str, stance: str, *,
                      reason: str = "", condition: str = "") -> None:
        if stance not in STANCE_LABEL:
            raise ContractError("INVALID_ENUM", f"未知立场 {stance}", "stance")
        if stance == "conditional" and not condition.strip():
            raise ContractError("MISSING_CONDITION", "有条件赞同必须写明条件", "condition")
        if stance == "oppose" and not reason.strip():
            raise ContractError("MISSING_REASON", "反对必须写明理由", "reason")
        self.stances.setdefault(role_id, {})[option_id] = stance
        for option in self.options:
            if option["id"] == option_id:
                option.setdefault("stance_reasons", {})[role_id] = {
                    "stance": stance, "reason": reason, "condition": condition}
                return
        raise ContractError("UNKNOWN_OPTION", f"不存在方案 {option_id}", "option_id")

    def add_decision(self, *, scope: str, choice: str, reason: str,
                     based_on: list[str] | None = None,
                     decider: str = "human") -> dict[str, Any]:
        self.decision_serial = max(self.decision_serial, max(
            (int(row["id"].split("-")[1]) for row in self.decisions
             if re.fullmatch(r"DEC-\d+", str(row.get("id", "")))), default=0)) + 1
        decision = {
            "id": f"DEC-{self.decision_serial:03d}",
            "scope": scope,
            "choice": choice,
            "reason": reason,
            "based_on": list(based_on or []),
            "decider": decider,
            "created_at": now_iso(),
        }
        self.decisions.append(decision)
        return decision

    def add_non_goal(self, item: str, reason: str) -> None:
        self.non_goals.append({"item": item, "reason": reason})

    # ---------- 派生判断 ----------

    def open_objections(self, severity: str | None = None) -> list[dict[str, Any]]:
        return [row for row in self.objections
                if row["status"] == "open" and (severity is None or row["severity"] == severity)]

    def unresolved_blocking(self) -> list[dict[str, Any]]:
        return self.open_objections("blocking")

    def consensus_state(self) -> str:
        """基础判定：阻断项未解决即不能称共识。

        流水线在收敛阶段会写入更完整的判定（含分歧分类与终止条件），
        此时以写入结果为准。
        """
        if self.consensus_override:
            return self.consensus_override["state"]
        if self.unresolved_blocking():
            return "no_consensus"
        if any(row["status"] == "unverified" and row["role"] != "tech"
               for row in self.assumptions):
            return "pending_verification"
        if any(stance == "conditional" for row in self.stances.values()
               for stance in row.values()):
            return "conditional"
        return "consensus"

    def consensus_reason(self) -> str:
        if self.consensus_override:
            return self.consensus_override["reason"]
        blocking = self.unresolved_blocking()
        if blocking:
            return f"存在 {len(blocking)} 条未解决的阻断异议（{blocking[0]['id']}）"
        if self.consensus_state() == "pending_verification":
            return "部分关键假设尚未验证"
        if self.consensus_state() == "conditional":
            return "存在有条件赞同，条件需写入确认书"
        return "无未解决阻断项，立场齐备"

    # ---------- 输出 ----------

    def checkpoint(self, label: str) -> None:
        self.history.append({"label": label, "stage": self.stage,
                             "version": self.version, "state": self.snapshot()})
        self.version += 1

    def discussion_feed(self, events: EventLog, completed: set[str]) -> dict[str, Any]:
        """只投影已入黑板的讨论记录，供运行时展示和回放。"""
        from .roles import DISCUSSION_ROLES

        order = ["clarify", "diverge", "baseline", "critique", "respond", "gate"]
        stage_keys = [*order, *sorted(completed.difference(order))]
        baseline_obj = self.baseline if isinstance(self.baseline, dict) else {}
        return deepcopy({
            "stage": self.stage, "round": self.round,
            "stages": [{"key": key, "done": key in completed} for key in stage_keys],
            "roles": [
                {"id": role.id, "name": role.name, "focus": role.focus,
                 "claims": sum(row.get("role") == role.id for row in self.claims),
                 "objections": sum(row.get("role") == role.id for row in self.objections),
                 "stances": len(self.stances.get(role.id, {})),
                 "participated": any(row.get("role") == role.id for row in self.claims)}
                for role in DISCUSSION_ROLES
            ],
            "claims": self.claims, "assumptions": self.assumptions,
            "objections": self.objections, "responses": self.responses,
            "options": self.options, "stances": self.stances, "decisions": self.decisions,
            "open_questions": self.open_questions, "events": events.events,
            "reviews": self.reviews or baseline_obj.get("reviews") or [],
            "issues": baseline_obj.get("issues") or [],
            "revisions": baseline_obj.get("revisions") or [],
            "termination": self.termination,
            "consensus": {"state": self.consensus_state(),
                          "label": CONSENSUS_LABEL[self.consensus_state()],
                          "reason": self.consensus_reason()},
        })

    def snapshot(self) -> dict[str, Any]:
        return {
            "idea": self.idea,
            "constraints": deepcopy(self.constraints),
            "assumptions": deepcopy(self.assumptions),
            "claims": deepcopy(self.claims),
            "objections": deepcopy(self.objections),
            "options": deepcopy(self.options),
            "stances": deepcopy(self.stances),
            "decisions": deepcopy(self.decisions),
            "non_goals": deepcopy(self.non_goals),
            "open_questions": deepcopy(self.open_questions),
            "stance_changes": deepcopy(self.stance_changes),
            "divergence": deepcopy(self.divergence),
            "responses": deepcopy(self.responses),
            "reviews": deepcopy(self.reviews),
            "termination": deepcopy(self.termination),
            "pseudo_check": deepcopy(self.pseudo_check),
            "not_adopted": deepcopy(self.not_adopted),
            "work_packages": deepcopy(self.work_packages),
            "narrative": deepcopy(self.narrative),
            "stage": self.stage,
            "round": self.round,
            "version": self.version,
            "clarification_loop": deepcopy(self.clarification_loop),
            "baseline": deepcopy(self.baseline),
            "decision_serial": self.decision_serial,
            "consensus": {
                "state": self.consensus_state(),
                "label": CONSENSUS_LABEL[self.consensus_state()],
                "reason": self.consensus_reason(),
            },
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> "Blackboard":
        """从持久快照恢复，只恢复数据，不重新推导决定。"""
        if not isinstance(data, dict) or not isinstance(data.get("idea"), str):
            raise ContractError("INVALID_SNAPSHOT", "黑板快照缺少 idea", "snapshot")
        board = cls(data["idea"], data.get("constraints") or [])
        for attr in ("assumptions", "claims", "objections", "options", "stances",
                     "decisions", "non_goals", "not_adopted", "open_questions",
                     "work_packages", "narrative", "stance_changes", "divergence",
                     "responses", "reviews", "termination", "pseudo_check", "history", "clarification_loop",
                     "baseline"):
            if attr in data:
                setattr(board, attr, deepcopy(data[attr]))
        board.stage = str(data.get("stage") or "guard")
        board.round = int(data.get("round") or 0)
        board.version = int(data.get("version") or 1)
        board.decision_serial = int(data.get("decision_serial") or 0)
        return board

    def claim_by_id(self, claim_id: str) -> dict[str, Any]:
        for claim in self.claims:
            if claim["id"] == claim_id:
                return claim
        raise ContractError("UNKNOWN_CLAIM", f"不存在论点 {claim_id}", "claim_id")
