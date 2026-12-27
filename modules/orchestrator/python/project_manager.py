"""Single owner of the active runtime and project epoch on 8012."""
from contextlib import ExitStack, contextmanager
import re
import shutil
import time
from threading import Condition, RLock
from uuid import uuid4

from checkpoint_store import CheckpointStore
from project_store import ProjectStore
from requirements_client import ACTIVE, RequirementsClient


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 160:
        raise ValueError("工程名称须为 1–160 个字符")
    return value.strip()


class ProjectConflict(RuntimeError):
    status = status_code = 409

    def __init__(self, code, message):
        self.code = code
        super().__init__(f'{code}: {message}')


class ProjectManager:
    def __init__(self, output, *, agent_class=None, requirements_client=None, pause_timeout=45, **options):
        if agent_class is None:
            from agent import RealtimeAgent
            agent_class = RealtimeAgent
        self.agent_class = agent_class
        self.options = options
        self.lock = RLock()
        self._exclusive_op: dict | None = None
        self._in_flight = 0
        self._no_in_flight = Condition(self.lock)
        self.store = ProjectStore(output)
        self.checkpoints = CheckpointStore(self.store)
        self.requirements = requirements_client if requirements_client is not None else RequirementsClient()
        self.pause_timeout = pause_timeout
        self._remote_pending = None
        index = self.store.index()
        if index["active_project_id"]:
            self.checkpoints.recover(index["active_project_id"])
            index = self.store.index()
        self.projects = {p["project_id"]: self.store.meta(p["project_id"])
                         for p in index["projects"]}
        self.active_project_id = index["active_project_id"]
        self.active_epoch = index["active_epoch"]
        self.agent = None
        if self.active_project_id:
            self._available(self.active_project_id)
            self.agent = self._open(self.active_project_id)
            try:
                meta = self.projects[self.active_project_id]
                if not self.agent.started and meta.get("req_job_id") and meta["lifecycle"] in {"running", "pausing", "paused"}:
                    self.agent.request_pause(include_idle=True)
                    self.agent.interrupted = True
                elif meta["lifecycle"] == "interrupted":
                    self.agent.interrupted = True
                    self.agent.global_paused = True
                self._persist()
            except Exception:
                self.agent.close()
                raise

    def _open(self, pid):
        agent = self.agent_class.from_project(self.store, pid, **self.options)
        agent.checkpoint_store = self.checkpoints
        self._bind(agent, self.projects[pid])
        return agent

    @staticmethod
    def _bind(agent, meta):
        with agent.lock:
            if agent.request_context.get("req_job_id") != meta.get("req_job_id"):
                agent.request_context.pop("req_job", None)
            agent.request_context.update({k: meta.get(k) for k in ("req_job_id", "req_run_id", "idea")})

    def _available(self, pid):
        self.store.directory(pid)
        if pid not in self.projects:
            raise FileNotFoundError("工程不存在")
        if self.projects[pid]["archived"]:
            raise RuntimeError("请先取消归档")

    @contextmanager
    def exclusive_operation(self, op_type, project_id=None, *, headers=None):
        with self.lock:
            if self._exclusive_op:
                raise ProjectConflict('CHANGE_WRITER_ACTIVE', '另一个工程写操作正在进行')
            if headers is not None and self.conflict(headers):
                raise ProjectConflict('PROJECT_CONTEXT_CHANGED', '活跃工程已改变')
            token = dict(op_type=op_type, op_id=uuid4().hex,
                         project_id=project_id or self.active_project_id)
            self._exclusive_op = token
        try:
            yield token
        finally:
            with self.lock:
                if self._exclusive_op is token:
                    self._exclusive_op = None

    def require_project_context(self, headers):
        with self.lock:
            if (not self.active_project_id or not headers or self.conflict(headers)
                    or not all(key in headers for key in ('X-IdeaFlow-Project', 'X-IdeaFlow-Epoch'))):
                raise ProjectConflict('PROJECT_CONTEXT_CHANGED', '请刷新工程上下文后重试')
            return self.context()

    def reset(self, pid=None):
        with self.exclusive_operation('reset', pid):
            self._active(pid or self.active_project_id)
            self._wait_in_flight()
            result = self.agent.reset()
            self.agent.persist_session()
            self._persist()
            return result

    def context(self):
        return dict(active_project_id=self.active_project_id, active_epoch=self.active_epoch)

    def conflict(self, headers):
        for name, expected in (("X-IdeaFlow-Project", self.active_project_id),
                               ("X-IdeaFlow-Epoch", self.active_epoch)):
            if name in headers and headers[name] != str(expected):
                return {"error": dict(code="PROJECT_CONTEXT_CHANGED",
                                      message="活跃工程已改变，请刷新后重试", **self.context())}

    def refresh_pause(self):
        with self.lock:
            if self._remote_pending:
                try:
                    if self.requirements.wait_quiescent(self._remote_pending, 0):
                        self._remote_pending = None
                except (RuntimeError, OSError):
                    return
            if self.agent and self.projects[self.active_project_id]["lifecycle"] == "pausing":
                if not self._remote_pending and self.agent.wait_quiescent(0):
                    self.agent.persist_session()
                self.sync_lifecycle()

    def progress_fields(self):
        agent = self.agent
        lifecycle = "idle"
        if agent and (agent.started or agent.global_paused or self.projects[self.active_project_id].get("req_job_id")):
            if agent.interrupted:
                lifecycle = "interrupted"
            elif agent.global_paused:
                lifecycle = "paused" if not self._remote_pending and agent.wait_quiescent(0) else "pausing"
            else:
                lifecycle = "running"
        return dict(project_id=self.active_project_id, active_epoch=self.active_epoch,
                    lifecycle=lifecycle, execution_held=bool(agent and agent._execution_held))

    def listing(self):
        with self.lock:
            rows = [dict(row) for row in self.projects.values()]
            for row in rows:
                row["active_checkpoint_id"] = self.checkpoints.listing(row["project_id"])["active_checkpoint_id"]
                if row["project_id"] == self.active_project_id:
                    row["lifecycle"] = self.progress_fields()["lifecycle"]
            return dict(projects=rows, **self.context())

    def sync_lifecycle(self):
        with self.lock:
            if self.agent:
                meta = self.projects[self.active_project_id]
                if (meta["lifecycle"] != self.progress_fields()["lifecycle"] or
                        meta["active_checkpoint_id"] != self.checkpoints.listing(self.active_project_id)["active_checkpoint_id"]):
                    self._persist()

    def _persist(self):
        if self.agent:
            meta = self.projects[self.active_project_id]
            meta["active_checkpoint_id"] = self.checkpoints.listing(self.active_project_id)["active_checkpoint_id"]
            meta["lifecycle"] = self.progress_fields()["lifecycle"]
            self.store.write_meta(meta)
        self.store.write_index(self.listing())

    def create(self, name="未命名工程", idea="", switch=True, *, headers=None):
        with self.exclusive_operation('create', headers=headers):
            if not isinstance(idea, str) or type(switch) is not bool:
                raise ValueError("idea 须为字符串，switch 须为布尔值")
            pid = "prj_" + uuid4().hex
            run = "req_" + uuid4().hex
            meta = dict(project_id=pid, name=_name(name), idea=idea, archived=False,
                        lifecycle="idle", req_run_id=run, req_run_ids=[run],
                        req_job_id=None, active_checkpoint_id=None)
            self.store.initialize(meta)
            self.projects[pid] = meta
            self._persist()
            if switch:
                try:
                    return self._switch(pid)
                except Exception:
                    if self.active_project_id != pid:
                        self.projects.pop(pid, None)
                        shutil.rmtree(self.store.directory(pid), ignore_errors=True)
                        self._persist()
                    raise
            return dict(project=dict(meta), **self.context())

    def ensure_agent(self):
        with self.lock:
            if self.agent is not None:
                return self.agent
            if not self.projects:
                self.create(name="默认工程")
                return self.agent
            target = self.active_project_id
            if not target or target not in self.projects or self.projects[target]["archived"]:
                target = next((pid for pid, meta in self.projects.items() if not meta["archived"]), None)
            if not target:
                self.create(name="默认工程")
                return self.agent
            self.agent = self._open(target)
            self.active_project_id = target
            self._persist()
            return self.agent

    @contextmanager
    def request_agent(self, headers, *, writer=None):
        with ExitStack() as stack:
            with self.lock:
                conflict = self.conflict(headers)
                operation = self._exclusive_op
                if operation and (writer or operation['op_type'] in {'switch', 'create', 'rollback', 'reset', 'close', '/api/reset'}):
                    raise ProjectConflict('CHANGE_WRITER_ACTIVE', '工程写操作正在进行')
                if not conflict:
                    agent = self.ensure_agent()
                    if writer:
                        stack.enter_context(self.exclusive_operation(writer))
                    self._in_flight += 1
            if conflict:
                yield None, conflict
                return
            try:
                yield agent, None
            finally:
                with self.lock:
                    self._in_flight -= 1
                    if self._in_flight == 0:
                        self._no_in_flight.notify_all()

    def _wait_in_flight(self, timeout=None):
        wait = self.pause_timeout if timeout is None else timeout
        with self._no_in_flight:
            if not self._no_in_flight.wait_for(lambda: self._in_flight == 0, timeout=wait):
                raise RuntimeError("当前工程有请求正在执行，请稍后再操作")

    def update(self, pid, changes, *, headers=None):
        with self.exclusive_operation('update', pid, headers=headers):
            return self._update(pid, changes)

    def _update(self, pid, changes):
        with self.lock:
            self.store.directory(pid)
            if pid not in self.projects:
                raise FileNotFoundError
            if not changes or changes.keys() - {"name", "archived", "req_run_id", "req_job_id", "idea"}:
                raise ValueError("未知工程字段")
            meta = dict(self.projects[pid])
            for key in ("req_run_id", "req_job_id"):
                if key not in changes:
                    continue
                value = changes[key]
                if key == "req_job_id" and value in (None, ""):
                    value = None
                elif (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value)
                      or re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", value, re.I)):
                    raise ValueError("非法需求标识")
                if value and any(other != pid and (value.lower() in {
                        rid.lower() for rid in p["req_run_ids"]} if key == "req_run_id"
                        else value == p.get(key)) for other, p in self.projects.items()):
                    raise RuntimeError("需求标识已绑定其他工程")
                meta[key] = value
            if "req_run_id" in changes:
                meta["req_run_ids"] = list(dict.fromkeys([*meta["req_run_ids"], meta["req_run_id"]]))
            if "idea" in changes:
                if not isinstance(changes["idea"], str):
                    raise ValueError("idea 须为字符串")
                meta["idea"] = changes["idea"]
            if "name" in changes:
                meta["name"] = _name(changes["name"])
            if "archived" in changes:
                archived = changes["archived"]
                if type(archived) is not bool:
                    raise ValueError("archived 须为布尔值")
                if archived and pid == self.active_project_id:
                    raise RuntimeError("请先切换到其他工程")
                meta["archived"] = archived
                meta["lifecycle"] = ("archived" if archived else
                                     "paused" if self.store.session(pid).get("started") else "idle")
            previous = self.projects[pid]
            if pid == self.active_project_id and previous.get("req_job_id") and (
                    meta.get("req_job_id") != previous["req_job_id"] or
                    meta["req_run_id"] != previous["req_run_id"]):
                jid = self._live_job()
                if jid:
                    self.requirements.pause(jid)
                    if not self.requirements.wait_quiescent(jid, self.pause_timeout):
                        raise RuntimeError("旧需求任务尚未静止，不能更换绑定")
                self._remote_pending = None
                if "req_job_id" not in changes:
                    meta["req_job_id"] = None
            self.store.write_meta(meta)
            self.projects[pid] = meta
            if pid == self.active_project_id:
                self._bind(self.agent, meta)
                self.agent.persist_session()
            self._persist()
            return dict(project=dict(meta), **self.context())

    def _active(self, pid):
        self._available(pid)
        if pid != self.active_project_id or not self.agent:
            raise RuntimeError("请先切换到目标工程")

    def _live_job(self):
        meta = self.projects[self.active_project_id]
        jid = meta.get("req_job_id")
        if jid:
            try:
                job = self.requirements.status(jid)
            except ConnectionRefusedError:
                if self._remote_pending:
                    raise RuntimeError("无法确认需求任务已暂停") from None
                return None
            if job and job["state"] in ACTIVE:
                if job.get("run_id") and job["run_id"] != meta["req_run_id"]:
                    raise RuntimeError("需求任务与工程运行目录不匹配")
                return jid

    def _drain(self, timeout, *, switching=False):
        deadline = time.monotonic() + timeout
        agent = self.agent
        bound = self.projects[self.active_project_id].get("req_job_id")
        agent.request_pause(draining=True, include_idle=bool(bound or not switching))
        try:
            jid = self._live_job()
            self._remote_pending = jid
            if jid:
                self.requirements.pause(jid)
                if self.requirements.wait_quiescent(jid, max(0, deadline - time.monotonic())):
                    self._remote_pending = None
            quiet = agent.wait_quiescent(max(0, deadline - time.monotonic())) and not self._remote_pending
            if quiet:
                agent.persist_session()
            self._persist()
            if not quiet and switching:
                raise RuntimeError("任务仍在收尾，工程未静止")
            return quiet
        except Exception:
            agent.request_pause(draining=False)
            raise

    def _result(self, pid):
        with self.agent.lock:
            progress = self.agent.enrich_progress({**self.agent.snapshot(), "edges": self.agent.edges})
            progress.update(self.progress_fields())
        return dict(project=dict(self.projects[pid]), progress=progress, **self.context())

    def pause(self, pid, *, headers=None):
        with self.exclusive_operation('pause', pid, headers=headers):
            self._active(pid)
            quiet = self._drain(min(0.3, self.pause_timeout))
            return dict(self._result(pid), lifecycle="paused" if quiet else "pausing",
                        paused=quiet, quiescent=quiet)

    def resume(self, pid, *, headers=None):
        with self.exclusive_operation('resume', pid, headers=headers):
            self._active(pid)
            self.agent._guard_recovery()
            if self.agent.global_paused and not self.agent.wait_quiescent(0):
                raise RuntimeError("暂停尚未完成")
            jid = self._live_job()
            extra = {}
            meta = self.projects[pid]
            resume_run = getattr(self.requirements, "resume_run", None)
            if jid:
                self.requirements.resume(jid)
            elif (not self.agent.started and meta.get("req_run_id") and resume_run
                  and (self.agent.interrupted or self.agent.global_paused
                       or meta["lifecycle"] in {"interrupted", "paused"})):
                try:
                    result = resume_run(meta["req_run_id"])
                except ConnectionRefusedError as exc:
                    raise RuntimeError("需求服务不可达，无法续跑") from exc
                if result.get("job_id"):
                    extra.update(req_job_id=result["job_id"], resumed_from_disk=True)
                elif result.get("already_done"):
                    extra.update(already_done=True)
                else:
                    raise RuntimeError("需求服务未确认续跑")
                meta["req_job_id"] = result.get("job_id")
                self._bind(self.agent, meta)
            self._remote_pending = None
            self.agent.resume_project()
            self._persist()
            return dict(self._result(pid), lifecycle=self.progress_fields()["lifecycle"], paused=False, **extra)

    def list_checkpoints(self, pid):
        with self.lock:
            self._available(pid)
            index = self.checkpoints.listing(pid)
            rows = index["checkpoints"]
            for row in rows:
                row.setdefault("scope", "orchestrator")
                row.setdefault("req_checkpoint_id", None)
                row["source"] = "orchestrator"
            rid = self.projects[pid].get("req_run_id")
            listing = getattr(self.requirements, "list_checkpoints", None)
            if rid and listing:
                try:
                    remote = listing(rid) or {}
                except ConnectionRefusedError:
                    remote = {}
                linked = {row["req_checkpoint_id"] for row in rows}
                rows.extend(dict(row, source="requirements", scope="requirements", project_id=pid)
                            for row in remote.get("checkpoints", []) if row["checkpoint_id"] not in linked)
                rows.sort(key=lambda row: row["created_at"])
            return index

    def _capture(self, pid, state, stage, name=None):
        rid = self.projects[pid].get("req_run_id")
        capture = getattr(self.requirements, "create_checkpoint", None)
        linked = None
        if rid and capture:
            try:
                linked = capture(rid, stage=stage, name=name)
            except ConnectionRefusedError:
                pass
        scope = "orchestrator"
        if linked:
            scope = "combined" if self.agent.started else "requirements"
        return self.checkpoints.create(pid, state, stage, name, scope=scope,
                                       req_checkpoint_id=linked["checkpoint_id"] if linked else None)

    def checkpoint(self, pid, body, *, headers=None):
        with self.exclusive_operation('checkpoint', pid, headers=headers):
            self._active(pid)
            name = _name(body.get("name"))
            changes = {k: body[k] for k in ("req_run_id", "req_job_id", "idea") if k in body}
            if changes:
                self._update(pid, changes)
            agent = self.agent
            if not agent.wait_quiescent(self.pause_timeout):
                raise RuntimeError("任务仍在执行，暂时无法存档")
            with agent._checkpoint_boundary():
                state = agent.export_state()
                job = body.get("req_job")
                if isinstance(job, dict):
                    summary = {k: job[k] for k in ("id", "idea", "state", "paused", "live")
                               if isinstance(job.get(k), (str, bool))}
                    if isinstance(job.get("constraints"), list):
                        summary["constraints"] = [v for v in job["constraints"] if isinstance(v, str)]
                    live = job.get("live_progress")
                    if isinstance(live, dict):
                        summary["live_progress"] = {k: live[k] for k in
                            ("phase", "substage", "round", "spec_step") if isinstance(live.get(k), (str, int))}
                    state["request_context"]["req_job"] = summary
                meta = self._capture(pid, state, "manual", name)
            self._persist()
            return meta

    def rollback(self, pid, cid, *, headers=None):
        with self.exclusive_operation('rollback', pid, headers=headers):
            self._active(pid)
            self._wait_in_flight()
            pure = isinstance(cid, str) and cid.startswith("rcp_")
            if pure and not re.fullmatch(r"rcp_[0-9a-f]{32}", cid):
                raise ValueError("非法需求检查点 ID")
            target = None if pure else self.checkpoints.find(pid, cid)
            self._drain(self.pause_timeout, switching=True)
            old, epoch, meta = self.agent, self.active_epoch, self.projects[pid]
            replacement = req_res = None
            remote_restore = getattr(self.requirements, "rollback", None)
            rid = meta.get("req_run_id") if pure else target.get("req_run_id")
            linked = cid if pure else target.get("req_checkpoint_id")
            try:
                protection = self._capture(pid, old.export_state(), "pre_rollback")
                evidence = old.iteration_store.archive_tacc_evidence(
                    old.iteration_id, self.store.directory(pid) / 'workspace-tacc-control',
                    (old.delivery_checks or {}).get('final_review'))
                self.options["backend"] = old.backend
                transaction = (self.checkpoints.reset_project_runtime(pid, {}, cid) if pure
                               else self.checkpoints.restore(pid, cid))
                with transaction as state:
                    if linked:
                        if not rid or not remote_restore:
                            raise RuntimeError("无法恢复关联需求检查点")
                        req_res = remote_restore(rid, linked)
                        if not req_res or not req_res.get("checkpoint"):
                            raise RuntimeError("需求回退失败")
                    context = dict(state.get("request_context", {}))
                    if not state.get("started"):
                        context["req_job_id"] = None
                    self.projects[pid] = dict(meta, **{k: context.get(k) for k in
                        ("req_run_id", "req_job_id", "idea") if k in context})
                    replacement = self._open(pid)
                    if pure:
                        target = req_res["checkpoint"]
                        replacement.global_paused = bool(req_res.get("resumable"))
                    replacement.iteration_start_seq = replacement.seq + 1
                    replacement.feedback_revision = max(old.feedback_revision, replacement.feedback_revision) + 1
                    replacement.delivery_seq = max(old.delivery_seq, replacement.delivery_seq,
                                                   old.iteration_store.ledger()['delivery_seq'])
                    replacement.persist_session()
                    with self.lock:
                        self.agent = replacement
                        self.active_epoch += 1
                    self._persist()
            except Exception:
                if replacement:
                    replacement.close()
                self.agent, self.active_epoch, self.projects[pid] = old, epoch, meta
                old.request_pause(draining=False)
                if req_res and req_res.get("pre_rollback_checkpoint_id"):
                    remote_restore(rid, req_res["pre_rollback_checkpoint_id"])
                raise
            old.close()
            target_iter = replacement.iteration_id if getattr(replacement, "_upgrade", None) else None
            replacement.iteration_store.finish_rollback(
                cid, evidence, replacement.delivery_seq, target_iteration_id=target_iter)
            replacement._recover_iterations()
            replacement.persist_session()
            return dict(self._result(pid), checkpoint=target, pre_rollback_checkpoint_id=protection["checkpoint_id"],
                        scope=target.get("scope", "orchestrator"), req_rollback=req_res,
                        resumable=bool(req_res and req_res.get("resumable")))

    def _stop(self):
        if not self.agent:
            return
        self._wait_in_flight()
        # An already queued resume must not restart dispatch during the drain.
        self._drain(self.pause_timeout, switching=True)
        self.options["backend"] = self.agent.backend
        self.agent.close()
        self.agent = None

    def switch(self, pid, *, headers=None):
        with self.exclusive_operation('switch', pid, headers=headers):
            return self._switch(pid)

    def _switch(self, pid):
        self._available(pid)
        if pid != self.active_project_id:
            old, epoch = self.active_project_id, self.active_epoch
            self._stop()
            try:
                replacement = self._open(pid)
                with self.lock:
                    self.agent = replacement
                    self.active_project_id = pid
                    self.active_epoch += 1
                self._persist()
            except Exception:
                if self.agent:
                    self.agent.close()
                self.active_project_id, self.active_epoch = old, epoch
                try:
                    self.agent = self._open(old) if old else None
                except Exception:
                    self.agent = None
                raise
        return self._result(pid)

    def close(self):
        with self.exclusive_operation('close'):
            self._stop()

    def route(self, method, path, body, *, headers=None):
        if not isinstance(body, dict):
            raise ValueError("需要 JSON 对象")
        if path == "/api/projects":
            if method == "GET":
                self.refresh_pause()
                return 200, self.listing()
            if method == "POST":
                if body.keys() - {"name", "idea", "switch"}:
                    raise ValueError("未知工程字段")
                return 201, self.create(**body, headers=headers)
        match = re.fullmatch(r"/api/projects/([^/]+)(/switch|/pause|/resume|/checkpoints|/rollback)?", path)
        if match:
            pid, action = match.groups()
            if method == "POST" and action in {"/switch", "/pause", "/resume"}:
                return 200, getattr(self, action[1:])(pid, headers=headers)
            if action == "/checkpoints":
                self._available(pid)
                if method == "GET":
                    return 200, self.list_checkpoints(pid)
                if method == "POST":
                    return 201, {"checkpoint": self.checkpoint(pid, body, headers=headers)}
            if action == "/rollback" and method == "POST":
                return 200, self.rollback(pid, body.get("checkpoint_id"), headers=headers)
            if method == "PATCH" and not action:
                return 200, self.update(pid, body, headers=headers)
        raise FileNotFoundError
