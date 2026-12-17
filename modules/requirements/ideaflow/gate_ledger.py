"""最终门的覆盖账本：一个原问题 = 若干必需字段。

与 `decision_lifecycle.DecisionLedger` 的分工：
- 那边验证“单请求暂停/答复/重启”闭环；
- 这边记录最终门里每个讨论条目被拆成哪些字段、哪些字段已有依据，
  以及哪些条目属于内部整理失败（技术故障），两者不能混用。

关键约束：
- 字段身份由 `key` 决定，题面只是展示；同一字段不会重复提问。
- 父项只有在全部必需字段都有覆盖时才算关闭。
- 拆解遗漏的原文片段保留为“未覆盖字段”，不允许静默放行。
- 失败按条目记录，不打断同批其他条目的正常提交。
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterable

from .storage import now_iso, replace_with_retry

FIELD_KEY = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
COVER_KINDS = {"evidence", "engineering", "discussion", "human", "default"}
DECISION_WORDS = re.compile(
    r"是否|什么|如何|怎样|怎么|多少|哪[个些种]|谁|何时|多久|还是|能否|输出|输入|格式|通道|退出码|"
    r"精度|范围|保留|支持|采用|处理|显示|返回|定义|限制|方式|流程|权限|时限|验收")


def _digest(text: str) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:12]


def _auto_key(text: str, used: set[str]) -> str:
    base = "f-" + _digest(text)
    key = base
    index = 2
    while key in used:
        key = f"{base}-{index}"
        index += 1
    used.add(key)
    return key


def _clauses(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[。；;？?！!\n]|[，,](?!\s*还是)", str(text or "")) if part.strip()]


def _bigrams(text: str) -> set[str]:
    value = re.sub(r"[\s（）()\[\]【】]", "", str(text or ""))
    return {value[i:i + 2] for i in range(len(value) - 1)} if len(value) > 1 else {value}


def _covers(clause: str, field_text: str) -> bool:
    """原文片段是否已被某个字段覆盖：共享至少两个实词片段。"""
    left, right = _bigrams(clause), _bigrams(field_text)
    if not left or not right:
        return False
    shared = left & right
    need = min(2, len(left))
    return len(shared) >= need


def is_question_bookkeeping(clause: str) -> bool:
    """识别自动拆解时误当成问题的议题归并备注。"""
    clause = clause.strip().rstrip("？?。")
    references = r"(?:Q|OBJ)-\d+(?:\s*[~～—–至、,，]\s*(?:Q|OBJ)-\d+)*"
    return bool(re.fullmatch(
        r"(?:是(?:唯一)?无法用默认值消解的交付范围冲突\s*)?"
        rf"[（(]?\s*(?:合并|归并)\s*{references}\s*[）)]?", clause, re.I))


def unmapped_clauses(item_text: str, field_texts: Iterable[str]) -> list[str]:
    """模型拆解后仍未映射到的原文片段；只保留带决策词的片段。"""
    fields = [text for text in field_texts if text]
    gaps = []
    clauses = _clauses(item_text)
    for index, clause in enumerate(clauses):
        if len(clause) < 4 or not DECISION_WORDS.search(clause) or is_question_bookkeeping(clause):
            continue
        if (re.search(r"用.+验证|(?:应|需|请|建议|必须)(?:验证|测试|确保|核验|检查)|^(?:验证|测试|确保|核验|检查)", clause)
                and not re.search(r"是否|什么|如何|怎样|怎么|多少|哪|谁|何时|多久|还是|能否|吗|或者", clause)
                and not re.search(re.escape(clause) + r"\s*[？?]", item_text)):
            continue
        dimensions = set(re.findall(r"输出通道|退出码|输出格式|保留时长|权限", clause))
        missing = len(dimensions) > 1 and any(term not in " ".join(fields) for term in dimensions)
        if not missing and any(_covers(clause, field) for field in fields):
            continue
        if index and (len(clause) <= 14 or re.search(
                r'这一预期|该预期|此项|上述|^(?:最多|最少|需要|能否|是否|哪些|哪个|怎么|如何|怎样|采用|谁负责|这一|该|此|还是)', clause)):
            clause = f"关于「{clauses[0]}」：{clause}"
        gaps.append(clause + "？")
    return gaps


class GateLedger:
    """落盘的最终门账本；写入原子替换，重启后按字段身份继续。"""

    SCHEMA_VERSION = 1

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {
            "schema_version": self.SCHEMA_VERSION,
            "version": 1,
            "items": {},
            "requests": {},
            "failures": {},
            "updated_at": now_iso(),
        }

    # ---------- 持久化 ----------

    @classmethod
    def load(cls, path: str | Path) -> "GateLedger":
        ledger = cls(path)
        if not ledger.path.is_file():
            return ledger
        try:
            data = json.loads(ledger.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ledger
        if isinstance(data, dict) and data.get("schema_version") == cls.SCHEMA_VERSION:
            ledger.data = data
        return ledger

    def save(self) -> None:
        self.data["updated_at"] = now_iso()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_with_retry(tmp, self.path)

    # ---------- 条目与字段 ----------

    def sync_items(self, rows: Iterable[dict[str, Any]]) -> None:
        """登记本轮所有阻断条目；题面变化才重置字段，否则沿用已有覆盖。"""
        active = set()
        for row in rows:
            item_id = str(row.get("id") or "")
            if not item_id:
                continue
            active.add(item_id)
            text = str(row.get("text") or "")
            entry = self.data["items"].get(item_id)
            if entry is None or entry.get("text") != text:
                self.clear_failure(item_id)
                self.data["items"][item_id] = {
                    "id": item_id,
                    "text": text,
                    "kind": "objection" if item_id.startswith("OBJ-") else "question",
                    "status": "open",
                    "digest": _digest(text),
                    "fields": [],
                    "unmapped": [],
                    "failure": None,
                }
        for item_id in self.data["failures"].keys() - active:
            self.clear_failure(item_id)
        self.data["version"] += 1

    def item(self, item_id: str) -> dict[str, Any] | None:
        return self.data["items"].get(item_id)

    def set_fields(self, item_id: str, fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """登记模型的字段拆解；同 key 保留既有覆盖，不因重试丢答案。"""
        entry = self.data["items"].setdefault(item_id, {
            "id": item_id, "text": "", "kind": "question", "status": "open",
            "digest": "", "fields": [], "unmapped": [], "failure": None,
        })
        existing = {field["key"]: field for field in entry.get("fields", [])}
        used = set(existing)
        normalized = []
        for raw in fields:
            text = str(raw.get("text") or "").strip()
            if not text:
                continue
            key = str(raw.get("key") or "").strip()
            if not FIELD_KEY.match(key):
                key = _auto_key(text, used)
            used.add(key)
            field = existing.get(key, {"key": key, "text": text, "coverage": None})
            field.update({
                "text": text,
                "impact": str(raw.get("impact") or "").strip(),
                "condition": str(raw.get("condition") or "").strip(),
                "options": list(raw.get("options") or []),
                "fallback": bool(raw.get("fallback")),
                "key": key,
            })
            normalized.append(field)
        entry["fields"] = normalized
        self.data["version"] += 1
        return normalized

    def set_unmapped(self, item_id: str, gaps: list[str]) -> None:
        entry = self.data["items"].get(item_id)
        if entry is not None:
            entry["unmapped"] = list(gaps)

    def cover(self, item_id: str, field_key: str, *, kind: str, value: str,
              ref: str = "", actor: str = "") -> None:
        if kind not in COVER_KINDS:
            raise ValueError(f"未知覆盖类型：{kind}")
        entry = self.data["items"].get(item_id)
        if entry is None:
            raise KeyError(item_id)
        for field in entry["fields"]:
            if field["key"] == field_key:
                field["coverage"] = {
                    "kind": kind, "value": str(value), "ref": str(ref),
                    "actor": str(actor), "at": now_iso(),
                }
                break
        else:
            raise KeyError(f"{item_id}:{field_key}")
        self.clear_failure(item_id)
        self.data["version"] += 1

    def covered_by_ref(self, item_id: str, ref: str) -> bool:
        entry = self.data["items"].get(item_id) or {}
        return any((field.get("coverage") or {}).get("ref") == ref
                   for field in entry.get("fields", []))

    def is_covered(self, item_id: str) -> bool:
        entry = self.data["items"].get(item_id)
        if not entry or not entry.get("fields"):
            return False
        if entry.get("unmapped"):
            return False
        return all(field.get("coverage") for field in entry["fields"])

    def uncovered_fields(self, item_id: str) -> list[dict[str, Any]]:
        entry = self.data["items"].get(item_id) or {}
        return [field for field in entry.get("fields", []) if not field.get("coverage")]

    def coverage_digest(self, item_id: str) -> str:
        entry = self.data["items"].get(item_id) or {}
        rows = [(field["key"], (field.get("coverage") or {}).get("value", ""))
                for field in entry.get("fields", [])]
        return _digest(json.dumps(rows, ensure_ascii=False, sort_keys=True))

    # ---------- 人工请求 ----------

    def open_requests(self, item_id: str, fields: list[dict[str, Any]],
                      existing_ids: Iterable[str] = ()) -> list[dict[str, Any]]:
        """为未覆盖字段开请求；同一字段已有请求时复用，不重复提问。"""
        entry = self.data["items"].get(item_id)
        requests = []
        known = {request["field_key"] for request in self.data["requests"].values()
                 if request["item_id"] == item_id and request["status"] == "pending"}
        for field in fields:
            if field.get("coverage") or field["key"] in known or entry is None:
                continue
            request_id = str(field.get("child_id") or "")
            if not request_id or request_id not in set(existing_ids):
                request_id = ""
            request = {
                "id": request_id or f"REQ-{_digest(item_id + field['key'])}",
                "item_id": item_id,
                "field_key": field["key"],
                "text": field["text"],
                "options": [],
                "status": "pending",
                "created_at": now_iso(),
            }
            self.data["requests"][request["id"]] = request
            field["child_id"] = request["id"]
            requests.append(request)
        if requests:
            self.data["version"] += 1
        return requests

    def bind_child(self, item_id: str, field_key: str, child_id: str) -> None:
        entry = self.data["items"].get(item_id) or {}
        for field in entry.get("fields", []):
            if field["key"] == field_key:
                field["child_id"] = child_id

    def request(self, request_id: str) -> dict[str, Any] | None:
        return self.data["requests"].get(request_id)

    def pending_requests(self) -> list[dict[str, Any]]:
        return [row for row in self.data["requests"].values() if row["status"] == "pending"]

    def answer(self, request_id: str, value: str, *, actor: str = "human") -> dict[str, Any]:
        request = self.data["requests"].get(request_id)
        if request is None:
            raise KeyError(request_id)
        text = str(value or "").strip()
        if not text:
            raise ValueError("答复不能为空")
        covered = self.covered_by_ref(request["item_id"], request_id)
        if request["status"] == "resolved" and covered:
            if request["item_id"] in self.data["failures"]:
                self.clear_failure(request["item_id"])
                self.save()
            return request
        request.update(status="resolved", answer=text, actor=actor, answered_at=now_iso())
        self.cover(request["item_id"], request["field_key"], kind="human",
                   value=text, ref=request_id, actor=actor)
        self.save()
        return request

    # ---------- 失败 ----------

    def fail(self, item_id: str, reason: str, *, attempt: int = 1) -> None:
        previous = self.data["failures"].get(item_id) or {}
        self.data["failures"][item_id] = {
            "item_id": item_id,
            "reason": str(reason),
            "attempts": int(previous.get("attempts", 0)) + 1,
            "attempt": int(attempt),
            "at": now_iso(),
        }
        entry = self.data["items"].get(item_id)
        if entry is not None:
            entry["failure"] = self.data["failures"][item_id]
            entry["status"] = "failed"
        self.data["version"] += 1

    def clear_failure(self, item_id: str) -> None:
        self.data["failures"].pop(item_id, None)
        entry = self.data["items"].get(item_id)
        if entry is not None:
            if entry.get("status") == "failed":
                entry["status"] = "open"
            entry["failure"] = None

    def failures(self) -> list[dict[str, Any]]:
        return list(self.data["failures"].values())

    def mark(self, item_id: str, status: str) -> None:
        if status != "failed":
            self.clear_failure(item_id)
        entry = self.data["items"].get(item_id)
        if entry is not None:
            entry["status"] = status

    # ---------- 汇总 ----------

    def summary(self) -> dict[str, Any]:
        entries = list(self.data["items"].values())
        return {
            "items": len(entries),
            "covered": sum(1 for row in entries if self.is_covered(row["id"])),
            "pending": len(self.pending_requests()),
            "failed": len(self.failures()),
            "unmapped": sum(len(row.get("unmapped") or []) for row in entries),
        }

    def snapshot(self) -> dict[str, Any]:
        return deepcopy(self.data)
