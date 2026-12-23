"""需求快照：把用户输入整理成带编号、带版本、可追溯的条目集合。

条目分三类（`requirement` / `constraint` / `open`），编号分别为 `R-01`、
`C-01`、`Q-01`，编号一旦分配就不再复用——草案和规格都靠它回指原始输入。

版本规则：
- 初始解析为 v1，状态 `draft`；
- `confirm()` 只改状态，不改内容，因此不升版本；
- 任何编辑走 `revise()`，版本 +1、状态退回 `draft`，旧版本文件保留只读。

来源规则：每条条目都带 `source{section,start_line,end_line,excerpt}`，
行号从 1 开始，指向原始输入里的真实位置，便于答辩时逐条对回原文。
"""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from .blackboard import _question_key
from .constraints import forbidden_subjects, introduces_subject, shares_topic
from .contracts import ContractError, has_confirmed_answer
from .acceptance import ACCEPTANCE_PROTOCOL_VERSION, parse_acceptance, parse_acceptance_legacy
from .storage import content_hash, now_iso, read_json, write_json

ITEM_TYPES = ("requirement", "constraint", "open")
ITEM_TYPE_LABEL = {
    "requirement": "明确要求",
    "constraint": "约束",
    "open": "待澄清",
}
ITEM_PREFIX = {"requirement": "R", "constraint": "C", "open": "Q"}
PRIORITIES = ("must", "should", "could")
PRIORITY_LABEL = {"must": "必须", "should": "应当", "could": "可选"}
SNAPSHOT_STATUS = ("draft", "confirmed")

_BULLET = re.compile(r"^\s*(?:[-*+•]|\(?\d+[.)、]|[①-⑳])\s*")
_EXPLICIT = re.compile(r"^\s*(需求|要求|约束|限制|边界|待澄清|澄清|问题)\s*[:：]\s*(.+)$")
_ACCEPTANCE = re.compile(r"验收(?:标准)?\s*(?:是|为|[:：])\s*(.+)$")
_SENTENCE_END = re.compile(r"(?<=[。；;！!？?])")
_CLAUSE = re.compile(r"[，,]")

_PREFIX_TYPE = {
    "需求": "requirement", "要求": "requirement",
    "约束": "constraint", "限制": "constraint", "边界": "constraint",
    "待澄清": "open", "澄清": "open", "问题": "open",
}

# 约束是“对外部边界的限制”，不是功能点；这里只收资源、时间、技术与合规类措辞
CONSTRAINT_HINTS = (
    "期限", "截止", "预算", "成本", "经费", "人力", "只有", "仅限", "仅为",
    "不得", "禁止", "不做", "不能", "不支持", "不引入", "不接", "技术栈",
    "合规", "审核", "天内", "周内", "月内", "人以内", "人以内完成", "上限",
    "不超过", "不超过", "至少", "最多", "兼容", "必须使用", "必须部署",
)
QUESTION_HINTS = (
    "待定", "待确认", "是否", "要不要", "不确定", "暂不明确", "需要确认",
    "可能", "或者", "？", "?",
)
MUST_HINTS = ("必须", "核心", "关键", "首要", "一定要")
COULD_HINTS = ("可选", "最好", "以后", "后续", "加分项", "可以不做")


def _next_id(prefix: str, used: set[str]) -> str:
    number = 1
    while f"{prefix}-{number:02d}" in used:
        number += 1
    return f"{prefix}-{number:02d}"


def _looks_constraint(text: str) -> bool:
    return any(word in text for word in CONSTRAINT_HINTS)


def _looks_question(text: str) -> bool:
    return any(word in text for word in QUESTION_HINTS)


def classify(text: str) -> str:
    """按“待澄清 > 约束 > 明确要求”的顺序判定类型。

    明确的 `约束：` 前缀优先于自动判定；没有前缀时看措辞。
    """
    if _looks_question(text):
        return "open"
    if _looks_constraint(text):
        return "constraint"
    return "requirement"


def _priority(text: str, kind: str) -> str:
    if kind == "constraint":
        return "must"
    if any(word in text for word in MUST_HINTS):
        return "must"
    if any(word in text for word in COULD_HINTS):
        return "could"
    return "should"


def _acceptance(text: str) -> list[str]:
    match = _ACCEPTANCE.search(text)
    if not match:
        return []
    value = match.group(1).strip(" 。；;")
    return [value] if value else []


def _split_sentences(text: str) -> list[str]:
    parts = [part.strip() for part in _SENTENCE_END.split(text)]
    return [part for part in parts if part]


def _split_clauses(text: str) -> list[str]:
    """约束句里常见“两周内上线，只有两名开发”，按逗号拆成两条更利于核对。"""
    clauses = [clause.strip() for clause in _CLAUSE.split(text) if clause.strip()]
    if len(clauses) > 1 and all(_looks_constraint(clause) for clause in clauses):
        return clauses
    return [text]


def acceptance_merge_key(text: str) -> tuple[str, ...]:
    """只用条件/动作/可观察结果生成合并键；边界或预期不同绝不合并。"""
    from .acceptance import parse_acceptance

    parsed = parse_acceptance(text)
    if parsed.get("parse_status") == "structured":
        return (
            "structured",
            _normalize_text(parsed.get("preconditions") or ""),
            _normalize_text(parsed.get("input") or ""),
            _normalize_text(parsed.get("expected") or ""),
        )
    return ("raw", _normalize_text(parsed.get("body") or parsed.get("raw") or text))


def merge_acceptance_duplicates(values: Iterable[Any], ids: Iterable[Any] | None = None,
                                *, requirement_id: str = "") -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """冻结前受控合并完全相同的验收条目，并保留来源映射；不同边界/结果不合并。"""
    items = [str(value).strip() for value in values if str(value).strip()]
    stored = [str(value).strip() for value in (ids or [])]
    kept: list[str] = []
    kept_ids: list[str] = []
    seen: dict[tuple[str, ...], int] = {}
    merges: list[dict[str, Any]] = []
    for index, text in enumerate(items):
        key = acceptance_merge_key(text)
        item_id = stored[index] if index < len(stored) else ""
        if key in seen:
            target = seen[key]
            merge_row = next((row for row in merges
                              if row["kept_index"] == target
                              and row["kept_text"] == kept[target]), None)
            if merge_row is None:
                merge_row = {
                    "requirement_id": requirement_id,
                    "kept_index": target,
                    "kept_id": kept_ids[target],
                    "kept_text": kept[target],
                    "merged_ids": [],
                    "merged": [],
                    "reason": "完全相同的前提、动作和可观察结果，冻结前受控合并並保留来源映射",
                }
                merges.append(merge_row)
            merge_row["merged_ids"].append(item_id)
            merge_row["merged"].append({"id": item_id, "text": text, "index": index})
            continue
        seen[key] = len(kept)
        kept.append(text)
        kept_ids.append(item_id)
    return kept, kept_ids, merges


def parse_items(raw: str) -> list[dict[str, Any]]:
    """把原文切成条目，保留行号与章节，不在这里分配编号。"""
    items: list[dict[str, Any]] = []
    section = "输入"
    for line_no, line in enumerate(raw.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            section = stripped.lstrip("#").strip() or section
            continue

        text = _BULLET.sub("", stripped).strip()
        if len(text) < 4:
            continue

        forced: str | None = None
        explicit = _EXPLICIT.match(text)
        if explicit:
            forced = _PREFIX_TYPE[explicit.group(1)]
            text = explicit.group(2).strip()
            if len(text) < 2:
                continue

        for sentence in _split_sentences(text):
            kind = forced or classify(sentence)
            pieces = _split_clauses(sentence) if kind == "constraint" else [sentence]
            for piece in pieces:
                clean = piece.strip(" 。；;")
                if len(clean) < 2:
                    continue
                items.append({
                    "type": kind,
                    "text": clean,
                    "priority": _priority(clean, kind),
                    "acceptance": _acceptance(sentence),
                    "source": {
                        "section": section,
                        "start_line": line_no,
                        "end_line": line_no,
                        "excerpt": stripped[:120],
                    },
                })
    return items


def _dedupe(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    result = []
    for item in items:
        key = (item["type"], item["text"])
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


@dataclass
class Snapshot:
    snapshot_id: str
    version: int
    status: str
    items: list[dict[str, Any]]
    raw_text: str
    created_at: str = field(default_factory=now_iso)
    parent_version: int | None = None
    confirmed_by: str | None = None
    confirmed_at: str | None = None
    retired_ids: list[str] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    publication: dict[str, Any] | None = None
    product: dict[str, Any] | None = None
    # 3：冻结规范化验收语义并记录解析协议版本；2：旧解析规则只读验证；1：历史快照只读验证。
    hash_version: int = 3
    acceptance_protocol_version: int = ACCEPTANCE_PROTOCOL_VERSION
    legacy_verified: bool = False
    freeze_on_init: bool = True

    def __post_init__(self) -> None:
        if self.freeze_on_init and self.hash_version >= 3:
            self.freeze_acceptance_semantics()

    def freeze_acceptance_semantics(self) -> None:
        """在哈希计算前冻结规范化验收内容，后续解析器升级不能改变已冻结哈希。"""
        for item in self.items:
            values = item.get("acceptance") or []
            item["acceptance_semantics"] = [parse_acceptance(value) for value in values]
            item["acceptance_protocol_version"] = self.acceptance_protocol_version
            item["acceptance_ids"] = [
                str(value) for value in (item.get("acceptance_ids") or [])
            ] or [f"ACC-{item['id']}-{index:02d}"
                  for index in range(1, len(values) + 1)]

    # ---------- 内容与查询 ----------

    @property
    def hash(self) -> str:
        return content_hash(self._content())

    def _content(self) -> dict[str, Any]:
        keys = ("id", "type", "text", "priority", "acceptance")
        optional = ("name", "user_goal", "actors", "preconditions", "trigger",
                    "normal_flow", "exceptions", "rules", "sources", "decisions", "assumptions")
        items = []
        for item in self.items:
            row = {key: item[key] for key in keys}
            for key in optional:
                if key in item and item[key] not in (None, [], ""):
                    row[key] = item[key]
            if self.hash_version >= 2:
                row["acceptance_ids"] = [
                    str(value) for value in (item.get("acceptance_ids") or [])
                ] or [f"ACC-{item['id']}-{index:02d}"
                      for index in range(1, len(item.get("acceptance") or []) + 1)]
                values = item.get("acceptance") or []
                frozen = item.get("acceptance_semantics")
                has_frozen = isinstance(frozen, list) and len(frozen) == len(values)
                if self.hash_version >= 3 and self.acceptance_protocol_version >= 3:
                    if values and not has_frozen:
                        raise ContractError(
                            "SNAPSHOT_FROZEN_FIELDS_MISSING",
                            f"快照条目 {item.get('id')} 缺少已冻结的验收语义", "items")
                    row["acceptance_semantics"] = deepcopy(frozen) if has_frozen else []
                elif self.hash_version >= 3:
                    # 历史协议：有冻结语义用冻结值；旧版本未冻结的条目按旧解析规则验证。
                    row["acceptance_semantics"] = (deepcopy(frozen) if has_frozen else [
                        parse_acceptance_legacy(value) for value in values])
                else:
                    row["acceptance_semantics"] = [
                        parse_acceptance_legacy(value) for value in values
                    ]
            items.append(row)
        content: dict[str, Any] = {"items": items}
        if self.hash_version >= 2:
            product = self.product if isinstance(self.product, dict) else {}
            content["hash_version"] = self.hash_version if self.hash_version >= 3 else 2
            content["delivery_contract"] = deepcopy(product.get("delivery_contract") or {})
        if self.hash_version >= 3:
            content["acceptance_protocol_version"] = self.acceptance_protocol_version
        return content

    def business_content(self) -> dict[str, Any]:
        """业务正文/范围/规则/交付契约与 ACC 原文指纹，不含解析后的验收语义与版本。"""
        content = deepcopy(self._content())
        for row in content.get("items") or []:
            row.pop("acceptance_semantics", None)
        content.pop("acceptance_protocol_version", None)
        content.pop("hash_version", None)
        return content

    def business_fingerprint(self) -> str:
        return content_hash(self.business_content())

    def inherits_from(self, parent: "Snapshot") -> bool:
        """仅当业务内容、ACC 原文和交付契约未变时，才允许下游按派生版本继承。"""
        if self.snapshot_id != parent.snapshot_id:
            return False
        if self.version <= parent.version:
            return False
        if self.parent_version is not None and self.parent_version != parent.version:
            if not any(str(row.get("hash") or "") == parent.hash for row in self.history):
                return False
        return self.business_fingerprint() == parent.business_fingerprint()

    def with_normalized_acceptance(self, normalized: dict[str, dict[str, Any]],
                                   *, reason: str = "",
                                   review: list[dict[str, Any]] | None = None,
                                   source_protocol_version: int | None = None,
                                   parent_hash: str | None = None) -> "Snapshot":
        """基于旧快照生成带定向归一化验收语义的新版本；保留原文与 ACC 编号。

        新版本始终从 draft 开始，必须重新通过确认/发布门禁，不能原地沿用 confirmed。
        """
        items = deepcopy(self.items)
        changed = False
        for item in items:
            if (item.get("type") != "requirement"):
                values = item.get("acceptance") or []
                existing = item.get("acceptance_semantics") or []
                if len(existing) != len(values):
                    item["acceptance_semantics"] = [parse_acceptance(v) for v in values]
                item["acceptance_protocol_version"] = ACCEPTANCE_PROTOCOL_VERSION
                item["acceptance_ids"] = [
                    str(value) for value in (item.get("acceptance_ids") or [])
                ] or [f"ACC-{item['id']}-{index:02d}" for index in range(1, len(values)+1)]
                continue
            acc_ids = item.get("acceptance_ids") or []
            values = item.get("acceptance") or []
            semantics = item.get("acceptance_semantics") or []
            for index, value in enumerate(values):
                acc_id = str(acc_ids[index] if index < len(acc_ids) else "")
                payload = normalized.get(acc_id)
                if not isinstance(payload, dict):
                    continue
                raw = str(value)
                action = str(payload.get("action") or "").strip()
                expected = str(payload.get("expected") or "").strip()
                preconditions = str(payload.get("preconditions") or "").strip()
                if not action or not expected:
                    continue
                steps = list(payload.get("steps") or
                             ([preconditions] if preconditions else []) + [action, expected])
                if not steps or steps[-1] != expected:
                    steps = [*steps, expected]
                sem = {
                    "source_id": acc_id, "body": raw, "raw": raw,
                    "input": action, "action": action, "expected": expected,
                    "preconditions": preconditions,
                    "steps": steps,
                    "parse_status": "structured", "ambiguity_reason": "",
                    "protocol_version": ACCEPTANCE_PROTOCOL_VERSION,
                }
                if index < len(semantics) and semantics[index] != sem:
                    semantics[index] = sem
                    changed = True
                elif index >= len(semantics):
                    semantics.append(sem)
                    changed = True
            item["acceptance_semantics"] = semantics
            item["acceptance_protocol_version"] = ACCEPTANCE_PROTOCOL_VERSION
        snapshot = Snapshot(
            snapshot_id=self.snapshot_id, version=self.version + 1,
            status="draft", items=items, raw_text=self.raw_text,
            created_at=now_iso(), parent_version=self.version,
            confirmed_by=None, confirmed_at=None,
            retired_ids=list(self.retired_ids), history=list(self.history),
            publication=None, product=deepcopy(self.product),
            hash_version=3, acceptance_protocol_version=ACCEPTANCE_PROTOCOL_VERSION,
            freeze_on_init=False,
        )
        record = {"version": snapshot.version, "hash": snapshot.hash,
                  "reason": reason or "验收定向归一化：生成新快照版本",
                  "actor": "normalization", "at": now_iso(),
                  "derivation": "acceptance_normalization",
                  "parent_version": self.version,
                  "parent_hash": parent_hash or self.hash,
                  "source_protocol_version": (source_protocol_version
                                              if source_protocol_version is not None
                                              else self.acceptance_protocol_version),
                  "acceptance_protocol_version": ACCEPTANCE_PROTOCOL_VERSION,
                  "review": deepcopy(review or [])}
        snapshot.history = [*self.history, record]
        return snapshot

    def migrate_acceptance(self, *, reason: str = "") -> "Snapshot":
        """旧解析协议快照迁移为新版本；旧下游绑定因版本/哈希变化自动失效。"""
        items = deepcopy(self.items)
        migrated = Snapshot(
            snapshot_id=self.snapshot_id, version=self.version + 1, status="draft",
            items=items, raw_text=self.raw_text, created_at=now_iso(),
            parent_version=self.version, confirmed_by=None, confirmed_at=None,
            retired_ids=list(self.retired_ids), history=list(self.history),
            publication=None, product=deepcopy(self.product),
            hash_version=3, acceptance_protocol_version=ACCEPTANCE_PROTOCOL_VERSION,
        )
        migrated.history = [*self.history, {
            "version": migrated.version, "hash": migrated.hash,
            "reason": reason or "验收解析协议迁移：冻结新规范化内容，需重新确认",
            "actor": "migration", "at": now_iso(),
            "derivation": "acceptance_protocol_migration",
            "parent_version": self.version, "parent_hash": self.hash,
            "source_protocol_version": self.acceptance_protocol_version,
            "acceptance_protocol_version": ACCEPTANCE_PROTOCOL_VERSION,
        }]
        return migrated

    def by_id(self, item_id: str) -> dict[str, Any]:
        for item in self.items:
            if item["id"] == item_id:
                return item
        raise ContractError("UNKNOWN_ITEM", f"快照里没有条目 {item_id}", "id")

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [item for item in self.items if item["type"] == kind]

    @property
    def requirements(self) -> list[dict[str, Any]]:
        return self.of_type("requirement")

    @property
    def constraints(self) -> list[dict[str, Any]]:
        return self.of_type("constraint")

    @property
    def questions(self) -> list[dict[str, Any]]:
        return self.of_type("open")

    def counts(self) -> dict[str, int]:
        return {kind: len(self.of_type(kind)) for kind in ITEM_TYPES}

    def ids(self, kind: str | None = None) -> set[str]:
        rows = self.items if kind is None else self.of_type(kind)
        return {item["id"] for item in rows}

    def ensure_known(self, ids: Iterable[str], *, path: str = "requirement_ids") -> None:
        known = self.ids()
        unknown = [item_id for item_id in ids if item_id not in known]
        if unknown:
            raise ContractError("UNKNOWN_REQUIREMENT",
                                f"引用了快照中不存在的条目：{', '.join(unknown)}", path)

    # ---------- 版本操作 ----------

    def confirm(self, by: str) -> "Snapshot":
        if self.status == "confirmed":
            raise ContractError("ALREADY_CONFIRMED", "快照已经是确认状态", "status")
        if not by.strip():
            raise ContractError("INVALID_FIELD", "确认人不能为空", "confirmed_by")
        confirmed = replace(self, status="confirmed", confirmed_by=by.strip(),
                            confirmed_at=now_iso())
        confirmed.history = self._append_history(confirmed, f"由 {by.strip()} 确认", by.strip())
        return confirmed

    def revise(self, operations: list[dict[str, Any]], *,
               reason: str, actor: str = "human") -> "Snapshot":
        if not operations:
            raise ContractError("NO_OPERATION", "修订至少需要一步操作", "operations")
        if not reason.strip():
            raise ContractError("MISSING_REASON", "修订必须写明原因", "reason")

        items = deepcopy(self.items)
        retired = list(self.retired_ids)
        for index, op in enumerate(operations):
            path = f"operations[{index}]"
            if not isinstance(op, dict):
                raise ContractError("INVALID_FIELD", "操作必须是对象", path)
            kind = op.get("op")
            if kind == "add":
                self._apply_add(items, retired, op, path)
            elif kind == "update":
                self._apply_update(items, op, path)
            elif kind == "remove":
                self._apply_remove(items, retired, op, path)
            elif kind == "retype":
                self._apply_retype(items, op, path)
            else:
                raise ContractError("INVALID_OP", f"不支持的操作 {kind}", path)

        updated = replace(self, version=self.version + 1, status="draft",
                          items=items, retired_ids=retired,
                          parent_version=self.version,
                          confirmed_by=None, confirmed_at=None,
                          hash_version=max(self.hash_version, 3),
                          acceptance_protocol_version=ACCEPTANCE_PROTOCOL_VERSION,
                          freeze_on_init=True)
        if updated.hash == self.hash:
            raise ContractError("NO_CHANGE", "修订前后内容一致，未升版本", "operations")
        updated.history = self._append_history(updated, reason.strip(), actor)
        return updated

    def _append_history(self, snapshot: "Snapshot", reason: str,
                        actor: str) -> list[dict[str, Any]]:
        return [*self.history, {"version": snapshot.version, "hash": snapshot.hash,
                                "reason": reason, "actor": actor, "at": now_iso()}]

    def _used_ids(self, items: list[dict[str, Any]], retired: list[str]) -> set[str]:
        return {item["id"] for item in items} | set(retired)

    def _apply_add(self, items: list[dict[str, Any]], retired: list[str],
                   op: dict[str, Any], path: str) -> None:
        kind = op.get("type")
        if kind not in ITEM_TYPES:
            raise ContractError("INVALID_ENUM", f"未知条目类型 {kind}", f"{path}.type")
        text = str(op.get("text", "")).strip()
        if len(text) < 2:
            raise ContractError("EMPTY_TEXT", "条目内容不能为空", f"{path}.text")
        used = self._used_ids(items, retired)
        item_id = _next_id(ITEM_PREFIX[kind], used)
        items.append({
            "id": item_id,
            "type": kind,
            "text": text,
            "priority": op.get("priority") or _priority(text, kind),
            "acceptance": list(op.get("acceptance") or _acceptance(text)),
            "source": {"section": op.get("section", "人工补充"),
                       "start_line": 0, "end_line": 0, "excerpt": text[:120]},
        })

    def _find(self, items: list[dict[str, Any]], item_id: str) -> dict[str, Any]:
        for item in items:
            if item["id"] == item_id:
                return item
        raise ContractError("UNKNOWN_ITEM", f"快照里没有条目 {item_id}", "id")

    def _apply_update(self, items: list[dict[str, Any]], op: dict[str, Any],
                      path: str) -> None:
        item = self._find(items, str(op.get("id", "")))
        if "text" in op:
            text = str(op["text"]).strip()
            if len(text) < 2:
                raise ContractError("EMPTY_TEXT", "条目内容不能为空", f"{path}.text")
            item["text"] = text
        if "priority" in op:
            if op["priority"] not in PRIORITIES:
                raise ContractError("INVALID_ENUM", "优先级取值不合法", f"{path}.priority")
            item["priority"] = op["priority"]
        if "acceptance" in op:
            item["acceptance"] = [str(value).strip() for value in op["acceptance"] if str(value).strip()]

    def _apply_remove(self, items: list[dict[str, Any]], retired: list[str],
                      op: dict[str, Any], path: str) -> None:
        item = self._find(items, str(op.get("id", "")))
        items.remove(item)
        retired.append(item["id"])

    def _apply_retype(self, items: list[dict[str, Any]], op: dict[str, Any],
                      path: str) -> None:
        item = self._find(items, str(op.get("id", "")))
        kind = op.get("type")
        if kind not in ITEM_TYPES:
            raise ContractError("INVALID_ENUM", f"未知条目类型 {kind}", f"{path}.type")
        item["type"] = kind

    def diff(self, other: "Snapshot") -> list[dict[str, Any]]:
        before = {item["id"]: item for item in self.items}
        after = {item["id"]: item for item in other.items}
        changes: list[dict[str, Any]] = []
        for item_id in sorted(set(before) | set(after)):
            if item_id not in after:
                changes.append({"op": "removed", "id": item_id, "text": before[item_id]["text"]})
            elif item_id not in before:
                changes.append({"op": "added", "id": item_id, "text": after[item_id]["text"]})
            else:
                for key in ("type", "text", "priority", "acceptance"):
                    if before[item_id][key] != after[item_id][key]:
                        changes.append({"op": "changed", "id": item_id, "field": key,
                                        "before": before[item_id][key],
                                        "after": after[item_id][key]})
        return changes

    # ---------- 序列化 ----------

    def to_json(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "version": self.version,
            "status": self.status,
            "hash": self.hash,
            "hash_version": self.hash_version,
            "acceptance_protocol_version": self.acceptance_protocol_version,
            "created_at": self.created_at,
            "parent_version": self.parent_version,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "retired_ids": list(self.retired_ids),
            "counts": self.counts(),
            "source": {"raw_text": self.raw_text, "char_count": len(self.raw_text)},
            "items": [
                {**item, "label": ITEM_TYPE_LABEL[item["type"]],
                 "priority_label": PRIORITY_LABEL[item["priority"]]}
                for item in self.items
            ],
            "history": list(self.history),
            "publication": deepcopy(self.publication),
            "product": deepcopy(self.product),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Snapshot":
        try:
            recorded = payload.get("hash")
            hash_version = int(payload.get("hash_version") or 2)
            protocol_version = int(payload.get("acceptance_protocol_version")
                                   or (ACCEPTANCE_PROTOCOL_VERSION if hash_version >= 3 else 1))
            snapshot = cls(
                snapshot_id=payload["snapshot_id"],
                version=int(payload["version"]),
                status=payload["status"],
                items=deepcopy(payload["items"]),
                raw_text=payload.get("source", {}).get("raw_text", ""),
                created_at=payload.get("created_at", now_iso()),
                parent_version=payload.get("parent_version"),
                confirmed_by=payload.get("confirmed_by"),
                confirmed_at=payload.get("confirmed_at"),
                retired_ids=list(payload.get("retired_ids", [])),
                history=list(payload.get("history", [])),
                publication=deepcopy(payload.get("publication")),
                product=deepcopy(payload.get("product")),
                hash_version=hash_version,
                acceptance_protocol_version=protocol_version,
                freeze_on_init=False,
            )
        except KeyError as error:
            raise ContractError("INVALID_SNAPSHOT", f"快照缺少字段 {error}", "snapshot") from None
        if hash_version >= 3 and protocol_version >= 3:
            for item in snapshot.items:
                if not (item.get("acceptance") or []):
                    continue
                semantics = item.get("acceptance_semantics")
                if (not isinstance(semantics, list)
                        or len(semantics) != len(item.get("acceptance") or [])
                        or "acceptance_protocol_version" not in item):
                    raise ContractError(
                        "SNAPSHOT_FROZEN_FIELDS_MISSING",
                        f"快照条目 {item.get('id')} 缺少已冻结的验收语义或解析协议版本",
                        "items")
                if int(item.get("acceptance_protocol_version") or 0) != protocol_version:
                    raise ContractError(
                        "SNAPSHOT_FROZEN_FIELDS_MISSING",
                        f"快照条目 {item.get('id')} 的验收解析协议版本与快照不一致",
                        "items")
        if recorded:
            if recorded == snapshot.hash:
                snapshot.legacy_verified = hash_version < 3
                return snapshot
            raise ContractError("HASH_MISMATCH", "快照内容与记录的哈希不一致", "hash")
        return snapshot


def _normalize_text(text: Any) -> str:
    """去重用的归一化：去掉空白与标点，统一小写。"""
    return re.sub(r"[\s，。；、,.;:：!！?？（）()\[\]【】\"'“”‘’]+", "",
                  str(text)).lower()


def _discussion_items(board: Any, *, existing: Iterable[str] = (),
                      limit: int | None = None) -> list[dict[str, Any]]:
    """把讨论结论映射成快照条目，正文仍以原文切分为准。

    - 与原文条目、彼此之间做归一化去重；
    - 条目带上提出者与轮次（source.actor / source.round），便于追溯；
    - 分别限制需求与补充条目；must 一律保留，阻断和非目标不占需求名额。
    """
    items: list[dict[str, Any]] = []
    seen = {_normalize_text(text) for text in existing}

    def add(kind: str, text: str, priority: str,
            acceptance: list[str] | None = None,
            actor: Any = None, round_no: Any = None,
            key_text: Any = None) -> None:
        clean = str(text).strip()
        key = _normalize_text(clean if key_text is None else key_text)
        if not clean or key in seen:
            return
        seen.add(key)
        source: dict[str, Any] = {
            "section": "讨论补充", "start_line": 0, "end_line": 0,
            "excerpt": clean[:120],
        }
        if actor:
            source["actor"] = str(actor)
        if isinstance(round_no, int) and round_no >= 0:
            source["round"] = round_no
        items.append({
            "type": kind, "text": clean, "priority": priority,
            "acceptance": acceptance or ([] if kind == "open" else _acceptance(clean)),
            "source": source,
        })

    covered = covered_discussion_ids(board)
    blocking = getattr(board, "unresolved_blocking", None)
    if callable(blocking):
        for row in blocking():
            if row.get("id") in covered:
                continue
            text = row.get("text", "")
            consequence = row.get("consequence", "")
            add("open", f"未解决阻断：{text}（{consequence}）" if consequence
                else f"未解决阻断：{text}", "must",
                actor=row.get("role"), round_no=row.get("round"))

    # 方案范围先于推断假设入列：可选条目的名额有限，先保住能落模块的范围。
    for row in getattr(board, "options", []):
        if not isinstance(row, dict):
            continue
        for scope in row.get("scope") or []:
            kind = "constraint" if re.match(r"^(?:禁止|禁用|不得|不允许|不使用)", scope.strip()) else "requirement"
            add(kind, scope if kind == "constraint" else f"范围：{scope}", "must" if kind == "constraint" else "should",
                actor=row.get("role") or "synthesizer", key_text=scope)

    for row in getattr(board, "assumptions", []):
        text = row.get("text") if isinstance(row, dict) else row
        actor = row.get("role") if isinstance(row, dict) else None
        round_no = row.get("round") if isinstance(row, dict) else None
        add("open", f"推断假设：{text}", "should", actor=actor, round_no=round_no,
            key_text=text)

    for row in getattr(board, "open_questions", []):
        if not isinstance(row, dict) or row.get("resolution") or row.get("id") in covered:
            continue
        add("open", row.get("text", ""), "must" if row.get("blocking") else "should",
            actor=row.get("source"), round_no=row.get("round"))

    for row in getattr(board, "non_goals", []):
        if not isinstance(row, dict):
            continue
        item = row.get("item", "")
        reason = row.get("reason", "")
        if item:
            add("constraint", f"不做 {item}", "must",
                [f"确认首版不实现 {item}"])

    if limit is not None:
        must = [row for row in items if row["priority"] == "must"]
        requirements = [row for row in items
                        if row["type"] == "requirement" and row["priority"] != "must"]
        supplemental = [row for row in items
                        if row["type"] != "requirement" and row["priority"] != "must"]
        must_requirements = sum(row["type"] == "requirement" for row in must)
        items = (must + requirements[:max(0, limit - must_requirements)]
                 + supplemental[:max(0, limit - (len(must) - must_requirements))])
    return items


def _human_resolutions(board: Any) -> list[dict[str, Any]]:
    """人工裁决是快照的一等输入，优先于此前候选范围。"""
    rows: list[dict[str, Any]] = []
    for row in getattr(board, "objections", []):
        if row.get("duplicate_of") or row.get("gate_children") or row.get("confirmed_answer_ids"):
            continue
        if row.get("status") != "resolved" or not has_confirmed_answer(row.get("resolution")):
            continue
        if row.get("outcome") not in ("human", None):
            continue
        rows.append({"id": row.get("id"), "kind": "objection", "question": row.get("text", ""),
                     "text": str(row["resolution"]).strip(),
                     "decider": row.get("decided_by") or "human",
                     "version": getattr(board, "version", 1)})
    for row in getattr(board, "open_questions", []):
        if row.get("duplicate_of") or row.get("gate_children") or row.get("confirmed_answer_ids"):
            continue
        if not has_confirmed_answer(row.get("resolution")) or row.get("owner") != "human":
            continue
        rows.append({"id": row.get("id"), "kind": "question", "question": row.get("text", ""),
                     "text": str(row["resolution"]).strip(),
                     "decider": row.get("owner") or "human",
                     "version": getattr(board, "version", 1)})
    return rows


def _legacy_scope_answers(rows: dict, answers: dict) -> dict[str, set[str]]:
    """兼容没有结构化决策键的旧版算式讨论。"""
    def same_scope(text: str) -> bool:
        return (bool(re.search(r"(?:算式|表达式|二元运算|首版语法)", text))
                and "优先级" in text and "括号" in text
                and bool(re.search(r"二元|算式语法|交付范围", text))
                and not re.search(r"一元|负数|嵌套深度|函数调用|浮点|小数精度|批量|历史记录", text))

    candidates = [answer for answer in answers.values() if same_scope(answer["question"])]
    supporting = {
        answer["id"] for answer in candidates
        if re.search(r"(?:首版|第一版).*?(?:支持|接受).*?优先级.*?括号", answer["text"])
        and all(introduces_subject(term, answer["text"]) for term in ("优先级", "括号"))
    }
    if not supporting or len(supporting) != len(candidates):
        return {}
    covered = {key for key, row in rows.items() if same_scope(row["text"])}
    for key, row in rows.items():
        if row.get("parent_id") in covered and (
            same_scope(row["text"])
            or re.search(r"(?:决定验收用例集|原始描述仅.{0,20}支持加减乘除[」』”\"]?)[？?]$", row["text"])
        ):
            covered.add(key)
    return {key: supporting for key in covered}


def _decision_key(row: dict) -> tuple[str, ...]:
    key = row.get("decision_key")
    if not isinstance(key, dict):
        return ("", "", "")
    return tuple(_question_key(key.get(part) or "") for part in ("subject", "condition", "dimension"))


def discussion_answer_coverage(board: Any) -> dict[str, set[str]]:
    """为覆盖的事项返回实际答复编号。组合问题的所有子项都须有答复。"""
    rows = {row["id"]: row for row in getattr(board, "open_questions", []) + getattr(board, "objections", [])
            if isinstance(row, dict) and row.get("id")}
    answers = {row["id"]: row for row in _human_resolutions(board) if row["id"] in rows}
    if not answers:
        return {}
    covered = {key: {key} for key in answers}
    legacy = _legacy_scope_answers(rows, answers)
    for key, row in rows.items():
        if key in covered or row.get("gate_children") or row.get("duplicate_of"):
            continue
        if row.get("resolution") and not row.get("confirmed_answer_ids"):
            continue
        identity = _decision_key(row)
        matches = [
            other for other in answers
            if (all(identity) and identity == _decision_key(rows[other]))
            or (key.startswith("Q-") and other.startswith("Q-")
                and (not all(identity) or not all(_decision_key(rows[other])))
                and row.get("text") and row["text"].strip() == rows[other].get("text", "").strip())
        ]
        if matches:
            if len({_question_key(answers[other]["text"]) for other in matches}) == 1:
                covered[key] = set(matches)
        elif not all(identity) and key in legacy:
            covered[key] = legacy[key]

    while True:
        propagated = {}
        for key, row in rows.items():
            linked = row.get("gate_children") or [row.get("duplicate_of")]
            if key not in covered and all(other in covered for other in linked):
                propagated[key] = set().union(*(covered[other] for other in linked))
        if not propagated:
            return covered
        covered.update(propagated)


def covered_discussion_ids(board: Any) -> set[str]:
    return set(discussion_answer_coverage(board))


def reconcile_discussion_answers(board: Any) -> dict[str, list[str]]:
    coverage = discussion_answer_coverage(board)
    closed = {}
    for row in board.open_questions + board.objections:
        basis = sorted(coverage.get(row["id"], ()))
        if not basis or row.get("resolution"):
            continue
        row.update(resolution=f"已由人工答复覆盖（{'、'.join(basis)}）",
                   owner="system:discussion", triage="resolved", confirmed_answer_ids=basis)
        if row["id"].startswith("OBJ-"):
            row.update(status="resolved", outcome="system", decided_by="system:discussion")
        closed[row["id"]] = basis
    return closed


def _topic_overlap(resolution: str, item_text: str) -> bool:
    if shares_topic(resolution, item_text):
        return True
    for token in re.findall(r"[\u4e00-\u9fff]{2,}", item_text):
        if token in ("人工裁决", "待人工裁决", "待确认", "待定"):
            continue
        for index in range(len(token) - 1):
            gram = token[index:index + 2]
            if gram in resolution:
                return True
    return False


def supersede_provisional_constraints(items: list[dict[str, Any]],
                                      resolutions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    superseded = []
    for resolution in resolutions:
        text = resolution["text"]
        if not text:
            continue
        for item in items:
            old = item["text"]
            if item["type"] != "constraint" or not re.search(r"待裁决|待人工确认|待人工裁决|默认范围外", old):
                continue
            # 只替换明确标成待裁决、且答复正面确认了同一组能力的默认约束。
            match = re.fullmatch(
                r"\s*(?:首版\s*)?不(?:做|支持|包含)\s*(?:首版)?(?:支持)?\s*"
                r"([^，,。；;（(]+)\s*[（(][^）)]*(?:待裁决|待人工确认|待人工裁决|默认范围外)[^）)]*[）)]\s*", old)
            if not match:
                continue
            subjects = [part.strip() for part in re.split(r"[/／、]|与|和", match.group(1)) if part.strip()]
            if subjects and all(part in text and introduces_subject(part, text) for part in subjects):
                item.update(type="open", priority="should", acceptance=[], text=f"已由人工裁决覆盖的默认范围：{old}")
                item["source"] = {**item["source"], "superseded_by": resolution["id"]}
                superseded.append({"id": item.get("id"), "text": old, "answer_ids": [resolution["id"]]})
    return superseded


def _apply_human_resolutions(items: list[dict[str, Any]], board: Any) -> None:
    resolutions = _human_resolutions(board)
    supersede_provisional_constraints(items, resolutions)
    for resolution in resolutions:
        text = resolution["text"]
        question = resolution.get("question", "").strip()
        contextual_answer = bool(re.fullmatch(
            r"(?:是|否|可以|不可以|允许|不允许|支持|不支持|有|没有|我|我自己|本人|同意|不同意)[。！.!]?", text
        ))
        requirement_text = f"{question} 答复：{text}" if question and contextual_answer else text
        # 已裁决的旧候选范围/待裁决条目，不再作为有效规格来源。
        items[:] = [item for item in items
                    if not (((item["type"] != "constraint" and not item["source"].get("superseded_by")
                              and ("待人工裁决" in item.get("text", "")
                              or "待确认" in item.get("text", "")
                              or "待定" in item.get("text", "")))
                             and _topic_overlap(text, item.get("text", "")))
                            or _normalize_text(item.get("text", "")) == _normalize_text(text))]
        items.append({
            "type": "requirement",
            "text": f"人工裁决：{requirement_text}",
            "priority": "must",
            "acceptance": _acceptance(requirement_text),
            "source": {
                "section": "人工裁决", "start_line": 0, "end_line": 0,
                "excerpt": text[:120], "kind": "human_resolution",
                "source_id": resolution["id"], "effective_version": resolution["version"],
                "decider": resolution["decider"],
            },
        })


def build(raw_text: str, *, constraints: Iterable[str] | None = None,
          questions: Iterable[str] | None = None, board: Any | None = None,
          snapshot_id: str = "REQSET-001", actor: str = "parser",
          baseline: Any | None = None) -> Snapshot:
    """从原始输入构建 v1 快照。额外约束/问题来自命令行或表单；可选吸收讨论结论。"""
    if not raw_text or not raw_text.strip():
        raise ContractError("EMPTY_INPUT", "输入不能为空", "raw_text")

    if baseline is None and board is not None and getattr(board, "baseline", None):
        from .baseline import Baseline
        baseline = Baseline.from_json(board.baseline)
    if baseline is not None:
        if getattr(baseline, "status", "") != "published":
            raise ContractError("REQUIREMENT_GATE_FAILED",
                                "需求基线未通过发布门禁，不能生成需求快照", "baseline")
        snapshot = baseline.to_snapshot(raw_text, snapshot_id=snapshot_id)
        extra_constraints = [str(item).strip() for item in (constraints or []) if str(item).strip()]
        existing = {item["text"] for item in snapshot.constraints}
        new_items = []
        next_index = len(snapshot.constraints) + 1
        for text in extra_constraints:
            if text in existing:
                continue
            existing.add(text)
            new_items.append({
                "id": f"C-{next_index:02d}", "type": "constraint", "text": text,
                "priority": "must", "acceptance": [],
                "source": {"section": "补充约束", "start_line": 0, "end_line": 0,
                           "excerpt": text[:120]},
            })
            next_index += 1
        if new_items:
            snapshot.items.extend(new_items)
        return snapshot

    parsed = parse_items(raw_text)
    for text in constraints or []:
        clean = str(text).strip()
        if not clean:
            continue
        parsed.append({
            "type": "constraint", "text": clean,
            "priority": "must", "acceptance": _acceptance(clean),
            "source": {"section": "补充约束", "start_line": 0, "end_line": 0,
                       "excerpt": clean[:120]},
        })
    for text in questions or []:
        clean = str(text).strip()
        if not clean:
            continue
        parsed.append({
            "type": "open", "text": clean,
            "priority": "should", "acceptance": [],
            "source": {"section": "补充问题", "start_line": 0, "end_line": 0,
                       "excerpt": clean[:120]},
        })

    if board is not None:
        parsed.extend(_discussion_items(
            board,
            existing=[str(row.get("text") or "") for row in parsed],
            limit=max(8, len(parsed) * 2),
        ))
        _apply_human_resolutions(parsed, board)

    from .baseline import default_acceptance
    for item in parsed:
        if item["type"] == "requirement" and not item.get("acceptance"):
            item["acceptance"] = [default_acceptance(item["text"])]
    items = _dedupe(parsed)
    if not items:
        raise ContractError("EMPTY_INPUT", "没有解析出任何条目", "raw_text")

    used: set[str] = set()
    for item in items:
        item["id"] = _next_id(ITEM_PREFIX[item["type"]], used)
        used.add(item["id"])
    items.sort(key=lambda item: (ITEM_TYPES.index(item["type"]), item["id"]))

    snapshot = Snapshot(snapshot_id=snapshot_id, version=1, status="draft",
                        items=items, raw_text=raw_text)
    snapshot.history = [{"version": 1, "hash": snapshot.hash, "reason": "初始解析",
                         "actor": actor, "at": now_iso()}]
    return snapshot


def save(snapshot: Snapshot, directory: str | Path) -> Path:
    """同时写版本文件与 latest 指针，旧版本不被覆盖。"""
    folder = Path(directory)
    versioned = write_json(folder / f"snapshot.v{snapshot.version}.json", snapshot.to_json())
    write_json(folder / "snapshot.json", snapshot.to_json())
    return versioned


def load(path: str | Path) -> Snapshot:
    target = Path(path)
    if target.is_dir():
        target = target / "snapshot.json"
    return Snapshot.from_json(read_json(target))
