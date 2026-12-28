"""本地 Web 工作台：输入想法 → 生成设计文档 → 在线预览与下载。

只依赖标准库。生成放在后台线程，前端轮询阶段日志，因此即便将来接上
真实模型（单次调用数十秒）也不会把 HTTP 请求拖到超时；同一进程内可以
同时跑多个任务，结果互不覆盖。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import threading
import time
import uuid
import webbrowser
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import llm_profiles
from .agents import LLMAgent
from .cli_agent import cli_settings
from .cli_process import CliControl
from .confirm import confirm_spec
from .contracts import (CONSENSUS_LABEL, DIVERGENCE_LABEL, SEVERITY_LABEL,
                        STANCE_LABEL, ContractError)
from .change_requests import ChangeRequestStore, human_inputs_alignment
from .feedback import FeedbackStore
from .pipeline import clarify_questions, run
from .render_html import PAPER_CSS, document_html, render_markdown
from .resolutions import _answer_lock, answer_question
from .roles import ALL_ROLES, DISCUSSION_ROLES
from .spec import load_spec
from .spec_edit import edit_spec_item
from .spec_reconcile import reconcile_spec
from .prd import trace_requirement
from .req_checkpoints import ReqCheckpointStore
from .resume import resume_final_gate
from .drafts import Draft
from .snapshot import Snapshot, load as load_snapshot
from .tradeoffs import build_tradeoffs
from .specflow import CASE_NAMES, classify_stop, load_case, run as run_spec
from .storage import content_hash, now_iso, read_json, write_json

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}
MAX_IDEA = 12000
MAX_CONSTRAINTS = 12
MAX_CONSTRAINT_LEN = 120
MAX_BODY = 64 * 1024

QID = re.compile(r"^Q-\d{3}$")

STATUS_LABEL = {"open": "未解决", "resolved": "已关闭"}
OUTCOME_LABEL = {"accept": "已接受", "refute": "已反驳"}


from . import replay as requirement_replay


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = dict(detail or {})


# ---------------------------------------------------------------- 任务模型


def _default_live_progress() -> dict[str, Any]:
    return {
        "phase": "",
        "substage": "",
        "completed_substages": [],
        "active_roles": [],
        "done_roles": [],
        "failed_roles": [],
        "role_claims": {},
        "round": 0,
        "spec_step": "",
        "completed_spec_steps": [],
        "current_action": "",
        "output_repair": "",
        "stage_steps": [],
        "batches": {"total": 0, "done": [], "current": "", "failed": ""},
    }


def _copy_live_progress(lp: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": lp.get("phase", ""),
        "substage": lp.get("substage", ""),
        "completed_substages": list(lp.get("completed_substages") or []),
        "active_roles": list(lp.get("active_roles") or []),
        "done_roles": list(lp.get("done_roles") or []),
        "failed_roles": list(lp.get("failed_roles") or []),
        "role_claims": dict(lp.get("role_claims") or {}),
        "round": int(lp.get("round") or 0),
        "spec_step": lp.get("spec_step", ""),
        "completed_spec_steps": list(lp.get("completed_spec_steps") or []),
        "current_action": lp.get("current_action", ""),
        "output_repair": lp.get("output_repair", ""),
        "stage_steps": [dict(row) for row in (lp.get("stage_steps") or []) if isinstance(row, dict)],
        "batches": {
            "total": int((lp.get("batches") or {}).get("total") or 0),
            "done": list((lp.get("batches") or {}).get("done") or []),
            "current": (lp.get("batches") or {}).get("current", ""),
            "failed": (lp.get("batches") or {}).get("failed", ""),
        },
    }


class _JobCancelled(BaseException):
    pass


@dataclass
class Job:
    id: str
    idea: str
    constraints: list[str]
    answers: dict[str, str]
    max_rounds: int
    threshold: float
    flow: str = "proposal"
    case: str | None = None
    confirmed_by: str | None = None
    live: bool = False
    backend: str = "api"
    cli_profiles: dict | None = None
    await_answers: bool = False
    confirm_inputs: bool = False
    require_snapshot_confirmation: bool = False
    answer_timeout: float = 0.0
    llm: dict[str, str] | None = None
    state: str = "queued"
    waiting_type: str = ""
    waiting_message: str = ""
    paused: bool = False
    _parked: bool = False
    _paused_at: float = 0.0
    _paused_seconds: float = 0.0
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    state_version: int = 0
    pending_questions: list[dict[str, Any]] = field(default_factory=list)
    answered_questions: list[dict[str, Any]] = field(default_factory=list)
    received_answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    _answer_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _answer_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _continue_requested: bool = False
    logs: list[dict[str, Any]] = field(default_factory=list)
    live_progress: dict[str, Any] = field(default_factory=_default_live_progress)
    live_discussion: dict[str, Any] | None = None
    error: dict[str, str] | None = None
    result: dict[str, Any] | None = None
    run_dir: Path | None = None
    replay_run_id: str | None = None
    replay_root: Path | None = field(default=None, repr=False)
    checkpoint: Path | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _lock: threading.Lock | None = field(default=None, repr=False, compare=False)
    cli_control: CliControl = field(default_factory=CliControl, repr=False, compare=False)

    _cancelled: bool = False
    _worker: threading.Thread | None = field(default=None, repr=False)
    _store: ReqCheckpointStore | None = field(default=None, repr=False)
    resume_artifacts: bool = False

    def persist(self):
        if self._store and self.run_dir and not self._cancelled:
            self._store.write_job_meta(self.run_dir.name, self)

    def milestone(self, stage, name):
        self.wait_if_paused()
        if self._store and self.run_dir:
            self.persist()
            self._store.create(self.run_dir.name, stage, name)

    def cancel(self):
        with self._answer_lock:
            self._cancelled = True
            self.pause_event.set()
            self._answer_event.set()
            self.cli_control.cancelled.set()

    def __post_init__(self):
        self.pause_event.set()

    def set_paused(self, paused: bool):
        with self._answer_lock:
            if paused == self.paused:
                return
            self.paused = paused
            if paused:
                self._paused_at = time.monotonic()
                self.pause_event.clear()
            else:
                self._paused_seconds += time.monotonic() - self._paused_at
                self.pause_event.set()
            self.persist()
            self._answer_event.set()

    @property
    def pause_requested(self):
        return self.paused and self.state in {"queued", "running", "awaiting_human"}

    @property
    def quiescent(self):
        return self.state not in {"queued", "running"} or self._parked or (
            self.state == "queued" and self.paused)

    def pause_status(self):
        with self._answer_lock:
            return dict(paused=self.pause_requested, pause_requested=self.pause_requested,
                        quiescent=self.quiescent)

    def wait_if_paused(self):
        while True:
            with self._answer_lock:
                if self._cancelled:
                    raise _JobCancelled
                self._parked = self.paused
                if not self.paused:
                    return
            self.pause_event.wait()

    def _active_time(self):
        return (self._paused_at if self.paused else time.monotonic()) - self._paused_seconds

    def wait_for_answers(self, questions: list[dict[str, Any]]) -> dict[str, str]:
        """阻塞工作线程，直到阻断项都有答复；返回 question_id -> answer。

        阻断项（澄清问题或需要人裁决的阻断异议）必须答复；可选的待澄清问题
        只是给人留出答复机会——答完或点「继续」都放行。没有可选项时，最后一个
        阻断项答完即自动继续，不必多按一次。
        """
        items = [dict(row) for row in questions]
        blocking = [row["id"] for row in items if row.get("blocking")]
        optional = [row["id"] for row in items if not row.get("blocking")]
        with self._answer_lock:
            self.pending_questions = items
            self.state = "awaiting_human"
            self.waiting_type = "clarification"
            self.waiting_message = f"等待人工答复：{len(items)} 项"
            self.state_version += 1
            self._continue_requested = False
            self._answer_event.clear()
            self.persist()
        self.log(f"等待人工处理：{len(items)} 项（阻断 {len(blocking)} 项）")
        with self._answer_lock:
            deadline = self._active_time() + self.answer_timeout if self.answer_timeout > 0 else None
        while True:
            with self._answer_lock:
                if self._cancelled:
                    raise _JobCancelled
                wait = None if self.paused or deadline is None else max(0, deadline - self._active_time())
                answered = set(self.received_answers)
                left = [key for key in optional if key not in answered]
                if not self.paused and all(key in answered for key in blocking) and (
                        self._continue_requested or not left):
                    answers = {row["id"]: self.received_answers[row["id"]]["answer"]
                               for row in self.pending_questions
                               if row["id"] in self.received_answers}
                    self.pending_questions = []
                    self._continue_requested = False
                    self.state = "running"
                    self.waiting_type = ""
                    self.waiting_message = ""
                    self.state_version += 1
                    return answers
                if wait == 0:
                    answers = {row["id"]: self.received_answers[row["id"]]["answer"]
                               for row in self.pending_questions
                               if row["id"] in self.received_answers}
                    answers["__timeout__"] = "1"
                    self.pending_questions = []
                    self._continue_requested = False
                    self.state = "running"
                    self.waiting_type = ""
                    self.waiting_message = ""
                    self.state_version += 1
                    self.log("等待人工答复超时")
                    return answers
                # 先清事件再释放锁：submit_answer 在锁内 set，避免丢唤醒。
                self._answer_event.clear()
            self._answer_event.wait(wait)

    def request_continue(self) -> dict[str, Any]:
        """可选项不想逐条答时直接继续；阻断项没答完不放行。"""
        with self._answer_lock:
            if self.state in ("done", "error"):
                raise ContractError("JOB_TERMINAL", "任务已结束，不能继续", "state")
            if self.state != "awaiting_human":
                raise ContractError("NOT_AWAITING", "当前任务不在等待答复状态", "state")
            waiting = [row["id"] for row in self.pending_questions
                       if row.get("blocking") and row["id"] not in self.received_answers]
            if waiting:
                raise ContractError("BLOCKING_UNANSWERED",
                                    f"仍有 {len(waiting)} 个阻断项未答复", "question_id")
            self._continue_requested = True
            self.waiting_type = ""
            self.waiting_message = ""
            self.state_version += 1
            self._answer_event.set()
            return {"state": "running", "state_version": self.state_version}

    def can_continue(self) -> bool:
        """阻断项都答完了，剩下的都是可选项，可以主动继续。"""
        with self._answer_lock:
            if self.state != "awaiting_human":
                return False
            return all(row["id"] in self.received_answers
                       for row in self.pending_questions if row.get("blocking"))

    def submit_answer(self, *, question_id: str, option: str, answer: str,
                      actor: str, expected_version: int | None) -> dict[str, Any]:
        with self._answer_lock:
            if self.state in ("done", "error"):
                raise ContractError("JOB_TERMINAL", "任务已结束，不能继续答复", "state")
            # 重复提交的判定要早于状态与版本校验：答过之后再重试，应报“已答复”，
            # 而不是“问题已失效”或“任务不在等待”，否则前端拿不到可读的原因。
            if question_id in self.received_answers:
                raise ContractError("QUESTION_ALREADY_ANSWERED", "该问题已经答复",
                                    "question_id")
            if self.state != "awaiting_human":
                raise ContractError("NOT_AWAITING", "当前任务不在等待答复状态", "state")
            question = next((row for row in self.pending_questions
                             if row["id"] == question_id), None)
            if question is None:
                raise ContractError("STALE_QUESTION", "问题已失效，请刷新", "question_id")
            if expected_version is not None and expected_version != self.state_version:
                raise ContractError("STALE_STATE", "任务状态已变化，请刷新后重试",
                                    "expected_state_version")
            option = (option or "").strip().upper()
            answer = (answer or "").strip()
            if option:
                allowed = {row.get("key") for row in question.get("options") or []}
                if option not in allowed:
                    raise ContractError("INVALID_OPTION", "选项不在待答范围内", "option")
            if not answer and option:
                matched = next((row for row in question.get("options") or []
                                if row.get("key") == option), None)
                answer = str(matched.get("text") or option) if matched else option
            if not answer:
                raise ContractError("INVALID_BODY", "选项和答复至少填一个", "answer")
            record = {
                "question_id": question_id, "option": option, "answer": answer,
                "actor": actor or "human", "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "run_id": self.id, "state_version": self.state_version + 1,
            }
            if self.replay_root is not None:
                remaining = [row for row in self.pending_questions
                             if row["id"] != question_id and row["id"] not in self.received_answers]
                try:
                    requirement_replay.append(
                        self.replay_root, "discussion", "answers_submitted", f"已提交 {question_id} 的答复",
                        pending_questions=remaining, answered_questions=[*self.answered_questions, record])
                except OSError as error:
                    raise ContractError("REPLAY_WRITE_FAILED", "暂无法保存答复回放，请重试", "question_id") from error
            self.received_answers[question_id] = record
            self.answered_questions.append(record)
            self.answers[question_id] = answer
            self.persist()
            self.state_version += 1
            self._answer_event.set()
            return record

    def log(self, text: str, store: "JobStore | None" = None) -> None:
        entry = {"at": round(time.time() - self.started_at, 3), "text": text}
        lock = store.lock if store is not None else self._lock
        if lock is None:
            self.logs.append(entry)
            return
        with lock:
            self.logs.append(entry)

    def apply_progress_event(self, event: dict[str, Any], store: "JobStore | None" = None) -> None:
        lock = store.lock if store is not None else self._lock

        def _apply() -> None:
            lp = self.live_progress
            etype = event.get("type", "")
            if etype == "discussion_updated":
                feed_seq = (self.live_discussion or {}).get("feed_seq", 0)
                self.live_discussion = {**event["discussion"], "feed_seq": feed_seq + 1}
                return
            if etype == "replay_available":
                self.replay_run_id = event["run_id"]
                if store is not None:
                    self.replay_root = store.runs_dir / self.replay_run_id
            phase = event.get("phase")
            if phase:
                lp["phase"] = phase
            if "round" in event and event["round"] is not None:
                lp["round"] = int(event["round"])
            if etype == "substage_start":
                substage = event.get("substage", "")
                lp["substage"] = substage
                lp["active_roles"] = []
                lp["done_roles"] = []
                lp["failed_roles"] = []
            elif etype == "substage_end":
                substage = event.get("substage", "")
                if substage and substage not in lp["completed_substages"]:
                    lp["completed_substages"].append(substage)
                lp["active_roles"] = []
            elif etype == "role_start":
                role = event.get("role", "")
                if role:
                    if role not in lp["active_roles"]:
                        lp["active_roles"].append(role)
                    if role in lp["done_roles"]:
                        lp["done_roles"].remove(role)
                    if role in lp["failed_roles"]:
                        lp["failed_roles"].remove(role)
            elif etype == "role_done":
                role = event.get("role", "")
                if role:
                    if role in lp["active_roles"]:
                        lp["active_roles"].remove(role)
                    if role not in lp["done_roles"]:
                        lp["done_roles"].append(role)
                    if role in lp["failed_roles"]:
                        lp["failed_roles"].remove(role)
                    if "claims_count" in event and event["claims_count"] is not None:
                        lp["role_claims"][role] = int(event["claims_count"])
            elif etype == "role_failed":
                role = event.get("role", "")
                if role:
                    if role in lp["active_roles"]:
                        lp["active_roles"].remove(role)
                    if role in lp["done_roles"]:
                        lp["done_roles"].remove(role)
                    if role not in lp["failed_roles"]:
                        lp["failed_roles"].append(role)
            elif etype in {"spec_step_start", "stage_progress"}:
                phase = str(event.get("phase") or lp.get("phase") or "")
                spec_step = str(event.get("spec_step") or lp.get("spec_step") or "")
                if phase:
                    lp["phase"] = phase
                if spec_step:
                    lp["spec_step"] = spec_step
                message = str(event.get("message") or "")
                if message:
                    lp["current_action"] = message
                if etype == "spec_step_start" or message:
                    steps = lp.setdefault("stage_steps", [])
                    for row in steps:
                        if (row.get("phase") == phase and row.get("spec_step") == spec_step
                                and row.get("status") == "running"
                                and row.get("label") != message):
                            row["status"] = "done"
                    if message:
                        steps.append({
                            "phase": phase, "spec_step": spec_step,
                            "label": message, "status": "running",
                            "at": event.get("at") or time.time(),
                        })
                        if len(steps) > 200:
                            del steps[:-200]
            elif etype == "spec_step_end":
                step = event.get("spec_step", "")
                phase = str(event.get("phase") or lp.get("phase") or "")
                if step and step not in lp["completed_spec_steps"]:
                    lp["completed_spec_steps"].append(step)
                for row in lp.get("stage_steps") or []:
                    if row.get("phase") == phase and row.get("spec_step") == step:
                        row["status"] = "done"
                if step == "done":
                    lp["spec_step"] = "done"
            elif etype == "spec_waiting":
                message = str(event.get("message") or "等待人工确认")
                lp["current_action"] = message
                lp["waiting_type"] = str(event.get("reason") or "change_preview")
                lp["waiting_message"] = message
                lp["active_roles"] = []
            elif etype == "spec_resumed":
                lp.pop("waiting_type", None)
                lp.pop("waiting_message", None)
                lp["current_action"] = str(event.get("message") or "正在恢复执行")
            elif etype == "batch_start":
                batches = lp.setdefault("batches", {"total": 0, "done": [], "current": "", "failed": ""})
                batches["total"] = int(event.get("batch_total") or batches.get("total") or 0)
                batches["current"] = str(event.get("batch_id") or "")
                batches["failed"] = ""
                lp["current_action"] = f"需求初稿批次 {batches['current']} 请求中"
            elif etype == "batch_done":
                batches = lp.setdefault("batches", {"total": 0, "done": [], "current": "", "failed": ""})
                bid = str(event.get("batch_id") or "")
                if bid and bid not in batches["done"]:
                    batches["done"].append(bid)
                batches["total"] = int(event.get("batch_total") or batches.get("total") or 0)
                if batches.get("current") == bid:
                    batches["current"] = ""
                lp["current_action"] = f"需求初稿批次 {bid} 已完成"
            elif etype == "output_repair":
                lp["output_repair"] = str(event.get("action") or "输出修复中")
                lp["current_action"] = lp["output_repair"]
            elif etype == "role_missing":
                lp["current_action"] = f"角色缺失：{event.get('role', '')}"
            elif etype == "provider_blocked":
                batches = lp.setdefault("batches", {"total": 0, "done": [], "current": "", "failed": ""})
                batches["failed"] = str(event.get("batch_id") or event.get("role") or "")
                lp["current_action"] = str(event.get("action") or "调用超时，已保存恢复位置")

        if lock is None:
            _apply()
            return
        with lock:
            before = json.dumps({
                "phase": self.live_progress.get("phase"),
                "spec_step": self.live_progress.get("spec_step"),
                "round": self.live_progress.get("round"),
                "substage": self.live_progress.get("substage"),
                "active": self.live_progress.get("active_roles"),
                "done": self.live_progress.get("done_roles"),
                "failed": self.live_progress.get("failed_roles"),
                "batches": self.live_progress.get("batches"),
                "action": self.live_progress.get("current_action"),
            }, ensure_ascii=False, sort_keys=True)
            _apply()
            after = json.dumps({
                "phase": self.live_progress.get("phase"),
                "spec_step": self.live_progress.get("spec_step"),
                "round": self.live_progress.get("round"),
                "substage": self.live_progress.get("substage"),
                "active": self.live_progress.get("active_roles"),
                "done": self.live_progress.get("done_roles"),
                "failed": self.live_progress.get("failed_roles"),
                "batches": self.live_progress.get("batches"),
                "action": self.live_progress.get("current_action"),
            }, ensure_ascii=False, sort_keys=True)
            if before != after:
                self.persist()

    def view(self, *, include_result: bool = True, store: "JobStore | None" = None) -> dict[str, Any]:
        lock = store.lock if store is not None else self._lock
        if lock is not None:
            with lock:
                logs_copy = list(self.logs)
                lp_copy = _copy_live_progress(self.live_progress)
                discussion = self.live_discussion
        else:
            logs_copy = list(self.logs)
            lp_copy = _copy_live_progress(self.live_progress)
            discussion = self.live_discussion
        payload = {
            "id": self.id,
            "state": self.state,
            **self.pause_status(),
            "run_id": self.run_dir.name if self.run_dir else None,
            "waiting_state": (
                "awaiting_change_preview"
                if self.state == "awaiting_human" and self.waiting_type == "change_preview"
                else ("awaiting_snapshot_confirmation"
                      if self.state == "awaiting_human"
                      and self.waiting_type == "snapshot_confirmation"
                      else ("awaiting_approval" if self.state == "awaiting_human" else ""))),
            "waiting_type": self.waiting_type,
            "waiting_message": self.waiting_message,
            "flow": self.flow,
            "case": self.case,
            "live": self.live,
            "backend": self.backend,
            "idea": self.idea,
            "constraints": list(self.constraints),
            "state_version": self.state_version,
            "max_rounds": self.max_rounds,
            "pending_questions": [row for row in self.pending_questions
                                  if row["id"] not in self.received_answers],
            "answered_questions": list(self.answered_questions),
            "can_continue": self.can_continue(),
            "logs": logs_copy,
            "live_progress": lp_copy,
            "elapsed_ms": round(((self.finished_at or time.time()) - self.started_at) * 1000),
        }
        if self.replay_run_id:
            payload["replay_run_id"] = self.replay_run_id
        if self.error:
            payload["error"] = self.error
        if include_result and self.result:
            payload["result"] = self.result
        elif include_result and self.state in {"running", "awaiting_human"}:
            live = (_live_run_payload(self.run_dir)
                    if self.flow == "spec" and self.run_dir is not None else None)
            if discussion is not None:
                live_discussion = deepcopy(discussion)
                if self.run_dir is not None:
                    live_discussion["human_inputs"] = _human_inputs_for_run(self.run_dir)
                live = {**(live or {"run_id": payload["run_id"], "live": True}),
                        "discussion": live_discussion}
            if live:
                payload["live_result"] = live
        return payload


class JobStore:
    """内存任务表：保存任务状态、运行目录与最近的结果。"""

    def __init__(self, runs_dir: Path, *, keep: int = 40) -> None:
        self.runs_dir = runs_dir
        self.checkpoints = ReqCheckpointStore(runs_dir)
        self.checkpoints.recover_all()
        self.operations = threading.RLock()
        self.keep = keep
        self.lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._runs: dict[str, Path] = {}

    def create(self, **kwargs: Any) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], _lock=self.lock, _store=self.checkpoints, **kwargs)
        with self.lock:
            self._jobs[job.id] = job
            if len(self._jobs) > self.keep:
                for stale in sorted(self._jobs.values(), key=lambda item: item.started_at)[:-self.keep]:
                    if stale.state in {"done", "error"}:
                        self._jobs.pop(stale.id, None)
        return job

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            job = self._jobs.get(job_id)
        if job is not None:
            return job
        return self._restore_job(job_id)

    def _restore_job(self, job_id: str) -> Job | None:
        """服务重启后按 job_meta 恢复最近失败/等待的任务，供恢复按钮继续使用。"""
        if not isinstance(job_id, str) or not job_id:
            return None
        root = self.checkpoints.root
        if not root.is_dir():
            return None
        for meta_path in root.glob("*/job_meta.json"):
            try:
                data = read_json(meta_path)
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict) or str(data.get("job_id") or "") != job_id:
                continue
            run_id = str(data.get("run_id") or meta_path.parent.name)
            try:
                target = self.checkpoints.target(run_id)
            except ValueError:
                continue
            if not target.is_dir():
                continue
            state = str(data.get("state") or "error")
            if state not in {"error", "awaiting_human", "done", "cancelled"}:
                continue
            checkpoint = max(
                (target / "discussion").glob("*/checkpoint.json"),
                key=lambda path: path.stat().st_mtime_ns, default=None)
            if checkpoint is None and (target / "checkpoint.json").is_file():
                checkpoint = target / "checkpoint.json"
            cli_profiles = None
            if str(data.get("backend") or "api") == "cli":
                try:
                    cli_profiles = cli_settings({}, probe=False)[0]
                except ContractError:
                    cli_profiles = None
            job = Job(
                id=job_id,
                idea=str(data.get("idea") or ""),
                constraints=list(data.get("constraints") or []),
                answers=dict(data.get("answers") or {}),
                max_rounds=int(data.get("max_rounds") or 6),
                threshold=float(data.get("threshold") or 0.7),
                flow=str(data.get("flow") or "proposal"),
                case=data.get("case"),
                confirmed_by=data.get("confirmed_by"),
                live=bool(data.get("live")),
                backend=str(data.get("backend") or "api"),
                cli_profiles=cli_profiles,
                await_answers=bool(data.get("await_answers")),
                confirm_inputs=bool(data.get("confirm_inputs")),
                require_snapshot_confirmation=bool(data.get("require_snapshot_confirmation")),
                answer_timeout=float(data.get("answer_timeout") or 0.0),
                state=state,
                waiting_type=str(data.get("waiting_type") or ""),
                waiting_message=str(data.get("waiting_message") or ""),
                answered_questions=list(data.get("answered_questions") or []),
                live_progress=dict(data.get("live_progress") or _default_live_progress()),
                run_dir=target,
                checkpoint=checkpoint if checkpoint and checkpoint.is_file() else None,
                finished_at=time.time() if state in {"error", "done", "cancelled"} else None,
                _lock=self.lock,
                _store=self.checkpoints,
                resume_artifacts=True,
            )
            if state == "error":
                flow = read_json(target / "flow.json") if (target / "flow.json").is_file() else {}
                flow = flow if isinstance(flow, dict) else {}
                flow_error = flow.get("error") if isinstance(flow.get("error"), dict) else {}
                code = str(flow_error.get("code") or "GROUP_FAILED")
                message = str(flow_error.get("message") or "任务失败")
                detail = flow.get("details") if isinstance(flow.get("details"), dict) else {}
                if not detail:
                    detail = {
                        "stage": flow.get("failed_stage") or "",
                        "design_repair_tasks": flow.get("design_repair_tasks") or [],
                        "failed_groups": flow.get("failed_groups") or [],
                    }
                job.error = {
                    "code": code, "message": message, "path": "",
                    **self._failure_details(job, code, message, detail),
                }
            with self.lock:
                self._jobs[job_id] = job
                self._runs[run_id] = target
            return job
        return None

    def record_answers(self, job: Job) -> None:
        """把人工答复落到运行目录，并让清单与目录保持一致。"""
        if not job.answered_questions or job.run_dir is None:
            return
        payload = {"run_id": job.run_dir.name, "answers": list(job.answered_questions)}
        written = []
        for name in ("answers.v1.json", "answers.json"):
            write_json(job.run_dir / name, payload)
            written.append(name)
        for name in ("run.json", "flow.json"):
            path = job.run_dir / name
            if not path.exists():
                continue
            try:
                data = read_json(path)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            data["answered_questions"] = list(job.answered_questions)
            write_json(path, data)
            written.append(name)
        self._sync_manifest(job.run_dir, written)

    @staticmethod
    def _sync_manifest(directory: Path, names: list[str]) -> None:
        """把答复相关文件补进运行清单，避免清单与目录不一致。"""
        path = directory / "manifest.json"
        if not path.exists():
            return
        try:
            manifest = read_json(path)
        except (OSError, ValueError):
            return
        if not isinstance(manifest, dict):
            return
        files = list(manifest.get("files") or [])
        extras = {row["file"]: row for row in manifest.get("extras") or []
                  if isinstance(row, dict) and row.get("file")}
        for name in names:
            target = directory / name
            if not target.exists():
                continue
            if name not in files:
                files.append(name)
            extras[name] = {"file": name, "hash": content_hash(read_json(target))}
        manifest["files"] = files
        manifest["extras"] = [extras[key] for key in sorted(extras)]
        write_json(path, manifest)


    def refresh_spec_status(self, run_id: str, *, status: str, version: int,
                            hash_value: str) -> None:
        with self.lock:
            for job in self._jobs.values():
                if job.run_dir is None or job.run_dir.name != run_id or not job.result:
                    continue
                result = job.result
                result["status"] = status
                result["status_label"] = {"draft": "草稿", "awaiting_human": "待人工决策",
                                          "confirmed": "审查通过", "blocked": "有阻断"}.get(status, status)
                spec = result.get("spec")
                if isinstance(spec, dict):
                    spec["status"] = status
                    spec["version"] = version
                    spec["hash"] = hash_value

    def attach_run(self, job: Job, run_id: str, path: Path) -> None:
        with self.lock:
            self._runs[run_id] = path
            job.run_dir = path
            job.persist()

    def run_dir(self, run_id: str) -> Path | None:
        with self.lock:
            known = self._runs.get(run_id)
        if known is not None:
            return known
        candidate = (self.runs_dir / run_id).resolve()
        if candidate.parent == self.runs_dir and (candidate / "flow.json").is_file():
            return candidate
        return None

    def submit(self, job: Job) -> None:
        self._start(job, self._execute)

    def _start(self, job, execute):
        def work():
            try:
                execute(job)
            except _JobCancelled:
                pass
            finally:
                if job._cancelled:
                    job.state = "cancelled"
                    job.finished_at = time.time()
                    job.live_progress["active_roles"] = []
                    job.live_progress["current_action"] = "已停止"
                    job.persist()

        job._worker = threading.Thread(target=work, daemon=True)
        job._worker.start()

    def jobs_for(self, target):
        with self.lock:
            return [job for job in self._jobs.values()
                    if job.run_dir is not None and _same_path(job.run_dir, target)]

    def shutdown_workers(self, timeout: float = 5.0) -> None:
        jobs = list(self._jobs.values())
        for job in jobs:
            worker = job._worker
            if worker is not None and worker.is_alive():
                job.cancel()
        deadline = time.monotonic() + timeout
        for job in jobs:
            worker = job._worker
            if worker is not None and worker.is_alive():
                worker.join(max(0.05, deadline - time.monotonic()))

    def rollback(self, target, cid):
        self.checkpoints.find(target.name, cid)
        for job in self.jobs_for(target):
            job.cancel()
            if job._worker:
                job._worker.join(10)
                if job._worker.is_alive() or job.cli_control.failed_cleanup.is_set():
                    raise ApiError(409, "JOB_BUSY", "需求任务仍在收尾，暂时无法回退")
            job.checkpoint = None
        result = self.checkpoints.restore(target.name, cid)
        result.update(run=load_run(self.runs_dir, target.name), resumable=not _finished(target))
        return result

    # ---------- 后台执行 ----------

    def _execute(self, job: Job) -> None:
        job.state = "running"
        job.waiting_type = ""
        job.waiting_message = ""
        job.error = None
        job.finished_at = None
        job.result = None
        job.live_progress.pop("waiting_type", None)
        job.live_progress.pop("waiting_message", None)
        job.wait_if_paused()

        def progress(message: str) -> None:
            job.log(message, self)

        def on_progress_event(event: dict[str, Any]) -> None:
            job.apply_progress_event(event, self)

        if job.flow == "spec":
            self._execute_spec(job, progress, on_progress_event)
            return

        agent = None
        if job.live or job.backend == "cli":
            try:
                agent = self._agent(job)
            except ContractError as error:
                self._fail(job, error.code, error.message, error.path, error.detail)
                return
        try:
            result = run(job.idea, constraints=job.constraints, out_dir=self.runs_dir,
                         target_dir=job.run_dir, answers=job.answers, max_rounds=job.max_rounds,
                         threshold=job.threshold, progress=progress, agent=agent,
                         on_progress_event=on_progress_event, wait_if_paused=job.wait_if_paused,
                         await_answers=job.await_answers, confirm_inputs=job.confirm_inputs,
                         on_checkpoint=job.milestone,
                         answer_gate=job.wait_for_answers,
                         on_run_dir=lambda path: self.attach_run(job, path.name, path))
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path, error.detail)
            return
        except Exception as error:  # noqa: BLE001 - 任何异常都要变成可读的失败信息
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return

        try:
            payload = _result_payload(result)
        except Exception as error:  # noqa: BLE001
            self._fail(job, "RESULT_ERROR", f"结果整理失败：{error}", "")
            return

        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("完成：文档已写入运行目录", self)
        job.finished_at = time.time()
        job.result = payload
        job.state = "done"
        job.persist()

    def _execute_spec(self, job: Job, progress: Any,
                      on_progress_event: Any = None) -> None:
        agent = None
        if job.live or job.backend == "cli":
            try:
                agent = self._agent(job)
            except ContractError as error:
                self._fail(job, error.code, error.message, error.path, error.detail)
                return
        try:
            raw = load_case(job.case) if job.case else job.idea
            result = run_spec(raw, job.constraints, out_dir=self.runs_dir,
                              target_dir=job.run_dir, case_name=job.case, progress=progress, agent=agent,
                              resume_artifacts=job.resume_artifacts, checkpoint=job.checkpoint,
                              cache_path=self._retry_cache(job), discuss_rounds=job.max_rounds,
                              confirm=job.confirmed_by,
                              discuss=True, answers=job.answers,
                              on_progress_event=on_progress_event, wait_if_paused=job.wait_if_paused,
                              await_answers=job.await_answers, confirm_inputs=job.confirm_inputs,
                              on_checkpoint=job.milestone,
                              answer_gate=job.wait_for_answers,
                              on_run_dir=lambda path: self.attach_run(job, path.name, path),
                              require_snapshot_confirmation=job.require_snapshot_confirmation)
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path, error.detail)
            return
        except Exception as error:  # noqa: BLE001
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return

        if self._settle_spec_waiting(job, result):
            return
        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("完成：规格与审查记录已写入运行目录", self)
        job.finished_at = time.time()
        job.result = result.payload
        job.state = "done"
        job.persist()

    def _settle_spec_waiting(self, job: Job, result: Any) -> bool:
        payload = getattr(result, "payload", None) or {}
        waiting_type = str(payload.get("waiting_type") or "").strip()
        if not waiting_type and payload.get("awaiting_human_input"):
            waiting_type = "change_preview"
        waiting = bool(
            (payload.get("awaiting_human_input") or payload.get("status") == "awaiting_human")
            and waiting_type in {"change_preview", "snapshot_confirmation"})
        if not waiting:
            return False
        self.attach_run(job, result.run_id, result.out_dir)
        job.run_dir = result.out_dir
        checkpoints = sorted(
            (result.out_dir / "discussion").glob("*/checkpoint.json"),
            key=lambda entry: entry.stat().st_mtime_ns, reverse=True)
        if checkpoints:
            job.checkpoint = checkpoints[0]
        elif (result.out_dir / "checkpoint.json").is_file():
            job.checkpoint = result.out_dir / "checkpoint.json"
        job.result = payload
        job.error = None
        job.waiting_type = waiting_type
        default_message = ("需求快照已生成，请确认后继续生成方案与规格。"
                           if waiting_type == "snapshot_confirmation"
                           else "修改预览已生成，请确认、补充或撤回。")
        job.waiting_message = str(payload.get("waiting_message") or default_message)
        job.pending_questions = []
        job.finished_at = None
        with self.lock:
            job.state = "awaiting_human"
            job.state_version += 1
            job.live_progress["active_roles"] = []
            job.live_progress["current_action"] = job.waiting_message
            job.live_progress["waiting_type"] = waiting_type
            job.live_progress["waiting_message"] = job.waiting_message
        job.persist()
        job.log(f"等待人工确认：{job.waiting_message}", self)
        return True

    @staticmethod
    def _agent(job: Job):
        if job.backend == "cli":
            from .cli_agent import CLIAgent
            if not job.cli_profiles:
                raise ContractError("CLI_NOT_CONFIGURED", "CLI 配置未加载", "backend")
            agent = CLIAgent(job.cli_profiles, job.cli_control)
            if job.run_dir is not None:
                agent.bind_run(job.run_dir)
            return agent
        config = job.llm or {}
        return LLMAgent(**config)

    def _fail(self, job: Job, code: str, message: str, path: str,
              detail: Any = None) -> None:
        if job._cancelled:
            raise _JobCancelled
        job.log(f"失败：{code} {message}", self)
        checkpoint = job.run_dir / "checkpoint.json" if job.run_dir else None
        if job.flow == "spec" and job.run_dir:
            latest = max((job.run_dir / "discussion").glob("*/checkpoint.json"),
                         key=lambda entry: entry.stat().st_mtime_ns, default=None)
            if latest and (path == "discussion" or not latest.with_name("run.json").exists()
                           or (job.run_dir / "snapshot.json").is_file()):
                checkpoint = latest
        job.checkpoint = checkpoint if checkpoint and checkpoint.is_file() else None
        details = self._failure_details(job, code, message, detail)
        job.error = {"code": code, "message": message, "path": path, **details}
        job.finished_at = time.time()
        job.state = "error"
        job.persist()

    @staticmethod
    def _failure_details(job: Job, code: str, message: str,
                         detail: Any = None) -> dict[str, Any]:
        """给前端展示真实失败诊断：剩余问题、修复次数、停止原因与可恢复位置。"""
        error_detail = detail if isinstance(detail, dict) else {}
        classified = classify_stop(code, error_detail)
        flow_data: dict[str, Any] = {}
        if job.flow == "spec" and job.run_dir:
            try:
                candidate = read_json(job.run_dir / "flow.json")
                if isinstance(candidate, dict):
                    flow_data = candidate
            except (OSError, ValueError, TypeError):
                flow_data = {}
        recoverable_hint = bool(
            error_detail.get("recoverable")
            or (job.run_dir and any((job.run_dir / name).is_file() for name in (
                "race.json", "features_state.json", "features.json", "model_cache.json"))))
        details: dict[str, Any] = {
            "recoverable": bool(job.checkpoint is not None) or recoverable_hint,
            "failure_class": "",
            "stop_reason": "",
            "stop_status": "",
            "next_action": "",
            "failed_stage": "",
            "valid_upstream": [],
            "design_repair_tasks": [],
            "failed_groups": [],
            "current_action": "",
            "remaining_issues": [],
            "repair_count": 0,
            "elapsed_ms": round(((time.time() - job.started_at) * 1000)),
            "offline_template": job.backend == "mock",
            "recovery_task": "",
            "recovery_reason": "",
            "recovery_executed": None,
            "recovery_blocked_reason": "",
            "failed_stage": "",
            "revision_candidates": [],
            "budget_exhausted": False,
            "retry_allowed": False,
        }
        details["failure_class"] = classified["failure_class"]
        details["stop_reason"] = classified["stop_reason"]
        details["stop_status"] = classified["stop_status"]
        details["next_action"] = classified["next_action"]
        details["failed_stage"] = str(error_detail.get("stage") or "")
        details["design_repair_tasks"] = [
            row for row in (error_detail.get("design_repair_tasks") or []) if isinstance(row, dict)
        ]
        details["failed_groups"] = [
            row for row in (error_detail.get("failed_groups") or []) if isinstance(row, dict)
        ]
        if flow_data:
            flow_error = flow_data.get("error") if isinstance(flow_data.get("error"), dict) else {}
            previous = {
                "stop_status": str(flow_data.get("stop_status") or flow_data.get("stop_reason") or ""),
                "stop_reason": str(flow_data.get("stop_reason") or ""),
                "failure_class": str(flow_data.get("failure_class") or ""),
                "failed_stage": str(flow_data.get("failed_stage") or ""),
                "code": str(flow_error.get("code") or ""),
                "message": str(flow_error.get("message") or ""),
                "next_action": str(flow_data.get("next_action") or ""),
                "design_repair_tasks": deepcopy(flow_data.get("design_repair_tasks") or []),
                "failed_groups": deepcopy(flow_data.get("failed_groups") or []),
                "valid_upstream": deepcopy(flow_data.get("valid_upstream") or []),
            }
            same_as_current = (
                previous["code"] == code
                and previous["stop_status"] == classified["stop_status"])
            if any(previous.values()) and not same_as_current:
                details["previous_failure"] = previous
            elif previous.get("valid_upstream"):
                details["valid_upstream"] = previous["valid_upstream"]
        if code in {"REQUIREMENT_GATE_FAILED", "TECHNICAL_ERROR"}:
            details["failure_class"] = classified["failure_class"]
        if job.checkpoint is not None:
            try:
                data = read_json(job.checkpoint)
                baseline = ((data.get("board") or {}).get("baseline")
                            if isinstance(data, dict) else None)
                if isinstance(baseline, dict):
                    issues = [row for row in baseline.get("issues") or []
                              if isinstance(row, dict)]
                    open_issues = [row for row in issues
                                   if row.get("status") in {"open", "pending_verification"}]
                    details["remaining_issues"] = [{
                        "id": row.get("id"), "requirement_id": row.get("requirement_id"),
                        "field": row.get("field"), "text": row.get("text"),
                        "status": row.get("status"),
                        "fix_attempts": int(row.get("fix_attempts") or 0),
                    } for row in open_issues[:8]]
                    details["repair_count"] = sum(
                        int(row.get("fix_attempts") or 0) for row in issues)
                    baseline_stop = str(baseline.get("stop_reason") or "")
                    if baseline_stop and classified["failure_class"] in {
                            "verification_failed", "internal_error"}:
                        details["stop_reason"] = baseline_stop
                        details["current_action"] = baseline_stop
                    elif not details["stop_reason"]:
                        details["stop_reason"] = baseline_stop or details["stop_reason"]
                    details["baseline_version"] = baseline.get("version")
                    budget = baseline.get("budget") or {}
                    details["budget_exhausted"] = bool(
                        budget.get("exhausted")
                        or str(baseline.get("stop_reason") or "") == "budget_exhausted")
                    recovery_info = budget.get("recovery") if isinstance(budget.get("recovery"), dict) else {}
                    details["recovery_task"] = str(recovery_info.get("recovery_task") or "")
                    details["recovery_reason"] = str(recovery_info.get("recovery_reason") or "")
                    details["recovery_executed"] = recovery_info.get("executed")
                    details["recovery_blocked_reason"] = str(recovery_info.get("blocked_reason") or "")
                    details["failed_stage"] = str(budget.get("failed_stage") or "")
                    details["revision_candidates"] = [
                        {"issue_ids": row.get("issue_ids"), "status": row.get("status"),
                         "validation": row.get("validation")}
                        for row in (budget.get("revision_candidates") or [])
                        if isinstance(row, dict)]
                    details["total_calls"] = int(budget.get("total_calls") or 0)
                    details["attempt"] = int(budget.get("attempt") or 1)
                    details["cumulative_active_seconds"] = float(
                        budget.get("cumulative_active_seconds") or 0.0)
                    details["attempt_started_at"] = budget.get("attempt_started_at")
                    details["active_seconds"] = (
                        details["cumulative_active_seconds"]
                        + (max(0.0, time.time() - float(details["attempt_started_at"]))
                           if details.get("attempt_started_at") else 0.0))
                    gate = baseline.get("gate") or {}
                    classes = list((gate.get("failure_classes") or {}).values())
                    if classes and classified["failure_class"] in {
                            "verification_failed", "internal_error"}:
                        details["failure_class"] = classes[0]
                    conflicts = []
                    for row in open_issues:
                        if row.get("kind") in {"constraint", "behavior_conflict"}:
                            conflicts.append({
                                "id": row.get("id"),
                                "kind": row.get("kind"),
                                "text": row.get("text"),
                                "left": row.get("left_text") or row.get("candidate_text") or "",
                                "right": row.get("right_text") or "",
                                "constraint": row.get("constraint") or "",
                                "evidence": row.get("evidence") or "",
                            })
                    details["conflicts"] = conflicts
                    if details["stop_reason"]:
                        details["current_action"] = {
                            "patch_rejected": "补丁被校验拒绝，尚未实际修改",
                            "verification_failed": "复核未通过，等待定向修复",
                            "no_progress": "本轮没有有效进展，已暂停",
                            "budget_exhausted": "预算已耗尽",
                            "round_limit": "达到配置的轮次上限",
                            "review_defects_pending": "审查发现新缺陷，待修订",
                            "review_failed_pending": "审查发现新缺陷，待修订",
                            "internal_error": "内部检查或接线异常",
                            "external_blocked": "外部条件未落实",
                            "provider_error": "模型/认证/余额故障",
                            "environment_blocked": "运行环境不可用",
                            "initial_draft_invalid": "需求初稿无效",
                            "missing_required_role": "必需角色恢复耗尽，已保存阻塞",
                            "verification_output_blocked": "复核输出无效，保留待复核阻塞",
                            "protocol_recovery_failed": "协议恢复失败，保留阻塞",
                            "patch_rejected": "补丁被拒绝，尚未修改需求稿",
                            "no_progress": "本轮没有有效进展",
                        }.get(details["stop_reason"], details["stop_reason"])
                    if details["stop_reason"] == "patch_rejected":
                        active_ids = {row.get("id") for row in open_issues}
                        rejection = next((row for attempt in reversed(budget.get("revision_rejections") or [])
                                          for row in reversed(attempt.get("rejected") or [])
                                          if row.get("issue_id") in active_ids
                                          and row.get("baseline_version") == baseline.get("version")
                                          and row.get("reason")), None)
                        if rejection:
                            details["current_action"] += (
                                f"（{rejection['issue_id']} {str(rejection['reason'])[:200]}）")
            except (OSError, ValueError, TypeError):
                pass
        if not details["stop_reason"]:
            details["stop_reason"] = details["failure_class"] or code
        if not details["stop_status"]:
            details["stop_status"] = details["failure_class"] or classified["stop_status"]
        if (classified["failure_class"] not in {"verification_failed", "internal_error"}
                and details["failure_class"] == classified["failure_class"]):
            details["current_action"] = classified.get("next_action") or message[:160]
        if not details["current_action"]:
            details["current_action"] = details.get("next_action") or message[:160]
        if job.backend == "mock":
            details["offline_template"] = True
        details["retry_allowed"] = bool(
            details.get("recoverable") and not details.get("budget_exhausted")
            and details.get("failure_class") not in {"provider_error", "export_corrupt"})
        return details

    def retry(self, job: Job, *, expected_state_version: int | None = None,
              expected_baseline_version: int | None = None,
              expected_baseline_hash: str | None = None) -> None:
        """优先从最终门恢复；拒绝过期页面操作和同一任务并发恢复。"""
        with self.lock:
            if job._cancelled or job.state != "error":
                raise ContractError("NOT_FAILED", "该任务当前不在可重试状态", "job_id")
            if expected_state_version is not None:
                if type(expected_state_version) is not int:
                    raise ContractError("INVALID_FIELD", "expected_state_version 必须是整数",
                                        "expected_state_version")
                if expected_state_version != job.state_version:
                    raise ContractError("STALE_STATE", "页面状态已过期，请刷新后再重试", "job_id")
            if expected_baseline_version is not None or expected_baseline_hash:
                baseline_info = self._checkpoint_baseline(job)
                if not baseline_info:
                    raise ContractError("NO_CHECKPOINT", "没有可核对版本的检查点", "job_id")
                if expected_baseline_version is not None and int(
                        baseline_info.get("version") or 0) != int(expected_baseline_version):
                    raise ContractError("STALE_CHECKPOINT", "检查点版本已变化，请刷新后再试",
                                        "job_id")
                if expected_baseline_hash and str(baseline_info.get("hash") or "") != str(
                        expected_baseline_hash):
                    raise ContractError("STALE_CHECKPOINT", "检查点内容已变化，请刷新后再试",
                                        "job_id")
            recoverable = (job.checkpoint is not None
                           or (job.flow == "spec" and self._retry_cache(job) is not None))
            if not recoverable:
                raise ContractError("NO_CHECKPOINT", "该任务没有可恢复的检查点或模型输出缓存", "job_id")
            if job.checkpoint is not None and Path(job.checkpoint).is_file():
                try:
                    checkpoint_data = read_json(Path(job.checkpoint))
                    baseline = ((checkpoint_data.get("board") or {}).get("baseline")
                                if isinstance(checkpoint_data, dict) else None)
                    if isinstance(baseline, dict):
                        budget = baseline.get("budget") or {}
                        if budget.get("exhausted") or str(baseline.get("stop_reason") or "") == "budget_exhausted":
                            raise ContractError(
                                "BUDGET_EXHAUSTED",
                                "当前累计预算已耗尽，不能普通重试；需先显式追加预算，再执行恢复任务",
                                "job_id")
                except ContractError:
                    raise
                except (OSError, ValueError, TypeError):
                    pass
            job.state = "running"
            job.error = None
            job.finished_at = None
            job.waiting_type = ""
            job.waiting_message = ""
            job.result = None
            if job.flow == "spec":
                job.resume_artifacts = True
            job.live_progress.pop("waiting_type", None)
            job.live_progress.pop("waiting_message", None)
            job.state_version += 1
        self._start(job, self._retry_execute)

    @staticmethod
    def _checkpoint_baseline(job: Job) -> dict[str, Any] | None:
        path = job.checkpoint
        if path is None or not Path(path).is_file():
            return None
        try:
            data = read_json(Path(path))
        except (OSError, ValueError):
            return None
        baseline = ((data.get("board") or {}).get("baseline")
                    if isinstance(data, dict) else None)
        if isinstance(baseline, dict):
            return {"version": baseline.get("version"), "hash": baseline.get("hash")}
        return None

    @staticmethod
    def _retry_cache(job: Job) -> Path | None:
        if job.run_dir is None:
            return None
        path = job.run_dir / "model_cache.json"
        return path if path.is_file() else None

    def _retry_execute(self, job: Job) -> None:
        agent = None
        if job.live or job.backend == "cli":
            try:
                agent = self._agent(job)
            except ContractError as error:
                self._fail(job, error.code, error.message, error.path, error.detail)
                return
        if job.flow == "spec":
            self._retry_spec(job, agent)
            return
        try:
            result = resume_final_gate(job.checkpoint, agent=agent, answers=job.answers,
                                       await_answers=job.await_answers,
                                       on_checkpoint=job.milestone,
                                       answer_gate=job.wait_for_answers if job.confirm_inputs else None,
                                       progress=lambda message: job.log(message, self),
                                       on_progress_event=lambda event: job.apply_progress_event(event, self),
                                       max_rounds=job.max_rounds)
            payload = _result_payload(result)
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path, error.detail)
            return
        except Exception as error:  # noqa: BLE001
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return
        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("恢复完成：文档已写入运行目录", self)
        job.finished_at = time.time()
        job.result = payload
        job.state = "done"
        job.persist()

    def _retry_spec(self, job: Job, agent: Any) -> None:
        """在原规格目录继续，检查点和账本分别位于讨论子目录和规格根目录。"""
        cache = self._retry_cache(job)
        try:
            raw = load_case(job.case) if job.case else job.idea
            result = run_spec(raw, job.constraints, out_dir=self.runs_dir,
                              case_name=job.case, progress=lambda message: job.log(message, self),
                              agent=agent, confirm=job.confirmed_by, discuss=True, answers=job.answers,
                              await_answers=job.await_answers, confirm_inputs=job.confirm_inputs,
                              require_snapshot_confirmation=job.require_snapshot_confirmation,
                              resume_artifacts=True,
                              on_checkpoint=job.milestone,
                              answer_gate=job.wait_for_answers,
                              on_run_dir=lambda path: self.attach_run(job, path.name, path),
                              on_progress_event=lambda event: job.apply_progress_event(event, self),
                              wait_if_paused=job.wait_if_paused,
                              target_dir=job.run_dir, cache_path=cache, checkpoint=job.checkpoint)
            payload = result.payload
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path, error.detail)
            return
        except Exception as error:  # noqa: BLE001
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return
        if self._settle_spec_waiting(job, result):
            return
        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("恢复完成：规格与审查记录已写入运行目录", self)
        job.finished_at = time.time()
        job.result = payload
        job.state = "done"
        job.persist()



class _BoardView:
    """只给 option_support 用的轻量视图：从 blackboard.json 的字典还原所需字段。"""

    def __init__(self, data: dict[str, Any]) -> None:
        self.options = list(data.get("options") or [])
        self.stances = dict(data.get("stances") or {})


def _consensus_matrix(board: dict[str, Any], support: list[dict[str, Any]]) -> dict[str, Any]:
    """角色 × 方案的立场矩阵；缺失理由/条件保留为空字符串。"""
    options = [{"id": row["id"], "key": row.get("key", ""), "name": row.get("name", "")}
               for row in board.get("options", [])]
    role_ids = list(board.get("stances", {}))
    cells = []
    for role_id in role_ids:
        for option in board.get("options", []):
            reason = (option.get("stance_reasons") or {}).get(role_id) or {}
            cells.append({
                "role": role_id,
                "role_name": ALL_ROLES[role_id].name if role_id in ALL_ROLES else role_id,
                "option": option["id"],
                "option_key": option.get("key", ""),
                "stance": reason.get("stance")
                or (board.get("stances", {}).get(role_id) or {}).get(option["id"], "unreviewed"),
                "reason": reason.get("reason", ""),
                "condition": reason.get("condition", ""),
            })
    return {
        "options": options,
        "roles": [{"id": role_id,
                   "name": ALL_ROLES[role_id].name if role_id in ALL_ROLES else role_id}
                  for role_id in role_ids],
        "cells": cells,
        "support": support,
    }


def _result_payload(result: Any) -> dict[str, Any]:
    markdown = result.proposal_path.read_text(encoding="utf-8")
    board = result.board.snapshot()
    meta_path = result.out_dir / "run.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    counts = result.report["counts"]

    options = []
    for option in board["options"]:
        reasons = option.get("stance_reasons", {})
        tally = Counter(item["stance"] for item in reasons.values())
        options.append({
            **{key: option[key] for key in ("id", "key", "name", "scope", "cost_days",
                                            "risk", "tradeoffs", "based_on")},
            "stances": {ALL_ROLES[role].name if role in ALL_ROLES else role: item["stance"]
                        for role, item in reasons.items()},
            "tally": {STANCE_LABEL[state]: tally.get(state, 0) for state in STANCE_LABEL},
        })

    objections = []
    for row in board["objections"]:
        response = row.get("response") or {}
        objections.append({
            "id": row["id"],
            "role": row["role"],
            "role_name": ALL_ROLES[row["role"]].name if row["role"] in ALL_ROLES else row["role"],
            "target": row["target"],
            "text": row["text"],
            "consequence": row.get("consequence", ""),
            "severity": row["severity"],
            "severity_label": SEVERITY_LABEL[row["severity"]],
            "status": row["status"],
            "status_label": OUTCOME_LABEL.get(row.get("outcome", ""), STATUS_LABEL[row["status"]]),
            "divergence": DIVERGENCE_LABEL.get(board["divergence"].get(row["id"], ""), ""),
            "resolution": row.get("resolution", ""),
            "response": {"position": response.get("position", ""),
                         "argument": response.get("argument", ""),
                         "by": response.get("role", "")},
        })

    questions = [{"id": row["id"], "text": row["text"], "blocking": row["blocking"],
                  "resolution": row["resolution"], "owner": row["owner"]}
                 for row in board["open_questions"]]

    return {
        "run_id": result.run_id,
        "created_at": meta.get("created_at", ""),
        "agent": meta.get("agent", ""),
        "idea": board["idea"],
        "constraints": board["constraints"],
        "markdown": markdown,
        "html": render_markdown(markdown),
        "counts": counts,
        "support": max((row["ratio"] for row in result.report["support"]), default=0.0),
        "option_support": result.report["support"],
        "consensus": {"state": board["consensus"]["state"],
                      "label": CONSENSUS_LABEL[board["consensus"]["state"]],
                      "reason": board["consensus"]["reason"]},
        "termination": result.report["termination"],
        "options": options,
        "consensus_matrix": _consensus_matrix(board, result.report["support"]),
        "decisions": board["decisions"],
        "objections": objections,
        "questions": questions,
        "warnings": result.report.get("warnings", []),
        "assumptions": board["assumptions"],
        "work_packages": board["work_packages"],
        "non_goals": board["non_goals"],
        "status": result.report.get("status"),
        "gate": result.report.get("gate"),
        "baseline": result.report.get("baseline"),
        "roles": [{"id": role.id, "name": role.name} for role in DISCUSSION_ROLES],
    }


# ---------------------------------------------------------------- 请求解析


def _clean_text(value: Any, *, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "INVALID_FIELD", f"{field} 必须是字符串")
    text = value.strip()
    if len(text) > limit:
        raise ApiError(400, "TOO_LONG", f"{field} 超过 {limit} 字")
    return text



def _llm_options(payload: dict[str, Any]) -> dict[str, str]:
    """只接受调用方显式提供的三项配置；不落盘、不回显。"""
    raw = payload.get("llm")
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise ApiError(400, "INVALID_FIELD", "llm 必须是对象")
    allowed = ("base_url", "api_key", "model")
    options: dict[str, str] = {}
    for key in allowed:
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ApiError(400, "INVALID_FIELD", f"llm.{key} 必须是字符串")
        value = value.strip()
        if len(value) > 500:
            raise ApiError(400, "INVALID_FIELD", f"llm.{key} 过长")
        if value:
            options[key] = value
    if options.get("base_url") and not options.get("api_key") and options["base_url"].rstrip("/") != os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/"):
        raise ApiError(400, "INVALID_FIELD", "更换模型服务地址需提供对应的 Key")
    return options


def _parse_generate(payload: Any, runtime=None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApiError(400, "INVALID_BODY", "请求体必须是 JSON 对象")

    backend = str(payload.get("backend") or ("api" if payload.get("live") else "api"))
    if backend not in ("api", "cli", "mock"):
        raise ApiError(400, "INVALID_BACKEND", "backend 只支持 api、cli 或 mock")
    live = bool(payload.get("live"))
    cli_profiles = None
    if backend == "cli":
        overrides = payload.get("cli_roles", {})
        if not isinstance(overrides, dict):
            raise ApiError(400, "INVALID_FIELD", "cli_roles 必须是对象")
        try:
            cli_profiles = cli_settings(overrides, probe=False)[0]
        except ContractError as error:
            raise ApiError(400, error.code, error.message) from error
    await_answers = payload.get("await_answers") is True
    try:
        answer_timeout = float(payload.get("answer_timeout", 0) or 0)
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_FIELD", "answer_timeout 必须是秒数") from None
    if answer_timeout < 0 or answer_timeout > 86400:
        raise ApiError(400, "INVALID_FIELD", "answer_timeout 应在 0—86400 秒之间")
    llm_config = _llm_options(payload)
    if live and backend != "cli":
        if runtime is not None and not payload.get("llm"):
            if not runtime["default"]:
                raise ApiError(400, "LLM_NOT_CONFIGURED", "请先分配需求模块的默认模型")
            llm_config = dict(runtime["default"], role_configs=runtime["roles"])
        if not (llm_config.get("api_key")
                or os.getenv("AI_API_KEY") or os.getenv("DASHSCOPE_API_KEY")):
            raise ApiError(400, "LLM_NOT_CONFIGURED",
                           "未提供 API Key，且服务端未配置 AI_API_KEY，无法使用真实模型")

    flow = payload.get("flow", "proposal")
    if flow not in ("proposal", "spec"):
        raise ApiError(400, "INVALID_FLOW", "flow 只支持 proposal 或 spec")

    case = payload.get("case") or None
    if case is not None and case not in CASE_NAMES:
        raise ApiError(400, "INVALID_CASE", "未知的案例名")

    idea = _clean_text(payload.get("idea", ""), field="想法", limit=MAX_IDEA)
    if not idea and not case:
        raise ApiError(400, "EMPTY_IDEA", "请先写下一句想法")

    raw_constraints = payload.get("constraints", [])
    if isinstance(raw_constraints, str):
        raw_constraints = raw_constraints.splitlines()
    if not isinstance(raw_constraints, list):
        raise ApiError(400, "INVALID_FIELD", "constraints 必须是字符串数组")

    constraints: list[str] = []
    for item in raw_constraints:
        text = _clean_text(item, field="约束", limit=MAX_CONSTRAINT_LEN)
        if text and text not in constraints:
            constraints.append(text)
    if len(constraints) > MAX_CONSTRAINTS:
        raise ApiError(400, "TOO_MANY_CONSTRAINTS", f"约束最多 {MAX_CONSTRAINTS} 条")

    raw_answers = payload.get("answers", {}) or {}
    if not isinstance(raw_answers, dict):
        raise ApiError(400, "INVALID_FIELD", "answers 必须是对象")
    answers: dict[str, str] = {}
    for key, value in raw_answers.items():
        if not QID.match(str(key)):
            raise ApiError(400, "INVALID_FIELD", f"澄清问题编号格式应为 Q-001，收到 {key}")
        text = _clean_text(value, field=f"答复 {key}", limit=300)
        if text:
            answers[str(key)] = text
    if len(answers) > 20:
        raise ApiError(400, "TOO_MANY_ANSWERS", "答复最多 20 条")

    try:
        max_rounds = int(payload.get("max_rounds", 6))
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_FIELD", "讨论轮次必须是整数") from None
    if not 1 <= max_rounds <= 8:
        raise ApiError(400, "INVALID_FIELD", "讨论轮次应在 1—8 之间")

    try:
        threshold = float(payload.get("threshold", 0.7))
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_FIELD", "共识阈值必须是数字") from None
    if not 0.3 <= threshold <= 1.0:
        raise ApiError(400, "INVALID_FIELD", "共识阈值应在 0.3—1.0 之间")

    require_snapshot_confirmation = bool(
        payload.get("require_snapshot_confirmation")
        if payload.get("require_snapshot_confirmation") is not None
        else payload.get("pause_after_snapshot"))
    raw_confirmer = payload.get("confirmed_by")
    confirmed_by = (_clean_text(raw_confirmer, field="确认人", limit=80) or None
                    if raw_confirmer is not None else None)
    # 需求基线通过质量门禁后可自动发布，不再强制要求人工确认人；提供时仅作为附加确认记录。
    return {"idea": idea or case or "", "constraints": constraints, "answers": answers,
            "max_rounds": max_rounds, "threshold": round(threshold, 2),
            "flow": flow, "case": case, "confirmed_by": confirmed_by,
            "live": live, "backend": backend,
            "cli_profiles": cli_profiles,
            "await_answers": await_answers, "answer_timeout": answer_timeout,
            "confirm_inputs": await_answers and payload.get("confirm_inputs", "run_id" in payload) is True,
            "require_snapshot_confirmation": require_snapshot_confirmation,
            "llm": llm_config}


# ---------------------------------------------------------------- HTTP 层



def _safe_run_dir(base: Path, run_id: str) -> Path | None:
    if not run_id or run_id.startswith(".") or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        return None
    target = (base / run_id).resolve()
    if target.parent != base.resolve() or not target.is_dir():
        return None
    return target


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def scan_runs(base: Path, *, limit: int = 60) -> list[dict[str, Any]]:
    """列出运行目录，供控制台侧栏使用。"""
    rows: list[dict[str, Any]] = []
    for folder in sorted(base.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        spec_data = _read_json(folder / "spec.json")
        spec = spec_data or {}
        snapshot = _read_json(folder / "snapshot.json") or {}
        features = _read_json(folder / "features.json") or {}
        proposal = folder / "proposal.md"
        if not (spec_data or snapshot or proposal.exists()):
            continue
        idea = ((snapshot.get("source") or {}).get("raw_text")
                or snapshot.get("raw_text") or "").strip().splitlines()
        rows.append({
            "id": folder.name,
            "flow": "spec" if spec_data else "proposal",
            "idea": (idea[0][:80] if idea else folder.name),
            "status": spec.get("status") or ("done" if proposal.exists() else "unknown"),
            "version": spec.get("version"),
            "features": len(features.get("features") or []),
            "modules": len(spec.get("modules") or []),
            "updated": datetime.fromtimestamp(folder.stat().st_mtime, timezone.utc).isoformat(),
        })
        if len(rows) >= limit:
            break
    return rows


_HISTORY_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
    "discussion", "saves", "attempts", "evidence", "files", "workspace", "archive",
}
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _is_history_run_dir(folder: Path) -> bool:
    if not folder.is_dir() or folder.name.startswith("."):
        return False
    try:
        names = {child.name for child in folder.iterdir() if child.is_file()}
    except OSError:
        return False
    if names & {"app_manifest.json", "scaffold_contract.json", "plan.json"}:
        return False
    if not names & {"spec.json", "snapshot.json", "proposal.md", "flow.json"}:
        return False
    return bool(names & {"proposal.md", "snapshot.json", "flow.json", "baseline.json"}) or (
        folder / "discussion").is_dir()


def local_history_roots(base: Path, *, repo_root: str | Path | None = None) -> list[Path]:
    """Collect the current runs_dir plus local requirement run stores under the repo."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            resolved = Path(path).resolve()
        except OSError:
            return
        if resolved in seen or not resolved.is_dir():
            return
        seen.add(resolved)
        roots.append(resolved)

    add(base)
    repo = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT
    add(repo / "modules" / "requirements" / "runs")
    output = repo / "output"
    if output.is_dir():
        for dirpath, dirnames, _filenames in os.walk(output):
            current = Path(dirpath)
            try:
                depth = len(current.relative_to(output).parts)
            except ValueError:
                continue
            if depth > 3:
                dirnames[:] = []
                continue
            dirnames[:] = [
                name for name in dirnames
                if not name.startswith(".") and name not in _HISTORY_SKIP_DIRS
            ]
            try:
                runs = [child for child in current.iterdir()
                        if child.is_dir() and _is_history_run_dir(child)]
            except OSError:
                continue
            if runs:
                add(current)
                run_names = {child.name for child in runs}
                dirnames[:] = [name for name in dirnames if name not in run_names]
    return roots


def scan_local_runs(base: Path, *, limit: int = 500,
                    repo_root: str | Path | None = None,
                    roots: list[Path] | None = None) -> list[dict[str, Any]]:
    """List runs from the current store and all local historical stores, newest first."""
    root_list = roots if roots is not None else local_history_roots(base, repo_root=repo_root)
    repo = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in root_list:
        try:
            scanned = scan_runs(root, limit=limit)
        except OSError:
            continue
        for row in scanned:
            run_id = str(row.get("id") or "")
            if not run_id or run_id in seen:
                continue
            seen.add(run_id)
            item = dict(row)
            try:
                item["root"] = root.resolve().relative_to(repo).as_posix()
            except (OSError, ValueError):
                item["root"] = str(root)
            rows.append(item)
    rows.sort(key=lambda row: str(row.get("updated") or ""), reverse=True)
    return rows[:limit]


def resolve_history_run(base: Path, run_id: str, *,
                        repo_root: str | Path | None = None) -> Path | None:
    """Find a run directory in the current store or any local historical store."""
    direct = _safe_run_dir(base, run_id)
    if direct is not None:
        return direct
    if not run_id or run_id.startswith(".") or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        return None
    base_resolved = base.resolve()
    for root in local_history_roots(base, repo_root=repo_root):
        if root == base_resolved:
            continue
        target = _safe_run_dir(root, run_id)
        if target is not None:
            return target
    return None


def _human_inputs_for_run(folder: Path) -> list[dict[str, Any]]:
    path = Path(folder) / "change_requests.json"
    if not path.is_file():
        return []
    try:
        data = _read_json(path)
    except (OSError, ValueError, TypeError):
        return []
    rows = data.get("requests") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    clean = [row for row in rows if isinstance(row, dict)]
    return sorted(clean, key=lambda row: (int(row.get("sequence") or 0),
                                          str(row.get("created_at") or "")))


def _discussion_view(board: dict[str, Any] | None, events: list[dict[str, Any]],
                     human_inputs: list[dict[str, Any]] | None = None
                     ) -> dict[str, Any] | None:
    """把黑板与讨论事件折成前端要的 discussion 结构（历史运行也能回看讨论）。"""
    if not board:
        return None
    from .roles import DISCUSSION_ROLES
    from .specflow import DISCUSSION_STAGES

    seen = {row.get("stage") for row in events if row.get("stage")}
    baseline_obj = board.get("baseline") if isinstance(board.get("baseline"), dict) else {}
    published = bool(
        baseline_obj.get("status") == "published" or baseline_obj.get("published_at")
        or (board.get("consensus") or {}).get("state") == "consensus")

    def stage_done(key: str) -> bool:
        if published or key in seen:
            return True
        if key == "baseline":
            return bool(baseline_obj)
        if key == "critique":
            return bool(board.get("reviews"))
        if key == "respond":
            return bool(baseline_obj or board.get("issues"))
        return False

    claims = list(board.get("claims") or [])
    objections = list(board.get("objections") or [])
    roles = []
    for role in DISCUSSION_ROLES:
        mine = [row for row in claims if row.get("role") == role.id]
        against = [row for row in objections if row.get("role") == role.id]
        roles.append({
            "id": role.id, "name": role.name, "focus": role.focus,
            "claims": len(mine), "objections": len(against),
            "stances": len((board.get("stances") or {}).get(role.id, {})),
            "participated": bool(mine),
        })
    return {
        "stage": board.get("stage"),
        "round": board.get("round"),
        "stages": [{"key": key, "label": label, "done": stage_done(key)}
                   for key, label in DISCUSSION_STAGES],
        "roles": roles,
        "claims": claims,
        "assumptions": list(board.get("assumptions") or []),
        "objections": objections,
        "responses": list(board.get("responses") or []),
        "options": list(board.get("options") or []),
        "stances": board.get("stances") or {},
        "decisions": list(board.get("decisions") or []),
        "open_questions": list(board.get("open_questions") or []),
        "reviews": list(board.get("reviews") or baseline_obj.get("reviews") or []),
        "issues": list(baseline_obj.get("issues") or []),
        "revisions": list(baseline_obj.get("revisions") or []),
        "events": list(events or []),
        "human_inputs": list(human_inputs or []),
        "divergence": board.get("divergence") or {},
        "termination": board.get("termination"),
        "consensus": board.get("consensus") or {},
        "baseline": board.get("baseline"),
    }


def _document_artifact(folder: Path, artifact: str) -> Path | None:
    names = [f"{artifact}.md"]
    if artifact == "prd" and not (folder / "prd.md").is_file():
        spec = _read_json(folder / "spec.json") or {}
        version = (spec.get("snapshot_ref") or {}).get("version")
        if isinstance(version, int):
            names.append(f"prd.v{version}.md")
    for name in names:
        path = (folder / name).resolve()
        if path.parent == folder.resolve() and path.is_file():
            return path
    return None


def _spec_markdown(folder: Path) -> str:
    candidates: list[str] = []
    bundle = _read_json(folder / "spec.bundle.json")
    if isinstance(bundle, dict):
        artifacts = bundle.get("artifacts") if isinstance(bundle.get("artifacts"), dict) else {}
        name = artifacts.get("markdown")
        if isinstance(name, str) and name:
            candidates.append(name)
    candidates.append("spec.md")
    spec = _read_json(folder / "spec.json") or {}
    version = spec.get("version") if isinstance(spec, dict) else None
    if isinstance(version, int):
        candidates.append(f"spec.v{version}.md")
    for name in candidates:
        path = (folder / name).resolve()
        if path.parent == folder.resolve() and path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                return ""
    return ""


def _restore_tradeoffs(snapshot: Any, drafts: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    groups = {row["group"]: row for row in drafts if row.get("group") in ("A", "B")}
    if len(groups) != 2:
        return None
    try:
        source = Snapshot.from_json(snapshot)
        plans = {group: Draft.from_json(row) for group, row in groups.items()}
        return build_tradeoffs(source, plans)
    except (ContractError, LookupError, TypeError, ValueError, AttributeError, OverflowError):
        # Legacy or incomplete artifacts must not prevent loading the rest of the run.
        return None


def _live_run_payload(folder: Path) -> dict[str, Any] | None:
    """运行中的入口 1 任务：快照/功能清单/草案等产物一落盘就提供给前端显示。"""
    folder = Path(folder)
    if not folder.is_dir():
        return None
    snapshot = _read_json(folder / "snapshot.json")
    features = _read_json(folder / "features.json")
    drafts: list[dict[str, Any]] = []
    draft_dir = folder / "drafts"
    if draft_dir.is_dir():
        for path in sorted(draft_dir.glob("*.json")):
            row = _read_json(path)
            if isinstance(row, dict):
                drafts.append(row)
    reviews = _read_json(folder / "review.json") or {}
    spec = _read_json(folder / "spec.json")
    audit = _read_json(folder / "audit.json")
    if not any((snapshot, features, drafts, reviews, spec)):
        return None
    files: dict[str, str] = {}
    for key in ("prd", "proposal"):
        try:
            path = _document_artifact(folder, key)
        except Exception:
            path = None
        if path is not None:
            files[key] = path.name
    return {
        "run_id": folder.name,
        "live": True,
        "snapshot": snapshot,
        "features": features,
        "drafts": drafts,
        "reviews": reviews,
        "spec": spec,
        "audit": audit,
        "files": files,
    }


def load_run(base: Path, run_id: str) -> dict[str, Any] | None:
    """把一个运行目录聚合成控制台需要的单份 payload。"""
    folder = _safe_run_dir(base, run_id)
    if folder is None:
        return None
    board = features = spec = events = None
    discussion_dir = None
    for candidate in sorted(folder.glob("discussion/*"),
                            key=lambda path: ((path / "run.json").exists(), path.stat().st_mtime_ns),
                            reverse=True):
        if candidate.is_dir() and (candidate / "blackboard.json").is_file():
            discussion_dir = candidate
            break
    if discussion_dir is not None:
        board = _read_json(discussion_dir / "blackboard.json")
        events = _read_events(discussion_dir / "events.jsonl")
    spec = _read_json(folder / "spec.json")
    features = _read_json(folder / "features.json")
    snapshot = _read_json(folder / "snapshot.json")
    drafts = []
    draft_dir = folder / "drafts"
    if draft_dir.is_dir():
        for path in sorted(draft_dir.glob("*.json")):
            row = _read_json(path)
            if isinstance(row, dict):
                drafts.append(row)
    reviews = _read_json(folder / "review.json") or {}
    discussion = _discussion_view(board, events or [], _human_inputs_for_run(folder)) or {}
    history = {"snapshot": [], "spec": []}
    for name, key, pattern in (("snapshot", "snapshot", "snapshot.v*.json"),
                               ("spec", "spec", "spec.v*.json")):
        for path in folder.glob(pattern):
            match = re.search(r"\.v(\d+)\.json$", path.name)
            if match:
                history[key].append(int(match.group(1)))
        history[key].sort()
    flow = _read_json(folder / "flow.json") or {}
    audit = _read_json(folder / "audit.json")
    matrix = None
    if board:
        from .convergence import option_support

        matrix = _consensus_matrix(board, option_support(_BoardView(board)))
    return {
        "id": folder.name,
        "flow": flow,
        "files": {key: path.name for key in ("prd", "proposal")
                  if (path := _document_artifact(folder, key)) is not None},
        "markdown": _spec_markdown(folder),
        "snapshot": snapshot,
        "drafts": drafts,
        "tradeoffs": _restore_tradeoffs(snapshot, drafts),
        "reviews": reviews,
        "discussion": discussion,
        "history": history,
        "board": board,
        "consensus_matrix": matrix,
        "features": features,
        "spec": spec,
        "events": events or [],
        "audit": audit,
    }


def _finished(target):
    return ((target / "flow.json").is_file() and (target / "spec.json").is_file()
            or (target / "run.json").is_file() and (target / "proposal.md").is_file())


def _legacy_options(target, checkpoint):
    data = read_json(checkpoint) if checkpoint else {}
    total = requirement_replay.index(target)["total"]
    if total:
        frame = requirement_replay.frame(target, total - 1)["state"]
        data.update({key: frame[key] for key in ("idea", "constraints", "answered_questions") if key in frame})
    elif (target / "replay.jsonl").is_file():
        for event in _read_events(target / "replay.jsonl"):
            state = event.get("state", event)
            data.update({key: state[key] for key in ("idea", "constraints", "answered_questions") if key in state})
    snapshot = _read_json(target / "snapshot.json") or {}
    data.update(flow="spec", confirmed_by=snapshot.get("confirmed_by"), await_answers=True,
                live=data.get("agent_name", "mock") != "mock")
    return data


def _is_active_execution_job(job: Job) -> bool:
    if job._cancelled:
        return False
    if job.state in {"queued", "running"}:
        return True
    if job.state == "awaiting_human" and job.waiting_type not in {
            "change_preview", "snapshot_confirmation"}:
        return job._worker is None or job._worker.is_alive()
    return False


def _waiting_change_preview_job(store: JobStore, target: Path) -> Job | None:
    jobs = [job for job in store.jobs_for(target)
            if not job._cancelled and job.state == "awaiting_human"
            and job.waiting_type == "change_preview"]
    return max(jobs, key=lambda job: job.started_at, default=None)


def _controlled_repair_request(body):
    if not isinstance(body, dict):
        return None
    for key in ("repair", "controlled_repair", "targeted_repair"):
        if key in body and body[key]:
            value = body[key]
            return value if isinstance(value, dict) else {"requested": value}
    mode = str(body.get("mode") or "").strip()
    if mode in {"repair", "targeted_repair", "controlled_repair"}:
        return {"mode": mode, "requested": body.get("tasks") or body.get("targets") or []}
    return None


def _repair_attempt_dirs(target: Path) -> list[Path]:
    return sorted(path for path in target.parent.glob(f"{target.name}-repair-*")
                  if path.is_dir())


def _existing_repair_attempt(target: Path, fingerprint: str) -> Path | None:
    for path in reversed(_repair_attempt_dirs(target)):
        try:
            meta = read_json(path / "attempt.json") or {}
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(meta, dict) or meta.get("request_fingerprint") != fingerprint:
            continue
        try:
            flow = read_json(path / "flow.json") or {}
        except (OSError, ValueError, TypeError):
            flow = {}
        if _finished(path) and str(flow.get("status") or "") in {"confirmed", "done"}:
            return path
    return None


def _create_repair_attempt(target: Path, repair: dict[str, Any], fingerprint: str) -> Path:
    suffix = 2
    while True:
        candidate = target.parent / f"{target.name}-repair-{suffix}"
        if not candidate.exists():
            break
        suffix += 1
    shutil.copytree(target, candidate)
    snapshot = _read_json(candidate / "snapshot.json") or {}
    spec = _read_json(candidate / "spec.json") or {}
    meta = {
        "attempt_id": candidate.name,
        "kind": "controlled_repair",
        "parent_run_id": target.name,
        "parent_dir": str(target),
        "request": repair,
        "request_fingerprint": fingerprint,
        "source_snapshot_ref": {"snapshot_id": snapshot.get("snapshot_id"),
                                "version": snapshot.get("version"),
                                "hash": snapshot.get("hash")},
        "source_spec_ref": {"spec_id": spec.get("spec_id"),
                            "version": spec.get("version"), "hash": spec.get("hash")},
        "created_at": now_iso(),
    }
    write_json(candidate / "attempt.json", meta)
    return candidate


def _same_path(left: Any, right: Any) -> bool:
    """Windows 短名/长名与不同写法指向同一目录时必须视为同一运行。"""
    if left is None or right is None:
        return False
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
            str(Path(right).resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
            os.path.abspath(str(right)))


def _latest_finished_job(store, target):
    jobs = [job for job in store.jobs_for(target)
            if job.state in {"done", "error", "cancelled"}]
    return max(jobs, key=lambda job: (job.finished_at or 0.0, job.started_at), default=None)


def _resume_run(store, target, body, runtime):
    source = target
    rid = source.name
    for job in store.jobs_for(target):
        if _is_active_execution_job(job):
            if job._cancelled:
                raise ApiError(409, "JOB_BUSY", "任务正在停止")
            job.set_paused(False)
            return 200, dict(job_id=job.id, state=job.state, resumed=True, existing=True, run_id=rid)
    repair = _controlled_repair_request(body)
    attempt_meta = None
    if _finished(target):
        if repair is None:
            return 200, dict(already_done=True, run_id=rid,
                             run=load_run(store.runs_dir, rid))
        fingerprint = content_hash({"parent": target.name, "repair": repair})
        existing = _existing_repair_attempt(target, fingerprint)
        if existing is not None:
            return 200, dict(already_done=True, run_id=existing.name,
                             parent_run_id=target.name, repair=True,
                             run=load_run(store.runs_dir, existing.name))
        target = _create_repair_attempt(target, repair, fingerprint)
        attempt_meta = read_json(target / "attempt.json")
        rid = target.name
    checkpoint = max(target.glob("discussion/*/checkpoint.json"),
                     key=lambda path: path.stat().st_mtime_ns, default=None)
    if checkpoint is None and (target / "checkpoint.json").is_file():
        checkpoint = target / "checkpoint.json"
    data = (store.checkpoints.read_job_meta(source.name)
            or _legacy_options(target, checkpoint))
    if not data.get("idea"):
        idea = ""
        if checkpoint is not None and Path(checkpoint).is_file():
            try:
                checkpoint_data = read_json(Path(checkpoint))
                board = (checkpoint_data.get("board") or {}) if isinstance(checkpoint_data, dict) else {}
                idea = (checkpoint_data.get("idea") or board.get("idea")
                        or ((board.get("baseline") or {}).get("idea")) or "")
            except (OSError, ValueError, TypeError):
                idea = ""
        if not idea:
            idea = (_read_json(target / "baseline.json") or {}).get("idea") or ""
        if idea:
            data["idea"] = idea
    options = {key: data[key] for key in ("idea", "case", "constraints", "max_rounds", "threshold", "flow",
                                         "live", "backend", "confirmed_by", "await_answers", "confirm_inputs",
                                         "require_snapshot_confirmation", "answer_timeout")
               if key in data}
    options.update({key: body[key] for key in ("live", "backend", "confirmed_by",
                                               "require_snapshot_confirmation",
                                               "llm", "cli_roles", "case",
                                               "max_rounds", "threshold")
                    if key in body})
    options.setdefault("confirm_inputs", data.get("state") == "awaiting_human")
    options = _parse_generate(options, runtime)
    records = {row["question_id"]: row for row in data.get("answered_questions", [])}
    answers = dict(data.get("answers", {}))
    answers.update({key: row["answer"] for key, row in records.items()})
    supplied = body.get("answers", {})
    if not isinstance(supplied, dict):
        raise ApiError(400, "INVALID_FIELD", "answers 必须是对象")
    for key, value in supplied.items():
        if not re.fullmatch(r"[\w-]{1,100}", key):
            raise ApiError(400, "INVALID_FIELD", "非法问题编号")
        answer = _clean_text(value, field="答复", limit=300)
        if answer:
            answers[key] = answer
            records[key] = dict(question_id=key, answer=answer, actor="human", option="")
    options.update(answers=answers, answered_questions=list(records.values()), received_answers=records,
                   run_dir=target, checkpoint=checkpoint, resume_artifacts=True)
    job = store.create(**options)
    store.attach_run(job, rid, target)
    store.submit(job)
    response = dict(job_id=job.id, state=job.state, run_id=rid, resumed=True)
    if attempt_meta is not None:
        response.update(parent_run_id=source.name, new_attempt=True,
                        attempt=attempt_meta)
    return 202, response


class _JobHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self) -> None:
        store = getattr(self, "job_store", None)
        if store is not None:
            try:
                store.shutdown_workers()
            except Exception:
                pass
        super().server_close()


def make_server(host: str, port: int, runs_dir: str | Path, *,
                quiet: bool = False, answer_timeout: float = 0.0,
                history_repo_root: str | Path | None = None) -> ThreadingHTTPServer:
    base = Path(runs_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    store = JobStore(base)
    feedback = FeedbackStore(store.checkpoints)
    runtime = None

    class Handler(BaseHTTPRequestHandler):
        server_version = "IdeaFlow/0.1"
        protocol_version = "HTTP/1.1"

        # ---------- 路由 ----------

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
            route = urlparse(self.path)
            try:
                if route.path in ("/", "/index.html"):
                    self._send_static("index.html")
                elif route.path in ("/console", "/console.html"):
                    self._send_static("console.html")
                elif route.path.startswith("/static/"):
                    self._send_static(route.path[len("/static/"):])
                elif route.path == "/api/health":
                    config = runtime
                    default = config["default"] if config is not None else {}
                    has_llm = bool(default) if config is not None else bool(
                        os.getenv("AI_API_KEY") or os.getenv("DASHSCOPE_API_KEY"))
                    cli_catalog = None
                    try:
                        _, cli_catalog = cli_settings(probe=True)
                    except ContractError:
                        pass
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "mode": "mock",
                        "llm_configured": has_llm,
                        "llm_model": default.get("model") or os.getenv("AI_MODEL", "") if has_llm else "",
                        "cli_configured": cli_catalog is not None,
                        "cli_catalog": cli_catalog,
                        "runs_dir": str(base),
                    })
                elif route.path == "/api/case":
                    self._handle_case(parse_qs(route.query))
                elif route.path == "/api/job":
                    self._handle_job(parse_qs(route.query))
                elif route.path == "/api/job/events":
                    self._handle_job_events(parse_qs(route.query))
                elif route.path == "/api/spec/trace":
                    self._handle_spec_trace(parse_qs(route.query))
                elif route.path == "/api/runs":
                    self._send_json(HTTPStatus.OK, {
                        "runs": scan_local_runs(base, repo_root=history_repo_root)})
                elif route.path == "/api/req/checkpoints":
                    self._requirements(route.path, {"run_id": parse_qs(route.query).get("run_id", [None])[0]})
                elif route.path == "/api/req/suggestions":
                    run_id = parse_qs(route.query).get("run_id", [None])[0]
                    self._suggestions({"run_id": run_id})
                elif route.path == "/api/req/replay":
                    self._handle_replay(parse_qs(route.query, keep_blank_values=True))
                elif route.path == "/api/run" or route.path.startswith("/api/run/"):
                    if route.path == "/api/run":
                        run_id = (parse_qs(route.query).get("id") or [""])[0]
                    else:
                        run_id = unquote(route.path[len("/api/run/"):])
                    run_dir = resolve_history_run(base, run_id, repo_root=history_repo_root)
                    payload = load_run(run_dir.parent, run_id) if run_dir is not None else None
                    if payload is None:
                        raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
                    self._send_json(HTTPStatus.OK, payload)
                elif route.path == "/api/download":
                    self._handle_download(parse_qs(route.query))
                else:
                    raise ApiError(404, "NOT_FOUND", f"找不到 {route.path}")
            except ApiError as error:
                self._send_error(error)

        def _requirements(self, path, body):
            if not isinstance(body, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            try:
                with store.operations:
                    target = store.checkpoints.target(body.get("run_id"))
                    if not target.is_dir():
                        raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
                    if self.command == "GET":
                        status, result = 200, store.checkpoints.listing(target.name)
                    elif path == "/api/req/checkpoints":
                        meta = store.checkpoints.create(target.name, body.get("stage", "manual"), body.get("name"))
                        status, result = 201, {"checkpoint": meta}
                    elif path == "/api/req/rollback":
                        status, result = 200, store.rollback(target, body.get("checkpoint_id"))
                    else:
                        status, result = _resume_run(store, target, body, runtime)
            except FileNotFoundError as exc:
                raise ApiError(404, "NOT_FOUND", "找不到运行或检查点") from exc
            except ValueError as exc:
                raise ApiError(400, "INVALID_FIELD", str(exc)) from exc
            except OSError as exc:
                raise ApiError(500, "CHECKPOINT_IO", "检查点读写失败") from exc
            self._send_json(status, result)

        def _dispatch_change_resume(self, target: Path, payload: dict[str, Any]) -> dict[str, Any]:
            jobs = store.jobs_for(target)
            active = next((job for job in sorted(jobs, key=lambda item: item.started_at, reverse=True)
                           if _is_active_execution_job(job)), None)
            if active is not None:
                return {
                    "resumed": True, "existing": True, "job_id": active.id,
                    "state": active.state, "waiting_type": active.waiting_type,
                    "waiting_message": active.waiting_message,
                }
            checkpoints = sorted(
                (target / "discussion").glob("*/checkpoint.json"),
                key=lambda entry: entry.stat().st_mtime_ns, reverse=True)
            checkpoint = (checkpoints[0] if checkpoints
                          else (target / "checkpoint.json" if (target / "checkpoint.json").is_file()
                                else None))
            waiting_job = _waiting_change_preview_job(store, target)
            if waiting_job is not None:
                with store.lock:
                    waiting_job.resume_artifacts = True
                    if checkpoint is not None:
                        waiting_job.checkpoint = checkpoint
                    waiting_job.state = "queued"
                    waiting_job.waiting_type = ""
                    waiting_job.waiting_message = ""
                    waiting_job.error = None
                    waiting_job.finished_at = None
                    waiting_job.result = None
                    waiting_job.state_version += 1
                    waiting_job.live_progress["active_roles"] = []
                    waiting_job.live_progress["current_action"] = "已确认人工输入，正在恢复执行"
                    waiting_job.live_progress.pop("waiting_type", None)
                    waiting_job.live_progress.pop("waiting_message", None)
                waiting_job.persist()
                waiting_job.log("人工输入状态已更新，恢复执行", store)
                store.submit(waiting_job)
                return {
                    "resumed": True, "existing": False, "job_id": waiting_job.id,
                    "state": waiting_job.state, "waiting_type": "",
                    "waiting_message": "",
                }
            if checkpoint is None or not checkpoint.is_file():
                return {"resumed": False, "existing": False, "job_id": None,
                        "state": "idle", "waiting_type": "", "waiting_message": ""}
            status, result = _resume_run(store, target, dict(payload or {}), runtime)
            if isinstance(result, dict):
                already = bool(result.get("already_done"))
                dispatch = {
                    "resumed": not already,
                    "existing": bool(result.get("existing")) or already,
                    "job_id": result.get("job_id"),
                    "state": result.get("state") or ("done" if already else "queued"),
                    "waiting_type": "",
                    "waiting_message": "",
                }
                if already and not dispatch["job_id"]:
                    finished = _latest_finished_job(store, target)
                    if finished is not None:
                        dispatch.update(job_id=finished.id, state=finished.state,
                                        existing=True)
                return dispatch
            return {"resumed": False, "existing": False, "job_id": None,
                    "state": "idle", "waiting_type": "", "waiting_message": ""}

        def _dispatch_snapshot_resume(self, target: Path,
                                      payload: dict[str, Any]) -> dict[str, Any]:
            jobs = store.jobs_for(target)
            active = next((job for job in sorted(jobs, key=lambda item: item.started_at, reverse=True)
                           if _is_active_execution_job(job)), None)
            if active is not None:
                return {"resumed": True, "existing": True, "job_id": active.id,
                        "state": active.state}
            waiting_job = next((
                job for job in sorted(jobs, key=lambda item: item.started_at, reverse=True)
                if not job._cancelled and job.state == "awaiting_human"
                and job.waiting_type == "snapshot_confirmation"), None)
            if waiting_job is not None:
                with store.lock:
                    waiting_job.resume_artifacts = True
                    waiting_job.state = "queued"
                    waiting_job.waiting_type = ""
                    waiting_job.waiting_message = ""
                    waiting_job.error = None
                    waiting_job.finished_at = None
                    waiting_job.result = None
                    waiting_job.state_version += 1
                    waiting_job.live_progress["active_roles"] = []
                    waiting_job.live_progress["current_action"] = "已确认需求快照，正在继续生成方案与规格"
                    waiting_job.live_progress.pop("waiting_type", None)
                    waiting_job.live_progress.pop("waiting_message", None)
                waiting_job.persist()
                waiting_job.log("需求快照已确认，继续生成方案与规格", store)
                store.submit(waiting_job)
                return {"resumed": True, "existing": False, "job_id": waiting_job.id,
                        "state": waiting_job.state}
            checkpoint = max(target.glob("discussion/*/checkpoint.json"),
                             key=lambda path: path.stat().st_mtime_ns, default=None)
            if checkpoint is None and (target / "checkpoint.json").is_file():
                checkpoint = target / "checkpoint.json"
            if checkpoint is None or not checkpoint.is_file():
                return {"resumed": False, "existing": False, "job_id": None, "state": "idle"}
            status, result = _resume_run(store, target, dict(payload or {}), runtime)
            if isinstance(result, dict):
                already = bool(result.get("already_done"))
                return {
                    "resumed": not already,
                    "existing": bool(result.get("existing")) or already,
                    "job_id": result.get("job_id"),
                    "state": result.get("state") or ("done" if already else "queued"),
                }
            return {"resumed": False, "existing": False, "job_id": None, "state": "idle"}

        def _confirm_snapshot(self, payload: Any) -> None:
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            run_id = str(payload.get("run_id") or "").strip()
            if not run_id:
                raise ApiError(400, "INVALID_FIELD", "缺少 run_id")
            actor = str(payload.get("actor") or "").strip()
            if not actor:
                raise ApiError(400, "INVALID_FIELD", "请填写确认人")
            from .specflow import confirm_snapshot
            with store.operations:
                try:
                    target = store.checkpoints.target(run_id)
                except ValueError as error:
                    raise ApiError(400, "INVALID_RUN_ID", str(error)) from error
                if not target.is_dir():
                    raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
                try:
                    record = confirm_snapshot(
                        target, actor=actor, reason=str(payload.get("reason") or ""),
                        version=payload.get("version"),
                        hash_value=payload.get("hash") or payload.get("source_hash"))
                except ContractError as error:
                    status = {"NO_SNAPSHOT": 404, "STALE_SNAPSHOT": 409}.get(error.code, 422)
                    raise ApiError(status, error.code, error.message) from error
                dispatch = self._dispatch_snapshot_resume(target, payload)
            self._send_json(202 if dispatch.get("resumed") else 200, {**record, **dispatch})

        def _suggestions(self, payload):
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            try:
                with store.operations:
                    target = None
                    if payload.get("run_id"):
                        target = store.checkpoints.target(payload.get("run_id"))
                    elif payload.get("job_id"):
                        job = store.get(payload.get("job_id"))
                        target = job.run_dir if job is not None else None
                    if target is None or not target.is_dir():
                        raise ApiError(404, "UNKNOWN_RUN", "找不到可修订的本地运行")
                    if self.command == "GET":
                        changes = ChangeRequestStore(target).list()
                        alignment = human_inputs_alignment(target)
                        status, data = 200, {
                            "suggestions": [*feedback.list(target.name), *changes],
                            "change_requests": changes,
                            "human_inputs_alignment": alignment,
                            "pending_change_requests": sum(
                                1 for row in changes
                                if row.get("status") in {"received", "pending", "processing"}),
                            "blocked_change_requests": sum(
                                1 for row in changes if row.get("status") == "blocked"),
                        }
                    else:
                        action = payload.get("action")
                        kind = payload.get("type") or payload.get("change_type")
                        change_id = (payload.get("change_request_id") or payload.get("request_id")
                                     or payload.get("record_id") or payload.get("id"))
                        actor = (payload.get("actor") or payload.get("submitted_by")
                                 or payload.get("submitter") or payload.get("user"))
                        if action in {"confirm_change", "confirm", "confirm_change_request"}:
                            source_version = payload.get("source_version")
                            if source_version is None:
                                source_version = payload.get("expected_version")
                            if source_version is None:
                                source_version = payload.get("baseline_version")
                            source_hash = (payload.get("source_hash")
                                           or payload.get("expected_hash")
                                           or payload.get("baseline_hash"))
                            try:
                                record, changed = ChangeRequestStore(target).confirm(
                                    change_id, actor=actor or "人工",
                                    preview_id=payload.get("preview_id") or payload.get("preview"),
                                    source_version=source_version,
                                    source_hash=source_hash)
                            except ContractError as error:
                                if error.code == "STALE_PREVIEW":
                                    try:
                                        ChangeRequestStore(target).invalidate_preview(
                                            change_id, error.message)
                                    except ContractError:
                                        pass
                                    dispatch = self._dispatch_change_resume(target, payload)
                                    raise ApiError(409, error.code, error.message,
                                                   detail={**dispatch, "refreshing": True}) from error
                                raise
                            dispatch = self._dispatch_change_resume(target, payload)
                            status = 202
                            data = {**record, "changed": changed,
                                    "queued": bool(dispatch.get("job_id")),
                                    **dispatch}
                        elif action in {"supplement_change", "supplement", "supplement_change_request"}:
                            record, changed = ChangeRequestStore(target).supplement(
                                change_id,
                                text=(payload.get("text") or payload.get("supplement")
                                      or payload.get("content") or payload.get("description")),
                                actor=actor or "人工", reason=payload.get("reason", ""))
                            dispatch = self._dispatch_change_resume(target, payload)
                            status = 202
                            data = {**record, "changed": changed,
                                    "queued": bool(dispatch.get("job_id")),
                                    **dispatch}
                        elif action in {"withdraw_change", "withdraw", "withdraw_change_request"}:
                            record, changed = ChangeRequestStore(target).withdraw(
                                change_id, actor=actor or "人工",
                                reason=payload.get("reason", ""))
                            dispatch = self._dispatch_change_resume(target, payload)
                            status = 202
                            data = {**record, "changed": changed,
                                    "queued": bool(dispatch.get("job_id")),
                                    **dispatch}
                        elif (kind in {"change_request", "business_change"}
                                or action in {"change_request", "business_change", "submit_change"}):
                            record, created = ChangeRequestStore(target).submit(
                                text=(payload.get("text") or payload.get("content")
                                      or payload.get("change") or payload.get("description")),
                                actor=(payload.get("actor") or payload.get("submitted_by")
                                       or payload.get("submitter") or payload.get("user")),
                                requirement_ids=payload.get("requirement_ids", payload.get("requirement_id")),
                                reason=payload.get("reason", ""),
                                rule_text=(payload.get("rule_text")
                                           if payload.get("rule_text") is not None
                                           else payload.get("conversion_table")),
                                source=payload.get("source") or "discussion",
                                category=(payload.get("category") or payload.get("input_type")
                                          or payload.get("human_category")))
                            status = 202
                            data = {**record, "duplicate": not created,
                                    "queued": record.get("status") in {"received", "pending"}}
                        else:
                            if any(job.state in {"queued", "running", "awaiting_human"}
                                   for job in store.jobs_for(target)):
                                raise ApiError(409, "JOB_BUSY", "请在当前运行结束后提交修订建议")
                            if action == "analyze":
                                status, data = 201, feedback.analyze(target, payload)
                            elif action == "apply":
                                status, data = 202, feedback.start(
                                    target, payload.get("feedback_id"),
                                    lambda: self._feedback_agent(target))
                            else:
                                raise ApiError(400, "INVALID_FIELD", "请选择分析或执行建议")
            except FileNotFoundError as error:
                raise ApiError(404, "FEEDBACK_SOURCE_NOT_FOUND", "找不到建议或对应的运行产物") from error
            except ContractError as error:
                status = 409 if error.code in {
                    "STALE_VERSION", "ANSWER_IN_PROGRESS", "BASELINE_BUSY",
                    "CHANGE_REQUEST_BUSY", "STALE_PREVIEW", "INVALID_STATE"} else (
                    404 if error.code == "UNKNOWN_CHANGE_REQUEST" else 422)
                raise ApiError(status, error.code, error.message) from error
            except ValueError as error:
                raise ApiError(400, "INVALID_FIELD", str(error)) from error
            except OSError as error:
                raise ApiError(500, "FEEDBACK_IO", "建议记录或检查点读写失败") from error
            self._send_json(status, data)

        def _feedback_agent(self, target):
            visited = set()
            while target.name not in visited:
                visited.add(target.name)
                jobs = store.jobs_for(target)
                if jobs:
                    from .cli_agent import CLIAgent
                    job = jobs[-1]
                    if job.backend == "cli":
                        return CLIAgent(job.cli_profiles)
                    return LLMAgent(**(job.llm or {})) if job.live else None
                meta = store.checkpoints.read_job_meta(target.name)
                if meta:
                    break
                source_id = ((_read_json(target / "flow.json") or {}).get("feedback") or {}).get("source_run_id")
                if not source_id:
                    break
                target = store.checkpoints.target(source_id)
            if not meta:
                checkpoint = next(target.glob("discussion/*/checkpoint.json"), None)
                agent_name = (_read_json(checkpoint) or {}).get("agent_name") if checkpoint else "mock"
                meta = {"live": agent_name not in (None, "mock"), "backend": "cli" if agent_name == "cli" else "api"}
            options = _parse_generate({"idea": "人工建议定向修订", "live": meta.get("live", False),
                                       "backend": meta.get("backend", "api")}, runtime)
            if options["backend"] == "cli":
                from .cli_agent import CLIAgent
                return CLIAgent(options["cli_profiles"])
            return LLMAgent(**options["llm"]) if options["live"] else None

        def do_POST(self) -> None:  # noqa: N802
            nonlocal runtime
            route = urlparse(self.path)
            try:
                if route.path not in ("/api/generate", "/api/spec/answer", "/api/clarify",
                                      "/api/spec/reconcile",
                                      "/api/spec/confirm", "/api/llm/config", "/api/llm/test",
                                      "/api/job/pause", "/api/job/resume", "/api/job/answer",
                                      "/api/job/retry", "/api/job/resume_run",
                                      "/api/req/checkpoints", "/api/req/rollback",
                                      "/api/req/suggestions", "/api/req/confirm_snapshot"):
                    raise ApiError(404, "NOT_FOUND", f"找不到 {route.path}")
                payload = self._read_json()
                if route.path == "/api/req/confirm_snapshot":
                    self._confirm_snapshot(payload)
                    return
                if route.path == "/api/req/suggestions":
                    self._suggestions(payload)
                    return
                if route.path in ("/api/req/checkpoints", "/api/req/rollback", "/api/job/resume_run"):
                    self._requirements(route.path, payload)
                    return
                if route.path == "/api/job/answer":
                    self._handle_job_answer(payload)
                    return
                if route.path == "/api/job/retry":
                    job_id = payload.get("job_id") if isinstance(payload, dict) else None
                    job = store.get(job_id) if isinstance(job_id, str) else None
                    if job is None:
                        raise ApiError(404, "UNKNOWN_JOB", "找不到需求任务")
                    expected_version = None
                    if isinstance(payload, dict) and payload.get("expected_state_version") is not None:
                        expected_version = payload.get("expected_state_version")
                    expected_bv = payload.get("expected_baseline_version") if isinstance(payload, dict) else None
                    expected_bh = payload.get("expected_baseline_hash") if isinstance(payload, dict) else None
                    new_max_rounds = None
                    if isinstance(payload, dict):
                        raw_max = payload.get("max_rounds")
                        raw_delta = payload.get("rounds_delta") or payload.get("add_rounds")
                        if raw_max is not None:
                            try:
                                new_max_rounds = int(raw_max)
                            except (TypeError, ValueError):
                                raise ApiError(400, "INVALID_FIELD", "max_rounds 必须是整数")
                        elif raw_delta is not None:
                            try:
                                delta = int(raw_delta)
                            except (TypeError, ValueError):
                                raise ApiError(400, "INVALID_FIELD", "rounds_delta 必须是整数")
                            if not 1 <= delta <= 8:
                                raise ApiError(400, "INVALID_FIELD", "每次最多增加 8 轮")
                            new_max_rounds = int(job.max_rounds or 6) + delta
                        if new_max_rounds is not None:
                            if not 1 <= new_max_rounds <= 16:
                                raise ApiError(400, "INVALID_FIELD", "讨论轮次上限应在 1—16 之间")
                            if new_max_rounds < int(job.max_rounds or 6):
                                raise ApiError(400, "INVALID_FIELD", "恢复时不能降低讨论轮次上限")
                    previous_rounds = job.max_rounds
                    if new_max_rounds is not None:
                        job.max_rounds = new_max_rounds
                    try:
                        with store.operations:
                            store.retry(job, expected_state_version=expected_version,
                                        expected_baseline_version=expected_bv,
                                        expected_baseline_hash=expected_bh)
                    except ContractError as error:
                        job.max_rounds = previous_rounds
                        status = 409 if error.code in {
                            "NOT_FAILED", "STALE_STATE", "STALE_CHECKPOINT"} else 400
                        raise ApiError(status, error.code, error.message) from error
                    self._send_json(200, {"job_id": job.id, "state": job.state,
                                          "state_version": job.state_version,
                                          "max_rounds": job.max_rounds})
                    return
                if route.path in {"/api/job/pause", "/api/job/resume"}:
                    job_id = payload.get("job_id") if isinstance(payload, dict) else None
                    job = store.get(job_id) if isinstance(job_id, str) else None
                    if job is None:
                        raise ApiError(404, "UNKNOWN_JOB", "找不到需求任务")
                    if job.state not in {"queued", "running", "awaiting_human"}:
                        raise ApiError(409, "JOB_TERMINAL", "需求任务已结束")
                    job.set_paused(route.path.endswith("/pause"))
                    self._send_json(200, {"job_id": job.id, **job.pause_status()})
                    return
                if route.path == "/api/llm/config":
                    if self.headers.get("Origin"):
                        raise ApiError(403, "ORIGIN_DENIED", "通过聚合工作台同步配置")
                    try:
                        runtime = llm_profiles.runtime(payload, "requirements")
                    except ValueError as exc:
                        raise ApiError(400, "INVALID_CONFIG", str(exc)) from exc
                    self._send_json(200, {"ok": True})
                    return
                if route.path == "/api/spec/answer":
                    self._handle_spec_answer(payload)
                    return
                if route.path == "/api/spec/reconcile":
                    self._handle_spec_reconcile(payload)
                    return
                if route.path == "/api/clarify":
                    self._handle_clarify(payload)
                    return
                if route.path == "/api/llm/test":
                    self._handle_llm_test(payload)
                    return
                if route.path == "/api/spec/confirm":
                    self._handle_spec_confirm(payload)
                    return
                options = _parse_generate(payload, runtime)
                if not payload.get("answer_timeout"):
                    options["answer_timeout"] = answer_timeout
                with store.operations:
                    resume_run_id = str(payload.get("resume_run_id") or "").strip()
                    if resume_run_id and "run_id" in payload:
                        raise ApiError(400, "INVALID_RUN_ID", "不能同时指定新建和恢复运行 ID")
                    if resume_run_id:
                        run_dir = (store.runs_dir / resume_run_id).resolve()
                        if (run_dir.parent != store.runs_dir.resolve()
                                or not (run_dir / "discussion").is_dir()):
                            raise ApiError(404, "UNKNOWN_RUN", "找不到要恢复的运行目录")
                        with store.lock:
                            active = next((row for row in store._jobs.values()
                                           if _same_path(row.run_dir, run_dir)
                                           and row.state in {"queued", "running", "awaiting_human"}),
                                          None)
                        if active is not None:
                            raise ApiError(409, "RUN_ACTIVE",
                                           "该运行已有活动恢复执行者，请等待或先停止")
                        checkpoints = sorted(
                            (run_dir / "discussion").glob("*/checkpoint.json"),
                            key=lambda entry: entry.stat().st_mtime_ns, reverse=True)
                        checkpoint = (checkpoints[0] if checkpoints
                                      else run_dir / "checkpoint.json")
                        if not checkpoint.is_file():
                            raise ApiError(404, "NO_CHECKPOINT", "该运行没有可恢复的检查点")
                        options.update(flow="spec", run_dir=run_dir, checkpoint=checkpoint)
                    elif "run_id" in payload:
                        rid = payload["run_id"]
                        if (not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", rid)
                                or re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", rid, re.I)):
                            raise ApiError(400, "INVALID_RUN_ID", "非法运行 ID")
                        target = base / rid
                        try:
                            target.mkdir()
                        except FileExistsError:
                            raise ApiError(409, "RUN_EXISTS", "运行目录已存在") from None
                        options["run_dir"] = target
                    job = store.create(**options)
                    store.submit(job)
                self._send_json(HTTPStatus.ACCEPTED, {"job_id": job.id,
                                                      "state": job.state,
                                                      "run_id": payload.get("run_id")})
            except ApiError as error:
                self._send_error(error)

        def do_DELETE(self) -> None:  # noqa: N802
            route = urlparse(self.path)
            try:
                if route.path != "/api/run":
                    raise ApiError(404, "NOT_FOUND", f"找不到 {route.path}")
                query = parse_qs(route.query)
                run_id = (query.get("id") or [""])[0]
                target = resolve_history_run(base, run_id, repo_root=history_repo_root)
                if target is None:
                    raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
                shutil.rmtree(target)
                self._send_json(HTTPStatus.OK, {"deleted": run_id})
            except ApiError as error:
                self._send_error(error)
            except OSError as error:
                self._send_error(ApiError(500, "DELETE_FAILED", str(error)))

        def do_PATCH(self) -> None:  # noqa: N802
            route = urlparse(self.path)
            if route.path != "/api/spec/item":
                self._send_error(ApiError(404, "NOT_FOUND", f"找不到 {route.path}"))
                return
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
                run_id = str(payload.get("run_id") or "").strip()
                directory = store.run_dir(run_id)
                if directory is None:
                    raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
                expected = payload.get("expected_version")
                if expected is not None and type(expected) is not int:
                    raise ApiError(400, "INVALID_FIELD", "expected_version 必须是整数")
                with _answer_lock(directory):
                    result = edit_spec_item(
                        directory, item_id=str(payload.get("item_id") or ""),
                        text=str(payload.get("text") or ""),
                        actor=str(payload.get("actor") or ""),
                        expected_version=expected,
                        expected_hash=(str(payload["expected_hash"]).strip()
                                       if payload.get("expected_hash") else None),
                    )
            except ApiError as error:
                self._send_error(error)
                return
            except ContractError as error:
                status = {"UNKNOWN_RUN": 404, "UNKNOWN_ITEM": 404,
                          "STALE_VERSION": 409, "ANSWER_IN_PROGRESS": 409, "NOT_EDITABLE": 422,
                          "INVALID_TEXT": 422}.get(error.code, 400)
                self._send_error(ApiError(status, error.code, error.message))
                return
            requirement_replay.record_spec(directory, "spec_updated")
            store.refresh_spec_status(run_id, status=result["status"],
                                      version=result["version"], hash_value=result["hash"])
            store.checkpoints.create(run_id, "req_spec_ready", f"规格修订 v{result['version']}")
            self._send_json(HTTPStatus.OK, result)

        # ---------- 处理函数 ----------

        def _handle_job_answer(self, payload: Any) -> None:
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            job_id = str(payload.get("job_id") or "").strip()
            job = store.get(job_id)
            if job is None:
                raise ApiError(404, "UNKNOWN_JOB", "找不到需求任务")
            action = str(payload.get("action") or "answer").strip().lower()
            if action not in ("answer", "continue"):
                raise ApiError(400, "INVALID_FIELD", "action 只支持 answer 或 continue")
            expected = payload.get("expected_state_version")
            if expected is not None and type(expected) is not int:
                raise ApiError(400, "INVALID_FIELD", "expected_state_version 必须是整数")
            if action == "continue":
                try:
                    result = job.request_continue()
                except ContractError as error:
                    status = {"JOB_TERMINAL": 409, "NOT_AWAITING": 409,
                              "BLOCKING_UNANSWERED": 409}.get(error.code, 400)
                    raise ApiError(status, error.code, error.message) from error
                self._send_json(HTTPStatus.OK, {
                    "job_id": job.id, "status": "continued", **result,
                    "job": job.view(include_result=False, store=store),
                })
                return
            actor = str(payload.get("actor") or "").strip()
            if not actor:
                raise ApiError(400, "INVALID_BODY", "缺少 actor")
            try:
                record = job.submit_answer(
                    question_id=str(payload.get("question_id") or ""),
                    option=str(payload.get("option") or ""),
                    answer=str(payload.get("answer") or ""),
                    actor=actor, expected_version=expected,
                )
            except ContractError as error:
                status = {"JOB_TERMINAL": 409, "STALE_STATE": 409,
                          "STALE_QUESTION": 409, "QUESTION_ALREADY_ANSWERED": 409,
                          "NOT_AWAITING": 409, "INVALID_OPTION": 400,
                          "REPLAY_WRITE_FAILED": 500, "INVALID_BODY": 400}.get(error.code, 400)
                raise ApiError(status, error.code, error.message) from error
            self._send_json(HTTPStatus.OK, {
                "job_id": job.id, "status": "accepted",
                "state_version": job.state_version, "question": record,
                "job": job.view(include_result=False, store=store),
            })

        def _handle_spec_reconcile(self, payload: Any) -> None:
            if not isinstance(payload, dict) or payload.get("action") not in ("preview", "apply"):
                raise ApiError(400, "INVALID_BODY", "请指定预览或应用")
            run_id = str(payload.get("run_id") or "").strip()
            directory = store.run_dir(run_id)
            if directory is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次规格运行")
            applying = payload["action"] == "apply"
            fields = {}
            if applying:
                fields = {name: payload.get(name) for name in
                          ("actor", "expected_version", "expected_hash", "expected_preview")}
                if (type(fields["expected_version"]) is not int
                        or any(not isinstance(fields[key], str) or not fields[key].strip()
                               for key in ("actor", "expected_hash", "expected_preview"))):
                    raise ApiError(400, "INVALID_BODY", "应用答复需要操作人及完整的预览引用")
            try:
                result = reconcile_spec(directory, **fields)
            except ContractError as error:
                raise ApiError(404 if error.code == "UNKNOWN_RUN" else 409,
                               error.code, error.message) from error
            if applying:
                requirement_replay.record_spec(directory, "spec_updated")
                store.refresh_spec_status(run_id, status=result["status"],
                                          version=result["version"], hash_value=result["hash"])
                store.checkpoints.create(run_id, "req_spec_ready", f"规格修订 v{result['version']}")
            self._send_json(HTTPStatus.OK, result)

        def _handle_spec_confirm(self, payload: Any) -> None:
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            run_id = str(payload.get("run_id") or "").strip()
            directory = store.run_dir(run_id)
            if directory is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
            try:
                with _answer_lock(directory):
                    result = confirm_spec(directory, actor=str(payload.get("actor") or ""),
                                          reason=str(payload.get("reason") or ""))
            except ContractError as error:
                status = {"UNKNOWN_RUN": 404, "AUDIT_BLOCKED": 409,
                          "UNRESOLVED_QUESTION": 409, "ANSWER_IN_PROGRESS": 409}.get(error.code, 400)
                raise ApiError(status, error.code, error.message) from error
            store.refresh_spec_status(run_id, status=result["status"],
                                      version=result["version"], hash_value=result["hash"])
            store.checkpoints.create(run_id, "req_spec_ready", "规格已确认")
            self._send_json(HTTPStatus.OK, result)

        def _handle_llm_test(self, payload: Any) -> None:
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            try:
                agent = LLMAgent(**_llm_options(payload))
                rows = clarify_questions("连接测试：一个最小需求", [], agent=agent)
            except ContractError as error:
                raise ApiError(422, error.code, error.message) from error
            except Exception as error:  # noqa: BLE001 - 网络错误统一回给设置页
                raise ApiError(502, "LLM_UNREACHABLE", str(error)) from None
            self._send_json(HTTPStatus.OK, {
                "ok": True, "model": agent.model, "questions": len(rows),
                "message": "连接成功，模型返回了可校验的澄清结果",
            })

        def _handle_clarify(self, payload: Any) -> None:
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            idea = str(payload.get("idea") or "").strip()
            if not idea:
                raise ApiError(400, "EMPTY_IDEA", "想法不能为空")
            constraints = payload.get("constraints") or []
            if not isinstance(constraints, list):
                raise ApiError(400, "INVALID_FIELD", "约束必须是数组")
            agent = None
            if payload.get("live"):
                try:
                    agent = LLMAgent(**_llm_options(payload))
                except ContractError as error:
                    raise ApiError(400, error.code, error.message) from error
            try:
                rows = clarify_questions(idea, [str(item) for item in constraints],
                                         agent=agent)
            except ContractError as error:
                raise ApiError(422, error.code, error.message) from error
            self._send_json(HTTPStatus.OK, {"questions": [
                {"id": row["id"], "text": row["text"], "blocking": row.get("blocking", True),
                 **{key: row.get(key) for key in ("options", "why_human", "impact", "answer_hint", "recommendation")}}
                for row in rows
            ]})

        def _handle_spec_answer(self, payload: Any) -> None:
            run_id = payload.get("run_id") if isinstance(payload, dict) else None
            if not isinstance(run_id, str) or not run_id.strip():
                raise ApiError(400, "INVALID_BODY", "请指定规格运行编号")
            directory = store.run_dir(run_id)
            if directory is None or not (directory / "spec.json").is_file():
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次规格运行")
            try:
                result = answer_question(directory, **{
                    key: payload.get(key) for key in
                    ("spec_ref", "question_id", "option", "answer", "actor")
                })
            except ContractError as error:
                status = {"INVALID_BODY": 400, "UNKNOWN_RUN": 404, "NO_AUTO_FIX": 422,
                          "MANUAL_REVISION_REQUIRED": 422}.get(error.code, 409)
                raise ApiError(status, error.code, error.message) from error
            requirement_replay.record_spec(directory, "spec_updated")
            spec = result.get("spec") or {}
            store.refresh_spec_status(run_id, status=result["status"],
                                      version=spec.get("version", 0),
                                      hash_value=spec.get("hash", ""))
            store.checkpoints.create(run_id, "req_spec_ready", f"规格修订 v{spec.get('version', 0)}")
            self._send_json(HTTPStatus.OK, result)

        def _handle_replay(self, query: dict[str, list[str]]) -> None:
            run_id = query.get("run_id", [""])[0]
            if not run_id:
                raise ApiError(400, "MISSING_RUN_ID", "需要 run_id")
            directory = resolve_history_run(base, run_id, repo_root=history_repo_root)
            if directory is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
            try:
                timeline = requirement_replay.index(directory)
                if "seq" not in query:
                    self._send_json(200, timeline)
                    return
                if not timeline["total"]:
                    raise ApiError(404, "REPLAY_NOT_FOUND", "该运行没有回放")
                seq = int(query["seq"][0])
                payload = requirement_replay.frame(directory, seq)
            except (IndexError, ValueError):
                raise ApiError(400, "SEQ_OUT_OF_RANGE", "回放序号超出范围") from None
            except OSError:
                raise ApiError(404, "REPLAY_NOT_FOUND", "找不到回放帧") from None
            self._send_json(200, payload)

        def _handle_case(self, query: dict[str, list[str]]) -> None:
            name = (query.get("name") or [""])[0]
            try:
                raw = load_case(name)
            except ContractError as error:
                raise ApiError(404, error.code, error.message) from None
            lines = [line for line in raw.splitlines() if not line.strip().startswith("#")]
            text = "\n".join(lines).strip()
            title = next((line.strip().lstrip("#").strip()
                          for line in raw.splitlines() if line.strip()), name)
            self._send_json(HTTPStatus.OK, {"name": name, "title": title, "text": text})

        def _handle_spec_trace(self, query: dict[str, list[str]]) -> None:
            run_id = (query.get("run_id") or [""])[0]
            requirement_id = (query.get("requirement_id") or [""])[0]
            run_dir = store.run_dir(run_id)
            if run_dir is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
            if not requirement_id:
                raise ApiError(400, "MISSING_REQUIREMENT", "需要 requirement_id")
            if not (run_dir / "spec.json").is_file():
                raise ApiError(404, "UNKNOWN_SPEC", "该次运行没有规格文件")
            spec = load_spec(run_dir)
            snapshot_path = run_dir / f"snapshot.v{spec.snapshot_version}.json"
            if not snapshot_path.is_file():
                raise ApiError(404, "UNKNOWN_SNAPSHOT", "找不到规格对应的需求快照")
            snapshot = load_snapshot(snapshot_path)
            try:
                trace = trace_requirement(spec, snapshot, requirement_id)
            except ContractError as error:
                raise ApiError(404, error.code, error.message) from error
            self._send_json(HTTPStatus.OK, trace)

        def _handle_job_events(self, query: dict[str, list[str]]) -> None:
            job_id = (query.get("id") or [""])[0]
            job = store.get(job_id)
            if job is None:
                raise ApiError(404, "UNKNOWN_JOB", "任务不存在或已过期")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            sent = 0
            try:
                while True:
                    logs = job.view(include_result=False)["logs"]
                    for row in logs[sent:]:
                        body = json.dumps({"type": "log", **row}, ensure_ascii=False)
                        self.wfile.write(f"data: {body}\n\n".encode("utf-8"))
                    sent = len(logs)
                    if job.state in ("done", "error"):
                        body = json.dumps({"type": "state", "state": job.state,
                                           "error": job.error}, ensure_ascii=False)
                        self.wfile.write(f"data: {body}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        return
                    self.wfile.flush()
                    time.sleep(0.4)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _handle_job(self, query: dict[str, list[str]]) -> None:
            job_id = (query.get("id") or [""])[0]
            job = store.get(job_id)
            if job is None:
                raise ApiError(404, "UNKNOWN_JOB", "任务不存在或已过期，请重新生成")
            self._send_json(HTTPStatus.OK, {"job": job.view()})

        def _handle_download(self, query: dict[str, list[str]]) -> None:
            run_id = (query.get("run_id") or [""])[0]
            artifact = (query.get("artifact") or [""])[0]
            run_dir = store.run_dir(run_id) or resolve_history_run(
                base, run_id, repo_root=history_repo_root)
            if run_dir is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行，请先生成文档")

            if artifact:
                self._send_artifact(run_dir, artifact, run_id)
                return

            fmt = (query.get("format") or ["md"])[0]
            if fmt not in ("md", "html"):
                raise ApiError(400, "INVALID_FORMAT", "format 只支持 md 或 html")

            target = (run_dir / "proposal.md").resolve()
            if not target.is_relative_to(run_dir.resolve()) or not target.exists():
                raise ApiError(404, "UNKNOWN_RUN", "运行目录不在允许范围内")

            markdown = target.read_text(encoding="utf-8")
            if fmt == "md":
                body = markdown.encode("utf-8")
                content_type = "text/markdown; charset=utf-8"
            else:
                body = document_html(markdown).encode("utf-8")
                content_type = "text/html; charset=utf-8"
            self._send_file(body, content_type, f"{run_id}.{fmt}", f"design-document.{fmt}")

        def _send_artifact(self, run_dir: Path, artifact: str, run_id: str) -> None:
            if artifact not in ("spec-md", "spec-json", "spec-input", "question", "prd", "proposal", "snapshot"):
                raise ApiError(400, "INVALID_ARTIFACT",
                               "artifact 只支持 spec-md、spec-json、spec-input、question、prd、proposal、snapshot")
            if artifact in ("prd", "proposal"):
                target = _document_artifact(run_dir, artifact)
                if target is None:
                    raise ApiError(404, "ARTIFACT_NOT_FOUND", f"该次运行没有 {artifact}.md")
                content_type = "text/markdown; charset=utf-8"
                fallback = suffix = f"{artifact}.md"
            elif artifact == "snapshot":
                target = (run_dir / "snapshot.json").resolve()
                content_type = "application/json; charset=utf-8"
                fallback = suffix = "snapshot.json"
            elif artifact == "question":
                spec = load_spec(run_dir)
                if not spec.escalation:
                    raise ApiError(404, "NO_OPEN_QUESTION", "该规格当前没有人工问题")
                target = (run_dir / f"human_question.v{spec.version}.json").resolve()
                if not target.exists():
                    target = (run_dir / "human_question.json").resolve()
                content_type = "application/json; charset=utf-8"
                fallback, suffix = "human-question.json", "question.json"
            else:
                meta_path = (run_dir / "spec.bundle.json").resolve()
                if not meta_path.exists():
                    meta_path = (run_dir / "spec.json").resolve()
                if not meta_path.exists():
                    raise ApiError(404, "UNKNOWN_SPEC", "该次运行没有规格文件")
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                artifacts = meta.get("artifacts", {})
                key = {"spec-md": "markdown", "spec-json": "bundle", "spec-input": "json"}[artifact]
                name = artifacts.get(key) or artifacts.get("json")
                if not name:
                    raise ApiError(404, "UNKNOWN_SPEC", "规格缺少导出记录")
                target = (run_dir / name).resolve()
                content_type = ("text/markdown; charset=utf-8" if artifact == "spec-md"
                                else "application/json; charset=utf-8")
                fallback, suffix = (("design-spec.md", "spec.md") if artifact == "spec-md"
                                    else ("design-spec.json", "spec.json"))

            if not target.is_relative_to(run_dir.resolve()) or not target.exists():
                raise ApiError(404, "UNKNOWN_RUN", "运行目录不在允许范围内")
            self._send_file(target.read_bytes(), content_type,
                            f"{run_id}-{suffix}", fallback)

        def _send_file(self, body: bytes, content_type: str, filename: str,
                       fallback: str) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition",
                             f"attachment; filename=\"{fallback}\"; "
                             f"filename*=UTF-8''{quote(filename)}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Any:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "INVALID_LENGTH", "Content-Length 不合法") from None
            if length <= 0:
                raise ApiError(400, "EMPTY_BODY", "请求体为空")
            if length > MAX_BODY:
                raise ApiError(413, "BODY_TOO_LARGE", "请求体过大")
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ApiError(400, "INVALID_JSON", "请求体不是合法的 UTF-8 JSON") from None

        def _send_static(self, name: str) -> None:
            if name == "paper.css":  # 与下载用的 HTML 共用同一份排版规则
                body = PAPER_CSS.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            target = (WEB_DIR / name).resolve()
            if not target.is_relative_to(WEB_DIR) or not target.is_file():
                raise ApiError(404, "NOT_FOUND", "静态资源不存在")
            body = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type",
                             STATIC_TYPES.get(target.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_error(self, error: ApiError) -> None:
            body = {"code": error.code, "message": error.message}
            if getattr(error, "detail", None):
                body.update(error.detail)
            self._send_json(error.status, {"error": body})

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            if not quiet:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] {fmt % args}", flush=True)

    server = _JobHTTPServer((host, port), Handler)
    server.job_store = store
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ideaflow-web",
        description="启动本地 Web 工作台：输入想法，生成并下载设计文档")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8000, help="端口，默认 8000")
    parser.add_argument("--out", default="runs", help="运行产物目录，默认 runs/")
    parser.add_argument("--answer-timeout", type=float, default=0.0,
                        help="等待人工答复的秒数，0 表示不超时")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args(argv)

    try:
        server = make_server(args.host, args.port, args.out,
                             answer_timeout=args.answer_timeout)
    except OSError as error:
        print(f"启动失败：{error}")
        print(f"端口 {args.port} 可能被占用，换一个：--port {args.port + 1}")
        return 1

    host, port = server.server_address[:2]
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{shown}:{port}/"
    print(f"IdeaFlow 工作台已启动：{url}")
    print(f"产物目录：{Path(args.out).resolve()}")
    print("按 Ctrl+C 停止。")
    if args.open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
