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
