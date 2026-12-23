import json
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))
from agent import AgentHandler, AgentServer, RealtimeAgent
from project_manager import ProjectManager
from modules.visualization import server as gateway


class PauseTest(unittest.TestCase):
    def test_paused_last_report_defers_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = RealtimeAgent(Path(tmp), mock=True, upload_path=Path(tmp) / "upload")
            try:
                agent.start({"tasks": [{"task_id": "T1", "name": "task", "suggested_role": "ai"}]}, b"{}")
                agent.process({"type": "human_op", "action": "approve"})
                agent.process({"type": "human_op", "action": "pause_all"})
                with patch.object(agent, "_run_delivery_checks") as checks:
                    agent.process({"type": "ai_report", "task_id": "T1", "result": "done"})
                    checks.assert_not_called()
                    self.assertIsNone(agent.delivery)
                    agent.process({"type": "human_op", "action": "resume_all"})
                    checks.assert_called_once()
            finally:
                agent.close()


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manager = ProjectManager(self.root, mock=True)
        self.addCleanup(lambda: self.manager.close())

    def run_task(self, key):
        pid = self.manager.create(key)["active_project_id"]
        agent = self.manager.agent
        data = {"tasks": [{"task_id": key, "name": key, "suggested_role": "ai"}]}
        agent.start(data, json.dumps(data).encode())
        agent.enqueue({"type": "human_op", "action": "approve"})
        self.assertTrue(agent.wait_quiescent(5))
        self.assertEqual(agent.tasks[key]["status"], "running")
        agent.enqueue({"type": "ai_report", "task_id": key, "result": "done"})
        self.assertTrue(agent.wait_quiescent(5))
        self.assertEqual(agent.tasks[key]["status"], "done")
        return pid

    def test_switch_stops_project_preview(self):
        self.manager.create("preview")
        agent = self.manager.agent
        (agent.out_dir / "index.html").write_text("preview", encoding="utf-8")
        agent.run_project_preview({})
        process = agent._preview_process
        self.assertIsNone(process.poll())
        self.manager.create("other")
        self.assertIsNotNone(process.wait(timeout=5))

    def test_managed_change_preserves_pre_repair_delivery(self):
        pid = self.run_task("TaskA")
        server = AgentServer(("127.0.0.1", 0), AgentHandler)
        server.manager = self.manager
        url = "http://127.0.0.1:" + str(self.serve(server))
        from tests.test_api_gaps import get_json, post_json
        baseline = get_json(url + "/api/project")["baseline_hash"]
        preview = post_json(url + "/api/change/preview", {"task_ids": ["TaskA"], "summary": "retry"})
        self.assertEqual(preview["baseline_hash"], baseline)
        post_json(url + "/api/change/confirm", {"change_id": preview["change_id"], "expected_baseline": baseline})
        self.assertIsNone(self.manager.agent.delivery)
        rows = self.manager.checkpoints.listing(pid)["checkpoints"]
        repair, = [row for row in rows if row["stage"] == "pre_repair"]
        self.manager.rollback(pid, repair["checkpoint_id"])
        restored = self.manager.agent
        self.assertEqual(restored.delivery["delivery_id"], "DLV-0001")
        self.assertEqual(restored.tasks["TaskA"]["status"], "done")
        self.assertIn(preview["change_id"], restored._change_previews)

    def test_switch_isolates_files_events_replay_and_upload(self):
        a = self.run_task("TaskA")
        old = self.manager.agent
        marker = old.out_dir / "only_a.txt"
        marker.write_text("A")
        identity = marker.stat().st_ino
        seq = old.seq
        b = self.run_task("TaskB")
        other = self.manager.agent
        self.assertFalse((other.out_dir / marker.name).exists())
        self.assertNotIn("TaskA", other.events_path.read_text(encoding="utf-8"))
        self.assertNotEqual(other.upload_path, old.upload_path)
        self.assertIn("TaskB", other.upload_path.read_text())
        with patch("shutil.copytree", side_effect=AssertionError("workspace copied")):
            result = self.manager.switch(a)
        restored = self.manager.agent
        self.assertIsNot(restored, old)
        self.assertEqual(marker.stat().st_ino, identity)
        self.assertEqual(restored.out_dir, old.out_dir)
        self.assertEqual(result["progress"]["lifecycle"], "paused")
        self.assertIn("TaskA", restored.upload_path.read_text())
        self.assertNotIn("TaskB", restored.events_path.read_text(encoding="utf-8"))
        self.assertEqual(restored.log, old.log)
        self.assertEqual(restored.replay(seq)["state"]["tasks"][0]["task_id"], "TaskA")
        self.assertEqual(self.manager.switch(b)["progress"]["tasks"][0]["task_id"], "TaskB")

    def test_interrupted_running_session_does_not_restart_executor(self):
        pid = self.manager.create()["active_project_id"]
        agent = self.manager.agent
        agent.start({"tasks": [{"task_id": "A", "name": "A", "suggested_role": "ai"}]}, b"{}")
        agent.enqueue({"type": "human_op", "action": "approve"})
        self.assertTrue(agent.wait_quiescent(5))
        self.assertEqual(self.manager.store.session(pid)["status"], "running")
        # Simulate losing the runtime without the manager's graceful pause.
        agent.close()
        self.manager = ProjectManager(self.root, mock=True, auto_exec=True)
        self.assertEqual(self.manager.progress_fields()["lifecycle"], "interrupted")
        self.assertTrue(self.manager.agent.global_paused)
        self.assertIsNone(self.manager.agent._auto_thread)

    def test_switch_waits_for_real_command_and_defers_delivery(self):
        pid = self.manager.create()["active_project_id"]
        target = self.manager.create(switch=False)["project"]["project_id"]
        agent = self.manager.agent
        task = {"task_id": "T1", "name": "Build", "suggested_role": "ai",
                "write_paths": ["started.txt", "result.txt"],
                "acceptance_items": ["cmd: python -B build.py"]}
        agent.start([task], json.dumps([task]).encode())
        (agent.out_dir / "build.py").write_text(
            "from pathlib import Path\nimport time\n"
            "Path('started.txt').touch()\ntime.sleep(0.6)\n"
            "Path('result.txt').write_text('finished')\n")
        agent.enqueue({"type": "human_op", "action": "approve"})
        deadline = time.monotonic() + 5
        while not (agent.out_dir / "started.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(agent.wait_quiescent(0))
        self.manager.switch(target)
        self.assertFalse(agent._worker_thread.is_alive())
        self.assertEqual((agent.out_dir / "result.txt").read_text(), "finished")
        self.assertFalse((self.manager.agent.out_dir / "result.txt").exists())
        state = self.manager.store.session(pid)
        self.assertEqual(state["tasks"]["T1"]["status"], "done")
        self.assertIsNone(state["delivery_checks"])

    def test_failed_restore_keeps_previous_context(self):
        pid = self.manager.create()["active_project_id"]
        target = self.manager.create(switch=False)["project"]["project_id"]
        self.manager.store.write_session(target, {"invalid": True})
        with self.assertRaises(KeyError):
            self.manager.switch(target)
        self.assertEqual(self.manager.store.index()["active_project_id"], pid)
        self.assertEqual(self.manager.active_epoch, 1)
        self.assertEqual(self.manager.agent.out_dir, self.manager.store.workspace(pid))
        self.assertTrue(self.manager.agent._worker_thread.is_alive())

    def test_fifty_switches_join_workers(self):
        a = self.manager.create()["active_project_id"]
        b = self.manager.create(switch=False)["project"]["project_id"]
        before = set(threading.enumerate())
        first = self.manager.agent._worker_thread
        for pid in [b, a] * 25:
            previous = self.manager.agent
            self.manager.switch(pid)
            self.assertFalse(previous._worker_thread.is_alive())
        current = self.manager.agent._worker_thread
        self.assertTrue(current.is_alive())
        self.assertEqual({t for t in threading.enumerate() if t.name == first.name} - before, {current})
        self.assertEqual(self.manager.active_epoch, 51)

    def test_restart_preserves_gate_without_execution(self):
        pid = self.manager.create(idea="demo")["active_project_id"]
        agent = self.manager.agent
        agent.start({"tasks": [{"task_id": "A", "name": "A", "suggested_role": "ai"}]}, b"{}")
        self.assertTrue(self.manager.store.session(pid)["pending_gates"])
        self.manager.close()
        with patch.object(RealtimeAgent, "_provider") as provider:
            self.manager = ProjectManager(self.root, backend="api", auto_exec=True)
            self.assertEqual(self.manager.active_project_id, pid)
            self.assertEqual(self.manager.agent.pending_gates, agent.pending_gates)
            self.assertTrue(self.manager.agent.global_paused)
            self.assertIsNone(self.manager.agent._auto_thread)
            provider.assert_not_called()

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_gateway_context_and_project_routes(self):
        server = AgentServer(("127.0.0.1", 0), AgentHandler)
        server.manager = self.manager
        url = "http://127.0.0.1:" + str(self.serve(server))
        port = self.serve(gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler))
        self.enterContext(patch.object(gateway.Config, "orchestrator", url))

        def call(method, path, data=None, headers=None, status=200):
            conn = HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, json.dumps(data) if data is not None else None, headers or {})
                response = conn.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, status, body)
                return body
            finally:
                conn.close()

        path = "/api/projects"
        a = call("POST", path, {"name": "A"}, status=201)["active_project_id"]
        stale = {"X-IdeaFlow-Project": a, "X-IdeaFlow-Epoch": "1"}
        b = call("POST", path, {"name": "B"}, stale, 201)["active_project_id"]
        self.assertEqual(call("GET", "/api/progress")["project_id"], b)
        self.assertEqual(len(call("GET", path)["projects"]), 2)
        for key in stale:
            error = call("POST", "/api/reset", {}, {key: stale[key]}, 409)["error"]
            self.assertEqual(error["code"], "PROJECT_CONTEXT_CHANGED")
            self.assertEqual((error["active_project_id"], error["active_epoch"]), (b, 2))
        self.assertEqual(gateway._http_json("POST", url + "/api/reset", {}, headers=stale)[0], 409)
        call("POST", path + "/" + a + "/switch", {})
        call("POST", "/api/events", {}, stale, 409)
        meta = call("PATCH", path + "/" + b, {"archived": True, "name": "old"})["project"]
        self.assertTrue(meta["archived"])
        self.assertEqual(meta["name"], "old")
        call("POST", path + "/" + b + "/switch", {}, status=409)
        for invalid in ("..", "%2e%2e%2f", "C:bad", "CON"):
            call("POST", path + "/" + invalid + "/switch", {}, status=400)
        self.assertEqual(call("GET", "/api/saves")["saves"], [])
        self.assertEqual(call("GET", "/api/progress")["active_epoch"], 3)
        call("POST", "/api/start", [{"task_id": "T1", "name": "A", "suggested_role": "ai"}])
        self.assertEqual(self.manager.store.meta(a)["lifecycle"], "running")
        save = call("POST", "/api/saves", {"name": "plan"}, status=201)["meta"]
        call("POST", "/api/reset", {})
        restored = call("POST", "/api/saves/load", {"save_id": save["save_id"]})
        self.assertEqual(restored["progress"]["waiting_on"]["gate_type"], "plan_approval")
        call("DELETE", "/api/saves?id=" + save["save_id"])
        self.assertEqual(call("GET", "/api/saves")["saves"], [])

    def test_cli_error_on_switch_never_spawns_default_projects_and_recovers(self):
        from cli_provider import CLIError

        pid = self.manager.create("Existing")["active_project_id"]
        server = AgentServer(("127.0.0.1", 0), AgentHandler)
        server.manager = self.manager
        port = self.serve(server)

        def call(method, path, data=None, status=200):
            conn = HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, json.dumps(data) if data is not None else None)
                response = conn.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, status, body)
                return body
            finally:
                conn.close()

        broken = CLIError("CLI_NOT_CONFIGURED", "config", "CLI roles 存在未知角色或字段")
        with patch.object(self.manager, "_open", side_effect=broken):
            err = call("POST", "/api/projects", {"name": "BrokenNew"}, status=422)
            self.assertEqual(err["error"], "CLI_NOT_CONFIGURED")
            self.assertEqual(len(self.manager.projects), 1)
            self.assertIsNone(self.manager.agent)
            for _ in range(3):
                poll_err = call("GET", "/api/progress", status=422)
                self.assertEqual(poll_err["error"], "CLI_NOT_CONFIGURED")
            health = call("GET", "/api/health", status=200)
            self.assertEqual(health["error"], "CLI_NOT_CONFIGURED")
            sync_res = call("POST", "/api/llm/config", {"default": {}, "roles": {}}, status=200)
            self.assertTrue(sync_res["ok"])
            self.assertEqual(len(self.manager.projects), 1)

        # Once the CLI config is fixed, the next poll automatically reopens the existing project.
        recovered = call("GET", "/api/progress", status=200)
        self.assertEqual(recovered["project_id"], pid)
        self.assertEqual(len(self.manager.projects), 1)

    def test_delivery_reject_then_reopen_auto_exec_completes_without_hang(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = ProjectManager(Path(tmp), mock=True, auto_exec=True)
            try:
                pid = manager.create("ReworkFlow")["active_project_id"]
                agent = manager.agent
                payload = {
                    "tasks": [
                        {"task_id": "T1", "name": "Core", "kind": "code", "suggested_role": "ai"},
                        {"task_id": "T2", "name": "Feature", "kind": "code", "suggested_role": "ai",
                         "depends_on": ["T1"]},
                    ]
                }
                agent.start(payload, json.dumps(payload).encode())
                agent.enqueue({"type": "human_op", "action": "approve"})

                deadline = time.monotonic() + 8
                while agent.status != "delivery_pending" and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(agent.status, "delivery_pending")
                self.assertEqual(agent.delivery["delivery_id"], "DLV-0001")

                # Wait briefly so the auto-executor thread exits on delivery_pending.
                deadline = time.monotonic() + 3
                while agent._auto_thread and agent._auto_thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)

                # Reject delivery -> blocked.
                agent.enqueue({"type": "human_op", "action": "reject", "reason": "修复除法边界"})
                self.assertTrue(agent.wait_quiescent(5))
                self.assertEqual(agent.status, "blocked")
                self.assertEqual(agent.delivery["status"], "rejected")

                # Submit rework change reopening AI task T2 (no shell command).
                agent.enqueue({"type": "change", "change_type": "repair",
                               "summary": "修复除法 OverflowError", "reopen": ["T2"]})

                deadline = time.monotonic() + 8
                while agent.status != "delivery_pending" and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(agent.status, "delivery_pending")
                self.assertEqual(agent.tasks["T2"]["status"], "done")
                self.assertEqual(agent.delivery["delivery_id"], "DLV-0002")
                self.assertEqual(agent.delivery["status"], "draft")
                stages = [cp["stage"] for cp in manager.checkpoints.listing(pid)["checkpoints"]]
                self.assertIn("pre_repair", stages)
            finally:
                manager.close()

    def test_slow_start_does_not_block_health_or_progress(self):
        pid = self.manager.create("SlowStart")["active_project_id"]
        server = AgentServer(("127.0.0.1", 0), AgentHandler)
        server.manager = self.manager
        port = self.serve(server)
        entered = threading.Event()
        release = threading.Event()
        orig_build = RealtimeAgent._build_plan_graph

        def slow_build(agent_self, tasks):
            entered.set()
            release.wait(5)
            return orig_build(agent_self, tasks)

        def call(method, path, data=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                conn.request(method, path, json.dumps(data) if data is not None else None)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        result = {}
        with patch.object(RealtimeAgent, "_build_plan_graph", slow_build):
            worker = threading.Thread(
                target=lambda: result.update(res=call("POST", "/api/start", {
                    "tasks": [{"task_id": "T1", "name": "A", "suggested_role": "ai"}]
                })),
                daemon=True,
            )
            worker.start()
            self.assertTrue(entered.wait(5))
            # Health, progress, and project listing must stay responsive while start() runs.
            h_status, h_body = call("GET", "/api/health")
            p_status, p_body = call("GET", "/api/progress")
            l_status, l_body = call("GET", "/api/projects")
            self.assertEqual(h_status, 200, h_body)
            self.assertEqual(p_status, 200, p_body)
            self.assertEqual(l_status, 200, l_body)
            self.assertEqual(p_body["project_id"], pid)
            release.set()
            worker.join(5)
            self.assertEqual(result["res"][0], 200)

    def test_local_workflow_saves_are_listed_across_output_stores(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            manager = ProjectManager(repo / "output", mock=True)
            manager.create("Current")
            save_id = "20261203-082248-3cc95129aa3d"
            old = repo / "output" / "old-demo" / "saves" / save_id
            old.mkdir(parents=True)
            (old / "meta.json").write_text(json.dumps({
                "name": "旧工程存档", "saved_at": "2026-12-03T08:22:48+08:00",
                "save_id": save_id, "status": "waiting_human", "done": 1, "total": 3,
            }, ensure_ascii=False), encoding="utf-8")
            server = AgentServer(("127.0.0.1", 0), AgentHandler)
            server.manager = manager
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                port = server.server_port

                def call(method, path, status=200):
                    conn = HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        conn.request(method, path)
                        response = conn.getresponse()
                        body = json.loads(response.read())
                        self.assertEqual(response.status, status, body)
                        return body
                    finally:
                        conn.close()

                with patch("agent._REPO_ROOT", repo):
                    saves = call("GET", "/api/saves")["saves"]
                    self.assertIn(save_id, [row["save_id"] for row in saves])
                    call("DELETE", "/api/saves?id=" + save_id)
                    self.assertFalse(old.exists())
                    self.assertNotIn(
                        save_id, [row["save_id"] for row in call("GET", "/api/saves")["saves"]])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                manager.close()

    def test_restart_marks_pausing_req_job_as_interrupted(self):
        class _DeadReq:
            def status(self, job_id):
                return None

        pid = self.manager.create("PausedReq")["active_project_id"]
        meta = dict(self.manager.projects[pid], lifecycle="pausing", req_job_id="dead-job-1")
        self.manager.store.write_meta(meta)
        self.manager.projects[pid] = meta
        self.manager.store.write_index(self.manager.listing())
        self.manager.agent.close()
        self.manager = ProjectManager(self.root, mock=True, requirements_client=_DeadReq())
        self.assertEqual(self.manager.progress_fields()["lifecycle"], "interrupted")
        self.assertTrue(self.manager.agent.interrupted)
        self.assertTrue(self.manager.agent.global_paused)

    def test_start_from_run_auto_resumes_paused_unstarted_project_after_restart(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import urllib.request
        import urllib.error

        calls = []
        state = {"paused": True, "started": False, "epoch": 2}

        class FakeReq(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                body = json.dumps({
                    "spec_id": "SPEC-DEMO-001", "version": 1, "hash": "a" * 64,
                    "status": "confirmed", "modules": [], "acceptance": [],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class FakeOrch(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _reply(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                calls.append(("GET", self.path))
                if self.path == "/api/progress":
                    self._reply(200, {
                        "paused": state["paused"], "started": state["started"],
                        "project_id": "prj_restart_1", "active_epoch": state["epoch"],
                    })
                    return
                self._reply(200, {})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                calls.append(("POST", self.path))
                if self.path == "/api/start":
                    if state["paused"]:
                        self._reply(409, {"error": "请先恢复工程"})
                        return
                    self._reply(200, {"ok": True, "plan_id": "PLAN-SPEC-DEMO-001"})
                    return
                if self.path == "/api/projects/prj_restart_1/resume":
                    state["paused"] = False
                    state["epoch"] += 1
                    self._reply(200, {"paused": False, "active_epoch": state["epoch"]})
                    return
                self._reply(404, {"error": "not found"})

        req_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeReq)
        orch_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOrch)
        gw_srv = ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        for srv in (req_srv, orch_srv, gw_srv):
            threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        old_req, old_orch = gateway.Config.requirements, gateway.Config.orchestrator
        gateway.Config.requirements = f"http://127.0.0.1:{req_srv.server_address[1]}"
        gateway.Config.orchestrator = f"http://127.0.0.1:{orch_srv.server_address[1]}"
        self.addCleanup(setattr, gateway.Config, "requirements", old_req)
        self.addCleanup(setattr, gateway.Config, "orchestrator", old_orch)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = f"http://127.0.0.1:{gw_srv.server_address[1]}/api/start-from-run?run_id=run-1&codegen=off"
        with opener.open(url, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            payload = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertIn(("POST", "/api/projects/prj_restart_1/resume"), calls)
        self.assertEqual(calls.count(("POST", "/api/start")), 2)

        # 安全边界：若工程已启动（started=True）且暂停中，绝不静默自动恢复，仍返回 409
        calls.clear()
        state.update(paused=True, started=True)
        with self.assertRaises(urllib.error.HTTPError) as err:
            opener.open(url, timeout=10)
        self.assertEqual(err.exception.code, 409)
        self.assertNotIn(("POST", "/api/projects/prj_restart_1/resume"), calls)
