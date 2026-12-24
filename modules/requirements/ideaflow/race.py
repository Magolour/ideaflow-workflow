"""赛马执行：组级失败隔离、尝试记录与单独重试。

一次赛马不是一个事务：某组失败只影响它自己，另一组的结果照常保留。
每次尝试都写入 `attempts`，重试只挑 `failed` 的组，已完成的组不会被重跑，
因此它们的产物哈希在重试前后保持不变——这正是可以对外证明的一点。
"""

from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .contracts import ContractError, error_failure_category, failure_category
from .drafts import DESIGN_PROTOCOL_VERSION, Draft, build_draft, validate_draft
from .snapshot import Snapshot, load as load_snapshot
from .storage import content_hash, now_iso, read_json, write_json

GROUP_STATES = ("pending", "running", "done", "failed")
STATE_LABEL = {"pending": "待执行", "running": "执行中", "done": "成功", "failed": "失败"}


@dataclass
class GroupState:
    group: str
    state: str = "pending"
    attempts: int = 0
    draft_hash: str | None = None
    error: dict[str, str] | None = None
    duration_ms: int = 0
    started_at: str | None = None
    finished_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "state": self.state,
            "state_label": STATE_LABEL[self.state],
            "attempts": self.attempts,
            "draft_hash": self.draft_hash,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class Race:
    snapshot_id: str
    snapshot_version: int
    snapshot_hash: str
    groups: dict[str, GroupState]
    attempts: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=now_iso)
    drafts: dict[str, Draft] = field(default_factory=dict)
    features_fingerprint: str = ""
    protocol_version: str = DESIGN_PROTOCOL_VERSION
    derived_from: dict[str, Any] = field(default_factory=dict)

    @property
    def done_groups(self) -> list[str]:
        return [group for group, state in self.groups.items() if state.state == "done"]

    @property
    def failed_groups(self) -> list[str]:
        return [group for group, state in self.groups.items() if state.state == "failed"]

    def to_json(self) -> dict[str, Any]:
        return {
            "snapshot_ref": {"snapshot_id": self.snapshot_id,
                             "version": self.snapshot_version,
                             "hash": self.snapshot_hash},
            "created_at": self.created_at,
            "features_fingerprint": self.features_fingerprint,
            "protocol_version": self.protocol_version,
            "groups": {group: state.to_json() for group, state in self.groups.items()},
            "attempts": self.attempts,
            **({"derived_from": deepcopy(self.derived_from)} if self.derived_from else {}),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Race":
        try:
            groups = {group: GroupState(group=group,
                                        state=row.get("state", "pending"),
                                        attempts=int(row.get("attempts", 0)),
                                        draft_hash=row.get("draft_hash"),
                                        error=row.get("error"),
                                        duration_ms=int(row.get("duration_ms", 0)),
                                        started_at=row.get("started_at"),
                                        finished_at=row.get("finished_at"))
                      for group, row in payload["groups"].items()}
            return cls(snapshot_id=payload["snapshot_ref"]["snapshot_id"],
                       snapshot_version=int(payload["snapshot_ref"]["version"]),
                       snapshot_hash=payload["snapshot_ref"]["hash"],
                       groups=groups,
                       attempts=list(payload.get("attempts", [])),
                       created_at=payload.get("created_at", now_iso()),
                       features_fingerprint=str(payload.get("features_fingerprint") or ""),
                       protocol_version=str(payload.get("protocol_version") or "legacy"),
                       derived_from=deepcopy(payload.get("derived_from") or {}))
        except KeyError as error:
            raise ContractError("INVALID_RACE", f"赛马记录缺少字段 {error}", "race") from None


def _record_attempt(race: Race, group: str, attempt: int, state: GroupState,
                    started: float, outcome: dict[str, Any]) -> None:
    race.attempts.append({
        "group": group,
        "attempt": attempt,
        "state": outcome["state"],
        "at": state.started_at,
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "hash": outcome.get("hash"),
        "error": outcome.get("error"),
    })


_TERMINAL_GROUP_ERRORS = {
    "DRAFT_DESIGN_INCOMPLETE", "DRAFT_DESIGN_MISSING",
    "CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_TIMEOUT",
    "CLI_START_FAILED", "MODEL_AUTH_REQUIRED", "MODEL_AUTH_FAILED",
    "MODEL_QUOTA", "LLM_NOT_CONFIGURED", "LLM_UNAVAILABLE",
}


def _terminal_group_error(race: Race, group: str) -> bool:
    error = race.groups[group].error or {}
    code = str(error.get("code") or "")
    category = str(error.get("failure_class") or "") or failure_category(
        code, message=str(error.get("message") or ""),
        detail=error.get("detail"), cause=error.get("cause"))
    if category == "provider":
        return code not in {"LLM_BAD_JSON", "LLM_BAD_OUTPUT", "CLI_BAD_OUTPUT"}
    return code in {"DRAFT_DESIGN_INCOMPLETE", "DRAFT_DESIGN_MISSING"}


def _draft_from_preserved_error(state: GroupState, error: dict[str, Any],
                                snapshot: Snapshot,
                                expected_fingerprint: str = "") -> Draft | None:
    detail = error.get("detail") if isinstance(error.get("detail"), dict) else {}
    preserved = detail.get("preserved") if isinstance(detail.get("preserved"), dict) else {}
    payload = preserved.get("draft") if isinstance(preserved.get("draft"), dict) else None
    if isinstance(payload, dict):
        try:
            draft = Draft.from_json(payload)
        except ContractError:
            return None
    elif isinstance(preserved.get("decisions"), list) and isinstance(preserved.get("design"), dict):
        from .drafts import GROUPS, DESIGN_PROTOCOL_VERSION

        group = str(state.group or "")
        if group not in GROUPS:
            return None
        draft = Draft(
            draft_id=f"DRAFT-{group}", group=group, group_name=GROUPS[group].name,
            objective=GROUPS[group].objective,
            snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
            snapshot_hash=snapshot.hash,
            summary=f"{GROUPS[group].name}：保留失败草案有效内容",
            decisions=deepcopy(preserved.get("decisions") or []),
            claims=deepcopy(preserved.get("claims") or []),
            assumptions=deepcopy(preserved.get("assumptions") or []),
            risks=deepcopy(preserved.get("risks") or []),
            constraints_checked=deepcopy(preserved.get("constraints_checked") or []),
            packages=deepcopy(preserved.get("packages") or []),
            estimate=deepcopy(preserved.get("estimate") or {}),
            attempt=max(1, int(state.attempts or 0)),
            design=deepcopy(preserved.get("design") or {}),
            features_fingerprint=expected_fingerprint,
            protocol_version=DESIGN_PROTOCOL_VERSION,
        )
    else:
        return None
    if (str(draft.snapshot_id) != str(snapshot.snapshot_id)
            or int(draft.snapshot_version) != int(snapshot.version)
            or str(draft.snapshot_hash) != snapshot.hash):
        return None
    if expected_fingerprint and draft.features_fingerprint != expected_fingerprint:
        return None
    candidates: list[dict[str, Any]] = []
    if isinstance(detail.get("working_candidate"), dict):
        candidates.append(detail["working_candidate"])
    for row in reversed(detail.get("rejected_candidates") or []):
        if isinstance(row, dict) and isinstance(row.get("candidate"), dict):
            candidates.append({"design": row["candidate"],
                               "hash": row.get("candidate_hash"),
                               "snapshot_ref": row.get("snapshot_ref")})
    for candidate in candidates:
        design = candidate.get("design")
        if not isinstance(design, dict):
            continue
        expected_hash = str(candidate.get("hash") or "")
        if expected_hash and content_hash(design) != expected_hash:
            continue
        reference = candidate.get("snapshot_ref") if isinstance(
            candidate.get("snapshot_ref"), dict) else {}
        if reference and (
                str(reference.get("snapshot_id") or "") != str(snapshot.snapshot_id)
                or int(reference.get("version") or 0) != int(snapshot.version)
                or str(reference.get("hash") or "") != snapshot.hash):
            continue
        draft.design = deepcopy(design)
        break
    return draft


def _preserved_resume_draft(state: GroupState, snapshot: Snapshot,
                            expected_fingerprint: str = "",
                            race: Race | None = None) -> Draft | None:
    errors: list[dict[str, Any]] = []
    current = state.error if isinstance(state.error, dict) else {}
    if current:
        errors.append(current)
    if race is not None:
        for row in reversed(race.attempts or []):
            if row.get("group") != state.group:
                continue
            error = row.get("error")
            if isinstance(error, dict):
                errors.append(error)
    seen: set[int] = set()
    for error in errors:
        if id(error) in seen:
            continue
        seen.add(id(error))
        draft = _draft_from_preserved_error(state, error, snapshot, expected_fingerprint)
        if draft is not None:
            return draft
    return None


def _repair_resumed_draft(draft: Draft, snapshot: Snapshot, group: str,
                          agent: Any | None, features: dict[str, Any] | None,
                          attempt: int) -> tuple[Draft, bool]:
    from .drafts import (GROUPS, _repair_draft_design, design_contract_problems,
                         group_context, validate_draft)

    resumed = deepcopy(draft)
    resumed.attempt = attempt
    issues = design_contract_problems(resumed, snapshot)
    if issues:
        if agent is None:
            raise ContractError(
                "DRAFT_DESIGN_INCOMPLETE",
                "缺少模型，无法定向修复失败草案设计："
                + "；".join(str(row.get("issue") or "") for row in issues[:4]),
                "design",
                detail={
                    "stage": "design_pending",
                    "draft_id": resumed.draft_id,
                    "design_repair_tasks": deepcopy(issues),
                    "preserved": {
                        "draft": resumed.to_json(),
                        "decisions": deepcopy(resumed.decisions),
                        "claims": deepcopy(resumed.claims),
                        "packages": deepcopy(resumed.packages),
                        "estimate": deepcopy(resumed.estimate),
                        "design": deepcopy(resumed.design),
                    },
                    "recoverable": True,
                },
            )
        view = group_context(snapshot, GROUPS[group], features=features)
        _repair_draft_design(resumed, snapshot, agent, view, group, features)
        resumed = deepcopy(resumed)
    validate_draft(resumed, snapshot)
    return resumed, True


def _attempt(race: Race, snapshot: Snapshot, group: str, attempt: int,
             *, simulate_failure: bool = False, agent: Any | None = None,
             features: dict[str, Any] | None = None,
             notify: Any | None = None,
             resume_draft: Draft | None = None,
             directory: str | Path | None = None) -> None:
    state = race.groups[group]
    state.state = "running"
    state.attempts = attempt
    state.started_at = now_iso()
    started = time.perf_counter()

    try:
        if simulate_failure:
            raise ContractError("SIMULATED_FAILURE",
                                f"{group} 组第 {attempt} 次尝试被模拟为失败", "group")
        if resume_draft is not None:
            draft, _ = _repair_resumed_draft(
                resume_draft, snapshot, group, agent, features, attempt)
        else:
            draft = build_draft(snapshot, group, attempt=attempt, agent=agent,
                                features=features, notify=notify, directory=directory)
    except ContractError as error:
        state.state = "failed"
        category = error_failure_category(error)
        state.error = {"code": error.code, "message": error.message, "path": error.path,
                       "failure_class": category}
        if error.detail is not None:
            state.error["detail"] = error.detail
        if error.cause is not None:
            state.error["cause"] = deepcopy(error.cause)
        if error.stage:
            state.error["stage"] = error.stage
        outcome = {"state": "failed", "error": state.error}
    except Exception as error:  # noqa: BLE001 - 任何异常都归到组级失败，不中断其他组
        state.state = "failed"
        state.error = {"code": "INTERNAL_ERROR",
                       "message": f"{type(error).__name__}: {error}", "path": "",
                       "failure_class": "internal"}
        outcome = {"state": "failed", "error": state.error}
    else:
        state.state = "done"
        state.error = None
        state.draft_hash = draft.hash
        race.drafts[group] = draft
        outcome = {"state": "done", "hash": draft.hash}

    state.duration_ms = int((time.perf_counter() - started) * 1000)
    state.finished_at = now_iso()
    _record_attempt(race, group, attempt, state, started, outcome)


def run_race(snapshot: Snapshot, *, groups: tuple[str, ...] = ("A", "B"),
             fail_groups: dict[str, int] | None = None, max_attempts: int = 1,
             on_attempt: Callable[[Race, str, int], None] | None = None,
             agent: Any | None = None,
             features: dict[str, Any] | None = None,
             directory: str | Path | None = None,
             notify: Any | None = None) -> Race:
    """跑一次赛马。`fail_groups={"B": 1}` 表示 B 组首次尝试注入一次失败。"""
    if snapshot.status != "confirmed":
        raise ContractError("SNAPSHOT_NOT_CONFIRMED", "开始赛马前必须先确认快照", "status")
    if max_attempts < 1:
        raise ContractError("INVALID_FIELD", "max_attempts 至少为 1", "max_attempts")

    remaining = {group: int((fail_groups or {}).get(group, 0)) for group in groups}
    fingerprint = ""
    if isinstance(features, dict):
        from .features import features_fingerprint

        fingerprint = features_fingerprint(features)
    race = Race(snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
                snapshot_hash=snapshot.hash,
                groups={group: GroupState(group=group) for group in groups},
                features_fingerprint=fingerprint,
                protocol_version=DESIGN_PROTOCOL_VERSION)

    for group in groups:
        for attempt in range(1, max_attempts + 1):
            simulate = remaining[group] > 0
            if simulate:
                remaining[group] -= 1
            _attempt(race, snapshot, group, attempt, simulate_failure=simulate,
                     agent=agent, features=features, notify=notify, directory=directory)
            if directory is not None:
                save_race(race, directory)
            if on_attempt is not None:
                on_attempt(race, group, attempt)
            if race.groups[group].state == "done":
                break
            if race.groups[group].state == "failed" and _terminal_group_error(race, group):
                break
    return race


def save_race(race: Race, directory: str | Path) -> Path:
    root = Path(directory)
    for draft in race.drafts.values():
        write_json(root / "drafts" / f"{draft.draft_id}.json", draft.to_json())
    return write_json(root / "race.json", race.to_json())


def load_race(directory: str | Path) -> Race:
    return Race.from_json(read_json(Path(directory) / "race.json"))


def _features_fingerprint(features: Any) -> str:
    if not isinstance(features, dict):
        return ""
    from .features import features_fingerprint

    return features_fingerprint(features)


def race_binding_problems(race: Race, snapshot: Snapshot, features: Any = None,
                          *, protocol_version: str = DESIGN_PROTOCOL_VERSION,
                          include_drafts: bool = True) -> list[str]:
    """核对赛马记录是否为当前快照、功能和设计协议的同一版产物。"""
    problems: list[str] = []
    if int(getattr(snapshot, "hash_version", 2) or 2) < 2:
        problems.append("需求快照使用旧哈希规则，不能静默复用为当前下游来源")
    if (str(race.snapshot_id) != str(snapshot.snapshot_id)
            or int(race.snapshot_version) != int(snapshot.version)
            or str(race.snapshot_hash) != snapshot.hash):
        problems.append("赛马绑定的需求快照与当前快照不一致")
    if str(race.protocol_version or "") != str(protocol_version):
        problems.append("赛马草案协议版本与当前设计协议不一致")
    expected = _features_fingerprint(features) if features is not None else race.features_fingerprint
    if expected and str(race.features_fingerprint or "") != str(expected):
        problems.append("赛马绑定的功能清单指纹与当前功能清单不一致")
    for group, draft in (sorted(race.drafts.items()) if include_drafts else []):
        if (str(draft.snapshot_id) != str(snapshot.snapshot_id)
                or int(draft.snapshot_version) != int(snapshot.version)
                or str(draft.snapshot_hash) != snapshot.hash):
            problems.append(f"{draft.draft_id} 绑定的需求快照已失效")
        if expected and str(draft.features_fingerprint or "") != str(expected):
            problems.append(f"{draft.draft_id} 绑定的功能清单指纹已变化")
        if str(draft.protocol_version or "") != str(protocol_version):
            problems.append(f"{draft.draft_id} 的草案协议版本已变化")
        state = race.groups.get(group)
        if state is not None and state.state == "done" and state.draft_hash != draft.hash:
            problems.append(f"{draft.draft_id} 的内容哈希与赛马记录不一致")
    return problems


def load_drafts(race: Race, directory: str | Path) -> None:
    """把已成功组的草案读回内存，重试时不需要重跑它们。"""
    root = Path(directory)
    for group, state in race.groups.items():
        if state.state != "done":
            continue
        path = root / "drafts" / f"DRAFT-{group}.json"
        if path.exists():
            draft = Draft.from_json(read_json(path))
            if (draft.snapshot_id != race.snapshot_id
                    or draft.snapshot_version != race.snapshot_version
                    or draft.snapshot_hash != race.snapshot_hash):
                continue
            race.drafts[group] = draft


def _inheritable_draft(draft: Draft, snapshot: Snapshot) -> bool:
    """结构/引用完整即可继承；设计缺口留给后续定向设计修复处理。"""
    try:
        validate_draft(draft, snapshot)
        return True
    except ContractError as error:
        return error.code == "DRAFT_DESIGN_INCOMPLETE"


def inherit_race_for_derived_snapshot(directory: str | Path, old_snapshot: Snapshot,
                                      snapshot: Snapshot, *, features: Any = None,
                                      reason: str = "") -> Race | None:
    """业务内容未变时把已完成草案/赛马派生到新快照版本，不重调模型。"""
    if not snapshot.inherits_from(old_snapshot):
        return None
    root = Path(directory)
    if not (root / "race.json").is_file():
        return None
    try:
        race = load_race(root)
        if (str(race.snapshot_id) != str(old_snapshot.snapshot_id)
                or int(race.snapshot_version) != int(old_snapshot.version)
                or str(race.snapshot_hash) != old_snapshot.hash):
            return None
        fingerprint = _features_fingerprint(features) if features is not None else race.features_fingerprint
        if (fingerprint and race.features_fingerprint
                and str(race.features_fingerprint) != str(fingerprint)):
            return None
        old_drafts: dict[str, Draft] = {}
        for group, state in race.groups.items():
            if state.state != "done":
                continue
            path = root / "drafts" / f"DRAFT-{group}.json"
            if not path.exists():
                continue
            draft = Draft.from_json(read_json(path))
            if (str(draft.snapshot_id) != str(old_snapshot.snapshot_id)
                    or int(draft.snapshot_version) != int(old_snapshot.version)
                    or str(draft.snapshot_hash) != old_snapshot.hash):
                continue
            if state.draft_hash != draft.hash:
                continue
            if not _inheritable_draft(draft, old_snapshot):
                continue
            old_drafts[group] = draft
        derivation = {
            "derivation": "acceptance_normalization",
            "reason": reason or "业务内容未变，仅验收解析协议派生",
            "source_snapshot_ref": {"snapshot_id": old_snapshot.snapshot_id,
                                    "version": old_snapshot.version,
                                    "hash": old_snapshot.hash},
            "source_race_snapshot_ref": race.to_json()["snapshot_ref"],
            "model_called": False,
            "at": now_iso(),
        }
        derived = Race(snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
                       snapshot_hash=snapshot.hash, groups={}, attempts=deepcopy(race.attempts),
                       created_at=now_iso(), features_fingerprint=fingerprint,
                       protocol_version=race.protocol_version, derived_from=derivation)
        archive = root / f"race.v{old_snapshot.version}.json"
        if not archive.exists():
            write_json(archive, race.to_json())
        for group, state in race.groups.items():
            new_state = GroupState(group=group, state=state.state, attempts=state.attempts,
                                   draft_hash=state.draft_hash, error=deepcopy(state.error),
                                   duration_ms=state.duration_ms, started_at=state.started_at,
                                   finished_at=state.finished_at)
            draft = old_drafts.get(group)
            if state.state == "done":
                if draft is None:
                    new_state.state = "failed"
                    new_state.error = {"code": "SOURCE_BINDING_MISMATCH",
                                       "message": f"{group} 组草案缺失或不满足派生继承条件",
                                       "path": "drafts"}
                else:
                    archived = root / "drafts" / f"DRAFT-{group}.v{old_snapshot.version}.json"
                    if not archived.exists():
                        write_json(archived, draft.to_json())
                    inherited = replace(
                        deepcopy(draft), snapshot_version=snapshot.version,
                        snapshot_hash=snapshot.hash, features_fingerprint=fingerprint,
                        derived_from={"derivation": "acceptance_normalization",
                                      "reason": derivation["reason"],
                                      "source_draft_id": draft.draft_id,
                                      "source_draft_hash": draft.hash,
                                      "source_snapshot_ref": derivation["source_snapshot_ref"],
                                      "model_called": False, "at": now_iso()})
                    try:
                        valid = _inheritable_draft(inherited, snapshot)
                    except ContractError as error:
                        valid = False
                        new_state.state = "failed"
                        new_state.error = {"code": error.code, "message": error.message,
                                           "path": error.path}
                    if valid:
                        derived.drafts[group] = inherited
                        new_state.state = "done"
                        new_state.draft_hash = inherited.hash
                        new_state.error = None
                    elif new_state.state != "failed":
                        new_state.state = "failed"
                        new_state.error = {"code": "SOURCE_BINDING_MISMATCH",
                                           "message": f"{group} 组草案不满足派生继承条件",
                                           "path": "drafts"}
            derived.groups[group] = new_state
        save_race(derived, root)
        return derived
    except (OSError, ValueError, TypeError, KeyError, ContractError):
        return None


def retry_failed(directory: str | Path, *, max_attempts: int = 1,
                 agent: Any | None = None,
                 features: dict[str, Any] | None = None,
                 protocol_version: str = DESIGN_PROTOCOL_VERSION,
                 notify: Any | None = None) -> Race:
    """只重跑失败或绑定失效的组；已完成的组不重跑，产物哈希保持不变。"""
    root = Path(directory)
    race = load_race(root)
    snapshot = load_snapshot(root)
    if features is None and (root / "features.json").is_file():
        payload = read_json(root / "features.json")
        state_path = root / "features_state.json"
        state = read_json(state_path) if state_path.is_file() else {}
        if not isinstance(payload, dict) or not isinstance(state, dict):
            raise ContractError("SOURCE_BINDING_MISMATCH",
                                "features.json 缺少可核对的当前绑定", "features")
        source = state.get("source") if isinstance(state.get("source"), dict) else {}
        if (str(state.get("features_hash") or "") != _features_fingerprint(payload)
                or str(source.get("snapshot_hash") or "") != snapshot.hash):
            raise ContractError("SOURCE_BINDING_MISMATCH",
                                "features.json 与当前快照或内容指纹不一致，不能复用", "features")
        features = payload
    expected_fingerprint = _features_fingerprint(features)
    binding = race_binding_problems(race, snapshot, features, protocol_version=protocol_version)
    if binding and (
            any("旧哈希规则" in problem for problem in binding)
            or race.snapshot_id != snapshot.snapshot_id
            or race.snapshot_version != snapshot.version
            or race.snapshot_hash != snapshot.hash
            or (expected_fingerprint and race.features_fingerprint
                and race.features_fingerprint != expected_fingerprint)
            or race.protocol_version != protocol_version):
        raise ContractError("SOURCE_BINDING_MISMATCH",
                            "赛马记录与当前快照/功能/协议不一致，不能复用：" + "；".join(binding[:3]),
                            "race")
    load_drafts(race, root)
    expected_fingerprint = (expected_fingerprint or race.features_fingerprint
                            or _features_fingerprint(features))
    for group, state in race.groups.items():
        if state.state != "done":
            continue
        draft = race.drafts.get(group)
        if draft is None:
            state.state = "failed"
            state.error = {"code": "SOURCE_BINDING_MISMATCH",
                           "message": f"{group} 组草案文件缺失或绑定失效", "path": "drafts"}
            continue
        invalid = []
        if (draft.snapshot_id != snapshot.snapshot_id
                or draft.snapshot_version != snapshot.version
                or draft.snapshot_hash != snapshot.hash):
            invalid.append("snapshot")
        if expected_fingerprint and draft.features_fingerprint != expected_fingerprint:
            invalid.append("features")
        if draft.protocol_version != protocol_version:
            invalid.append("protocol")
        if state.draft_hash != draft.hash:
            invalid.append("hash")
        if invalid:
            state.state = "failed"
            state.error = {"code": "SOURCE_BINDING_MISMATCH",
                           "message": f"{group} 组草案绑定失效（{'、'.join(invalid)}）",
                           "path": "drafts"}
            race.drafts.pop(group, None)
            state.draft_hash = None
    race.features_fingerprint = expected_fingerprint
    race.protocol_version = protocol_version
    unfinished = [group for group, state in race.groups.items()
                  if state.state != "done"]
    for group in unfinished:
        start_attempt = race.groups[group].attempts + 1
        for attempt in range(start_attempt, start_attempt + max_attempts):
            state = race.groups[group]
            resume_draft = _preserved_resume_draft(state, snapshot, expected_fingerprint, race=race)
            _attempt(race, snapshot, group, attempt, agent=agent, features=features,
                     notify=notify, resume_draft=resume_draft, directory=root)
            save_race(race, root)
            if race.groups[group].state == "done":
                break
            if race.groups[group].state == "failed" and _terminal_group_error(race, group):
                break
    save_race(race, root)
    return race


def unchanged_groups(before: Race, after: Race) -> dict[str, bool]:
    """重试前后，已成功组的哈希是否保持不变。"""
    result: dict[str, bool] = {}
    for group, state in after.groups.items():
        if state.state != "done":
            continue
        previous = before.groups.get(group)
        if previous is None or previous.state != "done":
            continue
        result[group] = previous.draft_hash == state.draft_hash
    return result
