"""单问题生命周期：类型化决策 + 原子持久检查点。

设计边界：
- 决策由“字段键 + 条件”确定，不由题面文本相似度决定；
- 题面只用于展示，重复提问不会重新打开已决定字段；
- 暂停/恢复以 request_id 为单位，重复提交幂等，冲突答复拒绝；
- 坏格式只影响当前请求，不污染其他待答项；
- 每次写入先落临时文件再原子替换，重启后从同一检查点恢复。

本模块先验证单问题闭环；完整七阶段接入在后续步骤进行。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class DecisionError(Exception):
    def __init__(self, code: str, message: str, path: str = "") -> None:
        self.code = code
        self.message = message
        self.path = path
        super().__init__(message)


@dataclass(frozen=True)
class DecisionField:
    """一个可答复字段；key 是稳定身份，text 只用于展示。"""

    key: str
    kind: str = "string"  # string | enum | bool | number
    options: tuple[str, ...] = ()

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.key):
            raise DecisionError("INVALID_FIELD", f"字段键非法：{self.key}", "field.key")
        if self.kind not in {"string", "enum", "bool", "number"}:
            raise DecisionError("INVALID_FIELD", f"未知字段类型：{self.kind}", "field.kind")
        if self.kind == "enum" and len(self.options) < 1:
            raise DecisionError("INVALID_FIELD", "枚举字段必须提供选项", "field.options")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_id(value: str, prefix: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
        raise DecisionError("INVALID_ID", f"{prefix} 编号非法：{value!r}", "id")
    return value


class DecisionLedger:
    """单进程使用的持久决策账本；写入原子替换。"""

    SCHEMA_VERSION = 1

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data = {
            "schema_version": self.SCHEMA_VERSION,
            "version": 1,
            "checkpoint": {"stage": "init", "pending": 0, "updated_at": _now()},
            "questions": {},
            "requests": {},
            "decisions": [],
        }

    # ---------- 持久化 ----------

    @classmethod
    def load(cls, path: str | Path) -> "DecisionLedger":
        ledger = cls(path)
        if not ledger.path.is_file():
            return ledger
        try:
            data = json.loads(ledger.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DecisionError("STATE_CORRUPT", f"检查点不可读：{exc}", "state") from exc
        if data.get("schema_version") != cls.SCHEMA_VERSION:
            raise DecisionError("STATE_VERSION", "检查点版本不兼容", "state")
        ledger.data = data
        return ledger

    def save(self) -> None:
        self.data["checkpoint"]["updated_at"] = _now()
        self.data["checkpoint"]["pending"] = len(self.pending())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp",
                                            dir=str(self.path.parent))
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(self.data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def set_stage(self, stage: str) -> None:
        self.data["checkpoint"]["stage"] = str(stage)
        self.save()

    # ---------- 查询 ----------

    def decision_for(self, field_key: str, condition: str = "") -> dict[str, Any] | None:
        key = self._field_key(field_key, condition)
        return self.data["decisions"][-1].get("__latest", {}).get(key) if False else \
            next((item for item in reversed(self.data["decisions"]) if item["field"] == key), None)

    def pending(self) -> list[dict[str, Any]]:
        return [request for request in self.data["requests"].values()
                if request["status"] == "pending"]

    def state(self) -> dict[str, Any]:
        return {
            "version": self.data["version"],
            "checkpoint": dict(self.data["checkpoint"]),
            "pending": self.pending(),
            "questions": dict(self.data["questions"]),
        }

    # ---------- 生命周期 ----------

    def ask(self, question_id: str, text: str, field: DecisionField,
            condition: str = "") -> dict[str, Any]:
        """已知字段直接返回决定；未知字段创建唯一 pending 请求。"""
        _safe_id(question_id, "question_id")
        field.validate()
        key = self._field_key(field.key, condition)
        existing = self._latest_decision(key)
        if existing:
            self.data["questions"].setdefault(question_id, {
                "id": question_id, "text": str(text), "field": field.key,
                "condition": condition, "status": "resolved",
                "decision_id": existing["id"], "request_id": None,
            })
            self.data["questions"][question_id]["status"] = "resolved"
            self.data["questions"][question_id]["decision_id"] = existing["id"]
            self.save()
            return {"status": "resolved", "decision": existing}
        pending = self._pending_for(key)
        if pending:
            return {"status": "pending", "request": pending}
        request = {
            "id": f"REQ-{len(self.data['requests']) + 1:04d}",
            "question_id": question_id,
            "field": key,
            "text": str(text),
            "kind": field.kind,
            "options": list(field.options),
            "status": "pending",
            "error": "",
            "created_at": _now(),
        }
        self.data["requests"][request["id"]] = request
        self.data["questions"][question_id] = {
            "id": question_id, "text": str(text), "field": field.key,
            "condition": condition, "status": "pending",
            "request_id": request["id"], "decision_id": None,
        }
        self.data["version"] += 1
        self.save()
        return {"status": "pending", "request": request}

    def answer(self, request_id: str, value: Any, *, actor: str = "human") -> dict[str, Any]:
        """答复一个确定请求；重复同值幂等，冲突值拒绝。"""
        request = self.data["requests"].get(request_id)
        if not request:
            raise DecisionError("UNKNOWN_REQUEST", f"不存在请求：{request_id}", "request_id")
        if request["status"] == "resolved":
            decision = next(item for item in self.data["decisions"]
                            if item["request_id"] == request_id)
            if self._normalize(value, request["kind"], request["options"]) == decision["value"]:
                return decision
            raise DecisionError("CONFLICT", "该请求已经用不同答案关闭", "value")
        try:
            normalized = self._normalize(value, request["kind"], request["options"])
        except DecisionError as error:
            request["error"] = error.message
            self.save()
            raise
        decision = {
            "id": f"DEC-{len(self.data['decisions']) + 1:04d}",
            "request_id": request_id,
            "field": request["field"],
            "value": normalized,
            "raw": str(value),
            "actor": str(actor),
            "at": _now(),
        }
        self.data["decisions"].append(decision)
        request.update(status="resolved", decision_id=decision["id"], answered_at=_now())
        question = self.data["questions"].get(request["question_id"])
        if question:
            question.update(status="resolved", decision_id=decision["id"])
        self.data["version"] += 1
        self.save()
        return decision

    # ---------- 内部 ----------

    @staticmethod
    def _field_key(field_key: str, condition: str) -> str:
        return f"{field_key}@{condition}" if condition else field_key

    def _latest_decision(self, key: str) -> dict[str, Any] | None:
        return next((item for item in reversed(self.data["decisions"])
                     if item["field"] == key), None)

    def _pending_for(self, key: str) -> dict[str, Any] | None:
        return next((request for request in self.data["requests"].values()
                     if request["field"] == key and request["status"] == "pending"), None)

    @staticmethod
    def _normalize(value: Any, kind: str, options: list[str]) -> Any:
        if kind == "bool":
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            if text in {"true", "yes", "1", "是"}:
                return True
            if text in {"false", "no", "0", "否"}:
                return False
            raise DecisionError("INVALID_VALUE", "布尔字段只接受是/否", "value")
        if kind == "number":
            try:
                return float(value)
            except (TypeError, ValueError):
                raise DecisionError("INVALID_VALUE", "数字字段格式错误", "value") from None
        text = str(value or "").strip()
        if not text:
            raise DecisionError("INVALID_VALUE", "答复不能为空", "value")
        if kind == "enum":
            if text not in options:
                raise DecisionError("INVALID_VALUE",
                                    f"答复必须是：{', '.join(options)}", "value")
            return text
        return text
