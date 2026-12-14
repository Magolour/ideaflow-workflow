"""统一的角色回合、请求计量和可选的运行预算。"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import threading
import uuid

from .contracts import ContractError
from .roles import Role


@dataclass(frozen=True)
class AgentRunRequest:
    stage: str
    role: Role
    context: dict


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _prices():
    """只使用服务所有者明确提供的每百万 Token 美元单价。"""
    try:
        prices = json.loads(os.getenv("IDEAFLOW_PRICES_USD", "{}"))
    except ValueError:
        return {}
    if not isinstance(prices, dict):
        return {}
    return {key: rates for key, rates in prices.items()
            if isinstance(rates, list) and len(rates) == 3 and all(
                type(rate) in (float, int) and 0 <= rate <= 1e9 and math.isfinite(rate)
                for rate in rates)}


def _totals():
    return dict(calls=0, prompt_tokens=0, completion_tokens=0, cached_prompt_tokens=0, unknown=0)


def _count(value):
    return value if type(value) is int and 0 <= value <= 10**15 else None


current_turn = ContextVar("ideaflow_turn", default=None)


class RunLedger:
    """一个任务内所有角色、格式修正和任务重试共用。"""
    def __init__(self, budget=None, cancel=None):
        self.limits = dict(budget or {})
        self.step = dict(self.limits)
        self.cancelled = cancel or threading.Event()
        self.cv = threading.Condition()
        self.total = _totals()
        self.prices = _prices()
        self.estimated_usd = 0.0
        self.priced_calls = 0
        self.roles = {}
        self.stages = {}
        self.inflight = 0
        self.reason = ""
        self.pause_id = 0
        self.ack_unknown = 0
        self.directory = None
        self.sessions = {}
        self.round = 0

    def bind(self, directory):
        with self.cv:
            if self.directory is None:
                self.directory = Path(directory).resolve()

    def snapshot(self):
        with self.cv:
            return {**self.total, "inflight": self.inflight, "limits": dict(self.limits),
                    "estimated_usd": round(self.estimated_usd, 8) if self.priced_calls else None,
                    "priced_calls": self.priced_calls,
                    "pause_reason": self.reason, "pause_id": self.pause_id, "step": dict(self.step),
                    "roles": {k: dict(v) for k, v in self.roles.items()},
                    "stages": {k: dict(v) for k, v in self.stages.items()}}

    def cancel(self):
        with self.cv:
            self.cancelled.set()
            self.reason = ""
            self.cv.notify_all()

    def extend(self, pause_id):
        with self.cv:
            if not self.reason or type(pause_id) is not int or pause_id != self.pause_id:
                raise ContractError("NOT_PAUSED", "当前没有预算暂停", "budget")
            if self.reason == "unknown":
                self.ack_unknown = self.total["unknown"]
            else:
                key = self.reason
                used = self.total["calls"] if key == "calls" else self.tokens
                self.limits[key] = max(used, self.limits[key]) + self.step[key]
            self.reason = ""
            self.cv.notify_all()

    @property
    def tokens(self):
        return self.total["prompt_tokens"] + self.total["completion_tokens"]

    def reserve(self, row):
        with self.cv:
            while True:
                if self.cancelled.is_set():
                    raise ContractError("CLI_CANCELLED", "任务已停止", "transport")
                if self.reason:
                    self.cv.wait()
                    continue
                if "tokens" in self.limits and self.inflight:
                    self.cv.wait()
                    continue
                if self.total["calls"] >= self.limits.get("calls", float("inf")):
                    self.reason = "calls"
                elif self.tokens >= self.limits.get("tokens", float("inf")):
                    self.reason = "tokens"
                elif "tokens" in self.limits and self.total["unknown"] > self.ack_unknown:
                    self.reason = "unknown"
                else:
                    break
                self.pause_id += 1
            self.inflight += 1
            row["attempt"] += 1
            for target in self._groups(row):
                target["calls"] += 1

    def _groups(self, row):
        return (self.total, self.roles.setdefault(row["role"], _totals()),
                self.stages.setdefault(row["stage"], _totals()))

    def complete(self, row, usage):
        with self.cv:
            incoming = _count(usage.get("prompt_tokens"))
            outgoing = _count(usage.get("completion_tokens"))
            cached = _count(usage.get("cached_prompt_tokens"))
            details = usage.get("prompt_tokens_details")
            if cached is None and isinstance(details, dict):
                cached = _count(details.get("cached_tokens"))
            key = f"{row['backend']}:{row['profile'] or ''}:{row['model']}"
            rates = self.prices.get(key)
            if (rates and incoming is not None and outgoing is not None
                    and (cached is not None or rates[0] == rates[2]) and (cached or 0) <= incoming):
                cost = ((incoming - (cached or 0)) * rates[0] + outgoing * rates[1]
                        + (cached or 0) * rates[2]) / 1_000_000
                self.estimated_usd += cost
                self.priced_calls += 1
                row["estimated_usd"] = row.get("estimated_usd", 0) + cost
            for target in (*self._groups(row), row):
                target["prompt_tokens"] += incoming or 0
                target["completion_tokens"] += outgoing or 0
                target["cached_prompt_tokens"] += cached or 0
                target["unknown"] += int(incoming is None or outgoing is None)
            self.inflight -= 1
            self.cv.notify_all()

    def write(self, row):
        if self.directory is None:
            return
        with self.cv:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / "turns.jsonl").open("a", encoding="utf8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def turn(self, stage, role, backend):
        return dict(turn_id=uuid.uuid4().hex, run_id=self.directory.name if self.directory else None,
                    stage=stage, role=role, backend=backend, round=self.round, attempt=0,
                    started_at=_now(), status="running", profile=None, model=None,
                    session_id=None, resumed=False, prompt_tokens=0, completion_tokens=0,
                    cached_prompt_tokens=0, unknown=0, error=None)


class AgentRunner:
    """子类实现 _generate，旧调用方仍可通过 respond 发起一个逻辑回合。"""
    live = True
    ledger = None

    def bind_run(self, directory):
        root = self.ledger.directory if self.ledger else None
        target = Path(directory).resolve()
        # 规格流程只在自身的 discussion 子目录和根目录之间切换。
        if self.ledger is None or (root and root != target and target.parent != root / "discussion"):
            self.ledger = RunLedger()
        self.ledger.bind(directory)

    def cancel(self):
        """每个 runner 只属于一次运行，取消后不再分配调用。"""
        if self.ledger is None:
            self.ledger = RunLedger()
        self.ledger.cancel()

    def respond(self, stage, role, context):
        return self.run(AgentRunRequest(stage, role, context))

    def run(self, request):
        if self.ledger is None:
            self.ledger = RunLedger()
        ledger = self.ledger
        row = ledger.turn(request.stage, request.role.id, self.backend)
        profile = getattr(self, "profiles", {})
        selected = profile.get(request.role.id, profile.get("default"))
        row["profile"] = getattr(selected, "profile_id", None)
        config = getattr(self, "role_configs", {}).get(request.role.id, {})
        row["model"] = getattr(selected, "model", config.get("model", getattr(self, "model", None)))
        ledger.write(row)
        token = current_turn.set((ledger, row))
        try:
            if ledger.cancelled.is_set():
                raise ContractError("CLI_CANCELLED", "任务已停止", "transport")
            result = self._generate(request.stage, request.role, request.context)
            row["status"] = "completed"
            return result
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            row["error"] = code
            row["status"] = {"CLI_CANCELLED": "cancelled", "CLI_TIMEOUT": "timeout",
                             "LLM_BAD_OUTPUT": "invalid_output", "CLI_BAD_OUTPUT": "invalid_output"
                             }.get(code, "failed")
            raise
        finally:
            current_turn.reset(token)
            row["finished_at"] = _now()
            ledger.write(row)

    def cached(self, stage, role):
        if self.ledger:
            row = self.ledger.turn(stage, role, self.backend)
            row.update(status="skipped", reason="cache", finished_at=_now())
            self.ledger.write(row)


def metered_call(fn, model):
    turn = current_turn.get()
    if turn is None:
        return fn()
    ledger, row = turn
    row["model"] = model
    try:
        ledger.reserve(row)
    except ContractError:
        row["cancelled_before_request"] = True
        raise
    usage = {}
    try:
        content, usage = fn()
        return content, usage if isinstance(usage, dict) else {}
    finally:
        ledger.complete(row, usage if isinstance(usage, dict) else {})
