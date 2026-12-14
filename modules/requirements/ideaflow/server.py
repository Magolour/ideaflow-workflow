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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import llm_profiles
from .agents import LLMAgent
from .confirm import confirm_spec
from .contracts import (CONSENSUS_LABEL, DIVERGENCE_LABEL, SEVERITY_LABEL,
                        STANCE_LABEL, ContractError)
from .pipeline import clarify_questions, run
from .render_html import PAPER_CSS, document_html, render_markdown
from .resolutions import answer_question
from .roles import ALL_ROLES, DISCUSSION_ROLES
from .spec import load_spec
from .spec_edit import edit_spec_item
from .resume import resume_final_gate
from .cli_process import CliControl
from .runner import RunLedger
from .specflow import CASE_NAMES, load_case, run as run_spec
from .storage import content_hash, read_json, write_json

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}
MAX_IDEA = 1200
MAX_CONSTRAINTS = 12
MAX_CONSTRAINT_LEN = 120
MAX_BODY = 64 * 1024

QID = re.compile(r"^Q-\d{3}$")

STATUS_LABEL = {"open": "未解决", "resolved": "已关闭"}
OUTCOME_LABEL = {"accept": "已接受", "refute": "已反驳"}


from . import replay as requirement_replay


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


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
    }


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
    live: bool = False
    confirmed_by: str | None = None
    await_answers: bool = False
    answer_timeout: float = 0.0
    llm: dict[str, str] | None = None
    backend: str = "mock"
    discussion_mode: str = "auto"
    cli_profiles: dict | None = field(default=None, repr=False)
    budget: dict = field(default_factory=dict)
    ledger: RunLedger = field(init=False, repr=False)
    cli_control: CliControl = field(default_factory=CliControl, repr=False)
    state: str = "queued"
    paused: bool = False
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
    error: dict[str, str] | None = None
    result: dict[str, Any] | None = None
    run_dir: Path | None = None
    replay_run_id: str | None = None
    replay_root: Path | None = field(default=None, repr=False)
    checkpoint: Path | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _lock: threading.Lock | None = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        self.ledger = RunLedger(self.budget, self.cli_control.cancelled)
        self.pause_event.set()

    def set_paused(self, paused: bool):
        self.paused = paused
        if paused:
            self.pause_event.clear()
        else:
            self.pause_event.set()

    def wait_if_paused(self):
        self.pause_event.wait()
        self.cli_control.check()

    def sign_snapshot(self, snapshot):
        from .prd import needs_example, scope_text
        missing = []
        for item in snapshot.requirements:
            if needs_example(item):
                missing.append({"id": f"CASE-{item['id']}", "kind": "acceptance_example",
                                "text": f"怎样判断「{item['text']}」完成了？请给一个例子，"
                                        "按“操作 → 预期结果”填写，例如“搜索 A01 → 只显示 A01”。",
                                "blocking": True, "options": []})
        if missing:
            examples = self.wait_for_answers(missing)
            for question in missing:
                key = question["id"]
                if not examples.get(key):
                    raise ContractError("MISSING_CASE", "缺少具体验收示例", key)
                snapshot.by_id(key[5:])["acceptance"] = [examples[key]]
            snapshot.history[0]["hash"] = snapshot.hash
        preview = scope_text(snapshot)

        key = f"PRD-v{snapshot.version}-{snapshot.hash[:12]}"
        answers = self.wait_for_answers([{
            "id": key, "kind": "snapshot_confirmation", "blocking": True,
            "text": f"请核对需求快照 v{snapshot.version} 和验收条件，填写本人姓名确认。",
            "preview": preview, "snapshot_hash": snapshot.hash, "options": [],
        }])
        return answers.get(key, "")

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
            self.cli_control.check()
            self.pending_questions = items
            self.state = "awaiting_human"
            self.state_version += 1
            self._continue_requested = False
            self._answer_event.clear()
        self.log(f"等待人工处理：{len(items)} 项（阻断 {len(blocking)} 项）")
        deadline = (time.monotonic() + self.answer_timeout) if self.answer_timeout > 0 else None
        while True:
            with self._answer_lock:
                self.cli_control.check()
                answered = set(self.received_answers)
                left = [key for key in optional if key not in answered]
                if all(key in answered for key in blocking) and (
                        self._continue_requested or not left):
                    answers = {row["id"]: self.received_answers[row["id"]]["answer"]
                               for row in self.pending_questions
                               if row["id"] in self.received_answers}
                    self.pending_questions = []
                    self._continue_requested = False
                    self.state = "running"
                    self.state_version += 1
                    return answers
                if deadline is not None and time.monotonic() >= deadline:
                    answers = {row["id"]: self.received_answers[row["id"]]["answer"]
                               for row in self.pending_questions
                               if row["id"] in self.received_answers}
                    answers["__timeout__"] = "1"
                    self.pending_questions = []
                    self._continue_requested = False
                    self.state = "running"
                    self.state_version += 1
                    self.log("等待人工答复超时")
                    return answers
                # 先清事件再释放锁：submit_answer 在锁内 set，避免丢唤醒。
                self._answer_event.clear()
            self._answer_event.wait(0.5)

    def request_continue(self) -> dict[str, Any]:
        """可选项不想逐条答时直接继续；阻断项没答完不放行。"""
        with self._answer_lock:
            if self.state in ("done", "error", "stopping", "stopped"):
                raise ContractError("JOB_TERMINAL", "任务已结束，不能继续", "state")
            if self.state != "awaiting_human":
                raise ContractError("NOT_AWAITING", "当前任务不在等待答复状态", "state")
            waiting = [row["id"] for row in self.pending_questions
                       if row.get("blocking") and row["id"] not in self.received_answers]
            if waiting:
                raise ContractError("BLOCKING_UNANSWERED",
                                    f"仍有 {len(waiting)} 个阻断项未答复", "question_id")
            self._continue_requested = True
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
            if question.get("kind") == "acceptance_example":
                from .prd import parse_example
                if not parse_example(answer):
                    raise ContractError("INVALID_BODY", "请按“具体操作 → 可观察的结果”填写", "answer")
            if question.get("kind") == "snapshot_confirmation":
                if expected_version is None or actor != answer or not answer or len(answer) > 80 or (
                        answer in {"human:web", "工作台用户", "未知，按假设继续", "产品经理", "human"}
                        or len(answer.splitlines()) > 1):
                    raise ContractError("INVALID_BODY", "请核对当前版本并填写本人姓名", "actor")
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
            elif etype == "spec_step_start":
                lp["spec_step"] = event.get("spec_step", "")
            elif etype == "spec_step_end":
                step = event.get("spec_step", "")
                if step and step not in lp["completed_spec_steps"]:
                    lp["completed_spec_steps"].append(step)
                if step == "done":
                    lp["spec_step"] = "done"

        if lock is None:
            _apply()
            return
        with lock:
            _apply()

    def view(self, *, include_result: bool = True, store: "JobStore | None" = None) -> dict[str, Any]:
        lock = store.lock if store is not None else self._lock
        if lock is not None:
            with lock:
                logs_copy = list(self.logs)
                lp_copy = _copy_live_progress(self.live_progress)
        else:
            logs_copy = list(self.logs)
            lp_copy = _copy_live_progress(self.live_progress)
        payload = {
            "id": self.id,
            "state": self.state,
            "paused": self.paused and self.state in {"queued", "running"},
            "flow": self.flow,
            "case": self.case,
            "live": self.live,
            "backend": self.backend,
            "idea": self.idea,
            "constraints": list(self.constraints),
            "state_version": self.state_version,
            "pending_questions": [row for row in self.pending_questions
                                  if row["id"] not in self.received_answers],
            "answered_questions": list(self.answered_questions),
            "can_continue": self.can_continue(),
            "logs": logs_copy,
            "live_progress": lp_copy,
            "elapsed_ms": round(((self.finished_at or time.time()) - self.started_at) * 1000),
        }
        if self.backend in {"api", "cli"}:
            payload["usage"] = self.ledger.snapshot()
        if self.backend == "cli":
            payload["cli_active"] = self.cli_control.snapshot()
        if self.replay_run_id:
            payload["replay_run_id"] = self.replay_run_id
        if self.error:
            payload["error"] = self.error
        if include_result and self.result:
            payload["result"] = self.result
        return payload


class JobStore:
    """内存任务表：保存任务状态、运行目录与最近的结果。"""

    def __init__(self, runs_dir: Path, *, keep: int = 40) -> None:
        self.runs_dir = runs_dir
        self.keep = keep
        self.lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._runs: dict[str, Path] = {}

    def create(self, **kwargs: Any) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], _lock=self.lock, **kwargs)
        with self.lock:
            self._jobs[job.id] = job
            if len(self._jobs) > self.keep:
                for stale in sorted(self._jobs.values(), key=lambda item: item.started_at)[:-self.keep]:
                    if stale.state in {"error", "done", "stopped"}:
                        self._jobs.pop(stale.id, None)
        return job

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self._jobs.get(job_id)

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
                root = job.run_dir
                latest = _read_json(root / "spec.json") or {}
                if latest.get("hash") == hash_value:
                    result["spec"] = {**latest, "id": latest["spec_id"]}
                    result["question"] = latest.get("escalation")
                    snapshot = _read_json(root / "snapshot.json") or {}
                    result["snapshot"] = {**snapshot, "id": snapshot.get("snapshot_id")}
                    result["audits"] = [*result.get("audits", [])[:-1], _read_json(root / "audit.json")]
                    result["files"].update(json=f"spec.v{version}.json", markdown=f"spec.v{version}.md")
                    text = (root / "spec.md").read_text("utf-8")
                    result.update(markdown=text, html=render_markdown(text), prd=None)
                    if latest.get("prd_ref"):
                        prd = (root / "prd.md").read_text("utf-8")
                        result["prd"] = {"markdown": prd, "html": render_markdown(prd)}

    def attach_run(self, job: Job, run_id: str, path: Path) -> None:
        with self.lock:
            self._runs[run_id] = path
            job.run_dir = path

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
        threading.Thread(target=self._execute, args=(job,), daemon=True).start()

    # ---------- 后台执行 ----------

    def cancel(self, job: Job) -> None:
        with job._answer_lock, self.lock:
            if job.backend != "cli" and not (job.backend == "api" and job.ledger.snapshot()["pause_reason"]):
                raise ApiError(409, "NOT_CLI", "仅可停止 CLI 讨论或等待预算确认的 API 任务")
            if job.state in {"stopping", "stopped"}:
                return
            if job.state not in {"queued", "running", "awaiting_human"}:
                raise ApiError(409, "JOB_TERMINAL", "任务已结束")
            job.state = "stopping"
            job.state_version += 1
            job.ledger.cancel()
            job.set_paused(False)
            job._answer_event.set()

    def _finish(self, job: Job, state: str, result=None, error=None) -> None:
        # 到达此处时并行角色已汇合，各自的进程树已完成退出检查。
        with self.lock:
            if job.cli_control.failed_cleanup.is_set() or job.cli_control.snapshot():
                state, result = "error", None
                error = {"code": "CLI_CLEANUP_FAILED", "message": "无法确认 CLI 进程树退出", "path": "transport"}
            elif job.cli_control.cancelled.is_set():
                state, result, error = "stopped", None, None
                job.pending_questions = []
            job.finished_at = time.time()
            job.state, job.result, job.error = state, result, error
        if state == "stopped":
            job.log("讨论已停止，本轮调用已结束", self)

    def _execute(self, job: Job) -> None:
        with self.lock:
            if not job.cli_control.cancelled.is_set():
                job.state = "running"
        if job.cli_control.cancelled.is_set():
            self._finish(job, "stopped")
            return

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
                self._fail(job, error.code, error.message, error.path)
                return
        try:
            result = run(job.idea, constraints=job.constraints, out_dir=self.runs_dir,
                         answers=job.answers, max_rounds=job.max_rounds,
                         threshold=job.threshold, progress=progress, agent=agent,
                         discussion_mode=job.discussion_mode,
                         on_progress_event=on_progress_event, wait_if_paused=job.wait_if_paused,
                         await_answers=job.await_answers,
                         answer_gate=job.wait_for_answers,
                         on_run_dir=lambda path: self.attach_run(job, path.name, path))
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path)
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
        self._finish(job, "done", payload)

    def _execute_spec(self, job: Job, progress: Any,
                      on_progress_event: Any = None) -> None:
        agent = None
        if job.live or job.backend == "cli":
            try:
                agent = self._agent(job)
            except ContractError as error:
                self._fail(job, error.code, error.message, error.path)
                return
        try:
            raw = load_case(job.case) if job.case else job.idea
            result = run_spec(raw, job.constraints, out_dir=self.runs_dir,
                              confirm=job.confirmed_by,
                              sign_snapshot=job.sign_snapshot if job.await_answers else None,
                              case_name=job.case, progress=progress, agent=agent,
                              discuss=True, discuss_rounds=job.max_rounds, discussion_mode=job.discussion_mode, answers=job.answers,
                              on_progress_event=on_progress_event, wait_if_paused=job.wait_if_paused,
                              await_answers=job.await_answers,
                              answer_gate=job.wait_for_answers,
                              on_run_dir=lambda path: self.attach_run(job, path.name, path))
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path)
            return
        except Exception as error:  # noqa: BLE001
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return

        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("完成：规格与审查记录已写入运行目录", self)
        self._finish(job, "done", result.payload)

    @staticmethod
    def _agent(job: Job):
        if job.backend == "cli":
            from .cli_agent import CLIAgent
            runner = CLIAgent(job.cli_profiles, job.cli_control)
        else:
            runner = LLMAgent(**(job.llm or {}))
        runner.ledger = job.ledger
        return runner

    def _fail(self, job: Job, code: str, message: str, path: str) -> None:
        if not job.cli_control.cancelled.is_set():
            job.log(f"失败：{code} {message}", self)
        checkpoint = job.run_dir / "checkpoint.json" if job.run_dir else None
        job.checkpoint = checkpoint if checkpoint and checkpoint.is_file() else None
        self._finish(job, "error", error={"code": code, "message": message, "path": path})

    def retry(self, job: Job) -> None:
        """失败任务重跑：有最终门检查点只跑最终门；规格任务用模型输出缓存复用已完成部分。"""
        if job.cli_control.failed_cleanup.is_set() or job.cli_control.snapshot():
            raise ContractError("CLI_CLEANUP_FAILED", "请先核实残留进程，无法自动重试", "job_id")
        if job.state != "error":
            raise ContractError("NOT_FAILED", "该任务当前不在失败状态", "job_id")
        recoverable = (self._retry_cache(job) is not None if job.flow == "spec"
                       else job.checkpoint is not None)
        if not recoverable:
            raise ContractError("NO_CHECKPOINT", "该任务没有可恢复的检查点或模型输出缓存", "job_id")
        with self.lock:
            if job.state != "error":
                raise ContractError("NOT_FAILED", "该任务已经在重试", "job_id")
            job.set_paused(False)
            job.state = "running"
            job.error = None
            job.finished_at = None
            job.state_version += 1
        threading.Thread(target=self._retry_execute, args=(job,), daemon=True).start()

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
                self._fail(job, error.code, error.message, error.path)
                return
        if job.flow == "spec":
            self._retry_spec(job, agent)
            return
        try:
            result = resume_final_gate(job.checkpoint, agent=agent, answers=job.answers,
                                       await_answers=job.await_answers,
                                       progress=lambda message: job.log(message, self))
            payload = _result_payload(result)
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path)
            return
        except Exception as error:  # noqa: BLE001
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return
        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("恢复完成：文档已写入运行目录", self)
        self._finish(job, "done", payload)

    def _retry_spec(self, job: Job, agent: Any) -> None:
        """写回同一运行目录：已完成的模型输出从缓存重放，只重跑失败及之后的步骤。"""
        cache = self._retry_cache(job)
        try:
            raw = load_case(job.case) if job.case else job.idea
            result = run_spec(raw, job.constraints, out_dir=self.runs_dir,
                              confirm=job.confirmed_by,
                              sign_snapshot=job.sign_snapshot if job.await_answers else None,
                              case_name=job.case, progress=lambda message: job.log(message, self),
                              agent=agent, discuss=True, answers=job.answers,
                              wait_if_paused=job.wait_if_paused, discuss_rounds=job.max_rounds, discussion_mode=job.discussion_mode,
                              on_progress_event=lambda event: job.apply_progress_event(event, self),
                              await_answers=job.await_answers,
                              answer_gate=job.wait_for_answers,
                              on_run_dir=lambda path: self.attach_run(job, path.name, path),
                              target_dir=job.run_dir, cache_path=cache)
            payload = result.payload
        except ContractError as error:
            self._fail(job, error.code, error.message, error.path)
            return
        except Exception as error:  # noqa: BLE001
            self._fail(job, "INTERNAL_ERROR", f"{type(error).__name__}: {error}", "")
            return
        self.attach_run(job, result.run_id, result.out_dir)
        self.record_answers(job)
        job.log("恢复完成：规格与审查记录已写入运行目录", self)
        self._finish(job, "done", payload)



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

    backend = payload.get("backend", "api" if payload.get("live") else "mock")
    if backend not in ("api", "cli", "mock"):
        raise ApiError(400, "INVALID_BACKEND", "backend 只支持 api、cli 或 mock")
    live = backend == "api"
    await_answers = bool(payload.get("await_answers", False))
    try:
        answer_timeout = float(payload.get("answer_timeout", 0) or 0)
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_FIELD", "answer_timeout 必须是秒数") from None
    if answer_timeout < 0 or answer_timeout > 86400:
        raise ApiError(400, "INVALID_FIELD", "answer_timeout 应在 0—86400 秒之间")
    llm_config = _llm_options(payload) if backend != "cli" else {}
    if live and runtime is not None and not payload.get("llm"):
        if not runtime["default"]:
            raise ApiError(400, "LLM_NOT_CONFIGURED", "请先分配需求模块的默认模型")
        llm_config = dict(runtime["default"], role_configs=runtime["roles"])
    if live and not (llm_config.get("api_key")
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
        max_rounds = int(payload.get("max_rounds", 2))
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_FIELD", "讨论轮次必须是整数") from None
    if not 1 <= max_rounds <= 4:
        raise ApiError(400, "INVALID_FIELD", "讨论轮次应在 1—4 之间")

    try:
        threshold = float(payload.get("threshold", 0.7))
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_FIELD", "共识阈值必须是数字") from None
    if not 0.3 <= threshold <= 1.0:
        raise ApiError(400, "INVALID_FIELD", "共识阈值应在 0.3—1.0 之间")

    discussion_mode = payload.get("discussion_mode", "auto")
    if discussion_mode not in ("auto", "full"):
        raise ApiError(400, "INVALID_FIELD", "讨论模式仅支持 auto 或 full")
    budget = payload.get("budget", {})
    if (not isinstance(budget, dict) or budget.keys() - {"calls", "tokens"}
            or any(type(n) is not int or not 1 <= n <= 10**12 for n in budget.values())
            or (backend == "mock" and budget)):
        raise ApiError(400, "INVALID_FIELD", "budget 仅支持真实后端的正整数 calls 和 tokens")
    cli_profiles = None
    if backend == "cli":
        from .cli_agent import configured_cli
        if not isinstance(payload.get("cli_roles", {}), dict):
            raise ApiError(400, "INVALID_FIELD", "cli_roles 必须是角色配置对象")
        try:
            cli_profiles = configured_cli(payload.get("cli_roles", {}))
        except ContractError as error:
            raise ApiError(400, error.code, error.message) from error

    signer = _clean_text(payload.get("confirmed_by", ""), field="确认人", limit=80)
    if flow == "spec" and not await_answers and not signer:
        raise ApiError(400, "MISSING_CONFIRMATION", "请填写确认人或启用交互式签核")
    return {"confirmed_by": signer or None, "idea": idea or case or "", "constraints": constraints, "answers": answers,
            "max_rounds": max_rounds, "threshold": round(threshold, 2),
            "flow": flow, "case": case, "live": live,
            "await_answers": await_answers, "answer_timeout": answer_timeout,
            "discussion_mode": discussion_mode,
            "llm": llm_config, "backend": backend, "cli_profiles": cli_profiles, "budget": budget}


# ---------------------------------------------------------------- HTTP 层



def _safe_run_dir(base: Path, run_id: str) -> Path | None:
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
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


def _discussion_view(board: dict[str, Any] | None, events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """把黑板与讨论事件折成前端要的 discussion 结构（历史运行也能回看讨论）。"""
    if not board:
        return None
    from .roles import DISCUSSION_ROLES
    from .specflow import DISCUSSION_STAGES

    seen = {row.get("stage") for row in events if row.get("stage")}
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
        "stages": [{"key": key, "label": label, "done": key in seen}
                   for key, label in DISCUSSION_STAGES],
        "roles": roles,
        "claims": claims,
        "assumptions": list(board.get("assumptions") or []),
        "objections": objections,
        "options": list(board.get("options") or []),
        "stances": board.get("stances") or {},
        "decisions": list(board.get("decisions") or []),
        "open_questions": list(board.get("open_questions") or []),
    }


def load_run(base: Path, run_id: str) -> dict[str, Any] | None:
    """把一个运行目录聚合成控制台需要的单份 payload。"""
    folder = _safe_run_dir(base, run_id)
    if folder is None:
        return None
    board = features = spec = events = None
    discussion_dir = None
    for candidate in sorted(folder.glob("discussion/*")):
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
    discussion = _discussion_view(board, events or []) or {}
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
        "snapshot": snapshot,
        "drafts": drafts,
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


def make_server(host: str, port: int, runs_dir: str | Path, *,
                quiet: bool = False, answer_timeout: float = 0.0) -> ThreadingHTTPServer:
    base = Path(runs_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    store = JobStore(base)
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
                    from .cli_agent import cli_settings
                    cli_catalog = None
                    try:
                        _, cli_catalog = cli_settings(probe=True)
                    except ContractError as error:
                        cli_ready, cli_reason = False, error.message
                    else:
                        cli_ready, cli_reason = True, ""
                    config = runtime
                    default = config["default"] if config is not None else {}
                    has_llm = bool(default) if config is not None else bool(
                        os.getenv("AI_API_KEY") or os.getenv("DASHSCOPE_API_KEY"))
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "mode": "mock",
                        "llm_configured": has_llm,
                        "cli_configured": cli_ready,
                        "cli_catalog": cli_catalog,
                        "cli_reason": cli_reason,
                        "llm_model": default.get("model") or os.getenv("AI_MODEL", "") if has_llm else "",
                        "runs_dir": str(base),
                    })
                elif route.path == "/api/case":
                    self._handle_case(parse_qs(route.query))
                elif route.path == "/api/job":
                    self._handle_job(parse_qs(route.query))
                elif route.path == "/api/job/events":
                    self._handle_job_events(parse_qs(route.query))
                elif route.path == "/api/runs":
                    self._send_json(HTTPStatus.OK, {"runs": scan_runs(base)})
                elif route.path == "/api/req/replay":
                    self._handle_replay(parse_qs(route.query, keep_blank_values=True))
                elif route.path == "/api/run":
                    query = parse_qs(route.query)
                    run_id = (query.get("id") or [""])[0]
                    payload = load_run(base, run_id)
                    if payload is None:
                        raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
                    self._send_json(HTTPStatus.OK, payload)
                elif route.path == "/api/download":
                    self._handle_download(parse_qs(route.query))
                else:
                    raise ApiError(404, "NOT_FOUND", f"找不到 {route.path}")
            except ApiError as error:
                self._send_error(error)

        def do_POST(self) -> None:  # noqa: N802
            nonlocal runtime
            route = urlparse(self.path)
            try:
                if route.path not in ("/api/generate", "/api/spec/answer", "/api/clarify",
                                      "/api/spec/confirm", "/api/llm/config", "/api/llm/test",
                                      "/api/job/pause", "/api/job/resume", "/api/job/answer",
                                      "/api/job/retry", "/api/job/cancel", "/api/job/extend-budget"):
                    raise ApiError(404, "NOT_FOUND", f"找不到 {route.path}")
                payload = self._read_json()
                if route.path == "/api/job/answer":
                    self._handle_job_answer(payload)
                    return
                if route.path in {"/api/job/retry", "/api/job/cancel", "/api/job/extend-budget"}:
                    job_id = payload.get("job_id") if isinstance(payload, dict) else None
                    job = store.get(job_id) if isinstance(job_id, str) else None
                    if job is None:
                        raise ApiError(404, "UNKNOWN_JOB", "找不到需求任务")
                    if route.path == "/api/job/cancel":
                        store.cancel(job)
                        self._send_json(200, {"job_id": job.id, "state": job.state})
                        return
                    try:
                        if route.path == "/api/job/extend-budget":
                            job.ledger.extend(payload.get("pause_id"))
                        else:
                            store.retry(job)
                    except ContractError as error:
                        raise ApiError(409, error.code, error.message) from error
                    self._send_json(200, {"job_id": job.id, "state": job.state})
                    return
                if route.path in {"/api/job/pause", "/api/job/resume"}:
                    job_id = payload.get("job_id") if isinstance(payload, dict) else None
                    job = store.get(job_id) if isinstance(job_id, str) else None
                    if job is None:
                        raise ApiError(404, "UNKNOWN_JOB", "找不到需求任务")
                    with store.lock:
                        if job.state not in {"queued", "running"}:
                            raise ApiError(409, "JOB_TERMINAL", "需求任务已结束")
                        job.set_paused(route.path.endswith("/pause"))
                    self._send_json(200, {"job_id": job.id, "paused": job.paused})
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
                job = store.create(**options)
                store.submit(job)
                self._send_json(HTTPStatus.ACCEPTED, {"job_id": job.id,
                                                      "state": job.state})
            except ApiError as error:
                self._send_error(error)

        def do_DELETE(self) -> None:  # noqa: N802
            route = urlparse(self.path)
            try:
                if route.path != "/api/run":
                    raise ApiError(404, "NOT_FOUND", f"找不到 {route.path}")
                query = parse_qs(route.query)
                run_id = (query.get("id") or [""])[0]
                target = _safe_run_dir(base, run_id)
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
                          "STALE_VERSION": 409, "NOT_EDITABLE": 422,
                          "INVALID_TEXT": 422}.get(error.code, 400)
                self._send_error(ApiError(status, error.code, error.message))
                return
            requirement_replay.record_spec(directory, "spec_updated")
            store.refresh_spec_status(run_id, status=result["status"],
                                      version=result["version"], hash_value=result["hash"])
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

        def _handle_spec_confirm(self, payload: Any) -> None:
            if not isinstance(payload, dict):
                raise ApiError(400, "INVALID_BODY", "请求体必须是对象")
            run_id = str(payload.get("run_id") or "").strip()
            directory = store.run_dir(run_id)
            if directory is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行")
            try:
                result = confirm_spec(directory, actor=str(payload.get("actor") or ""),
                                      reason=str(payload.get("reason") or ""))
            except ContractError as error:
                status = {"UNKNOWN_RUN": 404, "AUDIT_BLOCKED": 409,
                          "UNRESOLVED_QUESTION": 409}.get(error.code, 400)
                raise ApiError(status, error.code, error.message) from error
            store.refresh_spec_status(run_id, status=result["status"],
                                      version=result["version"], hash_value=result["hash"])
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
                {"id": row["id"], "text": row["text"], "blocking": row.get("blocking", True)}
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
            self._send_json(HTTPStatus.OK, result)

        def _handle_replay(self, query: dict[str, list[str]]) -> None:
            run_id = query.get("run_id", [""])[0]
            if not run_id:
                raise ApiError(400, "MISSING_RUN_ID", "需要 run_id")
            directory = _safe_run_dir(base, run_id)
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
                    if job.state in ("done", "error", "stopped"):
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
            run_dir = store.run_dir(run_id)
            if run_dir is None:
                raise ApiError(404, "UNKNOWN_RUN", "找不到该次运行，请先生成文档")

            if artifact:
                self._send_artifact(run_dir, artifact, run_id)
                return

            fmt = (query.get("format") or ["md"])[0]
            if fmt not in ("md", "html"):
                raise ApiError(400, "INVALID_FORMAT", "format 只支持 md 或 html")

            target = (run_dir / "proposal.md").resolve()
            if not target.is_relative_to(base) or not target.exists():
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
            if artifact not in ("spec-md", "spec-json", "spec-input", "question", "prd"):
                raise ApiError(400, "INVALID_ARTIFACT",
                               "artifact 只支持 spec-md、spec-json、spec-input、question、prd")
            if artifact == "prd":
                target = (run_dir / "prd.md").resolve()
                snapshot = _read_json(run_dir / "snapshot.json") or {}
                if not target.is_file() or not target.is_relative_to(base):
                    raise ApiError(404, "UNKNOWN_PRD", "当前运行没有正式 PRD")
                if snapshot.get("status") != "confirmed":
                    raise ApiError(409, "UNSIGNED_PRD", "快照已修改，须重新签核后导出 PRD")
                content_type = "text/markdown; charset=utf-8"
                import hashlib
                spec = _read_json(run_dir / "spec.json") or {}
                ref = spec.get("prd_ref") or {}
                if (ref.get("version") != snapshot.get("version")
                        or ref.get("hash") != hashlib.sha256(target.read_bytes()).hexdigest()):
                    raise ApiError(409, "STALE_PRD", "PRD 与签核版本不匹配，请重新核对")
                fallback = suffix = "prd.md"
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

            if not target.is_relative_to(base) or not target.exists():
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
            self._send_json(error.status,
                            {"error": {"code": error.code, "message": error.message}})

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            if not quiet:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] {fmt % args}", flush=True)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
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
