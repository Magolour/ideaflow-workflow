"""两个上游的演示替身（仅用于联调与走查，不属于交付链路）。

为什么有这个文件：成员 2/3/4 的接口（/api/job 的 stances、/api/graph/edit、/api/replay、
/api/summary、artifact/evidence、delivery）在 D1–D2 还没全部落地。页面按契约先搭起来，
需要一个「字段齐全」的上游来验证：三栏布局、九阶段、依赖图、检查器、交付看板、回放。
接口通了就直接换成真上游，页面不用改。

    python modules/visualization/demo_upstreams.py --orchestrator 8100 --requirements 8101
    python modules/visualization/server.py --orchestrator http://127.0.0.1:8100 \
        --requirements http://127.0.0.1:8101 --port 8080

数据严格按文档 6.1 / 6.2 / 6.3 / 6.4 / 6.7 的字段口径；没有的字段一律不造。
"""

from __future__ import annotations

import argparse
import copy
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TS = "2026-11-26T10:%02d:%02d+08:00"


def ts(minute: int, second: int = 0) -> str:
    return TS % (minute, second)


# ---------------------------------------------------------------- 编排器数据
TASKS = [
    {"task_id": "T-01", "name": "账号与登录", "status": "done", "attempts": 0, "kind": "code",
     "suggested_role": "ai", "priority": "high", "deliverable": "登录接口与页面",
     "acceptance_items": ["手机号登录可用", "会话 7 天有效"], "requirement_refs": ["R-01"],
     "design_refs": ["M-01"], "depends_on": [], "write_paths": ["api/auth", "web/login"],
     "estimate_days": 2, "started_at": ts(2, 5), "finished_at": ts(4, 11),
     "artifact_ids": ["ART-0001"],
     "evidence": [{"artifact_id": "ART-0001", "kind": "file", "command": "pytest tests/test_auth.py -q",
                   "exit_code": 0, "stdout_tail": "8 passed in 2.1s", "duration_ms": 2100,
                   "environment": "python 3.12 / windows",
                   "content_hash": "sha256:6f1c0a9be2d84f7c9c5e2f0b3a1d"}]},
    {"task_id": "T-02", "name": "图书列表", "status": "done", "attempts": 1, "kind": "code",
     "suggested_role": "ai", "priority": "high", "deliverable": "列表与筛选",
     "acceptance_items": ["按学院筛选", "分页 20 条"], "requirement_refs": ["R-02", "R-03"],
     "design_refs": ["M-02"], "depends_on": ["T-01"], "write_paths": ["web/books"],
     "estimate_days": 3, "started_at": ts(5, 0), "finished_at": ts(9, 40),
     "artifact_ids": ["ART-0002"],
     "evidence": [{"artifact_id": "ART-0002", "kind": "file", "command": "pytest tests/test_listing.py -q",
                   "exit_code": 0, "stdout_tail": "12 passed in 3.4s", "duration_ms": 3400,
                   "environment": "python 3.12 / windows",
                   "content_hash": "sha256:1b7d3c5e9f0a2c4d6e8f0a1b2c3d"}]},
    {"task_id": "T-03", "name": "订单与自提", "status": "review", "attempts": 0, "kind": "code",
     "suggested_role": "ai", "priority": "high", "deliverable": "订单接口、自提码生成",
     "acceptance_items": ["下单后 60 秒内生成自提码"], "requirement_refs": ["R-03"],
     "design_refs": ["M-05"], "depends_on": ["T-02"], "write_paths": ["api/order", "api/pickup"],
     "estimate_days": 5, "started_at": ts(10, 2), "finished_at": None,
     "artifact_ids": ["ART-0003"]},
    {"task_id": "T-04", "name": "搜索与筛选", "status": "done", "attempts": 0, "kind": "code",
     "suggested_role": "ai", "priority": "medium", "deliverable": "搜索服务",
     "acceptance_items": ["书名命中", "100ms 内返回"], "requirement_refs": ["R-04"],
     "design_refs": ["M-04"], "depends_on": ["T-01"], "write_paths": ["api/search"],
     "estimate_days": 2, "started_at": ts(5, 30), "finished_at": ts(8, 10),
     "artifact_ids": ["ART-0004"],
     "evidence": [{"artifact_id": "ART-0004", "kind": "file", "command": "pytest tests/test_search.py -q",
                   "exit_code": 1, "stdout_tail": "3 failed, 5 passed in 4.0s", "duration_ms": 4000,
                   "environment": "python 3.12 / windows",
                   "content_hash": "sha256:9a8b7c6d5e4f3a2b1c0d9e8f7a6b"}]},
    {"task_id": "T-05", "name": "评价与信用", "status": "pending", "attempts": 0, "kind": "review",
     "suggested_role": "human", "priority": "medium", "deliverable": "评价规则与人工校验记录",
     "acceptance_items": ["评价不可撤销", "信用分规则评审通过"], "requirement_refs": ["R-05"],
     "design_refs": ["M-06"], "depends_on": ["T-03"], "write_paths": [],
     "estimate_days": 1, "started_at": None, "finished_at": None, "artifact_ids": []},
    {"task_id": "T-06", "name": "集成与验收", "status": "pending", "attempts": 0, "kind": "test",
     "suggested_role": "ai", "priority": "high", "deliverable": "验收用例与回归报告",
     "acceptance_items": ["主流程走通", "回归全绿"], "requirement_refs": ["R-06"],
     "design_refs": ["M-07"], "depends_on": ["T-03", "T-04"], "write_paths": ["tests"],
     "estimate_days": 2, "started_at": None, "finished_at": None, "artifact_ids": []},
]
EDGES = [
    {"from": "T-01", "to": "T-02", "type": "force", "reason": "登录先行"},
    {"from": "T-01", "to": "T-04", "type": "force"},
    {"from": "T-02", "to": "T-03", "type": "force"},
    {"from": "T-02", "to": "T-06", "type": "data", "reason": "验收引用列表接口契约"},
    {"from": "T-03", "to": "T-05", "type": "force"},
    {"from": "T-03", "to": "T-06", "type": "force"},
    {"from": "T-04", "to": "T-06", "type": "resource", "reason": "共用图片存储配额（不阻塞）"},
]
LAYERS = [["T-01"], ["T-02", "T-04"], ["T-03"], ["T-05", "T-06"]]
DECISIONS = [
    {"decision_id": "DEC-0001", "target_type": "task", "target_id": "T-01", "target_version": 1,
     "action": "approve", "actor": "human:组长", "reason": "登录方案确认", "created_at": ts(4, 20)},
    {"decision_id": "DEC-0002", "target_type": "task", "target_id": "T-02", "target_version": 1,
     "action": "return", "return_to": "plan", "actor": "human:组长",
     "reason": "筛选缺少学院维度", "affected_ids": ["T-02", "T-03"], "created_at": ts(6, 30)},
]
PLAN_REVIEW = {
    "plan_id": "PLAN-SPEC-2026-001", "spec_ref": {"spec_id": "SPEC-2026-001", "version": 2},
    "counts": {"total": 2, "blocking": 2},
    "issues": [
        {"code": "TASK_SPLIT", "severity": "major", "task_id": "T-03",
         "message": "估时 5 天超出粒度上限，建议按接口拆分"},
        {"code": "TEST_MISSING", "severity": "major", "task_id": "T-04",
         "message": "code 任务缺少对应 test 任务"},
    ],
}
EVENTS = [
    ("system", "instance", "INST-2026-0001", "created", "实例创建，绑定计划 PLAN-SPEC-2026-001（规格 SPEC-2026-001 v2）"),
    ("system", "spec", "SPEC-2026-001", "spec_confirmed", "设计规格 v2 已确认，7 个模块"),
    ("system", "plan", "PLAN-SPEC-2026-001", "plan_validated", "计划校验通过：6 个任务、7 条依赖、4 层、无环"),
    ("system", "graph", "G-v1.0", "graph_built", "建图完成：6 个任务、4 个并行组"),
    ("system", "task", "T-01", "task_dispatched", "派发 账号与登录（ai）"),
    ("human:组长", "instance", "INST-2026-0001", "human_gate_exited", "approve T-01：登录方案确认"),
    ("system", "task", "T-01", "task_done", "登录接口与页面完成"),
    ("system", "task", "T-02", "task_dispatched", "派发 图书列表（ai）"),
    ("human:组长", "instance", "INST-2026-0001", "human_gate_exited", "return T-02：筛选缺少学院维度"),
    ("system", "task", "T-02", "task_reopened", "退回后重做：筛选补充学院维度"),
    ("system", "task", "T-02", "task_done", "列表与筛选完成"),
    ("system", "task", "T-04", "task_done", "搜索服务完成（evidence exit 1）"),
    ("system", "task", "T-03", "task_dispatched", "派发 订单与自提（ai）"),
    ("system", "task", "T-03", "task_review_entered", "订单与自提 进入待复核"),
    ("system", "instance", "INST-2026-0001", "human_gate_entered", "计划审批：PLAN-SPEC-2026-001 已批准，开始派发"),
    ("system", "task", "T-03", "human_gate_entered", "人工节点 T-03：订单与自提，等待人工复核"),
]


def now_seq() -> int:
    return len(EVENTS)


class Orchestrator:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tasks = copy.deepcopy(TASKS)
        self.edges = copy.deepcopy(EDGES)
        self.layers = copy.deepcopy(LAYERS)
        self.decisions = copy.deepcopy(DECISIONS)
        self.events = []
        self.plan_version = 3
        self.status = "waiting_human"
        self.waiting_on = {"gate_type": "task_execution", "waiting_for": "human",
                           "object_id": "T-03", "since": ts(12, 40)}
        self.delivery = None
        self.log = []
        for i, (actor, otype, oid, action, detail) in enumerate(EVENTS, 1):
            self._emit(actor, otype, oid, action, detail, minute=1 + i)

    # ---------- 基础 ----------
    def _emit(self, actor, object_type, object_id, action, detail, minute=None):
        seq = len(self.log) + 1
        self.log.append({"seq": seq, "ts": ts(minute if minute is not None else 13, min(59, seq)),
                         "actor": actor, "object_type": object_type,
                         "object_id": object_id, "action": action, "detail": detail})
        return self.log[-1]

    def _find(self, task_id):
        return next((t for t in self.tasks if t["task_id"] == task_id), None)

    def snapshot(self):
        done = sum(1 for t in self.tasks if t["status"] == "done")
        failed = sum(1 for t in self.tasks if t["status"] == "failed")
        blocked = sum(1 for t in self.tasks if t["status"] == "blocked")
        skipped = sum(1 for t in self.tasks if t["status"] == "skipped")
        running = sum(1 for t in self.tasks if t["status"] == "running")
        total = len(self.tasks)
        terminal = done + skipped
        return {
            "instance_id": "INST-2026-0001", "status": self.status,
            "mode": "mock", "model": "fixture/deepseek-chat",
            "plan_id": "PLAN-SPEC-2026-001", "plan_version": self.plan_version,
            "spec_version": "SPEC-2026-001 v2", "list_version": "v1.3",
            "graph_id": f"G-v1.{self.plan_version}", "phase": "plan",
            "storage": "sqlite + jsonl", "started_at": ts(1, 0),
            "finished_at": ts(20, 0) if self.status == "completed" else None,
            "total": total, "done": done, "failed": failed, "blocked": blocked,
            "skipped": skipped, "running": running, "pending": total - terminal - failed - blocked - running,
            "percent": round(100 * terminal / total, 1) if total else 0,
            "waiting_on": self.waiting_on, "last_error": "",
            "analysis": "计划来自 spec（plan_adapter）：6 个任务、4 个并行组；resource 边不参与分层",
            "plan_review": copy.deepcopy(PLAN_REVIEW),
            "tasks": copy.deepcopy(self.tasks), "edges": copy.deepcopy(self.edges),
            "layers": copy.deepcopy(self.layers), "decisions": copy.deepcopy(self.decisions),
            "delivery": copy.deepcopy(self.delivery),
        }

    # ---------- 人工操作 ----------
    def human_op(self, packet):
        action = str(packet.get("action") or "")
        reason = str(packet.get("reason") or "")
        operator = str(packet.get("operator") or "web")
        task_id = packet.get("task_id") or packet.get("object_id")
        target_type = str(packet.get("target_type") or "task")
        # 夹具专用：一键跑完，用来演示交付看板（真实编排器没有这个事件）
        if packet.get("type") == "demo_complete_all":
            for task in self.tasks:
                task["status"] = "done"
            self.delivery = {
                "delivery_id": "DLV-2026-001", "instance_id": "INST-2026-0001",
                "plan_id": "PLAN-SPEC-2026-001",
                "items": [{"task_id": t["task_id"], "artifact_ids": t.get("artifact_ids") or [],
                           "acceptance": ("failed" if any(int(e.get("exit_code") or 0) != 0
                                                          for e in (t.get("evidence") or []))
                                          else ("passed" if t.get("evidence") else "unverified"))}
                          for t in self.tasks],
                "status": "draft", "created_at": ts(20, 0),
            }
            self.status = "delivery_pending"
            self.waiting_on = {"gate_type": "delivery_confirm", "waiting_for": "human",
                               "object_id": "DLV-2026-001", "since": ts(20, 5)}
            self._emit("system", "instance", "INST-2026-0001", "delivery_created",
                       "全部任务终态，生成交付记录 DLV-2026-001，等待人工确认")
            return 202, {"accepted": 1}
        if action in {"reject", "return", "skip", "terminate"} and not reason:
            return 400, {"error": "REASON_REQUIRED", "message": "退回/跳过/终止必须填写理由", "details": {}}
        if target_type == "delivery":
            self._decide("delivery", "DLV-2026-001", action, operator, reason)
            if action in {"approve"}:
                self.delivery["status"] = "confirmed"
                self.delivery["decided_by"] = f"human:{operator}"
                self.delivery["decided_at"] = ts(21, 5)
                self.status = "completed"
                self.waiting_on = None
                self._emit(f"human:{operator}", "instance", "INST-2026-0001",
                           "delivery_confirmed", "交付确认 DLV-2026-001，实例完成")
            else:
                self.delivery["status"] = "rejected"
                self.delivery["decided_by"] = f"human:{operator}"
                self._emit(f"human:{operator}", "instance", "INST-2026-0001",
                           "delivery_rejected", f"交付退回：{reason}")
            return 202, {"accepted": 1}

        task = self._find(task_id) if task_id else None
        if action in {"pause", "resume"}:
            if not task:
                return 400, {"error": "INVALID_TASK", "message": "任务不存在", "details": {"task_id": task_id}}
            if action == "pause":
                task["status"] = "blocked"
                self._emit(f"human:{operator}", "task", task["task_id"], "task_paused", "人工暂停")
            else:
                task["status"] = "running"
                self._emit(f"human:{operator}", "task", task["task_id"], "task_resumed", "人工恢复")
            return 202, {"accepted": 1}

        if not self.waiting_on:
            return 400, {"error": "NO_GATE", "message": "当前没有等待人工的节点", "details": {}}
        gate_object = self.waiting_on["object_id"]
        self.waiting_on = None
        self.status = "running"
        if action == "approve":
            if task:
                task["status"] = "done"
            self._emit(f"human:{operator}", "instance", "INST-2026-0001",
                       "human_gate_exited", f"approve {gate_object}" + (f"：{reason}" if reason else ""))
            self._decide("plan", gate_object, "approve", operator, reason)
            self._emit(f"human:{operator}", "plan", gate_object, "plan_confirmed", "计划已批准，开始派发")
        elif action in {"return", "reject"}:
            if task:
                task["status"] = "blocked"
            self._emit(f"human:{operator}", "instance", "INST-2026-0001",
                       "human_gate_exited", f"return {gate_object}：{reason}")
            self._decide("plan", gate_object, "return", operator, reason)
            self._emit(f"human:{operator}", "plan", gate_object, "plan_returned", f"计划退回：{reason}")
        elif action == "skip":
            if task:
                task["status"] = "skipped"
            self._emit(f"human:{operator}", "task", task_id or gate_object, "task_skipped", reason)
        elif action == "terminate":
            if task:
                task["status"] = "skipped"
            self._emit(f"human:{operator}", "instance", "INST-2026-0001", "aborted", f"终止：{reason}")
            self.status = "aborted"
        elif action == "retry":
            if task:
                task["status"] = "running"
                task["attempts"] += 1
            self._emit(f"human:{operator}", "task", task_id, "task_retried", "人工重试")
        return 202, {"accepted": 1}

    def _decide(self, target_type, target_id, action, operator, reason):
        decision = {
            "decision_id": f"DEC-{len(self.decisions) + 1:04d}", "target_type": target_type,
            "target_id": target_id, "target_version": 1,
            "action": {"return": "return"}.get(action, action),
            "actor": f"human:{operator}", "created_at": ts(20, 10),
        }
        if reason:
            decision["reason"] = reason
        self.decisions.append(decision)
        self._emit(f"human:{operator}", "decision", decision["decision_id"], "decision_recorded",
                   f"{action} {target_id}" + (f"：{reason}" if reason else ""))

    # ---------- 图编辑 ----------
    def graph_edit(self, packet):
        version = packet.get("plan_version")
        if version != self.plan_version:
            return 409, {"error": "PLAN_VERSION_STALE",
                         "message": f"计划版本已变化（当前 v{self.plan_version}）",
                         "details": {"plan_version": self.plan_version}}
        ops = packet.get("ops") or []
        if not isinstance(ops, list) or not ops:
            return 422, {"error": "INVALID_OP", "message": "ops 不能为空", "details": {}}
        candidate = copy.deepcopy(self.edges)
        by_id = {t["task_id"]: t for t in self.tasks}
        for op in ops:
            kind = op.get("op")
            if kind == "add_edge":
                a, b = op.get("from"), op.get("to")
                if a not in by_id or b not in by_id:
                    return 422, {"error": "GRAPH_DANGLING", "message": "引用了不存在的任务",
                                 "details": {"missing": a if a not in by_id else b}}
                if a == b:
                    return 422, {"error": "GRAPH_SELF_DEP", "message": "不能自依赖",
                                 "details": {"task_id": a}}
                if any(e["from"] == a and e["to"] == b for e in candidate):
                    return 409, {"error": "GRAPH_DUP_ID", "message": "依赖已存在",
                                 "details": {"task_id": f"{a}->{b}"}}
                if by_id[a]["status"] != "pending":
                    return 409, {"error": "GRAPH_TASK_STARTED", "message": "上游任务已开始",
                                 "details": {"task_id": a, "status": by_id[a]["status"]}}
                candidate.append({"from": a, "to": b, "type": op.get("type", "force")})
            elif kind == "del_edge":
                a, b = op.get("from"), op.get("to")
                idx = next((i for i, e in enumerate(candidate) if e["from"] == a and e["to"] == b), -1)
                if idx < 0:
                    return 422, {"error": "GRAPH_DANGLING", "message": "边不存在",
                                 "details": {"missing": f"{a}->{b}"}}
                if by_id.get(b) and by_id[b]["status"] != "pending":
                    return 409, {"error": "GRAPH_TASK_STARTED", "message": "目标任务已开始",
                                 "details": {"task_id": b, "status": by_id[b]["status"]}}
                candidate.pop(idx)
            else:
                return 422, {"error": "INVALID_OP", "message": f"不支持的 op：{kind}", "details": {}}
        cycle = self._cycle(candidate)
        if cycle:
            return 422, {"error": "GRAPH_CYCLE", "message": "编辑后成环",
                         "details": {"cycle": cycle}}
        self.edges = candidate
        self.layers = self._layers(candidate)
        self.plan_version += 1
        self.status = "waiting_human"
        self.waiting_on = {"gate_type": "plan_approval", "waiting_for": "human",
                           "object_id": "PLAN-SPEC-2026-001", "since": ts(22, 0)}
        self._emit("human:web", "plan", "PLAN-SPEC-2026-001", "plan_edited",
                   f"图编辑：{len(ops)} 个操作，计划升版至 v{self.plan_version}")
        self._emit("system", "graph", f"G-v1.{self.plan_version}", "graph_validated",
                   f"校验通过：{len(self.edges)} 条依赖、{len(self.layers)} 层")
        return 200, {"plan": {"plan_id": "PLAN-SPEC-2026-001", "version": self.plan_version},
                     "edges": self.edges, "layers": self.layers}

    @staticmethod
    def _cycle(edge_list):
        graph = {}
        for e in edge_list:
            if e.get("type") == "resource":
                continue
            graph.setdefault(e["from"], []).append(e["to"])
        state, stack = {}, []
        def walk(node):
            state[node] = 1
            stack.append(node)
            for nxt in graph.get(node, []):
                if state.get(nxt) == 1:
                    return stack[stack.index(nxt):] + [nxt]
                if not state.get(nxt):
                    found = walk(nxt)
                    if found:
                        return found
            stack.pop()
            state[node] = 2
            return None
        for node in list(graph):
            if not state.get(node):
                found = walk(node)
                if found:
                    return found
        return None

    @staticmethod
    def _layers(edge_list):
        ids = [t["task_id"] for t in TASKS]
        level = {i: 0 for i in ids}
        incoming = {}
        for e in edge_list:
            if e.get("type") == "resource":
                continue
            incoming.setdefault(e["to"], []).append(e["from"])
        for _ in range(len(ids)):
            for i in ids:
                for pre in incoming.get(i, []):
                    level[i] = max(level[i], level.get(pre, 0) + 1)
        out = []
        for depth in range(max(level.values()) + 1 if level else 0):
            out.append([i for i in ids if level[i] == depth])
        return [row for row in out if row]

    # ---------- 回放 / 总结 ----------
    def replay(self, seq):
        if seq < 0 or seq > len(self.log):
            return 400, {"error": "SEQ_OUT_OF_RANGE", "message": f"seq 超出范围 0..{len(self.log)}", "details": {"max": len(self.log)}}
        state = copy.deepcopy(self.snapshot())
        # 简化重放：按事件把任务状态拨回当时
        status_by_task = {t["task_id"]: "pending" for t in self.tasks}
        for event in self.log[:seq]:
            action = event["action"]
            oid = event["object_id"]
            if action == "task_dispatched":
                status_by_task[oid] = "running"
            elif action == "task_done":
                status_by_task[oid] = "done"
            elif action == "task_review_entered":
                status_by_task[oid] = "review"
            elif action in {"task_failed"}:
                status_by_task[oid] = "failed"
            elif action == "task_reopened":
                status_by_task[oid] = "pending"
            elif action == "human_gate_exited":
                parts = str(event.get("detail") or "").split(" ")
                if len(parts) >= 2:
                    target = parts[1].rstrip("：")
                    if parts[0] == "approve":
                        status_by_task[target] = "done"
                    elif parts[0] == "return":
                        status_by_task[target] = "blocked"
        for task in state["tasks"]:
            task["status"] = status_by_task.get(task["task_id"], task["status"])
        state["decisions"] = [d for d in self.decisions if d["created_at"] <= (self.log[seq - 1]["ts"] if seq else "0")]
        state["delivery"] = None
        return 200, {"state": state, "edges": self.edges, "at": self.log[seq - 1]["ts"] if seq else ts(1, 0)}

    def summary(self):
        if self.status != "completed":
            return 409, {"error": "NOT_TERMINAL", "message": "实例未终态，不能生成总结", "details": {}}
        return 200, {
            "run_id": "INST-2026-0001", "status": self.status,
            "duration": {"start": ts(1, 0), "end": ts(21, 5), "seconds": 1205},
            "gate_waits": [{"gate_type": "plan_approval", "object_id": "PLAN-SPEC-2026-001",
                            "seconds": 96, "actor": "human:组长", "decision_id": "DEC-0003"}],
            "rework": {"retries": 1, "returns": 1, "changes": 0},
            "failures": [{"task_id": "T-04", "code": "TEST_FAILED", "detail": "3 failed"}],
            "coverage": {"requirements": 6, "with_module": 6, "with_acceptance": 6, "with_evidence": 4},
            "open_items": [{"id": "OPEN-01", "question": "自提点由校方提供还是共建", "blocking": False}],
        }


# ---------------------------------------------------------------- 需求模块数据
ITEMS = [
    {"id": "R-01", "type": "requirement", "label": "明确要求", "priority": "must",
     "text": "学生用手机号登录，会话保持 7 天", "source": {"section": "账号", "excerpt": "登录用手机号，别每次都要输密码", "actor": "产品", "round": 1}},
    {"id": "R-02", "type": "requirement", "label": "明确要求", "priority": "must",
     "text": "按学院筛选二手书列表", "source": {"section": "列表", "excerpt": "同学院的先看", "actor": "用户视角", "round": 1}},
    {"id": "R-03", "type": "requirement", "label": "明确要求", "priority": "should",
     "text": "下单后 60 秒内生成自提码", "source": {"section": "交易", "excerpt": "下单后马上给码", "actor": "技术", "round": 2}},
    {"id": "R-04", "type": "requirement", "label": "明确要求", "priority": "should",
     "text": "书名搜索 100ms 内返回", "source": {"section": "搜索", "excerpt": "搜索要快", "actor": "技术", "round": 2}},
    {"id": "R-05", "type": "requirement", "label": "明确要求", "priority": "could",
     "text": "交易后互评，评价不可撤销", "source": {"section": "评价", "excerpt": "可以评价对方", "actor": "用户视角", "round": 2}},
    {"id": "R-06", "type": "requirement", "label": "明确要求", "priority": "must",
     "text": "交付前通过完整回归", "source": {"section": "验收", "excerpt": "要能跑通主流程", "actor": "产品", "round": 3}},
    {"id": "C-01", "type": "constraint", "label": "约束", "priority": "must",
     "text": "只做校内，不支持跨校交易", "source": {"section": "范围", "excerpt": "先只做本校", "actor": "产品", "round": 1}},
    {"id": "C-02", "type": "constraint", "label": "约束", "priority": "should",
     "text": "不引入外部支付，线下交易", "source": {"section": "范围", "excerpt": "不走线上支付", "actor": "产品", "round": 1}},
    {"id": "Q-01", "type": "open", "label": "待澄清", "priority": "must",
     "text": "自提点由校方提供还是共建", "source": {"section": "待澄清", "excerpt": "自提点谁出", "actor": "风险", "round": 3}},
    {"id": "Q-02", "type": "open", "label": "待澄清", "priority": "could",
     "text": "信用分是否与学院打通", "source": {"section": "待澄清", "excerpt": "信用分要不要接学院", "actor": "风险", "round": 3}},
]
JOB_RESULT = {
    "flow": "spec", "run_id": "RUN-20261126-01", "case": "campus-books",
    "title": "校园二手书交易", "status": "awaiting_human", "status_label": "待人工决策",
    "ai_calls": 18,
    "snapshot": {"id": "SNAP-2026-001", "version": 3, "hash": "sha256:" + "a" * 60,
                 "counts": {"requirement": 6, "constraint": 2, "open": 2}, "items": ITEMS},
    "drafts": [
        {"draft_id": "DRAFT-A", "group": "A", "group_name": "A 组 · 最小版本",
         "objective": "先把发布、搜索、线下交易跑通，评价与信用后置",
         "summary": "6 个任务、2 周；放弃评价与信用分",
         "commit_days": 14, "hash": "sha256:" + "b" * 60, "attempts": 0,
         "declined": ["R-05"], "constraints_checked": ["C-01", "C-02"],
         "claims": [{"text": "评价不是首版必需", "reason": "交易闭环先成立", "requirement_ids": ["R-05"]},
                    {"text": "搜索可以先用数据库 like", "reason": "数据量小", "requirement_ids": ["R-04"]}],
         "decisions": [{"requirement_ids": ["R-05"], "satisfies": "partial"}]},
        {"draft_id": "DRAFT-B", "group": "B", "group_name": "B 组 · 完整版本",
         "objective": "覆盖评价与信用，按接口拆分任务",
         "summary": "9 个任务、3 周；含评价和信用分",
         "commit_days": 21, "hash": "sha256:" + "c" * 60, "attempts": 1,
         "declined": [], "constraints_checked": ["C-01"],
         "claims": [{"text": "评价是信任基础", "reason": "二手书交易纠纷多", "requirement_ids": ["R-05"]},
                    {"text": "自提点必须校方提供", "reason": "安全事故责任", "requirement_ids": ["Q-01"]}],
         "decisions": [{"requirement_ids": ["Q-01"], "satisfies": "partial"}]},
    ],
    "tradeoffs": {"rows": []},
    "reviews": {"drafts": {
        "DRAFT-A": {"scores": {"value": 4, "tech": 5}, "weighted": 4.4, "criteria": [],
                    "summary": "成本可控，但覆盖不全",
                    "disagreements": [
                        {"id": "DIS-A-01", "requirement_ids": ["R-05"], "claim_id": "CLM-003",
                         "reviewer": "产品评审", "severity": "major",
                         "text": "放弃评价会影响复购，需人工确认"},
                    ],
                    "open_items": [{"id": "OI-A-01", "text": "评价延后是否可接受"}]},
        "DRAFT-B": {"scores": {"value": 5, "tech": 3}, "weighted": 4.1, "criteria": [],
                    "summary": "覆盖完整，但工期与自提点假设有风险",
                    "disagreements": [
                        {"id": "DIS-B-01", "requirement_ids": ["Q-01"], "claim_id": "CLM-007",
                         "reviewer": "风险评审", "severity": "blocking",
                         "text": "自提点归属未定，影响交付"},
                    ],
                    "open_items": []}},
        "verdict": "awaiting_human", "ranking": ["DRAFT-A", "DRAFT-B"]},
    "spec": {"id": "SPEC-2026-001", "version": 2, "hash": "sha256:" + "d" * 60,
             "status": "awaiting_human", "base_draft": "DRAFT-A",
             "architecture": "单体 + REST",
             "decisions": [{"id": "D-01", "text": "以 A 组为基线，评价后置到 v2"}],
             "modules": [
                 {"id": "M-01", "name": "账号", "responsibility": "登录与会话", "acceptance": ["手机号登录"]},
                 {"id": "M-02", "name": "图书列表", "responsibility": "列表与筛选", "acceptance": ["按学院筛选"]},
                 {"id": "M-03", "name": "发布", "responsibility": "发布与编辑", "acceptance": ["可发布"]},
                 {"id": "M-04", "name": "搜索", "responsibility": "书名检索", "acceptance": ["100ms 内"]},
                 {"id": "M-05", "name": "订单", "responsibility": "下单与自提码", "acceptance": ["60s 内出码"]},
                 {"id": "M-06", "name": "评价", "responsibility": "互评（后置）", "acceptance": ["不可撤销"]},
                 {"id": "M-07", "name": "验收", "responsibility": "回归与验收", "acceptance": ["主流程走通"]}],
             "mapping": {"R-01": ["M-01"], "R-02": ["M-02"], "R-03": ["M-05"], "R-04": ["M-04"],
                         "R-05": ["M-06"], "R-06": ["M-07"]},
             "acceptance": [{"id": "AC-01", "text": "主流程可走通"}],
             "open_items": [{"id": "OPEN-01", "text": "自提点由校方提供还是共建", "blocking": True,
                             "resolution": ""}],
             "not_adopted": [{"id": "NA-01", "text": "B 组完整版（评价前置）未采纳，理由：工期超 3 周"}],
             "non_goals": ["跨校交易", "线上支付"], "effort": {"days": 14}},
    "audits": [{"kind": "覆盖审查", "passed": True, "counts": {"blocking": 0, "warn": 1}},
               {"kind": "冲突审查", "passed": False, "counts": {"blocking": 1, "warn": 0}}],
    "revisions": [],
    "discussion": {
        "stage": "critique", "round": 2,
        "stages": [{"key": "diverge", "label": "独立发散", "done": True},
                   {"key": "critique", "label": "交叉质疑", "done": True},
                   {"key": "integrate", "label": "方案整合", "done": True},
                   {"key": "sign", "label": "立场签署", "done": False}],
        "roles": [
            {"id": "product", "name": "产品经理", "focus": "用户价值与范围", "claims": 3, "objections": 0, "stances": 2, "participated": True},
            {"id": "user", "name": "用户视角", "focus": "真实使用场景", "claims": 2, "objections": 1, "stances": 2, "participated": True},
            {"id": "tech", "name": "技术专家", "focus": "可行性与依赖", "claims": 2, "objections": 1, "stances": 2, "participated": True},
            {"id": "risk", "name": "风险评审", "focus": "成本进度安全", "claims": 2, "objections": 2, "stances": 2, "participated": True},
            {"id": "innov", "name": "创新顾问", "focus": "替代方案", "claims": 1, "objections": 0, "stances": 0, "participated": True},
            {"id": "skeptic", "name": "质疑者", "focus": "攻击关键假设", "claims": 1, "objections": 2, "stances": 2, "participated": True},
        ],
        "claims": [
            {"id": "CLM-001", "role": "product", "text": "首版必须先跑通发布与线下交易",
             "reason": "作业演示需要一条完整链路", "requirement_ids": ["R-01", "R-02"], "round": 1},
            {"id": "CLM-002", "role": "user", "text": "同学院优先展示能显著提高成交率",
             "reason": "学生活动范围集中", "requirement_ids": ["R-02"], "round": 1},
            {"id": "CLM-003", "role": "tech", "text": "搜索用数据库 like 足够，不必上搜索引擎",
             "reason": "单校数据量在万级", "requirement_ids": ["R-04"], "round": 2},
            {"id": "CLM-007", "role": "risk", "text": "自提点归属未定，交付存在责任风险",
             "reason": "安全事故责任无法界定", "requirement_ids": ["Q-01"], "round": 2},
        ],
        "assumptions": [
            {"id": "ASM-01", "text": "自提点由校方提供", "status": "unverified"},
            {"id": "ASM-02", "text": "单校日活在 500 以内", "status": "unverified"},
        ],
        "objections": [
            {"id": "OBJ-01", "role": "risk", "requirement_ids": ["Q-01"], "severity": "blocking",
             "text": "自提点归属未定，不能作为交付依据", "status": "open"},
            {"id": "OBJ-02", "role": "skeptic", "requirement_ids": ["R-05"],
             "severity": "major", "text": "评价不可撤销会放大差评风险", "status": "deferred"},
        ],
        "options": [{"id": "OPT-A", "name": "最小版本"}, {"id": "OPT-B", "name": "完整版本"}],
        "stances": {
            "product": {"OPT-A": "agree", "OPT-B": "conditional"},
            "user": {"OPT-A": "conditional", "OPT-B": "agree"},
            "tech": {"OPT-A": "agree", "OPT-B": "oppose"},
            "risk": {"OPT-A": "agree", "OPT-B": "oppose"},
            "innov": {"OPT-A": "unreviewed", "OPT-B": "conditional"},
            "skeptic": {"OPT-A": "agree", "OPT-B": "oppose"},
        },
        "open_questions": [{"id": "OQ-01", "text": "信用分是否与学院打通"}],
        "reviews": [], "divergence": None,
        "key_opinions": [{"id": "KO-01", "text": "自提点归属必须先澄清"}],
        "termination": {"reason": "存在 blocking 异议，转人工", "support": 0.67},
        "consensus": {"state": "no_consensus", "label": "未达成共识",
                      "reason": "OBJ-01 为 blocking，不能判定共识"},
        "events": [
            {"seq": 1, "ts": ts(2, 1), "actor": "system", "stage": "diverge", "round": 1,
             "action": "diverge_start", "detail": "A/B 两组独立发散，互不可见"},
            {"seq": 2, "ts": ts(3, 10), "actor": "ai:product", "stage": "diverge", "round": 1,
             "action": "claim", "detail": "产品经理提出 CLM-001：首版先跑通发布与线下交易"},
            {"seq": 3, "ts": ts(3, 40), "actor": "ai:tech", "stage": "diverge", "round": 1,
             "action": "claim", "detail": "技术专家提出 CLM-003：搜索用 like 足够"},
            {"seq": 4, "ts": ts(4, 5), "actor": "system", "stage": "critique", "round": 2,
             "action": "critique_start", "detail": "进入交叉质疑，各角色对他人观点表态"},
            {"seq": 5, "ts": ts(4, 30), "actor": "ai:risk", "stage": "critique", "round": 2,
             "action": "objection", "detail": "风险评审提出 OBJ-01（blocking）：自提点归属未定"},
            {"seq": 6, "ts": ts(5, 0), "actor": "ai:skeptic", "stage": "critique", "round": 2,
             "action": "objection", "detail": "质疑者提出 OBJ-02：评价不可撤销放大差评风险"},
            {"seq": 7, "ts": ts(6, 0), "actor": "system", "stage": "integrate", "round": 2,
             "action": "integrate", "detail": "整合以 A 组为基线，评价后置"},
            {"seq": 8, "ts": ts(7, 0), "actor": "human:组长", "stage": "critique", "round": 2,
             "action": "human_note", "detail": "组长：自提点问题必须人工裁决"},
        ],
    },
    "question": {
        "id": "HUMAN-Q-01", "type": "VALUE_CONFLICT",
        "question": "首版是否必须支持「交易后互评」（R-05）？",
        "background": ["R-05 明确要求「交易后互评，评价不可撤销」，当前决策是「评价后置」，只满足了一部分。",
                       "约束 C-02「不引入外部支付」与它不冲突，但工期已承诺 14 天。"],
        "options": [
            {"key": "A", "text": "保留 R-05，首版做评价", "cost_days": 21,
             "consequence": "工期增加约 7 天，需要重新评估演示时间"},
            {"key": "B", "text": "评价后置，先交付交易闭环", "cost_days": 14,
             "consequence": "R-05 记为未满足，需在规格未决项里标注"},
            {"key": "C", "text": "只做单向评价（买家评书）", "cost_days": 16,
             "consequence": "工期增加 2 天，撤销能力不做"},
        ],
        "affected": {"requirements": ["R-05"], "constraints": [], "issues": ["E-003"]},
        "if_undecided": "规格保持未通过，不能作为开发依据。",
        "recommended": "B", "status": "open", "created_at": ts(18, 30),
    },
    "files": {"markdown": "spec.v2.md", "html": "spec.v2.html"},
    "markdown": "# 校园二手书交易\n", "html": "<h1>校园二手书交易</h1>",
}
JOB = {
    "id": "JOB-20261126-01", "state": "done", "flow": "spec", "case": "campus-books",
    "live": False, "idea": "校园二手书交易小程序", "constraints": ["只做本校"],
    "logs": [{"at": 0.3, "text": "解析输入，识别 10 条条目"},
             {"at": 1.1, "text": "A/B 两组独立出案（互不可见）"},
             {"at": 8.4, "text": "A 组第 1 版因缺少学院维度被退回"},
             {"at": 12.9, "text": "交叉质疑：风险组提出自提点归属问题"},
             {"at": 18.2, "text": "整合规格 v2，自审查 1 阻断"},
             {"at": 19.0, "text": "进入待人工决策（awaiting_human）"}],
    "elapsed_ms": 19000, "result": JOB_RESULT,
}


class Requirements:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.job = copy.deepcopy(JOB)
        self.spec_version = 2

    def patch_item(self, packet):
        item_id = packet.get("item_id")
        text = (packet.get("text") or "").strip()
        reason = (packet.get("reason") or "").strip()
        if not text:
            return 422, {"error": "INVALID_TEXT", "message": "文本不能为空", "details": {}}
        if not reason:
            return 422, {"error": "INVALID_TEXT", "message": "修改必须带理由", "details": {}}
        items = self.job["result"]["snapshot"]["items"]
        item = next((i for i in items if i["id"] == item_id), None)
        if item is None:
            return 404, {"error": "UNKNOWN_ITEM", "message": f"条目 {item_id} 不存在", "details": {}}
        item["text"] = text
        self.spec_version += 1
        self.job["result"]["spec"]["version"] = self.spec_version
        self.job["result"]["spec"]["status"] = "draft"
        self.job["result"]["audits"][1]["counts"]["blocking"] = 0
        self.job["result"]["audits"][1]["passed"] = True
        self.job["logs"].append({"at": 20.5, "text": f"人工修改 {item_id}：{reason}；规格升版至 v{self.spec_version}"})
        return 200, {"spec": {"id": self.job["result"]["spec"]["id"], "version": self.spec_version,
                              "hash": "sha256:" + "e" * 60},
                     "audit": {"counts": {"blocking": 0}, "passed": True}}


ORCH = Orchestrator()
REQ = Requirements()


def make_handler(role: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if role == "orchestrator":
                if parsed.path == "/api/health":
                    return self._send(200, {"status": "ok", "started": True,
                                            "instance_status": ORCH.status})
                if parsed.path == "/api/progress":
                    with ORCH.lock:
                        payload = ORCH.snapshot()
                        since = int((query.get("since") or ["0"])[0] or 0)
                        limit = min(int((query.get("limit") or ["200"])[0] or 200), 1000)
                        remaining = [e for e in ORCH.log if e["seq"] > since]
                        events = remaining[:limit]
                        payload.update({"event_log": events,
                                        "next_since": events[-1]["seq"] if events else since,
                                        "has_more": len(remaining) > limit})
                    return self._send(200, payload)
                if parsed.path == "/api/replay":
                    seq = int((query.get("seq") or ["0"])[0] or 0)
                    with ORCH.lock:
                        return self._send(*ORCH.replay(seq))
                if parsed.path == "/api/summary":
                    with ORCH.lock:
                        return self._send(*ORCH.summary())
            else:
                if parsed.path == "/api/health":
                    return self._send(200, {"ok": True, "mode": "fixture"})
                if parsed.path == "/api/job":
                    with REQ.lock:
                        return self._send(200, {"job": REQ.job})
            return self._send(404, {"error": "NOT_FOUND", "message": parsed.path, "details": {}})

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            packet = json.loads(self.rfile.read(length) or b"{}")
            if role == "orchestrator":
                with ORCH.lock:
                    if parsed.path == "/api/events":
                        return self._send(*ORCH.human_op(packet))
                    if parsed.path == "/api/graph/edit":
                        return self._send(*ORCH.graph_edit(packet))
            else:
                with REQ.lock:
                    if parsed.path == "/api/spec/answer":
                        return self._send(200, {"ok": True, "answer": packet.get("answer")})
                    if parsed.path == "/api/generate":
                        return self._send(202, {"job_id": REQ.job["id"], "state": "queued"})
            return self._send(404, {"error": "NOT_FOUND", "message": parsed.path, "details": {}})

        def do_PATCH(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            packet = json.loads(self.rfile.read(length) or b"{}")
            if role == "requirements" and parsed.path == "/api/spec/item":
                with REQ.lock:
                    return self._send(*REQ.patch_item(packet))
            return self._send(404, {"error": "NOT_FOUND", "message": parsed.path, "details": {}})

    return Handler


def serve(port: int, role: str) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(role))
    server.daemon_threads = True
    print(f"[fixture] {role} → http://127.0.0.1:{port}")
    server.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description="可视化联调用的双上游替身")
    parser.add_argument("--orchestrator", type=int, default=8100)
    parser.add_argument("--requirements", type=int, default=8101)
    args = parser.parse_args()
    threading.Thread(target=serve, args=(args.requirements, "requirements"), daemon=True).start()
    serve(args.orchestrator, "orchestrator")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
