"""Mid-discussion business change requests.

The queue persists user intent and deduplicates requests.  Applying a change is
delegated to the coordinator's existing restricted-patch protocol
(``revise_draft`` + ``normalize_revision_output`` + ``Baseline.apply_revisions``)
on an atomic candidate copy; domain-specific text rewriting is intentionally not
performed here.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import os
from pathlib import Path
import time
from typing import Any, Callable

from .baseline import (Baseline, POLICY_TEXT, PRODUCT_FIELDS, REQUIREMENT_FIELDS,
                       acceptance_item_ids, allowed_references,
                       normalize_revision_output)
from .contracts import ContractError
from .roles import SYNTHESIZER, role_card
from .storage import content_hash, now_iso, read_json, write_json


HUMAN_CATEGORIES = ("change", "issue", "suggestion")
CATEGORY_ALIASES = {
    "change": "change", "requirement": "change", "explicit_change": "change",
    "explicit": "change", "must": "change", "业务变更": "change", "明确要求": "change",
    "issue": "issue", "defect": "issue", "error": "issue", "bug": "issue",
    "遗漏": "issue", "错误": "issue",
    "suggestion": "suggestion", "advice": "suggestion", "proposal": "suggestion",
    "建议": "suggestion", "普通建议": "suggestion",
}
HUMAN_STATUS_LABELS = {
    "received": "已收到", "generating_preview": "生成预览中",
    "pending_confirmation": "待确认", "candidate_pending_review": "候选待复核",
    "applied": "已落实", "needs_supplement": "需补充", "blocked": "处理受阻",
    "withdrawn": "已撤回", "not_adopted": "不采纳", "superseded": "已替代",
    # 旧运行只读兼容
    "pending": "候选待复核", "processing": "生成预览中",
    "needs_clarification": "需补充", "rejected": "处理受阻", "failed": "处理受阻",
}
CANDIDATE_STATUS_LABELS = {
    "generating": "生成预览中", "preview_ready": "预览待确认",
    "format_invalid": "格式无效", "validation_failed": "校验失败",
    "pending_verification": "候选待复核", "passed": "通过", "not_adopted": "不采纳",
    "rejected": "处理受阻",
}
FAILURE_STAGE_LABELS = {
    "preview_generation": "生成预览", "preview_confirmation": "确认预览",
    "candidate_generation": "候选补丁生成", "candidate_format": "补丁格式校验",
    "candidate_validation": "业务校验", "conflict_review": "冲突复核",
    "model_call": "模型调用", "verification": "独立复核",
    "budget_exhausted": "预算不足", "coordinator_refused": "协调者拒绝",
    "issue_flow": "问题处理流程", "preview_stale": "预览过期",
}
HUMAN_TERMINAL_STATUSES = {"applied", "not_adopted", "superseded", "withdrawn"}
HUMAN_WAITING_STATUSES = {"received", "generating_preview", "pending_confirmation",
                          "candidate_pending_review", "needs_supplement", "blocked"}
HUMAN_STOP_REASONS = {"human_input_blocked", "awaiting_human_input"}


def _record_change_progress(row: dict[str, Any], step: str, *,
                            status: str | None = None, detail: str = "",
                            **extra: Any) -> None:
    entry = {"step": step, "at": now_iso(),
             "status": status if status is not None else str(row.get("status") or ""),
             "detail": detail}
    entry.update(extra)
    row["progress"] = deepcopy(entry)
    history = list(row.get("progress_log") or [])
    history.append(entry)
    row["progress_log"] = history[-50:]


def normalize_category(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "change"
    if text in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[text]
    for key, canonical in CATEGORY_ALIASES.items():
        if key.lower() == text:
            return canonical
    raise ContractError("INVALID_FIELD", "人工输入类别必须是 change / issue / suggestion", "category")


def _value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "string[]"
    if isinstance(value, dict):
        return "object"
    return "string"


_RULE_LIKE_FIELDS = {
    "name", "text", "user_goal", "trigger", "normal_flow", "exceptions", "rules",
    "acceptance", "preconditions",
}


def _text_field(payload: dict[str, Any], key: str, limit: int) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ContractError("INVALID_FIELD", f"{key} 必须填写且不能超过 {limit} 字", key)
    return value.strip()


def _optional_text(payload: dict[str, Any], key: str, limit: int) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ContractError("INVALID_FIELD", f"{key} 必须是不超过 {limit} 字的文本", key)
    return value.strip()


def _requirement_ids(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("requirement_ids")
    if raw is None and payload.get("requirement_id"):
        raw = [payload.get("requirement_id")]
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ContractError("INVALID_FIELD", "requirement_ids 必须是需求编号数组", "requirement_ids")
    ids: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text or len(text) > 80:
            raise ContractError("INVALID_FIELD", "需求编号无效", "requirement_ids")
        if text not in ids:
            ids.append(text)
    return ids


@contextmanager
def _change_lock(root: Path, timeout: float = 2.0):
    path = Path(root) / ".change-requests.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        deadline = time.monotonic() + timeout
        while True:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise ContractError("CHANGE_REQUEST_BUSY",
                                        "该运行的变更队列正被处理，请稍后重试", "run_id") from error
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def baseline_ref(root: str | Path) -> dict[str, Any]:
    """Latest active baseline version/hash visible in the run directory."""
    root = Path(root)
    best: tuple[int, float, str] | None = None
    candidates: list[Path] = []
    if (root / "checkpoint.json").is_file():
        candidates.append(root / "checkpoint.json")
    candidates.extend(sorted(root.glob("discussion/*/checkpoint.json")))
    for path in candidates:
        try:
            data = read_json(path)
            row = ((data.get("board") or {}).get("baseline") or {})
            version = int(row.get("version") or 0)
            digest = str(row.get("hash") or "")
            mtime = path.stat().st_mtime_ns
        except (OSError, ValueError, TypeError):
            continue
        if best is None or (version, mtime) > (best[0], best[1]):
            best = (version, mtime, digest)
    if best is not None:
        return {"version": best[0], "hash": best[2]}
    path = root / "baseline.json"
    if path.is_file():
        try:
            data = read_json(path)
            return {"version": int(data.get("version") or 0), "hash": str(data.get("hash") or "")}
        except (OSError, ValueError, TypeError):
            pass
    return {"version": 0, "hash": ""}


class ChangeRequestStore:
    """Durable per-run queue of business change requests."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.path = self.root / "change_requests.json"

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            data = read_json(self.path)
        except (OSError, ValueError):
            return []
        rows = data.get("requests") if isinstance(data, dict) else data
        return [deepcopy(row) for row in rows or [] if isinstance(row, dict)]

    def _save(self, rows: list[dict[str, Any]]) -> None:
        write_json(self.path, {"run_id": self.root.name, "requests": rows})

    def list(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id is not None and str(run_id) != self.root.name:
            raise ContractError("UNKNOWN_RUN", "找不到该次运行", "run_id")
        rows = self._load()
        _correct_legacy_supersedes(rows)
        return sorted(rows, key=lambda row: (str(row.get("created_at") or ""),
                                             str(row.get("id") or "")), reverse=True)

    def pending(self) -> list[dict[str, Any]]:
        active = HUMAN_WAITING_STATUSES | {"pending", "processing", "needs_clarification"}
        return sorted(
            [row for row in self._load() if row.get("status") in active],
            key=lambda row: (int(row.get("sequence") or 0), str(row.get("created_at") or "")))

    def submit(self, *, text: Any, actor: Any, requirement_ids: Any = None,
               reason: Any = "", rule_text: Any = None,
               source: str = "discussion", category: Any = None) -> tuple[dict[str, Any], bool]:
        payload = {"text": text, "actor": actor, "requirement_ids": requirement_ids,
                   "reason": reason, "rule_text": rule_text}
        clean_text = _text_field(payload, "text", 3000)
        clean_actor = _text_field(payload, "actor", 80)
        clean_reason = _optional_text(payload, "reason", 1000)
        clean_rule = _optional_text(payload, "rule_text", 4000) if rule_text is not None else ""
        ids = _requirement_ids({"requirement_ids": requirement_ids})
        supplied_category = str(category or "").strip()
        clean_category = normalize_category(category)
        category_source = "user" if supplied_category else "system_default"
        normalized = " ".join(clean_text.split())
        token = content_hash({
            "run_id": self.root.name, "text": normalized,
            "requirement_ids": sorted(ids), "rule_text": clean_rule,
        })[:16]
        request_id = f"CR-{token}"
        with _change_lock(self.root):
            rows = self._load()
            existing = next((row for row in rows if row.get("id") == request_id), None)
            if existing is not None:
                return existing, False
            ref = baseline_ref(self.root)
            sequence = max((int(row.get("sequence") or 0) for row in rows), default=0) + 1
            record = {
                "id": request_id,
                "type": "change_request",
                "run_id": self.root.name,
                "sequence": sequence,
                "text": clean_text,
                "actor": clean_actor,
                "reason": clean_reason,
                "requirement_ids": ids,
                "rule_text": clean_rule or None,
                "source": str(source or "discussion"),
                "category": clean_category,
                "category_source": category_source,
                "status": "received",
                "submitted_version": int(ref.get("version") or 0),
                "submitted_hash": str(ref.get("hash") or ""),
                "applied_version": None,
                "applied_hash": "",
                "resolution": None,
                "preview": None,
                "confirmation": None,
                "supplements": [],
                "stale_previews": [],
                "supersedes": [],
                "superseded_by": "",
                "failure_stage": "",
                "attempts": 0,
                "progress": {},
                "progress_log": [],
                "changed_fields": [],
                "affected_requirements": [],
                "candidate": None,
                "error_code": "",
                "error": "",
                "status_history": [{"status": "received", "at": now_iso(), "detail": "输入已接收"}],
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }
            rows.append(record)
            self._save(rows)
            return deepcopy(record), True

    def _mutate(self, request_id: Any, callback: Callable[[list[dict[str, Any]], dict[str, Any]],
                                                         tuple[dict[str, Any], bool]]) -> tuple[dict[str, Any], bool]:
        rid = str(request_id or "").strip()
        if not rid:
            raise ContractError("INVALID_FIELD", "缺少 change_request_id", "change_request_id")
        with _change_lock(self.root):
            rows = self._load()
            row = next((item for item in rows if str(item.get("id") or "") == rid), None)
            if row is None:
                raise ContractError("UNKNOWN_CHANGE_REQUEST", f"找不到人工输入 {rid}",
                                    "change_request_id", value=rid)
            record, changed = callback(rows, row)
            if changed:
                row["updated_at"] = now_iso()
                self._save(rows)
            return deepcopy(record), changed

    def confirm(self, request_id: Any, *, actor: Any = "人工", preview_id: Any = None,
                source_version: Any = None, source_hash: Any = None,
                expected_version: Any = None, expected_hash: Any = None
                ) -> tuple[dict[str, Any], bool]:
        clean_actor = str(actor or "人工").strip()[:80] or "人工"
        supplied_preview = str(preview_id or "").strip()
        version_raw = source_version if source_version is not None else expected_version
        hash_raw = source_hash if source_hash not in (None, "") else expected_hash
        supplied_hash = str(hash_raw or "").strip()
        if not supplied_preview:
            raise ContractError("INVALID_FIELD", "确认必须携带 preview_id", "preview_id")
        if version_raw is None or str(version_raw).strip() == "":
            raise ContractError("INVALID_FIELD", "确认必须携带 source_version", "source_version")
        try:
            supplied_version = int(version_raw)
        except (TypeError, ValueError):
            raise ContractError("INVALID_FIELD", "source_version 必须是整数", "source_version") from None
        if not supplied_hash:
            raise ContractError("INVALID_FIELD", "确认必须携带 source_hash", "source_hash")

        def apply(rows: list[dict[str, Any]], row: dict[str, Any]):
            status = str(row.get("status") or "")
            if status == "withdrawn":
                raise ContractError("INVALID_STATE", "该人工输入已撤回，不能确认", "change_request_id")
            if status == "superseded":
                raise ContractError("INVALID_STATE", "该人工输入已被替代，不能确认", "change_request_id")
            preview = row.get("preview") if isinstance(row.get("preview"), dict) else {}
            if not preview:
                raise ContractError("STALE_PREVIEW", "修改预览不存在，请刷新后重新确认", "preview_id")
            pid = str(preview.get("preview_id") or "")
            preview_version = int(preview.get("source_version") or 0)
            preview_hash = str(preview.get("source_hash") or "")
            if supplied_preview != pid:
                raise ContractError("STALE_PREVIEW",
                                    "确认的预览编号与当前预览不一致，请刷新后重新查看",
                                    "preview_id", expected=pid, value=supplied_preview)
            if supplied_version != preview_version:
                raise ContractError("STALE_PREVIEW",
                                    "确认绑定的 source_version 与当前预览不一致，请刷新后重新查看",
                                    "source_version", expected=preview_version,
                                    value=supplied_version)
            if supplied_hash != preview_hash:
                raise ContractError("STALE_PREVIEW",
                                    "确认绑定的 source_hash 与当前预览不一致，请刷新后重新查看",
                                    "source_hash", expected=preview_hash, value=supplied_hash)
            confirmation = row.get("confirmation") if isinstance(row.get("confirmation"), dict) else {}
            if status in {"candidate_pending_review", "applied"}:
                if (confirmation.get("preview_id") == pid
                        and int(confirmation.get("source_version") or 0) == preview_version
                        and str(confirmation.get("source_hash") or "") == preview_hash):
                    return row, False
                raise ContractError("INVALID_STATE",
                                    f"人工输入当前状态为{status}，不能再次确认",
                                    "change_request_id")
            if confirmation.get("status") in {"confirmed", "applied"} and status == "pending_confirmation":
                return row, False
            if status != "pending_confirmation":
                raise ContractError("INVALID_STATE", "当前没有待确认的修改预览", "change_request_id")
            current = baseline_ref(self.root)
            if int(current.get("version") or 0) and (
                    int(current.get("version") or 0) != preview_version
                    or (str(current.get("hash") or "")
                        and str(current.get("hash")) != preview_hash)):
                raise ContractError(
                    "STALE_PREVIEW",
                    "修改预览基于的基线已变化，请刷新预览后重新确认",
                    "source_version", expected=current.get("version"), value=preview_version)
            row["confirmation"] = {
                "status": "confirmed", "actor": clean_actor, "at": now_iso(),
                "preview_id": pid,
                "source_version": preview_version,
                "source_hash": preview_hash,
                "sequence": int(row.get("sequence") or 0),
            }
            _record_change_progress(
                row, "confirmation_recorded", status="pending_confirmation",
                detail="人工已确认修改预览，等待恢复任务应用候选基线",
                preview_id=pid, actor=clean_actor, source_version=preview_version,
                source_hash=preview_hash)
            _append_status(row, "pending_confirmation", "人工已确认修改预览，等待恢复任务应用候选基线")
            return row, True

        return self._mutate(request_id, apply)

    def invalidate_preview(self, request_id: Any, reason: str = "") -> tuple[dict[str, Any], bool]:
        def apply(rows: list[dict[str, Any]], row: dict[str, Any]):
            if not row.get("preview"):
                return row, False
            stale = list(row.get("stale_previews") or [])
            stale.append({**deepcopy(row["preview"]), "invalidated_at": now_iso(),
                          "invalidated_reason": reason or "确认时基线已变化"})
            row["stale_previews"] = stale[-5:]
            row["preview"] = None
            row["confirmation"] = None
            row["candidate"] = None
            row["failure_stage"] = ""
            row["error_code"] = ""
            row["error"] = ""
            _record_change_progress(
                row, "preview_invalidated", status="received",
                detail=reason or "修改预览已过期，待重新生成")
            _append_status(row, "received", reason or "修改预览已过期，待重新生成")
            return row, True

        return self._mutate(request_id, apply)

    def supplement(self, request_id: Any, *, text: Any, actor: Any = "人工",
                   reason: Any = "") -> tuple[dict[str, Any], bool]:
        clean_text = _text_field({"text": text}, "text", 3000)
        clean_actor = str(actor or "人工").strip()[:80] or "人工"
        clean_reason = str(reason or "").strip()[:1000]

        def apply(rows: list[dict[str, Any]], row: dict[str, Any]):
            status = str(row.get("status") or "")
            if status == "withdrawn":
                raise ContractError("INVALID_STATE", "该人工输入已撤回", "change_request_id")
            if status in {"applied", "superseded"} or row.get("applied_version") is not None:
                raise ContractError("INVALID_STATE", "已落实的人工输入不能再补充改写", "change_request_id")
            supplements = list(row.get("supplements") or [])
            supplements.append({"text": clean_text, "actor": clean_actor,
                                "reason": clean_reason, "at": now_iso()})
            row["supplements"] = supplements
            if row.get("preview"):
                stale = list(row.get("stale_previews") or [])
                stale.append({**deepcopy(row["preview"]), "invalidated_at": now_iso(),
                              "invalidated_reason": "人工补充说明"})
                row["stale_previews"] = stale[-5:]
            row["preview"] = None
            row["confirmation"] = None
            row["candidate"] = None
            row["preview_attempts"] = int(row.get("preview_attempts") or 0)
            row["failure_stage"] = ""
            row["error_code"] = ""
            row["error"] = ""
            _append_status(row, "received", "人工补充说明，待重新生成预览")
            return row, True

        return self._mutate(request_id, apply)

    def withdraw(self, request_id: Any, *, actor: Any = "人工",
                 reason: Any = "") -> tuple[dict[str, Any], bool]:
        clean_actor = str(actor or "人工").strip()[:80] or "人工"
        clean_reason = str(reason or "").strip()[:1000]

        def apply(rows: list[dict[str, Any]], row: dict[str, Any]):
            status = str(row.get("status") or "")
            if status == "withdrawn":
                return row, False
            if status == "applied" or row.get("applied_version") is not None:
                raise ContractError("INVALID_STATE", "已落实的人工输入不能撤回", "change_request_id")
            if status == "candidate_pending_review" or row.get("candidate_applied_version") is not None:
                raise ContractError("INVALID_STATE", "候选基线已提交，不能撤回，请走修订流程", "change_request_id")
            row["withdrawn"] = {"actor": clean_actor, "reason": clean_reason, "at": now_iso()}
            row["confirmation"] = None
            _append_status(row, "withdrawn", clean_reason or "人工撤回")
            return row, True

        return self._mutate(request_id, apply)


def effective_input_text(record: dict[str, Any]) -> str:
    parts = [str(record.get("text") or "").strip()]
    for item in record.get("supplements") or []:
        if isinstance(item, dict) and str(item.get("text") or "").strip():
            parts.append(str(item.get("text")).strip())
    return "\n".join(part for part in parts if part)


def has_pending_change_requests(change_root: str | Path) -> bool:
    root = Path(change_root)
    if not (root / "change_requests.json").is_file():
        return False
    try:
        return bool(ChangeRequestStore(root).pending())
    except (OSError, ValueError):
        return False


def human_inputs_alignment(root: str | Path) -> dict[str, Any]:
    """Latest persisted human-input alignment state for display and gate context."""
    root = Path(root)
    best: tuple[int, float, dict[str, Any]] | None = None
    candidates: list[Path] = []
    if (root / "checkpoint.json").is_file():
        candidates.append(root / "checkpoint.json")
    candidates.extend(sorted(root.glob("discussion/*/checkpoint.json")))
    for path in candidates:
        try:
            data = read_json(path)
            baseline = ((data.get("board") or {}).get("baseline") or {})
            summary = ((baseline.get("budget") or {}).get("human_inputs") or {})
            version = int(baseline.get("version") or 0)
            mtime = path.stat().st_mtime_ns
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(summary, dict) or not summary:
            continue
        if best is None or (version, mtime) > (best[0], best[1]):
            best = (version, mtime, deepcopy(summary))
    if best is not None:
        return best[2]
    path = root / "baseline.json"
    if path.is_file():
        try:
            data = read_json(path)
            summary = ((data.get("budget") or {}).get("human_inputs") or {})
            if isinstance(summary, dict):
                return deepcopy(summary)
        except (OSError, ValueError, TypeError):
            pass
    return {
        "inputs": [], "max_sequence": 0, "aligned_sequence": 0,
        "processed_sequence": 0, "updated_at": "",
    }


# ---------- 协调者上下文与协议辅助 ----------

def _change_targets(baseline: Baseline) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    for row in baseline.requirements:
        rid = str(row.get("id") or "")
        for field in REQUIREMENT_FIELDS:
            targets.append({
                "ref": f"{rid}.{field}", "kind": "requirement_field",
                "requirement_id": rid, "current": deepcopy(row.get(field)),
            })
    for field in PRODUCT_FIELDS:
        targets.append({
            "ref": f"product.{field}", "kind": "product_field",
            "requirement_id": "product", "current": deepcopy((baseline.product or {}).get(field)),
        })
    for row in baseline.decisions:
        did = str(row.get("id") or "")
        targets.append({"ref": did, "kind": "decision", "requirement_id": "product",
                        "current": deepcopy(row)})
        for field in ("scope", "choice", "reason", "policy", "decision_key", "requirement_id"):
            targets.append({
                "ref": f"{did}.{field}", "kind": "decision_field",
                "requirement_id": "product", "current": deepcopy(row.get(field)),
            })
    for row in baseline.effective_assumptions():
        aid = str(row.get("id") or "")
        targets.append({"ref": aid, "kind": "assumption", "requirement_id": "product",
                        "current": deepcopy(row)})
        for field in ("text", "verify_by", "status"):
            targets.append({
                "ref": f"{aid}.{field}", "kind": "assumption_field",
                "requirement_id": "product", "current": deepcopy(row.get(field)),
            })
    for key, value in (baseline.decision_table or {}).items():
        targets.append({"ref": f"decision_table.{key}", "kind": "decision_table",
                        "requirement_id": "product", "current": deepcopy(value)})
    for item in targets:
        item["value_type"] = _value_type(item.get("current"))
    return targets


def _new_change_issue(baseline: Baseline, record: dict[str, Any],
                      round_no: int) -> dict[str, Any]:
    known = {str(row.get("id") or "") for row in baseline.requirements}
    requested = [rid for rid in (record.get("requirement_ids") or []) if rid in known]
    requirement_refs = requested or sorted(known)
    requirement_id = requested[0] if len(requested) == 1 else ""
    return {
        "id": str(record["id"]),
        "role": "human",
        "round": round_no,
        "requirement_id": requirement_id,
        "field": "change_request",
        "kind": "change_request",
        "category": "requirement_defect",
        "text": f"业务变更请求：{effective_input_text(record)}",
        "consequence": "业务变更需联动更新真正承载规则的实体，并保留未受影响的既有规则与验收",
        "suggestion": effective_input_text(record),
        "severity": "blocking",
        "blocking": True,
        "status": "open",
        "opened_version": baseline.version,
        "opened_hash": baseline.hash,
        "revision_id": None,
        "resolution": None,
        "system": False,
        "target_field": "change_request",
        "target_path": "",
        "target_refs": [],
        "requirement_refs": requirement_refs,
        "counterexample": "变更请求要求与当前生效规则、决定或假设不一致",
        "evidence_refs": [],
        "verification": "独立复核候选补丁是否真正修改来源实体，并核对保留规则与验收影响",
        "related_reports": [],
        "fix_attempts": 0,
        "failed_fixes": [],
        "diagnosis": None,
        "source": "change_request",
        "change_request_id": str(record["id"]),
        "human_category": record.get("category") or "change",
        "actor": record.get("actor") or "",
    }


def _change_context(baseline: Baseline, record: dict[str, Any],
                    issue: dict[str, Any], round_no: int) -> dict[str, Any]:
    requirement_ids = [str(row.get("id")) for row in baseline.requirements]
    full_draft = baseline.task_view_draft()
    change_request = {
        "id": record.get("id"), "text": effective_input_text(record),
        "original_text": record.get("text") or "",
        "supplements": deepcopy(record.get("supplements") or []),
        "reason": record.get("reason") or "",
        "actor": record.get("actor") or "",
        "category": record.get("category") or "change",
        "category_source": record.get("category_source") or "",
        "sequence": record.get("sequence"),
        "requirement_ids": list(record.get("requirement_ids") or []),
        "rule_text": record.get("rule_text") or "",
        "source": record.get("source") or "discussion",
        "submitted_version": record.get("submitted_version"),
        "submitted_hash": record.get("submitted_hash"),
        "supersedes": list(record.get("supersedes") or []),
        "preview_only": True,
        "permissions": {
            "human_confirmation_required": True,
            "independent_review_required": True,
            "publish": "只能由既有质量门禁完成",
        },
    }
    known_requirement_ids = {str(row.get("id")) for row in baseline.requirements}
    requested_rids = [str(rid) for rid in (record.get("requirement_ids") or [])
                      if str(rid) in known_requirement_ids]
    catalog_all = baseline.acceptance_catalog()
    targets_all = _change_targets(baseline)
    if requested_rids:
        # 限定范围的变更只提供相关需求与验收目录，避免把全部需求目标一次性塞给模型。
        catalog = {rid: catalog_all.get(rid, []) for rid in requested_rids}
        requested_set = set(requested_rids)
        decision_owners = {str(row.get("id") or ""): str(row.get("requirement_id") or "")
                           for row in baseline.decisions if row.get("id")}
        referenced_decisions: set[str] = set()
        for row in baseline.requirements:
            if str(row.get("id") or "") in requested_set:
                referenced_decisions.update(str(item) for item in (row.get("decisions") or []))
        targets: list[dict[str, Any]] = []
        for item in targets_all:
            kind = str(item.get("kind") or "")
            if kind in {"assumption", "assumption_field", "decision_table"}:
                targets.append(item)
            elif kind == "requirement_field" and str(item.get("requirement_id")) in requested_set:
                targets.append(item)
            elif kind in {"decision", "decision_field"}:
                did = str(item.get("ref") or "").split(".", 1)[0]
                owner = decision_owners.get(did, "")
                if owner in requested_set or not owner or did in referenced_decisions:
                    targets.append(item)
    else:
        catalog = catalog_all
        targets = targets_all
    context = {
        "task_view": "change_request",
        "coordinator_protocol": True,
        "baseline_version": baseline.version,
        "baseline_hash": baseline.hash,
        "requirement_draft": full_draft,
        "_full_requirement_draft": full_draft,
        "issues": [deepcopy(issue)],
        "issue_ids": [str(issue["id"])],
        "requirement_ids": requirement_ids,
        "acceptance_catalog": catalog,
        "constraints": deepcopy(baseline.constraints),
        "policy": POLICY_TEXT,
        "round": round_no,
        "change_request": change_request,
        "change_targets": targets,
        "patch_permissions": {
            "allowed_containers": [
                "requirement_id+changes", "requirement_changes", "product_changes",
                "decision_updates", "assumption_updates", "decision_table",
                "acceptance_changes", "acceptance_mapping", "unchanged_refs",
            ],
            "source_entities": ["decisions", "assumptions", "decision_table",
                                "requirements", "product"],
            "acceptance": "只能通过 acceptance_changes/acceptance_mapping 按稳定 ACC ID 更新，"
                          "禁止把 acceptance 整表写入 requirement_changes",
            "forbidden": [
                "改写硬约束", "只在需求文字里写忽略旧规则来绕过来源实体",
                "把验收整表写进 requirement_changes",
                "提交独立复核证明或自报通过",
            ],
        },
    }
    context["allowed_references"] = allowed_references(
        {**context, "requirement_draft": full_draft})
    return context


def _error_payload(error: ContractError) -> dict[str, Any]:
    try:
        payload = error.payload()
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload.setdefault("code", error.code)
    payload.setdefault("message", error.message)
    if error.path and not payload.get("field_path"):
        payload["field_path"] = error.path
    return payload


_PROVIDER_CODES = {
    "LLM_REQUEST_FAILED", "LLM_NOT_CONFIGURED", "MODEL_AUTH_FAILED", "MODEL_QUOTA",
    "CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_START_FAILED", "CLI_TIMEOUT",
    "PROVIDER_UNAVAILABLE", "LLM_UNAVAILABLE",
}


class _PatchRejected(Exception):
    def __init__(self, error: ContractError, rejected: list[dict[str, Any]] | None = None):
        super().__init__(error.message)
        self.error = error
        self.rejected = rejected or []


class _BudgetPaused(Exception):
    pass


class _ProviderPaused(Exception):
    def __init__(self, error: ContractError):
        super().__init__(error.message)
        self.error = error


def _invoke_coordinator(baseline: Baseline, context: dict[str, Any], *,
                        kind: str,
                        stage: str = "revise_draft",
                        role: Any | None = None,
                        call_model: Callable[..., Any] | None,
                        agent: Any | None,
                        remember: Callable[[dict[str, Any], Any], None] | None) -> Any:
    if baseline.budget_exceeded():
        raise _BudgetPaused()
    role_obj = role or (role_card("skeptic") if stage == "critique" else SYNTHESIZER)
    if call_model is not None:
        try:
            try:
                raw = call_model(context, kind, stage, role_obj)
            except TypeError:
                raw = call_model(context, kind)
        except ContractError as error:
            if error.code in _PROVIDER_CODES:
                raise _ProviderPaused(error) from error
            raise
        if remember is not None and raw is not None:
            try:
                remember(context, raw, stage, role_obj)
            except TypeError:
                remember(context, raw)
        return raw
    active = agent
    if active is None:
        from .agents import MockAgent
        active = MockAgent()
    baseline.budget["total_calls"] = int(baseline.budget.get("total_calls") or 0) + 1
    stages = baseline.budget.setdefault("calls_by_stage", {})
    stages[stage] = int(stages.get(stage) or 0) + 1
    if stage == "revise_draft":
        baseline.budget["revision_calls"] = int(baseline.budget.get("revision_calls") or 0) + 1
    if kind == "format":
        baseline.budget["format_repairs"] = int(baseline.budget.get("format_repairs") or 0) + 1
    else:
        baseline.budget["business_repairs"] = int(baseline.budget.get("business_repairs") or 0) + 1
    params = dict(context)
    params["_retry_owner"] = "pipeline"
    try:
        return active.respond(stage, role_obj, params)
    except ContractError as error:
        if error.code in _PROVIDER_CODES:
            raise _ProviderPaused(error) from error
        raise


# ---------- 候选差异、影响分析与校验 ----------

def _flatten_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _flatten_strings(item)]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _flatten_strings(item)]
    return []


def _diff_baseline(before: Baseline, after: Baseline) -> dict[str, Any]:
    changed: list[str] = []
    before_reqs = {str(row.get("id")): row for row in before.requirements}
    after_reqs = {str(row.get("id")): row for row in after.requirements}
    for rid, row in after_reqs.items():
        old = before_reqs.get(rid)
        if old is None:
            changed.extend([f"new_requirement:{rid}", f"{rid}.text"])
            continue
        for field in REQUIREMENT_FIELDS:
            if old.get(field) != row.get(field):
                changed.append(f"{rid}.{field}")
    for rid in sorted(set(before_reqs) - set(after_reqs)):
        changed.append(f"removed_requirement:{rid}")
    for field in PRODUCT_FIELDS:
        if (before.product or {}).get(field) != (after.product or {}).get(field):
            changed.append(f"product.{field}")
    before_decisions = {str(row.get("id")): row for row in before.decisions}
    after_decisions = {str(row.get("id")): row for row in after.decisions}
    for did in sorted(set(before_decisions) | set(after_decisions)):
        old, new = before_decisions.get(did), after_decisions.get(did)
        if old is None or new is None:
            changed.append(did)
            continue
        for field in ("scope", "choice", "reason", "policy", "decision_key", "requirement_id"):
            if old.get(field) != new.get(field):
                changed.append(f"{did}.{field}")
    before_assumptions = {str(row.get("id")): row for row in before.assumptions}
    after_assumptions = {str(row.get("id")): row for row in after.assumptions}
    for aid in sorted(set(before_assumptions) | set(after_assumptions)):
        old, new = before_assumptions.get(aid), after_assumptions.get(aid)
        if old is None or new is None:
            changed.append(aid)
            continue
        for field in ("text", "verify_by", "status", "superseded_by", "superseded_reason"):
            if old.get(field) != new.get(field):
                changed.append(f"{aid}.{field}")
    before_table = before.decision_table or {}
    after_table = after.decision_table or {}
    for key in sorted(set(before_table) | set(after_table)):
        if before_table.get(key) != after_table.get(key):
            changed.append(f"decision_table.{key}")
    if before.conditions != after.conditions:
        changed.append("conditions")
    return {"changed_paths": sorted(dict.fromkeys(changed))}





def _candidate_statements(before: Baseline, after: Baseline,
                          changed_paths: list[str]) -> tuple[list[tuple[str, str]],
                                                              list[tuple[str, str]],
                                                              dict[str, Any]]:
    changed_set = set(changed_paths)
    changed_req_fields: dict[str, set[str]] = {}
    for path in changed_paths:
        if path.startswith("R-") and "." in path:
            rid, _, field = path.partition(".")
            changed_req_fields.setdefault(rid, set()).add(field)

    def texts(ref: str, value: Any) -> list[tuple[str, str]]:
        return [(ref, text) for text in _flatten_strings(value) if text.strip()]

    changed: list[tuple[str, str]] = []
    unchanged: list[tuple[str, str]] = []
    after_reqs = {str(row.get("id")): row for row in after.requirements}
    before_reqs = {str(row.get("id")): row for row in before.requirements}
    for rid in sorted(set(after_reqs) | set(before_reqs)):
        row_after = after_reqs.get(rid) or {}
        row_before = before_reqs.get(rid) or {}
        fields = changed_req_fields.get(rid, set())
        for field in sorted(_RULE_LIKE_FIELDS):
            if field not in row_after and field not in row_before:
                continue
            ref = f"{rid}.{field}"
            if field in fields or (ref in changed_set):
                changed.extend(texts(ref, row_after.get(field)))
            else:
                unchanged.extend(texts(ref, row_after.get(field)))
    after_decisions = {str(row.get("id")): row for row in after.decisions}
    before_decisions = {str(row.get("id")): row for row in before.decisions}
    for did in sorted(set(after_decisions) | set(before_decisions)):
        row_after = after_decisions.get(did) or {}
        row_before = before_decisions.get(did) or {}
        for field in ("scope", "choice", "reason"):
            ref = f"{did}.{field}"
            if ref in changed_set or (row_before.get(field) != row_after.get(field)):
                changed.extend(texts(ref, row_after.get(field)))
            else:
                unchanged.extend(texts(ref, row_after.get(field)))
    after_assumptions = {str(row.get("id")): row for row in after.assumptions}
    before_assumptions = {str(row.get("id")): row for row in before.assumptions}
    for aid in sorted(set(after_assumptions) | set(before_assumptions)):
        row_after = after_assumptions.get(aid) or {}
        row_before = before_assumptions.get(aid) or {}
        if str(row_after.get("status") or "") == "superseded":
            continue
        for field in ("text", "verify_by"):
            ref = f"{aid}.{field}"
            if ref in changed_set or (row_before.get(field) != row_after.get(field)):
                changed.extend(texts(ref, row_after.get(field)))
            else:
                unchanged.extend(texts(ref, row_after.get(field)))
    for key, value in (after.decision_table or {}).items():
        ref = f"decision_table.{key}"
        if ref in changed_set or (before.decision_table or {}).get(key) != value:
            changed.extend(texts(ref, value))
        else:
            unchanged.extend(texts(ref, value))
    links = {
        "decisions": {str(row.get("id")): str(row.get("requirement_id") or "")
                      for row in after.decisions},
        "requirements": {rid: row for rid, row in after_reqs.items()},
    }
    return changed, unchanged, links


def _suspected_conflicts(before: Baseline, after: Baseline,
                         changed_paths: list[str]) -> list[dict[str, Any]]:
    """只按结构化关联挑出需要独立语义复核的疑似对，不靠词语或数字直接裁决。"""
    changed, unchanged, links = _candidate_statements(before, after, changed_paths)
    pairs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    decision_links = links.get("decisions") or {}

    def add(left_ref: str, left_text: str, right_ref: str, right_text: str,
            relation: str) -> None:
        if not left_text.strip() or not right_text.strip():
            return
        if left_ref == right_ref:
            return
        key = (left_ref, left_text, right_ref, right_text)
        if key in seen:
            return
        seen.add(key)
        pairs.append({
            "pair_id": f"CF-{len(pairs) + 1:03d}",
            "changed_ref": left_ref, "changed_text": left_text,
            "unchanged_ref": right_ref, "unchanged_text": right_text,
            "relation": relation,
        })

    for left_ref, left_text in changed:
        left_base, _, left_field = left_ref.partition(".")
        for right_ref, right_text in unchanged:
            right_base, _, right_field = right_ref.partition(".")
            relation = ""
            if (left_base.startswith("R-") and left_field in _RULE_LIKE_FIELDS
                    and right_base.startswith("BDEC-") and right_field == "choice"
                    and decision_links.get(right_base) == left_base):
                relation = "linked_requirement_decision"
            elif (left_base.startswith("BDEC-") and left_field == "choice"
                    and right_base == decision_links.get(left_base)
                    and right_field in {"rules", "text", "normal_flow", "acceptance"}):
                relation = "linked_decision_requirement"
            if relation:
                add(left_ref, left_text, right_ref, right_text, relation)
            if len(pairs) >= 16:
                return pairs
    return pairs


def normalize_change_conflict_output(raw: Any, *, context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "冲突复核输出必须是对象", "conflict_checks")
    rows = raw.get("conflict_checks")
    if rows is None:
        rows = raw.get("checks")
    if rows is None:
        rows = raw.get("conflicts") or []
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "conflict_checks 必须是数组", "conflict_checks")
    pairs = {str(row.get("pair_id")): row for row in context.get("conflict_pairs") or []
             if isinstance(row, dict) and row.get("pair_id")}
    checks = []
    seen = set()
    for index, row in enumerate(rows):
        path = f"conflict_checks[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "冲突复核项必须是对象", path)
        pair_id = str(row.get("pair_id") or row.get("id") or "").strip()
        if pair_id not in pairs:
            raise ContractError("UNKNOWN_CONFLICT", f"冲突复核引用了不存在的 pair_id：{pair_id}",
                                f"{path}.pair_id", expected=sorted(pairs), value=pair_id)
        if pair_id in seen:
            raise ContractError("DUPLICATE_CONFLICT", f"同一冲突对重复返回：{pair_id}", f"{path}.pair_id")
        seen.add(pair_id)
        flags = {}
        for key in ("same_object", "same_precondition", "same_behavior", "same_result"):
            value = row.get(key)
            if not isinstance(value, bool):
                raise ContractError("INVALID_FIELD", f"{key} 必须是布尔值", f"{path}.{key}",
                                    expected="boolean", actual_type=type(value).__name__)
            flags[key] = value
        verdict = str(row.get("verdict") or "").strip().lower()
        if verdict not in {"conflict", "compatible", "uncertain"}:
            raise ContractError("INVALID_ENUM",
                                "verdict 必须是 conflict / compatible / uncertain",
                                f"{path}.verdict", expected=["conflict", "compatible", "uncertain"],
                                value=verdict)
        if verdict == "conflict" and not all(flags.values()):
            raise ContractError(
                "INVALID_FIELD",
                "判为冲突必须同时确认对象、前提、行为和结果相同且互斥", f"{path}.verdict")
        evidence = str(row.get("evidence") or row.get("note") or "").strip()
        if not evidence:
            raise ContractError("INVALID_FIELD", "冲突复核必须给出具体依据", f"{path}.evidence")
        checks.append({"pair_id": pair_id, "verdict": verdict,
                       "evidence": evidence, **flags})
    missing = sorted(set(pairs) - seen)
    if missing:
        raise ContractError("INCOMPLETE_CONFLICT_REVIEW",
                            "冲突复核未覆盖全部疑似冲突：" + "、".join(missing), "conflict_checks")
    return {"checks": checks}


def _gate_problem_set(row: dict[str, Any] | None) -> set[str]:
    if not row or row.get("passed"):
        return set()
    detail = str(row.get("detail") or "").strip()
    if not detail:
        return {str(row.get("key") or "")}
    return {part.strip() for part in detail.split("；") if part.strip()}


def _check_candidate_gate(before: Baseline, after: Baseline) -> None:
    before_gate = before.evaluate_gate()
    before_checks = {row["key"]: row for row in before_gate.get("checks") or []}
    after.sync_constraint_candidates()
    after.sync_behavior_candidates()
    after_gate = after.evaluate_gate()
    ignored = {
        "role_reviews", "review_version_bound", "stale_reviews_ignored",
        "issues_closed", "required_role_outputs", "human_inputs_aligned",
    }
    failures = []
    for row in after_gate.get("checks") or []:
        if row.get("passed"):
            continue
        key = str(row.get("key") or "")
        if key in ignored:
            continue
        detail = str(row.get("detail") or "")
        if "缺少当前版本审查" in detail or "未审查当前版本" in detail:
            continue
        previous = before_checks.get(key)
        if previous is not None and not previous.get("passed"):
            introduced = _gate_problem_set(row) - _gate_problem_set(previous)
            if not introduced:
                continue
            failures.append({**row, "detail": "；".join(sorted(introduced))})
            continue
        failures.append(row)
    if failures:
        first = failures[0]
        raise ContractError(
            "CHANGE_VALIDATION_FAILED",
            f"候选校验未通过（{first.get('key')}）：{first.get('detail')}",
            str(first.get("key") or "gate"))


def _issue_refs(issue: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    for value in [*(issue.get("target_refs") or []), issue.get("target_path")]:
        ref = str(value or "").strip()
        if not ref:
            continue
        if ref.startswith("BDEC:"):
            ref = "BDEC-" + ref.split(":", 1)[1]
        elif ref.startswith("ASM:"):
            ref = "ASM-" + ref.split(":", 1)[1]
        if ref not in refs:
            refs.append(ref)
    req_id = str(issue.get("requirement_id") or "")
    field_name = str(issue.get("field") or issue.get("target_field") or "")
    if (req_id and field_name and req_id != "product"
            and field_name in REQUIREMENT_FIELDS):
        ref = f"{req_id}.{field_name}"
        if ref not in refs:
            refs.append(ref)
    return refs


def _refs_overlap(refs: list[str], changed_paths: set[str]) -> bool:
    for ref in refs:
        if ref in changed_paths:
            return True
        if any(path == ref or path.startswith(ref + ".") or ref.startswith(path + ".")
               for path in changed_paths):
            return True
    return False


def _issue_superseded_refs(refs: list[str], before: Baseline, after: Baseline) -> list[str]:
    before_decisions = {str(row.get("id")) for row in before.decisions}
    after_decisions = {str(row.get("id")) for row in after.decisions}
    before_assumptions = {str(row.get("id")): row for row in before.assumptions}
    after_assumptions = {str(row.get("id")): row for row in after.assumptions}
    before_reqs = {str(row.get("id")) for row in before.requirements}
    after_reqs = {str(row.get("id")) for row in after.requirements}
    superseded: list[str] = []
    for ref in refs:
        base = ref.split(".", 1)[0]
        if base.startswith("BDEC-"):
            if base in (before_decisions - after_decisions):
                superseded.append(ref)
        elif base.startswith("ASM-"):
            row = after_assumptions.get(base)
            if base in before_assumptions and (
                    row is None or str(row.get("status") or "") == "superseded"):
                superseded.append(ref)
        elif base.startswith("R-") and base in (before_reqs - after_reqs):
            superseded.append(ref)
        elif ref.startswith("decision_table."):
            key = ref.split(".", 1)[1]
            if key not in (after.decision_table or {}):
                superseded.append(ref)
    return superseded


def _impact_analysis(before: Baseline, after: Baseline,
                     changed_paths: list[str], record: dict[str, Any],
                     touched_ids: list[str], superseded_ids: list[str],
                     candidate_issue_id: str) -> dict[str, Any]:
    affected_reqs = sorted({
        path.split(".", 1)[0] for path in changed_paths
        if path.startswith("R-") and "." in path
    })
    before_reqs = {str(row.get("id")): row for row in before.requirements}
    after_reqs = {str(row.get("id")): row for row in after.requirements}
    before_decisions = {str(row.get("id")): row for row in before.decisions}
    after_decisions = {str(row.get("id")): row for row in after.decisions}
    superseded_decisions = []
    for did in sorted(set(before_decisions) | set(after_decisions)):
        old, new = before_decisions.get(did), after_decisions.get(did)
        if old is None:
            continue
        if new is None:
            superseded_decisions.append({
                "id": did, "outcome": "removed", "old_scope": old.get("scope"),
                "old_choice": old.get("choice"), "new_scope": "", "new_choice": "",
            })
        elif (old.get("scope"), old.get("choice"), old.get("decision_key")) != (
                new.get("scope"), new.get("choice"), new.get("decision_key")):
            superseded_decisions.append({
                "id": did, "outcome": "replaced", "old_scope": old.get("scope"),
                "old_choice": old.get("choice"), "new_scope": new.get("scope"),
                "new_choice": new.get("choice"),
            })
    before_table = before.decision_table or {}
    after_table = after.decision_table or {}
    for key in sorted(set(before_table) & set(after_table)):
        if before_table.get(key) != after_table.get(key):
            superseded_decisions.append({
                "id": f"decision_table.{key}", "outcome": "replaced",
                "old_scope": key, "old_choice": before_table.get(key),
                "new_scope": key, "new_choice": after_table.get(key),
            })
    before_assumptions = {str(row.get("id")): row for row in before.assumptions}
    after_assumptions = {str(row.get("id")): row for row in after.assumptions}
    superseded_assumptions = []
    for aid in sorted(set(before_assumptions) | set(after_assumptions)):
        old, new = before_assumptions.get(aid), after_assumptions.get(aid)
        if old is None:
            continue
        if new is None or str(new.get("status") or "") == "superseded":
            superseded_assumptions.append({
                "id": aid, "outcome": "removed_or_superseded",
                "old_text": old.get("text"),
                "new_text": (new or {}).get("text"),
            })
        elif old.get("text") != new.get("text") or old.get("verify_by") != new.get("verify_by"):
            superseded_assumptions.append({
                "id": aid, "outcome": "replaced", "old_text": old.get("text"),
                "new_text": new.get("text"),
            })

    preserved_rules = []
    for rid, row in after_reqs.items():
        old_rules = list((before_reqs.get(rid) or {}).get("rules") or [])
        for rule in row.get("rules") or []:
            if rule in old_rules:
                preserved_rules.append({"requirement_id": rid, "rule": rule})
    acceptance_impact = []
    for rid in affected_reqs:
        old = before_reqs.get(rid) or {}
        new = after_reqs.get(rid) or {}
        old_ids = acceptance_item_ids(old)
        new_ids = acceptance_item_ids(new)
        old_map = dict(zip(old_ids, old.get("acceptance") or []))
        new_map = dict(zip(new_ids, new.get("acceptance") or []))
        updated = [{"id": item_id, "before": old_map[item_id], "after": new_map[item_id]}
                   for item_id in sorted(set(old_map) & set(new_map))
                   if old_map[item_id] != new_map[item_id]]
        added = [{"id": item_id, "text": new_map[item_id]}
                 for item_id in new_ids if item_id not in old_map]
        removed = [{"id": item_id, "text": old_map[item_id]}
                   for item_id in old_ids if item_id not in new_map]
        acceptance_impact.append({
            "requirement_id": rid, "changed": bool(updated or added or removed),
            "updated": updated, "added": added, "removed": removed,
        })
    return {
        "scope": list(changed_paths),
        "affected_targets": list(changed_paths),
        "affected_requirements": affected_reqs,
        "requested_requirements": list(record.get("requirement_ids") or []),
        "superseded_decisions": superseded_decisions,
        "superseded_assumptions": superseded_assumptions,
        "preserved_rules": preserved_rules,
        "preserved_constraints": [] if before.constraints != after.constraints else list(after.constraints),
        "acceptance_impact": acceptance_impact,
        "candidate_issue_id": candidate_issue_id,
        "pending_verification_issues": sorted(set(touched_ids) | {candidate_issue_id}),
        "superseded_issues": sorted(set(superseded_ids)),
    }


def _candidate_id(record: dict[str, Any]) -> str:
    token = str(record.get("id") or "")
    if "-" in token:
        token = token.split("-", 1)[1]
    return "CAND-" + token


def _candidate_trace(record: dict[str, Any], baseline: Baseline) -> dict[str, Any]:
    return {
        "id": _candidate_id(record),
        "request_id": record.get("id"),
        "status": "generating",
        "source_version": baseline.version,
        "source_hash": baseline.hash,
        "created_at": now_iso(),
        "failure_stage": "",
        "validation": {"passed": False, "errors": []},
        "impact_analysis": {
            "scope": [], "affected_targets": [], "affected_requirements": [],
            "superseded_decisions": [], "superseded_assumptions": [],
            "preserved_rules": [], "preserved_constraints": [],
            "acceptance_impact": [], "pending_verification_issues": [],
            "superseded_issues": [],
        },
        "revisions": [],
    }


def _explicit_supersedes(raw: Any, known_prior_ids: set[str]) -> tuple[list[str], dict[str, str]]:
    rows: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        rows.append(raw)
        revisions = raw.get("revisions")
        if isinstance(revisions, list):
            rows.extend(item for item in revisions if isinstance(item, dict))
    supersedes: list[str] = []
    bases: dict[str, str] = {}
    for row in rows:
        raw_ids = row.get("supersedes_input_ids")
        if raw_ids in (None, "", []):
            raw_ids = row.get("supersedes")
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        if not isinstance(raw_ids, list):
            continue
        basis = str(row.get("supersede_reason") or row.get("supersedes_reason")
                    or row.get("supersede_basis") or "").strip()
        if not basis:
            continue
        for item in raw_ids:
            sid = str(item or "").strip()
            if not sid or sid not in known_prior_ids:
                continue
            if sid not in supersedes:
                supersedes.append(sid)
            bases.setdefault(sid, basis)
    return supersedes, bases


def _apply_candidate(baseline: Baseline, record: dict[str, Any], raw: Any,
                     context: dict[str, Any], round_no: int) -> dict[str, Any]:
    try:
        normalized = normalize_revision_output(raw, context=context)["revisions"]
    except ContractError:
        raise
    if not normalized:
        raise ContractError("CHANGE_NO_PATCH", "协调者没有提交任何修订补丁", "revisions")
    non_accept = [row for row in normalized if row.get("action") != "accept"]
    if non_accept:
        raise ContractError(
            "CHANGE_NOT_ACCEPTED",
            f"业务变更候选必须提交可执行 accept 补丁，收到 action={non_accept[0].get('action')}",
            "revisions")

    before_snapshot = deepcopy(baseline)
    candidate = deepcopy(baseline)
    issue = deepcopy(context["issues"][0])
    candidate.issues.append(issue)
    existing_revision_ids = {str(row.get("id")) for row in candidate.revisions}
    apply_result = candidate.apply_revisions(normalized, round_no=round_no)
    if apply_result.get("rejected"):
        rejected = deepcopy(apply_result["rejected"])
        first = rejected[0]
        raise _PatchRejected(ContractError(
            str(first.get("code") or "PATCH_REJECTED"),
            str(first.get("reason") or "候选补丁未通过业务校验"),
            str(first.get("path") or "revisions")), rejected)
    if not apply_result.get("applied"):
        raise ContractError("CHANGE_NO_EFFECT", "候选补丁没有产生任何有效修改", "revisions")
    candidate_issue = next((row for row in candidate.issues
                            if str(row.get("id")) == str(issue["id"])), None)
    if candidate_issue is None or candidate_issue.get("status") != "pending_verification":
        raise ContractError("CHANGE_NOT_PENDING_VERIFICATION",
                            "候选补丁未进入待复核状态，拒绝提交为有效基线", "revisions")
    new_revisions = [row for row in candidate.revisions
                     if str(row.get("id")) not in existing_revision_ids]
    if not new_revisions:
        raise ContractError("CHANGE_NO_REVISION", "候选补丁缺少可追溯修订记录", "revisions")
    candidate.status = "draft"
    candidate.stop_reason = ""
    candidate.gate = None
    candidate.published_by = None
    candidate.published_at = None
    diff = _diff_baseline(before_snapshot, candidate)
    changed_paths = diff["changed_paths"]
    if not changed_paths:
        raise ContractError("CHANGE_NO_EFFECT", "候选补丁没有实际内容变化", "revisions")
    suspected_conflicts = _suspected_conflicts(before_snapshot, candidate, changed_paths)
    _check_candidate_gate(before_snapshot, candidate)

    before_issue_ids = {str(row.get("id")) for row in before_snapshot.issues}
    old_issues = [row for row in candidate.issues
                  if str(row.get("id")) in before_issue_ids]
    changed_set = set(changed_paths)
    touched_ids: list[str] = []
    superseded_ids: list[str] = []
    for old_issue in old_issues:
        if old_issue.get("status") == "superseded":
            continue
        refs = _issue_refs(old_issue)
        superseded_refs = _issue_superseded_refs(refs, before_snapshot, candidate)
        changed_refs = [ref for ref in refs if _refs_overlap([ref], changed_set)]
        if superseded_refs and not changed_refs:
            old_issue["status"] = "superseded"
            old_issue["superseded_by_change_request"] = record.get("id")
            old_issue["superseded_version"] = candidate.version
            old_issue["superseded_hash"] = candidate.hash
            old_issue["superseded_at"] = now_iso()
            old_issue["superseded_reason"] = (
                "业务变更后原目标决定/假设/范围已被移除或取代，该问题不再适用")
            candidate.history_suggestions.append({
                "kind": "issue", "id": old_issue.get("id"),
                "text": old_issue.get("text", ""), "outcome": "superseded",
                "reason": old_issue["superseded_reason"],
                "replaced_by": record.get("id"), "change_request_id": record.get("id"),
                "superseded_in_version": candidate.version,
            })
            superseded_ids.append(str(old_issue.get("id")))
            continue
        if changed_refs:
            old_issue["status"] = "pending_verification"
            old_issue["reopened_by_change_request"] = record.get("id")
            old_issue["change_request_modified_version"] = candidate.version
            old_issue["change_request_modified_hash"] = candidate.hash
            old_issue["resolution"] = None
            old_issue.pop("closed_version", None)
            old_issue.pop("closed_hash", None)
            old_issue.pop("last_verification", None)
            touched_ids.append(str(old_issue.get("id")))
    for group in candidate.issue_groups:
        members = {str(item) for item in (group.get("issue_ids") or [])}
        if not members:
            continue
        statuses = [row.get("status") for row in candidate.issues
                    if str(row.get("id")) in members]
        if statuses and all(status == "superseded" for status in statuses):
            group["status"] = "superseded"
            group["superseded_by_change_request"] = record.get("id")
        elif members & set(touched_ids):
            group["status"] = "pending_verification"
            group["change_request_modified_version"] = candidate.version

    analysis = _impact_analysis(before_snapshot, candidate, changed_paths, record,
                                touched_ids, superseded_ids, str(issue["id"]))
    affected_requirements = sorted(set(analysis["affected_requirements"])
                                   | set(analysis.get("requested_requirements") or []))
    for revision in new_revisions:
        revision["source"] = "change_request"
        revision["change_request_id"] = record.get("id")
        revision["candidate_id"] = _candidate_id(record)
        revision["request_text"] = record.get("text")
        revision["covered_issue_ids"] = sorted(set(touched_ids))
        revision["superseded_issue_ids"] = sorted(set(superseded_ids))
        revision["affected_requirements"] = affected_requirements
        revision["impact_analysis"] = deepcopy(analysis)
    if new_revisions:
        latest_revision_id = str(new_revisions[-1].get("id") or "")
        for old_issue in old_issues:
            if str(old_issue.get("id")) in touched_ids:
                prior = old_issue.get("revision_id")
                if prior and prior != latest_revision_id:
                    old_issue.setdefault("prior_revision_ids", []).append(prior)
                old_issue["revision_id"] = latest_revision_id
                old_issue["guidance"] = {
                    "target_refs": _issue_refs(old_issue),
                    "change_request_id": record.get("id"),
                    "revision_id": latest_revision_id,
                    "baseline_version": candidate.version,
                }
    # 路径重叠只用于冲突与影响分析；替代关系必须有用户明确表达或可追溯的规则替代依据。
    known_prior_ids = {
        str(prior.get("id") or "") for prior in (baseline.budget.get("applied_change_requests") or [])
        if prior.get("id")
    }
    known_prior_ids.discard(str(record.get("id") or ""))
    supersedes, supersede_bases = _explicit_supersedes(raw, known_prior_ids)
    trace = {
        "id": record.get("id"), "type": "change_request", "text": record.get("text"),
        "actor": record.get("actor"), "reason": record.get("reason") or record.get("text"),
        "category": record.get("category") or "change",
        "sequence": int(record.get("sequence") or 0),
        "requirement_ids": list(record.get("requirement_ids") or []),
        "submitted_version": int(record.get("submitted_version") or 0),
        "submitted_hash": str(record.get("submitted_hash") or ""),
        "applied_version": candidate.version, "applied_hash": candidate.hash,
        "candidate_id": _candidate_id(record), "issue_id": issue["id"],
        "changed_fields": changed_paths, "scope": analysis["scope"],
        "affected_requirements": affected_requirements,
        "superseded_decisions": analysis["superseded_decisions"],
        "superseded_assumptions": analysis["superseded_assumptions"],
        "preserved_rules": analysis["preserved_rules"],
        "acceptance_impact": analysis["acceptance_impact"],
        "pending_verification_issues": analysis["pending_verification_issues"],
        "superseded_issues": analysis["superseded_issues"],
        "supersedes": supersedes,
        "supersede_bases": deepcopy(supersede_bases),
        "target_refs": sorted({
            str(ref) for revision in new_revisions
            for ref in (revision.get("target_refs") or []) if str(ref).strip()
        }) or changed_paths,
        "source": record.get("source") or "discussion",
        "at": now_iso(),
    }
    candidate.budget.setdefault("applied_change_requests", []).append(trace)
    applied_ids = candidate.budget.setdefault("applied_change_request_ids", [])
    if record.get("id") and record["id"] not in applied_ids:
        applied_ids.append(record["id"])
    candidate_trace = {
        "id": _candidate_id(record),
        "request_id": record.get("id"),
        "status": "pending_verification",
        "source_version": before_snapshot.version,
        "source_hash": before_snapshot.hash,
        "created_at": now_iso(),
        "generated_at": now_iso(),
        "result_version": candidate.version,
        "result_hash": candidate.hash,
        "candidate_issue_id": str(issue["id"]),
        "failure_stage": "",
        "validation": {"passed": True, "errors": []},
        "impact_analysis": analysis,
        "revisions": deepcopy(new_revisions),
        "suspected_conflicts": deepcopy(suspected_conflicts),
        "supersedes": supersedes,
        "supersede_bases": deepcopy(supersede_bases),
    }
    return {
        "candidate": candidate,
        "candidate_trace": candidate_trace,
        "trace": trace,
        "revisions": new_revisions,
        "changed_fields": changed_paths,
        "affected_requirements": affected_requirements,
        "suspected_conflicts": suspected_conflicts,
        "supersedes": supersedes,
        "supersede_bases": deepcopy(supersede_bases),
        "candidate_issue_id": str(issue["id"]),
    }


def _record_rejection(trace: dict[str, Any], error: ContractError,
                      errors: list[dict[str, Any]] | None = None, *,
                      status: str = "validation_failed",
                      failure_stage: str = "candidate_validation") -> dict[str, Any]:
    trace = deepcopy(trace)
    trace["status"] = status
    trace["failure_stage"] = failure_stage
    trace["failed_at"] = now_iso()
    trace["validation"] = {
        "passed": False,
        "errors": deepcopy(errors or [_error_payload(error)]),
    }
    return trace


def _review_suspected_conflicts(baseline: Baseline, pairs: list[dict[str, Any]],
                                context: dict[str, Any], *,
                                call_model, agent, remember) -> list[dict[str, Any]]:
    review_context_base = {
        "task_view": "change_conflict",
        "review_task": "change_conflict",
        "conflict_pairs": deepcopy(pairs),
        "change_request": deepcopy(context.get("change_request") or {}),
        "requirement_draft": deepcopy(context.get("requirement_draft") or {}),
        "constraints": deepcopy(context.get("constraints") or []),
        "baseline_version": baseline.version,
        "baseline_hash": baseline.hash,
    }
    last_error: ContractError | None = None
    for attempt in range(2):
        review_context = deepcopy(review_context_base)
        if attempt:
            review_context["repair_error"] = (
                "上次冲突复核输出格式或字段不合格。只修复协议字段，保持 pair_id 完整，"
                "逐项判断 same_object / same_precondition / same_behavior / same_result 四者是否相同，"
                "再给出 conflict / compatible / uncertain 及具体依据。")
            if last_error is not None:
                review_context["previous_raw_output"] = deepcopy(
                    getattr(last_error, "raw_output", None))
                review_context["validation_error"] = _error_payload(last_error)
        try:
            raw = _invoke_coordinator(
                baseline, review_context, kind="conflict_review",
                stage="critique", role=role_card("skeptic"),
                call_model=call_model, agent=agent, remember=remember)
            normalized = normalize_change_conflict_output(raw, context=review_context)
            uncertain = [row for row in normalized["checks"] if row["verdict"] != "compatible"]
            if uncertain:
                conflicts = [row for row in uncertain if row["verdict"] == "conflict"]
                message = "；".join(
                    f"{row['pair_id']} {row['verdict']}：{row['evidence']}"
                    for row in uncertain[:3])
                raise ContractError(
                    "CHANGE_CONFLICT_CONFIRMED" if conflicts else "CHANGE_CONFLICT_UNCERTAIN",
                    "冲突复核确认候选与当前保留口径仍有冲突：" + message,
                    uncertain[0]["pair_id"])
            return normalized["checks"]
        except ContractError as error:
            if error.code in {"CHANGE_CONFLICT_CONFIRMED", "CHANGE_CONFLICT_UNCERTAIN"}:
                raise
            last_error = error
            continue
    error = last_error or ContractError(
        "CONFLICT_REVIEW_FAILED", "冲突复核连续未返回有效结论", "conflict_checks")
    raise ContractError(
        "CONFLICT_REVIEW_FAILED",
        f"冲突复核失败：{error.code} {error.message}", "conflict_checks")


def _preview_value(baseline: Baseline, path: str) -> tuple[bool, Any]:
    try:
        value = baseline._read_target_path(path)
    except (AttributeError, TypeError, ValueError):
        return False, None
    if value is None:
        return False, None
    return True, deepcopy(value)


def _build_preview(record: dict[str, Any], baseline: Baseline,
                   result: dict[str, Any], raw_output: Any) -> dict[str, Any]:
    candidate = result["candidate"]
    trace = result["candidate_trace"]
    changed_fields = list(result.get("changed_fields") or [])
    affected = list(result.get("affected_requirements") or [])
    analysis = deepcopy(trace.get("impact_analysis") or {})
    raw = raw_output if isinstance(raw_output, dict) else {}
    raw_preview = raw.get("preview") if isinstance(raw.get("preview"), dict) else {}
    revisions = deepcopy(result.get("revisions") or [])

    replaced: list[dict[str, Any]] = []
    source_values: dict[str, dict[str, Any]] = {}
    for path in changed_fields:
        if path.startswith(("new_requirement:", "removed_requirement:")) or path == "conditions":
            continue
        present, before = _preview_value(baseline, path)
        _, after = _preview_value(candidate, path)
        if present:
            source_values[path] = {"present": True, "value": deepcopy(before)}
        else:
            source_values[path] = {"present": False}
        if before != after:
            replaced.append({"ref": path, "before": before, "after": after})
    for ref in trace.get("target_refs") or []:
        if ref in source_values or str(ref).startswith("new_requirement:"):
            continue
        present, before = _preview_value(baseline, str(ref))
        source_values[str(ref)] = {"present": present, "value": deepcopy(before)}

    related_changes = {
        "requirements": affected,
        "decisions": sorted({path.split(".", 1)[0] for path in changed_fields
                             if path.startswith("BDEC-") and "." in path}),
        "assumptions": sorted({path.split(".", 1)[0] for path in changed_fields
                               if path.startswith("ASM-") and "." in path}),
        "acceptance": [row for row in analysis.get("acceptance_impact") or []
                       if row.get("changed")],
        "decision_table": sorted({path.split(".", 1)[1] for path in changed_fields
                                  if path.startswith("decision_table.") and "." in path}),
        "fields": changed_fields,
    }

    raw_defaults = raw.get("ai_defaults") or raw.get("defaults") \
        or raw_preview.get("ai_defaults") or raw_preview.get("defaults") or []
    if isinstance(raw_defaults, dict):
        raw_defaults = [raw_defaults]
    ai_defaults: list[dict[str, Any]] = []
    if isinstance(raw_defaults, list):
        ai_defaults.extend(deepcopy(item) for item in raw_defaults if isinstance(item, dict))
    for path in changed_fields:
        if not path.startswith("BDEC-") or "." not in path:
            continue
        did, field_name = path.split(".", 1)
        if field_name not in {"choice", "scope", "reason", "policy"}:
            continue
        _, after = _preview_value(candidate, path)
        decision = next((row for row in candidate.decisions
                         if str(row.get("id") or "") == did), {})
        if not any(str(item.get("id") or "") == did for item in ai_defaults):
            ai_defaults.append({
                "id": did, "field": field_name, "choice": after,
                "reason": str(decision.get("reason") or ""),
                "policy": str(decision.get("policy") or ""),
                "source": "coordinator_default",
            })
    raw_questions = raw.get("user_questions") or raw.get("questions") \
        or raw_preview.get("user_questions") or []
    if isinstance(raw_questions, str):
        raw_questions = [raw_questions]
    user_questions = [str(item).strip() for item in raw_questions if str(item).strip()]
    clarification = str(raw.get("clarification_question") or "").strip()
    if clarification and clarification not in user_questions:
        user_questions.append(clarification)

    supplied_understanding = str(
        raw.get("understanding") or raw.get("interpretation")
        or raw_preview.get("understanding") or "").strip()
    if not supplied_understanding:
        first_reason = next((str(row.get("reason") or row.get("proposed_resolution") or "").strip()
                             for row in revisions if isinstance(row, dict)
                             and str(row.get("reason") or row.get("proposed_resolution") or "").strip()),
                            "")
        supplied_understanding = first_reason or (
            "按人工输入更新需求基线：" + "、".join(changed_fields[:4])
            if changed_fields else "人工输入已形成候选补丁，等待确认")
    source_values_clean = {
        path: {"present": bool(item.get("present")),
               "value": deepcopy(item.get("value"))}
        for path, item in source_values.items()
    }
    token = str(record.get("id") or "")
    if "-" in token:
        token = token.split("-", 1)[1]
    preview_seed = content_hash({
        "request": record.get("id"), "source_version": baseline.version,
        "source_hash": baseline.hash, "raw": raw_output,
        "attempt": int(record.get("preview_attempts") or 0),
    })[:8]
    return {
        "preview_id": f"PV-{token}-{preview_seed}",
        "request_id": record.get("id"),
        "source_version": baseline.version,
        "source_hash": baseline.hash,
        "sequence": int(record.get("sequence") or 0),
        "created_at": now_iso(),
        "understanding": supplied_understanding,
        "replaced": replaced[:24],
        "superseded_decisions": deepcopy(analysis.get("superseded_decisions") or []),
        "superseded_assumptions": deepcopy(analysis.get("superseded_assumptions") or []),
        "related_changes": related_changes,
        "ai_defaults": ai_defaults[:16],
        "user_questions": user_questions[:8],
        "source_values": source_values_clean,
        "changed_fields": changed_fields,
        "affected_requirements": affected,
        "supersedes": list(result.get("supersedes") or []),
        "supersede_bases": deepcopy(result.get("supersede_bases") or {}),
        "raw_output": deepcopy(raw_output),
        "revisions": revisions,
        "candidate_id": str(trace.get("id") or ""),
        "candidate_version": trace.get("result_version"),
        "candidate_hash": trace.get("result_hash"),
        "status": "ready",
    }


def _run_candidate(baseline: Baseline, record: dict[str, Any], round_no: int, *,
                   call_model, agent, remember) -> dict[str, Any]:
    trace = _candidate_trace(record, baseline)
    issue = _new_change_issue(baseline, record, round_no)
    context0 = _change_context(baseline, record, issue, round_no)
    if int(record.get("submitted_version") or 0):
        submitted_version = int(record.get("submitted_version") or 0)
        submitted_hash = str(record.get("submitted_hash") or "")
        if submitted_version != baseline.version or (
                submitted_hash and submitted_hash != baseline.hash):
            trace["rebased_from_version"] = submitted_version
            trace["rebased_from_hash"] = submitted_hash
            trace["rebased_to_version"] = baseline.version
            trace["rebased_to_hash"] = baseline.hash

    last_error: ContractError | None = None
    last_errors: list[dict[str, Any]] = []
    validation_payload: dict[str, Any] = {}
    rejected_feedback: list[dict[str, Any]] = []
    raw_output: Any = None
    failure_stage = "candidate_format"
    candidate_status = "format_invalid"
    for attempt in range(2):
        context = deepcopy(context0)
        if attempt:
            if raw_output is not None:
                context["previous_raw_output"] = deepcopy(raw_output)
            if validation_payload:
                context["validation_error"] = deepcopy(validation_payload)
            if rejected_feedback:
                context["rejection_feedback"] = deepcopy(rejected_feedback)
            context["target_audit"] = [
                {"ref": row["ref"], "kind": row["kind"], "type": row.get("value_type"),
                 "current": row["current"]}
                for row in context0.get("change_targets") or []
                if row.get("kind") in {"decision_field", "assumption_field",
                                       "decision_table", "requirement_field"}
            ]
            context["repair_error"] = (
                "上次人工输入补丁未通过校验（尚未应用）。先检查目标定位与补丁权限："
                "确认修改的是真正承载规则的来源实体（决定用 decision_updates、假设用 "
                "assumption_updates、决策表用 decision_table、需求字段用 requirement_changes）；"
                "验收只能用 acceptance_changes 按稳定 ACC 编号修改，不能把 acceptance 整表放进 "
                "requirement_changes；严格使用 change_targets/allowed_references 中的合法路径与类型。"
                "只修正被拒绝的补丁项，保持其他合法内容；不要把明确要求降级或忽略。")
        try:
            raw_output = _invoke_coordinator(
                baseline, context, kind="business" if attempt == 0 else "format",
                call_model=call_model, agent=agent, remember=remember)
        except _BudgetPaused:
            raise
        except _ProviderPaused as paused:
            trace["status"] = "generating"
            trace["failure_stage"] = "model_call"
            trace["validation"] = {"passed": False, "errors": [_error_payload(paused.error)]}
            raise _CandidateFailure(
                paused.error, trace, candidate_status="generating",
                failure_stage="model_call", record_status="blocked") from paused
        except ContractError as error:
            last_error = error
            if getattr(error, "raw_output", None) is not None:
                raw_output = error.raw_output
            last_errors.append(_error_payload(error))
            validation_payload = _error_payload(error)
            rejected_feedback = []
            failure_stage = "candidate_generation"
            candidate_status = "format_invalid"
            continue
        if isinstance(raw_output, dict):
            hint_status = str(raw_output.get("outcome") or raw_output.get("status")
                              or raw_output.get("decision") or "").strip().lower()
            question = str(raw_output.get("clarification_question")
                           or raw_output.get("question") or "").strip()
            reason_text = str(raw_output.get("reason") or raw_output.get("conclusion_reason")
                              or raw_output.get("note") or "").strip()
            if raw_output.get("needs_clarification") or hint_status in {
                    "needs_clarification", "clarification", "clarification_required"}:
                return {"kind": "needs_clarification", "question": question,
                        "reason": reason_text or question or "需要补充澄清",
                        "candidate_trace": trace}
            if raw_output.get("not_adopted") or hint_status in {
                    "not_adopted", "not-applicable", "rejected_suggestion"}:
                if record.get("category") == "suggestion" and reason_text:
                    trace["status"] = "not_adopted"
                    trace["conclusion_reason"] = reason_text
                    return {"kind": "not_adopted", "reason": reason_text,
                            "candidate_trace": trace}
                error = ContractError(
                    "COORDINATOR_REFUSED",
                    "明确要求或问题报告不能被标记为不采纳" + (f"：{reason_text}" if reason_text else ""),
                    "revisions")
                last_error = error
                last_errors.append(_error_payload(error))
                validation_payload = _error_payload(error)
                failure_stage = "candidate_validation"
                candidate_status = "validation_failed"
                continue
        try:
            normalized = normalize_revision_output(raw_output, context=context)["revisions"]
        except ContractError as error:
            last_error = error
            last_errors.append(_error_payload(error))
            validation_payload = _error_payload(error)
            rejected_feedback = []
            failure_stage = "candidate_format"
            candidate_status = "format_invalid"
            continue
        if not normalized or all(str(row.get("action") or "") in {"refute", "defer"}
                                 for row in normalized):
            reason_text = "；".join(
                str(row.get("reason") or row.get("proposed_resolution") or "").strip()
                for row in normalized if str(row.get("reason") or "").strip())
            if any(str(row.get("action") or "") == "defer" for row in normalized):
                return {"kind": "needs_clarification",
                        "question": reason_text,
                        "reason": reason_text or "需要补充澄清",
                        "candidate_trace": trace}
            if record.get("category") == "suggestion" and reason_text:
                trace["status"] = "not_adopted"
                trace["conclusion_reason"] = reason_text
                return {"kind": "not_adopted", "reason": reason_text,
                        "candidate_trace": trace}
            error = ContractError(
                "COORDINATOR_REFUSED",
                "明确要求不能仅以 refute 结束而未落实" + (f"：{reason_text}" if reason_text else ""),
                "revisions")
            last_error = error
            last_errors.append(_error_payload(error))
            validation_payload = _error_payload(error)
            failure_stage = "candidate_validation"
            candidate_status = "validation_failed"
            continue
        try:
            result = _apply_candidate(baseline, record, raw_output, context, round_no)
            if result.get("suspected_conflicts"):
                review_checks = _review_suspected_conflicts(
                    baseline, result["suspected_conflicts"], context,
                    call_model=call_model, agent=agent, remember=remember)
                result["candidate_trace"]["conflict_review"] = review_checks
        except _PatchRejected as exc:
            last_error = exc.error
            last_errors.append(_error_payload(exc.error))
            validation_payload = _error_payload(exc.error)
            rejected_feedback = deepcopy(exc.rejected)
            trace["revisions"] = []
            failure_stage = "candidate_validation"
            candidate_status = "validation_failed"
            continue
        except ContractError as error:
            last_error = error
            last_errors.append(_error_payload(error))
            validation_payload = _error_payload(error)
            rejected_feedback = []
            if error.code in {"CHANGE_CONFLICT_CONFIRMED", "CHANGE_CONFLICT_UNCERTAIN",
                              "CONFLICT_REVIEW_FAILED", "INCOMPLETE_CONFLICT_REVIEW"} or (
                    str(error.path or "") == "conflict_checks"):
                failure_stage = "conflict_review"
            else:
                failure_stage = "candidate_validation"
            candidate_status = "validation_failed"
            continue
        preview = _build_preview(record, baseline, result, raw_output)
        trace.update(result["candidate_trace"])
        trace["validation"] = {"passed": True, "errors": []}
        trace["status"] = "preview_ready"
        trace["preview_id"] = preview["preview_id"]
        return {
            "kind": "preview_ready",
            "candidate": result["candidate"],
            "candidate_trace": trace,
            "preview": preview,
            "trace": result["trace"],
            "changed_fields": result["changed_fields"],
            "affected_requirements": result["affected_requirements"],
            "candidate_issue_id": result["candidate_issue_id"],
            "supersedes": result.get("supersedes") or [],
            "supersede_bases": result.get("supersede_bases") or {},
            "revisions": result.get("revisions") or [],
        }
    error = last_error or ContractError(
        "CHANGE_PATCH_REJECTED", "候选补丁连续未通过校验", "revisions")
    failure_trace = _record_rejection(
        trace, error, last_errors or None,
        status=candidate_status, failure_stage=failure_stage)
    raise _CandidateFailure(error, failure_trace,
                            candidate_status=candidate_status,
                            failure_stage=failure_stage,
                            record_status="blocked")


class _CandidateFailure(Exception):
    def __init__(self, error: ContractError, candidate_trace: dict[str, Any],
                 *, candidate_status: str = "validation_failed",
                 failure_stage: str = "candidate_validation",
                 record_status: str = "blocked"):
        super().__init__(error.message)
        self.error = error
        self.candidate_trace = candidate_trace
        self.candidate_status = candidate_status
        self.failure_stage = failure_stage
        self.record_status = record_status


@contextmanager
def change_queue_lock(change_root: str | Path, timeout: float = 5.0):
    with _change_lock(Path(change_root), timeout=timeout):
        yield


def _ensure_issue_request(baseline: Baseline, record: dict[str, Any],
                          round_no: int = 0) -> str:
    existing_id = str(record.get("issue_id") or "")
    if existing_id:
        existing = next((row for row in baseline.issues
                         if str(row.get("id") or "") == existing_id), None)
        if existing is not None:
            return existing_id
    known = {str(row.get("id") or "") for row in baseline.requirements}
    requested = [rid for rid in (record.get("requirement_ids") or []) if rid in known]
    requirement_id = requested[0] if len(requested) == 1 else (
        "product" if not requested else "")
    requirement_refs = requested or (["product"] if not requested else [])
    issue_id = baseline._next_id("ISS", baseline.issues)
    issue = {
        "id": issue_id, "role": "human", "round": round_no,
        "requirement_id": requirement_id, "field": "human_report",
        "kind": "issue_report", "category": "requirement_defect",
        "text": str(record.get("text") or ""),
        "consequence": "人工指出错误或遗漏，需核实并修订当前需求稿",
        "suggestion": str(record.get("reason") or record.get("text") or ""),
        "severity": "blocking", "blocking": True, "status": "open",
        "opened_version": baseline.version, "opened_hash": baseline.hash,
        "revision_id": None, "resolution": None, "system": False,
        "target_field": "human_report", "target_path": "",
        "target_refs": list(requested),
        "requirement_refs": requirement_refs,
        "counterexample": str(record.get("text") or ""),
        "evidence_refs": [], "verification": "独立复核确认该人工指出的问题已修复或被反驳",
        "related_reports": [], "fix_attempts": 0, "failed_fixes": [],
        "diagnosis": None, "source": "human_input",
        "change_request_id": str(record.get("id") or ""),
        "actor": record.get("actor") or "",
    }
    baseline.issues.append(issue)
    baseline.budget.setdefault("human_input_issues", []).append({
        "request_id": record.get("id"), "issue_id": issue_id,
        "sequence": int(record.get("sequence") or 0), "at": now_iso(),
    })
    return issue_id


def _append_status(row: dict[str, Any], status: str, detail: str = "") -> None:
    history = list(row.get("status_history") or [])
    if history and history[-1].get("status") == status and not detail:
        return
    history.append({"status": status, "at": now_iso(), "detail": detail})
    row["status_history"] = history[-50:]
    row["status"] = status


def _restore_status_after_supersede(row: dict[str, Any]) -> str:
    resolution = row.get("resolution") if isinstance(row.get("resolution"), dict) else {}
    verified_by = str(resolution.get("verified_by") or resolution.get("role") or "").strip()
    if verified_by and verified_by not in {"change_request", "current_version_reviews"}:
        return "applied"
    candidate = row.get("candidate") if isinstance(row.get("candidate"), dict) else {}
    if (row.get("candidate_applied_version") is not None
            or candidate.get("status") == "pending_verification"):
        return "candidate_pending_review"
    preview = row.get("preview") if isinstance(row.get("preview"), dict) else {}
    if preview:
        return "pending_confirmation"
    for entry in reversed(row.get("status_history") or []):
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "")
        if status and status not in {"superseded", "withdrawn"}:
            return status
    if row.get("issue_id") or row.get("candidate_issue_id"):
        return "pending"
    return "received"


def _correct_legacy_supersedes(rows: list[dict[str, Any]],
                               baseline: Baseline | None = None) -> bool:
    """撤销缺少明确依据的历史替代关系，并留下可追溯修正记录。

    旧实现把修改路径重叠当成替代依据；只有新版显式 supersede_basis 或
    替代方行上的 supersede_bases 才视为有依据，其余按事实恢复原状态。
    """
    changed = False
    rows_by_id = {str(row.get("id") or ""): row for row in rows if row.get("id")}
    for row in rows:
        prior_id = str(row.get("id") or "")
        superseded_by = str(row.get("superseded_by") or "")
        if not superseded_by:
            continue
        if str(row.get("supersede_basis") or "").strip():
            continue
        superseding = rows_by_id.get(superseded_by) or {}
        bases = superseding.get("supersede_bases")
        if isinstance(bases, dict) and str(bases.get(prior_id) or "").strip():
            continue
        restored_status = _restore_status_after_supersede(row)
        previous_status = str(row.get("status") or "superseded")
        correction = {
            "prior_request_id": prior_id,
            "old_superseded_by": superseded_by,
            "previous_status": previous_status,
            "restored_status": restored_status,
            "reason": "旧记录仅按修改路径重叠推断替代关系，缺少用户明确表达或可追溯规则替代依据；"
                      "按追溯修正恢复原状态，保留既有落实位置与复核结论。",
            "actor": "system_trace_correction",
            "at": now_iso(),
        }
        corrections = list(row.get("supersede_corrections") or [])
        corrections.append(correction)
        row["supersede_corrections"] = corrections[-10:]
        row["superseded_by"] = ""
        row["supersede_basis"] = ""
        row["superseded_reason"] = ""
        row["updated_at"] = now_iso()
        _append_status(
            row, restored_status,
            f"追溯修正：撤销无依据替代关系（原被 {superseded_by} 替代）")
        _record_change_progress(
            row, "supersede_corrected", status=restored_status,
            detail=correction["reason"], old_superseded_by=superseded_by)
        if superseding:
            supersedes = [str(item) for item in (superseding.get("supersedes") or [])
                          if str(item) != prior_id]
            superseding["supersedes"] = supersedes
            if isinstance(superseding.get("supersede_bases"), dict):
                superseding["supersede_bases"].pop(prior_id, None)
            superseding.setdefault("supersede_corrections", []).append(correction)
        if baseline is not None:
            traces = baseline.budget.get("applied_change_requests") or []
            for trace in traces:
                if str(trace.get("id") or "") != superseded_by:
                    continue
                trace["supersedes"] = [
                    str(item) for item in (trace.get("supersedes") or [])
                    if str(item) != prior_id]
                if isinstance(trace.get("supersede_bases"), dict):
                    trace["supersede_bases"].pop(prior_id, None)
            global_corrections = baseline.budget.setdefault("supersede_corrections", [])
            key = (prior_id, superseded_by)
            if not any((str(item.get("prior_request_id") or ""),
                        str(item.get("old_superseded_by") or "")) == key
                       for item in global_corrections if isinstance(item, dict)):
                global_corrections.append({**correction, "baseline_version": baseline.version})
        changed = True
    for row in rows:
        supersedes = [str(item) for item in (row.get("supersedes") or [])]
        if not supersedes:
            continue
        row_id = str(row.get("id") or "")
        bases = row.get("supersede_bases") if isinstance(row.get("supersede_bases"), dict) else {}
        kept: list[str] = []
        dropped: list[str] = []
        for sid in supersedes:
            if str(bases.get(sid) or "").strip():
                kept.append(sid)
                continue
            prior = rows_by_id.get(sid)
            if (prior is not None
                    and str(prior.get("superseded_by") or "") == row_id
                    and str(prior.get("supersede_basis") or "").strip()):
                kept.append(sid)
            else:
                dropped.append(sid)
        if not dropped:
            continue
        row["supersedes"] = kept
        if bases:
            row["supersede_bases"] = {key: value for key, value in bases.items() if key in kept}
        for sid in dropped:
            correction = {
                "prior_request_id": sid,
                "old_superseded_by": row_id,
                "previous_status": "superseded",
                "restored_status": "",
                "reason": "历史关系仅按修改路径重叠记录替代，缺少明确依据；已从替代列表中清理。",
                "actor": "system_trace_correction",
                "at": now_iso(),
            }
            corrections = list(row.get("supersede_corrections") or [])
            if not any(item.get("prior_request_id") == sid for item in corrections
                       if isinstance(item, dict)):
                corrections.append(correction)
                row["supersede_corrections"] = corrections[-10:]
            if baseline is not None:
                for trace in baseline.budget.get("applied_change_requests") or []:
                    if str(trace.get("id") or "") != row_id:
                        continue
                    trace["supersedes"] = [item for item in (trace.get("supersedes") or [])
                                           if str(item) != sid]
                    if isinstance(trace.get("supersede_bases"), dict):
                        trace["supersede_bases"].pop(sid, None)
        changed = True
    return changed


def _sync_human_inputs_locked(root: Path, baseline: Baseline,
                              rows: list[dict[str, Any]] | None = None,
                              *, save: bool = True) -> dict[str, Any]:
    store = ChangeRequestStore(root)
    rows = [deepcopy(row) for row in (rows if rows is not None else (
        store._load() if store.path.is_file() else []))]
    changed = False
    by_issue = {str(issue.get("id")): issue for issue in baseline.issues
                if isinstance(issue, dict) and issue.get("id")}
    sorted_rows = sorted(rows, key=lambda row: (
        int(row.get("sequence") or 0), str(row.get("created_at") or "")))
    if _correct_legacy_supersedes(sorted_rows, baseline):
        changed = True
    for index, row in enumerate(sorted_rows, 1):
        if not row.get("sequence"):
            row["sequence"] = index
            changed = True
        issue_id = str(row.get("candidate_issue_id") or row.get("issue_id") or "")
        issue = by_issue.get(issue_id) if issue_id else None
        old_status = row.get("status")
        active_issue_statuses = {
            "received", "generating_preview", "pending_confirmation",
            "candidate_pending_review", "pending", "processing", "needs_supplement",
        }
        if issue is not None and old_status in active_issue_statuses:
            if issue.get("status") == "resolved":
                resolution = issue.get("resolution") or {}
                candidate = deepcopy(row.get("candidate") or {}) if isinstance(
                    row.get("candidate"), dict) else {}
                verified_by = resolution.get("verified_by") or resolution.get("role") or ""
                # change_request 本身不是独立复核者；如果是历史占位值则视为无复核。
                if verified_by == "change_request":
                    verified_by = ""
                if not verified_by or verified_by == "current_version_reviews":
                    # 未取得真实独立复核前不能提前标记已落实。
                    if old_status != "candidate_pending_review":
                        _append_status(row, "candidate_pending_review",
                                       "缺少独立复核结果，保持候选待复核")
                    changed = True
                    continue
                record_resolution = {
                    "issue_id": str(issue.get("id") or issue_id),
                    "revision_id": str(issue.get("revision_id") or ""),
                    "verified_by": verified_by,
                    "note": str(resolution.get("note") or resolution.get("detail") or ""),
                    "baseline_version": resolution.get("baseline_version") or issue.get("closed_version") or baseline.version,
                    "verified_at": resolution.get("at") or now_iso(),
                    "via": row.get("resolution_via") or (
                        "initial_draft" if (candidate.get("via") == "initial_draft") else "candidate_patch"),
                }
                row["resolution"] = record_resolution
                base_version = (candidate.get("result_version")
                                or row.get("candidate_applied_version")
                                or row.get("applied_version") or baseline.version)
                base_hash = (candidate.get("result_hash")
                             or row.get("candidate_applied_hash")
                             or row.get("applied_hash") or baseline.hash)
                row["applied_version"] = base_version
                row["applied_hash"] = base_hash
                if candidate:
                    candidate["status"] = "passed"
                    candidate["review"] = deepcopy(record_resolution)
                    candidate["validation"] = {"passed": True, "errors": []}
                    row["candidate"] = candidate
                row["failure_stage"] = ""
                row["error_code"] = ""
                row["error"] = ""
                _record_change_progress(
                    row, "review_passed", status="applied",
                    detail=f"已落实到基线 v{base_version} 并经独立复核",
                    verified_by=verified_by, issue_id=record_resolution["issue_id"],
                    applied_version=base_version, applied_hash=base_hash)
                _append_status(row, "applied", f"已落实到基线 v{base_version} 并经独立复核")
                changed = True
            elif issue.get("status") == "pending_verification":
                if old_status != "candidate_pending_review":
                    _append_status(row, "candidate_pending_review", "候选基线待独立复核")
                    _record_change_progress(
                        row, "candidate_pending_review", status="candidate_pending_review",
                        detail="候选基线待独立复核",
                        candidate_issue_id=str(issue.get("id") or issue_id))
                candidate = row.get("candidate")
                if isinstance(candidate, dict) and candidate.get("status") != "pending_verification":
                    candidate["status"] = "pending_verification"
                changed = True
            elif issue.get("status") == "open":
                if old_status == "received":
                    _append_status(row, "pending", "问题已登记，等待修订")
                    _record_change_progress(
                        row, "issue_registered", status="pending",
                        detail="问题已登记，等待修订",
                        candidate_issue_id=str(issue.get("id") or issue_id))
                if int(issue.get("fix_attempts") or 0) >= 2:
                    row["failure_stage"] = "verification"
                    row["error_code"] = row.get("error_code") or "VERIFICATION_RETRYING"
                    row["error"] = row.get("error") or "连续修复未通过复核，等待协调者处理"
                    _record_change_progress(
                        row, "review_retrying", status=row.get("status"),
                        detail=row["error"], failure_stage="verification",
                        error_code=row["error_code"])
                changed = True
            elif issue.get("status") == "blocked":
                _append_status(row, "blocked", "问题被阻塞")
                row["failure_stage"] = row.get("failure_stage") or "verification"
                row["error_code"] = row.get("error_code") or "ISSUE_BLOCKED"
                row["error"] = row.get("error") or (issue.get("resolution") or {}).get("detail", "问题被阻塞")
                if old_status != "blocked":
                    _record_change_progress(
                        row, "review_blocked", status="blocked",
                        detail=row["error"], failure_stage=row["failure_stage"],
                        error_code=row["error_code"])
                changed = True
        if (row.get("superseded_by") and row.get("supersede_basis")
                and row.get("status") not in {"superseded", "not_adopted"}):
            _append_status(
                row, "superseded",
                f"已被 {row.get('superseded_by')} 替代：{row.get('supersede_basis')}")
            _record_change_progress(
                row, "superseded", status="superseded",
                detail=f"已被 {row.get('superseded_by')} 替代：{row.get('supersede_basis')}",
                superseded_by=row.get("superseded_by"),
                supersede_basis=row.get("supersede_basis"))
            changed = True

    inputs = []
    for row in sorted_rows:
        resolution = row.get("resolution") if isinstance(row.get("resolution"), dict) else {}
        candidate = row.get("candidate") if isinstance(row.get("candidate"), dict) else {}
        preview = row.get("preview") if isinstance(row.get("preview"), dict) else {}
        confirmation = row.get("confirmation") if isinstance(row.get("confirmation"), dict) else {}
        inputs.append({
            "id": row.get("id"), "sequence": int(row.get("sequence") or 0),
            "category": row.get("category") or "change",
            "status": row.get("status") or "received",
            "text": row.get("text") or "", "actor": row.get("actor") or "",
            "submitted_version": int(row.get("submitted_version") or 0),
            "submitted_hash": str(row.get("submitted_hash") or ""),
            "submitted_at": row.get("created_at") or "",
            "updated_at": row.get("updated_at") or "",
            "candidate_status": candidate.get("status") or "",
            "preview_id": preview.get("preview_id") or row.get("preview_id") or "",
            "preview_source_version": preview.get("source_version"),
            "confirmation_status": confirmation.get("status") or "",
            "failure_stage": row.get("failure_stage") or "",
            "error_code": row.get("error_code") or "",
            "error": row.get("error") or "",
            "applied_version": row.get("applied_version"),
            "applied_hash": row.get("applied_hash") or "",
            "candidate_applied_version": row.get("candidate_applied_version"),
            "candidate_applied_hash": row.get("candidate_applied_hash") or "",
            "changed_fields": list(row.get("changed_fields") or []),
            "affected_requirements": list(row.get("affected_requirements") or []),
            "supersede_basis": row.get("supersede_basis") or "",
            "resolution_issue_id": resolution.get("issue_id") or row.get("candidate_issue_id") or row.get("issue_id") or "",
            "resolution_revision_id": resolution.get("revision_id") or "",
            "resolution_verified_by": resolution.get("verified_by") or "",
            "resolution_note": resolution.get("note") or "",
            "resolution_reason": row.get("conclusion_reason") or "",
            "resolution_via": resolution.get("via") or "",
            "supersedes": list(row.get("supersedes") or []),
            "superseded_by": row.get("superseded_by") or "",
            "progress": deepcopy(row.get("progress") or {}),
            "progress_log": deepcopy((row.get("progress_log") or [])[-10:]),
            "last_apply_failure": deepcopy(row.get("last_apply_failure")),
        })
    terminal = set(HUMAN_TERMINAL_STATUSES)
    aligned = 0
    for row in inputs:
        if row["status"] in terminal:
            aligned = row["sequence"]
        else:
            break
    processed = max((row["sequence"] for row in inputs
                     if row["status"] in terminal | {"blocked", "needs_supplement"}), default=0)
    summary = {
        "inputs": inputs,
        "max_sequence": max((row["sequence"] for row in inputs), default=0),
        "aligned_sequence": aligned,
        "processed_sequence": processed,
        "updated_at": now_iso(),
    }
    baseline.budget["human_inputs"] = summary
    baseline.budget["human_input_aligned_sequence"] = aligned
    if save and rows and (changed or not store.path.is_file()):
        store._save(rows)
    return summary


def sync_human_inputs(change_root: str | Path, baseline: Baseline) -> dict[str, Any]:
    """Synchronize human request status from baseline verification and expose gate state."""
    root = Path(change_root)
    if not (root / "change_requests.json").is_file():
        summary = {
            "inputs": [], "max_sequence": 0, "aligned_sequence": 0,
            "processed_sequence": 0, "updated_at": now_iso(),
        }
        baseline.budget["human_inputs"] = summary
        baseline.budget["human_input_aligned_sequence"] = 0
        return summary
    try:
        with _change_lock(root):
            return _sync_human_inputs_locked(root, baseline)
    except ContractError as error:
        if error.code == "CHANGE_REQUEST_BUSY":
            return baseline.budget.get("human_inputs") or {
                "inputs": [], "max_sequence": 0, "aligned_sequence": 0,
                "processed_sequence": 0}
        raise


def _human_input_blocked(baseline: Baseline, row: dict[str, Any], *,
                         failure_stage: str, error: ContractError,
                         candidate: dict[str, Any] | None = None) -> None:
    baseline.stop_reason = "human_input_blocked"
    detail = {
        "request_id": row.get("id"), "sequence": int(row.get("sequence") or 0),
        "category": row.get("category") or "change",
        "failure_stage": failure_stage,
        "error_code": error.code, "message": error.message,
        "at": now_iso(),
    }
    baseline.budget.setdefault("human_input_blocked", []).append(detail)
    if candidate is not None:
        row["candidate"] = candidate


def _preview_stale_reason(baseline: Baseline, preview: Any) -> str:
    if not isinstance(preview, dict) or not preview:
        return "缺少修改预览"
    source_version = int(preview.get("source_version") or 0)
    source_hash = str(preview.get("source_hash") or "")
    if source_version == baseline.version and (
            not source_hash or source_hash == baseline.hash):
        return ""
    values = preview.get("source_values")
    if not isinstance(values, dict) or not values:
        return "基线版本已变化，且旧预览没有可核对的目标内容"
    for path, item in values.items():
        if not isinstance(item, dict):
            continue
        present, current = _preview_value(baseline, str(path))
        stored_present = bool(item.get("present"))
        if present != stored_present:
            return f"确认前目标字段存在性已变化：{path}"
        if stored_present and current != item.get("value"):
            return f"确认前目标字段已变化：{path}"
    return ""


def _set_human_wait(baseline: Baseline, row: dict[str, Any], *,
                    stop_reason: str, failure_stage: str = "") -> None:
    baseline.stop_reason = stop_reason
    record = {
        "request_id": row.get("id"), "sequence": int(row.get("sequence") or 0),
        "status": row.get("status") or "",
        "failure_stage": failure_stage,
        "at": now_iso(),
    }
    baseline.budget.setdefault("human_input_waiting", []).append(record)


def process_pending_change_requests(change_root: str | Path, baseline: Baseline, *,
                                    round_no: int = 0,
                                    events: Any | None = None,
                                    say: Callable[[str], None] | None = None,
                                    call_model: Callable[..., Any] | None = None,
                                    agent: Any | None = None,
                                    remember: Callable[[dict[str, Any], Any], None] | None = None
                                    ) -> list[dict[str, Any]]:
    """Process human inputs at a safe boundary.

    Preview generation never mutates the effective baseline.  Only a preview
    confirmed by a human may submit a candidate baseline, which then still has
    to go through independent verification and the existing quality gate.
    """
    root = Path(change_root)
    store = ChangeRequestStore(root)
    if not store.path.is_file():
        return []
    try:
        with _change_lock(root):
            rows = store._load()
            ordered = sorted(rows, key=lambda row: (
                int(row.get("sequence") or 0), str(row.get("created_at") or "")))
            actionable_statuses = {
                "received", "generating_preview", "pending", "processing",
                "pending_confirmation",
            }
            if not any(row.get("status") in actionable_statuses for row in ordered):
                _sync_human_inputs_locked(root, baseline, rows)
                return []
            applied_now: list[dict[str, Any]] = []
            known_applied = set((baseline.budget or {}).get("applied_change_request_ids") or [])

            def _block_row(row: dict[str, Any], trace: dict[str, Any], error: ContractError,
                           failure_stage: str, *, stop_reason: str = "human_input_blocked",
                           event_action: str = "change_request_blocked") -> None:
                row.update(status="blocked", error_code=error.code, error=error.message,
                           failure_stage=failure_stage, candidate=trace,
                           changed_fields=[], affected_requirements=[])
                _record_change_progress(
                    row, "blocked", status="blocked",
                    detail=f"{failure_stage}: {error.message}",
                    failure_stage=failure_stage, error_code=error.code,
                    error_message=error.message)
                _append_status(row, "blocked", f"{failure_stage}: {error.message}")
                _human_input_blocked(
                    baseline, row, failure_stage=failure_stage,
                    error=error, candidate=trace)
                if stop_reason != "human_input_blocked":
                    baseline.stop_reason = stop_reason
                store._save(rows)
                if events is not None:
                    events.emit("human", event_action,
                                f"人工输入 {row.get('id')} 处理受阻（{failure_stage}）："
                                f"{error.message}",
                                object_type="baseline",
                                object_id=baseline.baseline_id, version=baseline.version)
                if say is not None:
                    say(f"人工输入 {row.get('id')} 处理受阻（{failure_stage}）：{error.message}")

            def _generate_preview(row: dict[str, Any]) -> str:
                trace = _candidate_trace(row, baseline)
                row.update(status="generating_preview",
                           attempts=int(row.get("attempts") or 0) + 1,
                           preview_attempts=int(row.get("preview_attempts") or 0) + 1,
                           error_code="", error="", failure_stage="", candidate=trace)
                _record_change_progress(
                    row, "preview_generating", status="generating_preview",
                    detail="开始生成修改预览")
                _append_status(row, "generating_preview", "开始生成修改预览")
                store._save(rows)
                try:
                    result = _run_candidate(
                        baseline, row, round_no, call_model=call_model,
                        agent=agent, remember=remember)
                except _BudgetPaused:
                    error = ContractError(
                        "BUDGET_EXHAUSTED",
                        "累计调用或时间预算不足，人工输入保留为处理受阻，不按旧要求发布", "budget")
                    failed = _record_rejection(trace, error, status="generating",
                                               failure_stage="budget_exhausted")
                    _block_row(row, failed, error, "budget_exhausted")
                    return "stop"
                except _ProviderPaused as paused:
                    failed = _record_rejection(
                        trace, paused.error, status="generating", failure_stage="model_call")
                    _block_row(row, failed, paused.error, "model_call")
                    return "stop"
                except _CandidateFailure as failure:
                    _block_row(row, failure.candidate_trace, failure.error,
                               failure.failure_stage)
                    return "stop"
                except Exception as error:  # noqa: BLE001 - keep request/checkpoint audited
                    wrapped = ContractError(
                        "CHANGE_FAILED", f"人工输入处理失败：{error}", "change_request")
                    failed = _record_rejection(trace, wrapped, status="validation_failed",
                                               failure_stage="preview_generation")
                    _block_row(row, failed, wrapped, "preview_generation")
                    return "stop"
                kind = str(result.get("kind") or "")
                if kind == "not_adopted":
                    trace = deepcopy(result.get("candidate_trace") or trace)
                    trace["status"] = "not_adopted"
                    reason = str(result.get("reason") or "未采纳")
                    row.update(status="not_adopted", failure_stage="", error_code="",
                               error="", conclusion_reason=reason, candidate=trace)
                    _record_change_progress(
                        row, "not_adopted", status="not_adopted",
                        detail=reason, conclusion_reason=reason)
                    _append_status(row, "not_adopted", reason)
                    store._save(rows)
                    if events is not None:
                        events.emit("human", "change_request_not_adopted",
                                    f"普通建议 {row.get('id')} 未采纳：{reason}",
                                    object_type="baseline",
                                    object_id=baseline.baseline_id, version=baseline.version)
                    if say is not None:
                        say(f"普通建议 {row.get('id')} 未采纳：{reason}")
                    return "continue"
                if kind == "needs_clarification":
                    trace = deepcopy(result.get("candidate_trace") or trace)
                    trace["status"] = "generating"
                    trace["failure_stage"] = "coordinator_refused"
                    trace["validation"] = {"passed": False, "errors": [{
                        "code": "NEEDS_CLARIFICATION",
                        "message": result.get("reason") or "需要补充信息"}]}
                    row.update(status="needs_supplement", failure_stage="coordinator_refused",
                               error_code="NEEDS_CLARIFICATION",
                               error=result.get("reason") or "需要补充信息",
                               clarification_question=result.get("question") or "",
                               candidate=trace)
                    _record_change_progress(
                        row, "needs_supplement", status="needs_supplement",
                        detail=result.get("reason") or "需要补充信息",
                        clarification_question=result.get("question") or "")
                    _append_status(row, "needs_supplement",
                                   result.get("reason") or "需要补充信息")
                    _set_human_wait(baseline, row, stop_reason="awaiting_human_input",
                                    failure_stage="coordinator_refused")
                    store._save(rows)
                    if say is not None:
                        say(f"人工输入 {row.get('id')} 需要补充：{result.get('reason') or ''}")
                    return "waiting"
                if kind != "preview_ready":
                    error = ContractError("CHANGE_PREVIEW_MISSING",
                                          "协调者未返回可确认的修改预览", "preview")
                    failed = _record_rejection(trace, error, status="validation_failed",
                                               failure_stage="preview_generation")
                    _block_row(row, failed, error, "preview_generation")
                    return "stop"
                preview = result["preview"]
                candidate_trace = result["candidate_trace"]
                row.update(
                    status="pending_confirmation", updated_at=now_iso(),
                    preview=preview,
                    preview_id=preview.get("preview_id"),
                    confirmation={"status": "pending", "preview_id": preview.get("preview_id"),
                                  "source_version": preview.get("source_version"),
                                  "source_hash": preview.get("source_hash"),
                                  "sequence": int(row.get("sequence") or 0)},
                    changed_fields=result["changed_fields"],
                    affected_requirements=result["affected_requirements"],
                    supersedes=list(result.get("supersedes") or []),
                    supersede_bases=deepcopy(result.get("supersede_bases") or {}),
                    candidate_issue_id=str(result.get("candidate_issue_id") or ""),
                    candidate=candidate_trace,
                    failure_stage="", error_code="", error="")
                _record_change_progress(
                    row, "preview_ready", status="pending_confirmation",
                    detail=f"修改预览 {preview.get('preview_id')} 已生成，等待人工确认、补充或撤回",
                    preview_id=preview.get("preview_id"),
                    source_version=preview.get("source_version"),
                    source_hash=preview.get("source_hash"))
                _append_status(
                    row, "pending_confirmation",
                    f"修改预览 {preview.get('preview_id')} 已生成，等待人工确认、补充或撤回")
                store._save(rows)
                _set_human_wait(baseline, row, stop_reason="awaiting_human_input")
                if events is not None:
                    events.emit("human", "change_request_preview_ready",
                                f"人工输入 {row.get('id')} 的修改预览已生成，等待确认",
                                object_type="baseline",
                                object_id=baseline.baseline_id, version=baseline.version)
                if say is not None:
                    say(f"人工输入 {row.get('id')} 修改预览已生成，等待人工确认")
                return "waiting"

            for row in ordered:
                request_id = str(row.get("id") or "")
                status = str(row.get("status") or "")
                if status in {"pending", "processing", "generating_preview"}:
                    # 旧检查点/中断恢复：旧状态按新流程重新生成预览。
                    status = "received"
                    row["status"] = "received"
                    row["preview"] = None
                    row["confirmation"] = None
                if status not in {"received", "pending_confirmation"}:
                    continue
                if request_id in known_applied:
                    issue_id = str(row.get("candidate_issue_id") or "")
                    if issue_id:
                        if status != "candidate_pending_review":
                            _append_status(row, "candidate_pending_review",
                                           "恢复运行：复用已落盘候选，等待独立复核")
                    else:
                        _append_status(row, "applied", "恢复运行：复用已应用结果")
                    _record_change_progress(
                        row, "resume_reused_applied_candidate", status=row.get("status"),
                        detail="恢复运行：复用已落盘候选，不重复应用",
                        candidate_issue_id=issue_id)
                    row["updated_at"] = now_iso()
                    store._save(rows)
                    continue
                if row.get("requirement_ids"):
                    known_ids = {str(item.get("id")) for item in baseline.requirements}
                    unknown = [rid for rid in row["requirement_ids"] if rid not in known_ids]
                    if unknown:
                        error = ContractError(
                            "UNKNOWN_REQUIREMENT",
                            "找不到关联需求：" + "、".join(unknown), "requirement_ids")
                        trace = _record_rejection(
                            _candidate_trace(row, baseline), error,
                            status="validation_failed", failure_stage="candidate_validation")
                        _block_row(row, trace, error, "candidate_validation")
                        break
                if row.get("category") == "issue" and status == "received":
                    issue_id = _ensure_issue_request(baseline, row, round_no)
                    row.update(issue_id=issue_id, resolution_via="issue_flow",
                               updated_at=now_iso(), error_code="", error="")
                    _append_status(row, "pending", f"问题已登记 {issue_id}，进入现有问题处理流程")
                    store._save(rows)
                    if events is not None:
                        events.emit("human", "human_input_issue_created",
                                    f"人工问题 {request_id} 已登记为 {issue_id}",
                                    object_type="issue", object_id=issue_id,
                                    version=baseline.version)
                    if say is not None:
                        say(f"人工问题 {request_id} 已进入问题流程：{issue_id}")
                    continue
                if status == "received":
                    outcome = _generate_preview(row)
                    if outcome in {"waiting", "stop"}:
                        break
                    continue

                # pending_confirmation
                confirmation = row.get("confirmation") if isinstance(
                    row.get("confirmation"), dict) else {}
                if confirmation.get("status") != "confirmed":
                    _set_human_wait(baseline, row, stop_reason="awaiting_human_input")
                    continue
                preview = row.get("preview")
                stale_reason = _preview_stale_reason(baseline, preview)
                if stale_reason:
                    stale = list(row.get("stale_previews") or [])
                    if isinstance(preview, dict):
                        stale.append({**deepcopy(preview), "invalidated_at": now_iso(),
                                      "invalidated_reason": stale_reason})
                    row["stale_previews"] = stale[-5:]
                    row["preview"] = None
                    row["confirmation"] = None
                    row["candidate"] = None
                    row["status"] = "received"
                    _record_change_progress(
                        row, "preview_stale", status="received",
                        detail=f"确认时发现内容已变化，旧预览失效并重新核对：{stale_reason}")
                    _append_status(row, "received",
                                   f"确认时发现内容已变化，旧预览失效并重新核对：{stale_reason}")
                    store._save(rows)
                    if events is not None:
                        events.emit("human", "change_request_preview_stale",
                                    f"人工输入 {request_id} 的旧预览因内容变化失效，重新生成预览",
                                    object_type="baseline",
                                    object_id=baseline.baseline_id, version=baseline.version)
                    outcome = _generate_preview(row)
                    if outcome in {"waiting", "stop"}:
                        break
                    continue
                issue = _new_change_issue(baseline, row, round_no)
                context = _change_context(baseline, row, issue, round_no)
                trace = _candidate_trace(row, baseline)
                _record_change_progress(
                    row, "candidate_applying", status="pending_confirmation",
                    detail="人工已确认，正在候选副本上应用修改",
                    preview_id=preview.get("preview_id"),
                    confirmed_by=confirmation.get("actor") or row.get("actor") or "人工",
                    source_version=preview.get("source_version"),
                    source_hash=preview.get("source_hash"))
                store._save(rows)
                try:
                    result = _apply_candidate(
                        baseline, row, preview.get("raw_output"), context, round_no)
                    if result.get("suspected_conflicts"):
                        checks = _review_suspected_conflicts(
                            baseline, result["suspected_conflicts"], context,
                            call_model=call_model, agent=agent, remember=remember)
                        result["candidate_trace"]["conflict_review"] = checks
                except _BudgetPaused:
                    error = ContractError(
                        "BUDGET_EXHAUSTED",
                        "累计调用或时间预算不足，已确认的候选未提交，保留待处理状态", "budget")
                    failed = _record_rejection(trace, error, status="preview_ready",
                                               failure_stage="budget_exhausted")
                    row["confirmation"] = {**confirmation, "status": "confirmed"}
                    _block_row(row, failed, error, "budget_exhausted")
                    break
                except _ProviderPaused as paused:
                    failed = _record_rejection(trace, paused.error, status="preview_ready",
                                               failure_stage="model_call")
                    _block_row(row, failed, paused.error, "model_call")
                    break
                except _PatchRejected as exc:
                    failed = _record_rejection(trace, exc.error, status="validation_failed",
                                               failure_stage="candidate_validation")
                    _block_row(row, failed, exc.error, "candidate_validation")
                    break
                except ContractError as error:
                    stage = ("conflict_review" if error.code in {
                        "CHANGE_CONFLICT_CONFIRMED", "CHANGE_CONFLICT_UNCERTAIN",
                        "CONFLICT_REVIEW_FAILED", "INCOMPLETE_CONFLICT_REVIEW"}
                             or str(error.path or "") == "conflict_checks"
                             else "candidate_validation")
                    failed = _record_rejection(trace, error, status="validation_failed",
                                               failure_stage=stage)
                    _block_row(row, failed, error, stage)
                    break
                except Exception as error:  # noqa: BLE001 - 内部异常保留确认，不能伪装成撤回
                    wrapped = ContractError(
                        "CHANGE_APPLY_INTERNAL_ERROR",
                        f"候选应用内部失败：{type(error).__name__}: {error}", "candidate")
                    failed = _record_rejection(
                        trace, wrapped, status="validation_failed",
                        failure_stage="candidate_application")
                    row.update(
                        failure_stage="candidate_application",
                        error_code=wrapped.code, error=wrapped.message,
                        candidate=failed,
                        last_apply_failure={
                            "type": type(error).__name__, "message": str(error),
                            "at": now_iso(),
                        })
                    _record_change_progress(
                        row, "apply_internal_failure", status="pending_confirmation",
                        detail=wrapped.message,
                        failure_stage="candidate_application",
                        error_code=wrapped.code, exception_type=type(error).__name__)
                    _human_input_blocked(
                        baseline, row, failure_stage="candidate_application",
                        error=wrapped, candidate=failed)
                    store._save(rows)
                    break
                candidate_baseline = result["candidate"]
                authorization = {
                    "request_id": request_id,
                    "preview_id": str(preview.get("preview_id") or row.get("preview_id") or ""),
                    "confirmed_by": str(confirmation.get("actor") or row.get("actor") or "人工"),
                    "confirmed_at": str(confirmation.get("at") or now_iso()),
                    "source_version": preview.get("source_version"),
                    "source_hash": preview.get("source_hash"),
                    "sequence": int(row.get("sequence") or 0),
                }
                candidate_issue_id = str(result.get("candidate_issue_id") or "")
                for candidate_issue in candidate_baseline.issues:
                    if str(candidate_issue.get("id") or "") == candidate_issue_id:
                        candidate_issue["human_authorized"] = True
                        candidate_issue["authorization"] = deepcopy(authorization)
                for revision in candidate_baseline.revisions:
                    if (revision.get("issue_id") == candidate_issue_id
                            or revision.get("change_request_id") == request_id):
                        revision["human_authorized"] = True
                        revision["authorization"] = deepcopy(authorization)
                baseline.__dict__.update(candidate_baseline.__dict__)
                candidate_trace = result["candidate_trace"]
                candidate_trace["status"] = "pending_verification"
                candidate_trace["authorization"] = deepcopy(authorization)
                supersedes = list(result.get("supersedes") or [])
                supersede_bases = deepcopy(result.get("supersede_bases") or {})
                row.update(
                    status="candidate_pending_review", updated_at=now_iso(),
                    confirmation={**confirmation, "status": "applied",
                                  "applied_at": now_iso()},
                    applied_version=None, applied_hash="",
                    candidate_applied_version=candidate_trace.get("result_version"),
                    candidate_applied_hash=candidate_trace.get("result_hash"),
                    changed_fields=result["changed_fields"],
                    affected_requirements=result["affected_requirements"],
                    candidate_issue_id=candidate_issue_id,
                    supersedes=supersedes,
                    supersede_bases=supersede_bases,
                    candidate=candidate_trace,
                    failure_stage="", error_code="", error="",
                    authorization=deepcopy(authorization))
                _record_change_progress(
                    row, "candidate_applied", status="candidate_pending_review",
                    detail=f"候选基线 v{candidate_trace.get('result_version')} 已提交，等待独立复核",
                    candidate_version=candidate_trace.get("result_version"),
                    candidate_hash=candidate_trace.get("result_hash"),
                    candidate_issue_id=candidate_issue_id,
                    preview_id=preview.get("preview_id"),
                    confirmed_by=authorization["confirmed_by"])
                _append_status(
                    row, "candidate_pending_review",
                    f"人工已确认，候选基线 v{candidate_trace.get('result_version')} 已提交，等待独立复核")
                for prior in rows:
                    if prior is row or str(prior.get("id") or "") not in supersedes:
                        continue
                    prior_id = str(prior.get("id") or "")
                    basis = str(supersede_bases.get(prior_id) or "").strip()
                    if not basis:
                        continue
                    prior["superseded_by"] = request_id
                    prior["supersede_basis"] = basis
                    prior["superseded_reason"] = basis
                    if prior.get("status") not in {"not_adopted"}:
                        _append_status(
                            prior, "superseded", f"被后续人工输入 {request_id} 替代：{basis}")
                        _record_change_progress(
                            prior, "superseded", status="superseded",
                            detail=f"被后续人工输入 {request_id} 替代：{basis}",
                            superseded_by=request_id, supersede_basis=basis)
                    prior["updated_at"] = now_iso()
                store._save(rows)
                applied_now.append(deepcopy(row))
                if events is not None:
                    events.emit("human", "change_request_candidate_applied",
                                f"人工输入 {request_id} 已确认，候选基线已提交为 "
                                f"v{baseline.version}，等待独立复核",
                                object_type="baseline",
                                object_id=baseline.baseline_id, version=baseline.version)
                if say is not None:
                    say(f"人工输入 {request_id} 已确认，候选基线已提交为基线 v{baseline.version}，待独立复核")
            _sync_human_inputs_locked(root, baseline, rows)
            return applied_now
    except ContractError as error:
        if error.code == "CHANGE_REQUEST_BUSY":
            if say is not None:
                say("变更队列正在被另一个进程处理，稍后在下一阶段边界重试")
            return []
        raise
    except OSError as error:
        if say is not None:
            say(f"读取变更队列失败，稍后重试：{error}")
        return []


def change_request_ref(record: dict[str, Any]) -> dict[str, Any]:
    return {"version": record.get("submitted_version"), "hash": record.get("submitted_hash")}
