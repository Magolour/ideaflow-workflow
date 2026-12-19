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
sys.path.insert(0, str(ROOT / "modules/requirements"))
from agent import AgentHandler, AgentServer
from ideaflow.server import make_server
from modules.visualization import server as gateway
from project_manager import ProjectManager
from requirements_client import RequirementsClient


class LinkedCheckpoints(unittest.TestCase):
    def serve(self, server):
        threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.requirements = make_server("127.0.0.1", 0, self.base / "runs", quiet=True)
        url = self.serve(self.requirements)
        self.client = RequirementsClient(url)
        self.manager = ProjectManager(self.base / "projects", mock=True, requirements_client=self.client)
        self.addCleanup(lambda: self.manager.close())
        self.pid = self.manager.create(idea="图书借阅")["active_project_id"]
        self.rid = self.manager.projects[self.pid]["req_run_id"]
        self.run = self.base / "runs" / self.rid
        self.path = "/api/projects/" + self.pid
        self.orch = AgentServer(("127.0.0.1", 0), AgentHandler)
        self.orch.manager = self.manager
        self.enterContext(patch.object(gateway.Config, "orchestrator", self.serve(self.orch)))
        self.enterContext(patch.object(gateway.Config, "requirements", url))
        self.proxy = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        self.serve(self.proxy)

    def call(self, path, body=None, status=200):
        connection = HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=15)
        try:
            connection.request("GET" if body is None else "POST", path,
                               json.dumps(body) if body is not None else None,
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(status, response.status, result.get("error"))
            return result
        finally:
            connection.close()

    def wait(self, jid, state="done"):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = self.client.status(jid)
            if job["state"] in (state, "done", "error"):
                self.assertEqual(state, job["state"], job.get("error"))
                return job
            time.sleep(.03)
        self.fail("job did not finish")

    def generate(self, waiting=False):
        jid = self.call("/api/generate", dict(idea="做一个校园二手书交易小程序", flow="spec",
                                              confirmed_by="tester", run_id=self.rid,
                                              await_answers=waiting), 202)["job_id"]
        self.manager.update(self.pid, {"req_job_id": jid})
        return self.wait(jid, "awaiting_human" if waiting else "done")

    def test_entry_two_to_entry_one_and_back(self):
        self.generate()
        manual = self.call(self.path + "/checkpoints", {"name": "Entry 1"}, 201)["checkpoint"]
        self.assertEqual(manual["scope"], "requirements")
        self.assertTrue(manual["req_checkpoint_id"].startswith("rcp_"))
        tasks = [{"task_id": "A", "name": "Build", "suggested_role": "ai"}]
        self.manager.agent.start(tasks, json.dumps(tasks).encode())
        workspace = self.manager.agent.out_dir
        marker = workspace / "branch.txt"
        marker.write_text("entry two")
        local = workspace / ".llm_config.json"
        local.write_text("{}")
        rows = self.call(self.path + "/checkpoints")["checkpoints"]
        self.assertEqual({row["source"] for row in rows}, {"requirements", "orchestrator"})
        self.assertNotIn(manual["req_checkpoint_id"], [row["checkpoint_id"] for row in rows])
        self.assertEqual(rows, sorted(rows, key=lambda row: row["created_at"]))
        snapshot = next(row for row in rows if row["stage"] == "req_snapshot_ready")
        original = (self.run / "spec.json").read_bytes()
        result = self.call(self.path + "/rollback", {"checkpoint_id": snapshot["checkpoint_id"]})
        self.assertTrue(result["resumable"])
        self.assertFalse(self.manager.agent.started)
        self.assertIsNone(result["project"]["req_job_id"])
        self.assertFalse(marker.exists())
        self.assertTrue(local.exists())
        self.assertFalse((self.run / "spec.json").exists())
        protection = result["pre_rollback_checkpoint_id"]
        self.assertEqual(self.manager.checkpoints.find(self.pid, protection)["scope"], "combined")
        resumed = self.call(self.path + "/resume", {})
        self.assertTrue(resumed["resumed_from_disk"])
        self.wait(resumed["req_job_id"])
        self.call(self.path + "/rollback", {"checkpoint_id": protection})
        self.assertTrue(self.manager.agent.started)
        self.assertEqual(marker.read_text(), "entry two")
        self.assertEqual((self.run / "spec.json").read_bytes(), original)

    def test_restart_binds_new_worker(self):
        waiting = self.generate(True)
        self.manager.close()
        worker = self.requirements.job_store.get(waiting["id"])
        worker.cancel()
        worker._worker.join(5)
        self.requirements.shutdown()
        self.requirements = make_server("127.0.0.1", 0, self.base / "runs", quiet=True)
        self.client = RequirementsClient(self.serve(self.requirements))
        self.manager = ProjectManager(self.base / "projects", mock=True, requirements_client=self.client)
        self.orch.manager = self.manager
        self.assertTrue(self.manager.agent.interrupted)
        resumed = self.call(self.path + "/resume", {})
        jid = resumed["req_job_id"]
        self.assertNotEqual(jid, waiting["id"])
        self.assertEqual(self.manager.agent.request_context["req_job_id"], jid)
        pending = self.wait(jid, "awaiting_human")["pending_questions"]
        self.client._request("/api/job/answer", dict(job_id=jid, actor="tester",
                                                    question_id=pending[0]["id"], answer="图书馆验收"))
        self.wait(jid)
        self.assertTrue((self.run / "spec.json").exists())
        self.call(self.path + "/pause", {})
        self.assertTrue(self.call(self.path + "/resume", {})["already_done"])
        self.assertIsNone(self.manager.projects[self.pid]["req_job_id"])

    def test_link_failure_recovers_local_tree(self):
        self.generate()
        checkpoint = self.manager.checkpoint(self.pid, {"name": "before"})
        marker = self.manager.agent.out_dir / "after.txt"
        marker.write_text("unchanged")
        with patch.object(self.client, "rollback", side_effect=RuntimeError("offline")), \
             self.assertRaisesRegex(RuntimeError, "offline"):
            self.manager.rollback(self.pid, checkpoint["checkpoint_id"])
        self.assertEqual(marker.read_text(), "unchanged")
        self.assertFalse((marker.parent.parent / "rollback.json").exists())
        history = self.call("/api/req/checkpoints?run_id=" + self.rid)
        self.assertTrue(history["checkpoints"])
        data = {"run_id": self.rid}
        manual = self.call("/api/req/checkpoints", data, 201)["checkpoint"]
        self.assertTrue(self.call("/api/req/rollback", dict(data, checkpoint_id=manual["checkpoint_id"]))["ok"])
        self.assertTrue(self.call("/api/job/resume_run", data)["already_done"])
