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
from modules.visualization import server as gateway
from project_manager import ProjectManager
from ideaflow.server import Job, JobStore, make_server
from requirements_client import RequirementsClient


class RequirementBinding(unittest.TestCase):
    def test_exclusive_run_and_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = make_server("127.0.0.1", 0, tmp, quiet=True)
            threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
            def call(method, path, data=None, status=200):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path, json.dumps(data) if data else None,
                                 {"Content-Type": "application/json"})
                    response = conn.getresponse()
                    result = json.loads(response.read())
                    self.assertEqual(response.status, status, result)
                    return result
                finally:
                    conn.close()
            try:
                body = {"idea": "制作一个图书借阅登记系统", "run_id": "req_test"}
                for bad in ("../bad", "CON", "x:y", "", 12):
                    call("POST", "/api/generate", dict(body, run_id=bad), 400)
                job = call("POST", "/api/generate", body, 202)
                call("POST", "/api/generate", body, 409)
                self.assertEqual(job["run_id"], "req_test")
                for _ in range(200):
                    view = call("GET", "/api/job?id=" + job["job_id"])["job"]
                    if view["quiescent"]:
                        break
                    time.sleep(0.02)
                self.assertEqual(view["state"], "done", view.get("error"))
                self.assertTrue((Path(tmp) / "req_test" / "proposal.md").exists())
                client = RequirementsClient(f"http://127.0.0.1:{server.server_port}")
                spec = call("POST", "/api/generate", dict(body, run_id="req_spec", flow="spec", confirmed_by="tester"), 202)
                for _ in range(250):
                    view = client.status(spec["job_id"])
                    if view["state"] in {"done", "error"}:
                        break
                    time.sleep(0.02)
                self.assertEqual(view["state"], "done", view.get("error"))
                self.assertEqual(view["run_id"], "req_spec")
                self.assertTrue((Path(tmp) / "req_spec" / "flow.json").exists())
                with patch.object(JobStore, "submit", autospec=True) as submit:
                    jid = call("POST", "/api/generate", dict(body, run_id="req_wait"), 202)["job_id"]
                    waiting = submit.call_args.args[1]
                waiting.state = "running"
                self.assertFalse(client.pause(jid)["quiescent"])
                worker = threading.Thread(target=waiting.wait_if_paused, daemon=True)
                worker.start()
                try:
                    self.assertTrue(client.wait_quiescent(jid, 1))
                    self.assertTrue(client.status(jid)["pause_requested"])
                finally:
                    client.resume(jid)
                worker.join(1)
                self.assertFalse(worker.is_alive())
                waiting.answer_timeout = 1.0
                answers = {}
                manager = ProjectManager(Path(tmp) / "output", mock=True, requirements_client=client)
                try:
                    pid = manager.create()["active_project_id"]
                    manager.update(pid, {"req_job_id": jid, "req_run_id": "req_wait"})
                    gate = threading.Thread(target=lambda: answers.update(waiting.wait_for_answers(
                        [{"id": "q", "blocking": True}])), daemon=True)
                    gate.start()
                    deadline = time.monotonic() + 2
                    while (client.status(jid)["state"] != "awaiting_human"
                           and time.monotonic() < deadline):
                        time.sleep(0.01)
                    self.assertEqual(client.status(jid)["state"], "awaiting_human")
                    manager.create()
                    time.sleep(1.1)
                    job_view = client.status(jid)
                    self.assertEqual(job_view["state"], "awaiting_human")
                    self.assertTrue(job_view["pause_requested"] and job_view["quiescent"])
                    manager.switch(pid)
                    self.assertTrue(client.status(jid)["paused"])
                    manager.resume(pid)
                    gate.join(3)
                    self.assertEqual(answers, {"__timeout__": "1"})
                finally:
                    waiting.state = "done"
                    waiting.set_paused(False)
                    manager.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_frozen_human_timeout(self):
        job = Job("j", "idea", [], {}, 1, 0.8, answer_timeout=0.25)
        outcome = {}
        worker = threading.Thread(target=lambda: outcome.update(
            job.wait_for_answers([{"id": "q", "blocking": True}])), daemon=True)
        worker.start()
        for _ in range(100):
            if job.state == "awaiting_human":
                break
            time.sleep(0.01)
        job.set_paused(True)
        try:
            self.assertTrue(job.view()["quiescent"])
            time.sleep(0.6)
            self.assertTrue(worker.is_alive())
        finally:
            job.set_paused(False)
        worker.join(0.08)
        self.assertTrue(worker.is_alive())
        worker.join(1)
        self.assertEqual(outcome, {"__timeout__": "1"})


class ProjectCheckpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = ProjectManager(Path(self.tmp.name), mock=True)
        self.addCleanup(lambda: self.manager.close())
        self.pid = self.manager.create()["active_project_id"]
        self.agent = self.manager.agent
        self.path = "/api/projects/" + self.pid

    def start(self):
        task = [{"task_id": "A", "name": "Build", "suggested_role": "ai"}]
        self.agent.start(task, json.dumps(task).encode())

    def rows(self):
        return self.manager.route("GET", self.path + "/checkpoints", {})[1]["checkpoints"]

    def test_confirmed_input(self):
        raw = (ROOT / "cases/specs/calculator.standard.spec.json").read_bytes()
        self.agent.start(json.loads(raw), raw)
        self.assertEqual([r["stage"] for r in self.rows()], ["spec_confirmed", "plan_ready"])
        self.manager.rollback(self.pid, self.rows()[0]["checkpoint_id"])
        self.assertFalse(self.manager.agent.started)
        self.assertTrue(self.manager.agent.global_paused)
        self.assertEqual(self.manager.agent.upload_path.read_bytes(), raw)

    def test_branch_and_gate(self):
        self.start()
        manager = self.manager
        cid = self.rows()[0]["checkpoint_id"]
        self.assertEqual(self.rows()[0]["stage"], "plan_ready")
        self.agent.process({"type": "human_op", "action": "approve"})
        self.agent.process({"type": "ai_report", "task_id": "A", "result": "done"})
        self.assertEqual([r["stage"] for r in self.rows()], ["plan_ready", "pre_delivery"])
        self.agent._build = {"baseline_scope": "future"}
        self.agent._tacc_baseline = {"status": "frozen"}
        self.agent.delivery_checks = {"t_acc": {"status": "passed"}}
        self.agent._t_acc_round = 2
        control = self.agent.out_dir.parent / "workspace-tacc-control" / "future"
        control.write_text("future")
        epoch = manager.active_epoch
        result = manager.route("POST", self.path + "/rollback", {"checkpoint_id": cid})[1]
        agent = manager.agent
        self.assertEqual(result["active_epoch"], epoch + 1)
        self.assertEqual(self.rows()[-1]["kind"], "pre_rollback")
        self.assertEqual(self.rows()[-1]["checkpoint_id"], result["pre_rollback_checkpoint_id"])
        self.assertFalse(control.exists())
        self.assertTrue(agent.global_paused)
        self.assertTrue(agent._waiting_for_plan())
        self.assertIsNone(agent._tacc_baseline)
        self.assertIsNone(agent.delivery_checks)
        self.assertEqual(agent._t_acc_round, 0)
        self.assertNotEqual(agent._build["baseline_scope"], "future")
        with patch.object(agent, "_provider") as provider:
            self.assertFalse(manager.resume(self.pid)["paused"])
            self.assertTrue(agent._waiting_for_plan())
            self.assertTrue(manager.pause(self.pid)["quiescent"])
            provider.assert_not_called()
        manager.rollback(self.pid, result["pre_rollback_checkpoint_id"])
        self.assertEqual(manager.agent._t_acc_round, 2)
        self.assertEqual(manager.agent._build["baseline_scope"], "future")
        self.assertEqual(control.read_text(), "future")

    def test_review_and_execution_survive_save_switch_and_rollback(self):
        self.start()
        self.agent.process({"type": "human_op", "action": "approve"})
        self.agent.process({"type": "ai_report", "task_id": "A", "result": "done"})
        self.agent._tacc_baseline = {"status": "frozen"}
        self.agent.delivery_checks["final_review"] = {"status": "issues_found"}
        self.agent._verification_pin = {"report_hash": "original"}
        self.agent.model_calls = 7
        self.agent.model_budget = 20
        self.agent.delivery_seq = 4
        preview = self.agent.preview_change({"task_ids": ["A"], "summary": "revisit"})
        dispatch = self.agent.tasks["A"]["execution"]["dispatch_id"]
        saved = self.agent.create_save({"name": "review"})
        self.agent.model_calls = self.agent.delivery_seq = 0
        self.agent.load_save(saved["save_id"])

        def check_restored():
            current = self.manager.agent
            self.assertEqual(current.delivery_seq, 4)
            self.assertEqual((current.model_calls, current.model_budget), (7, 20))
            self.assertEqual(current.delivery_checks["final_review"]["status"], "issues_found")
            self.assertEqual(current._verification_pin, {"report_hash": "original"})
            self.assertEqual(current.tasks["A"]["execution"]["dispatch_id"], dispatch)
            self.assertIn(preview["change_id"], current._change_previews)

        check_restored()
        self.manager.create("other")
        self.manager.switch(self.pid)
        check_restored()
        checkpoint = self.manager.checkpoint(self.pid, {"name": "review"})
        self.manager.agent.delivery_checks = None
        self.manager.rollback(self.pid, checkpoint["checkpoint_id"])
        check_restored()

    def test_manual_filter_and_foreign_id(self):
        self.start()
        workspace = self.agent.out_dir
        for key in (".env", ".ENV.local", "cli-config.local.json", "server.key",
                    "session.db-wal", ".llm_config.json", "key.pem", "session.db-shm"):
            (workspace / key).write_text("secret-value")
        (workspace / "keep.txt").write_text("public")
        status, result = self.manager.route("POST", self.path + "/checkpoints",
            {"name": "save", "req_job": {"api_key": "secret-value", "state": "done"}})
        self.assertEqual(status, 201)
        cid = result["checkpoint"]["checkpoint_id"]
        folder = self.manager.checkpoints.root(self.pid) / cid
        self.assertTrue((folder / "files/workspace/keep.txt").exists())
        self.assertFalse(any(b"secret-value" in p.read_bytes() for p in folder.rglob("*") if p.is_file()))
        legacy = self.agent.create_save({"name": "legacy"})["save_id"]
        self.manager.rollback(self.pid, cid)
        self.assertEqual((workspace / ".env").read_text(), "secret-value")
        self.assertEqual(self.manager.agent.list_saves()[0]["save_id"], legacy)
        new = self.manager.create()["active_project_id"]
        with self.assertRaises(FileNotFoundError):
            self.manager.rollback(new, cid)
        self.assertEqual(self.manager.checkpoints.listing(new)["checkpoints"], [])

    def test_failure_mid_install(self):
        self.start()
        marker = self.agent.out_dir / "current"
        marker.write_text("keep")
        epoch = self.manager.active_epoch
        rename = Path.rename
        def fail(src, dst):
            if src.name == "inputs" and src.parent.name == "new":
                raise OSError("file in use")
            return rename(src, dst)
        with patch.object(Path, "rename", fail), self.assertRaises(OSError):
            self.manager.rollback(self.pid, self.rows()[0]["checkpoint_id"])
        self.assertEqual(marker.read_text(), "keep")
        self.assertEqual(self.manager.active_epoch, epoch)
        self.assertIs(self.manager.agent, self.agent)
        self.assertTrue(self.agent.upload_path.is_file())
        self.assertFalse((marker.parent.parent / "rollback.json").exists())
        self.assertTrue(self.agent._worker_thread.is_alive())

    def test_remote_barrier_and_binding(self):
        from unittest.mock import Mock
        remote = self.manager.requirements = Mock()
        remote.status.return_value = {"state": "running", "run_id": "req_new"}
        remote.wait_quiescent.return_value = False
        for _ in range(2):
            meta = self.manager.update(self.pid, {"req_job_id": "job", "req_run_id": "req_new",
                                                 "idea": "changed"})["project"]
        self.assertEqual(meta["req_run_ids"].count("req_new"), 1)
        self.assertEqual(self.manager.pause(self.pid)["lifecycle"], "pausing")
        with self.assertRaises(RuntimeError):
            self.manager.update(self.pid, {"req_job_id": "different"})
        self.assertEqual(self.manager.projects[self.pid]["req_job_id"], "job")
        second = self.manager.create(switch=False)["project"]["project_id"]
        with self.assertRaises(RuntimeError):
            self.manager.switch(second)
        self.assertEqual(self.manager.active_project_id, self.pid)
        remote.wait_quiescent.return_value = True
        self.assertTrue(self.manager.pause(self.pid)["paused"])
        self.manager.resume(self.pid)
        remote.resume.assert_called_once_with("job")
        self.manager.switch(second)
        remote.pause.assert_called_with("job")
        self.assertEqual(self.manager.store.meta(self.pid)["lifecycle"], "paused")

    def test_recover_interrupted_transaction(self):
        self.start()
        live = self.agent.out_dir
        flag = live / "flag"
        flag.write_text("before")
        (live / ".env").write_text("local")
        self.manager.pause(self.pid)
        self.agent.close()
        store = self.manager.checkpoints
        cid = self.rows()[0]["checkpoint_id"]
        with self.assertRaises(KeyboardInterrupt):
            with store.restore(self.pid, cid):
                self.assertFalse(flag.exists())
                raise KeyboardInterrupt
        self.assertTrue((live.parent / "rollback.json").exists())
        self.manager = ProjectManager(Path(self.tmp.name), mock=True)
        self.assertEqual(flag.read_text(), "before")
        self.assertEqual((live / ".env").read_text(), "local")
        self.assertFalse((live.parent / "rollback.json").exists())
        self.assertTrue(self.manager.agent._waiting_for_plan())

    def test_gateway_roundtrip(self):
        self.start()
        orch = AgentServer(("127.0.0.1", 0), AgentHandler)
        orch.manager = self.manager
        proxy = gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
        for server in (orch, proxy):
            threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.enterContext(patch.object(gateway.Config, "orchestrator", f"http://127.0.0.1:{orch.server_port}"))

        def call(method, suffix, body=None, status=200):
            conn = HTTPConnection("127.0.0.1", proxy.server_port, timeout=10)
            try:
                conn.request(method, self.path + suffix, json.dumps(body) if body is not None else None)
                response = conn.getresponse()
                data = json.loads(response.read())
                self.assertEqual(response.status, status, data)
                return data
            finally:
                conn.close()

        meta = call("PATCH", "", {"idea": "test", "req_run_id": "req_gateway"})["project"]
        self.assertEqual(meta["req_run_ids"][-1], "req_gateway")
        self.assertTrue(call("POST", "/pause", {})["quiescent"])
        self.assertEqual(call("POST", "/resume", {})["progress"]["waiting_on"]["gate_type"], "plan_approval")
        cp = call("POST", "/checkpoints", {"name": "manual"}, 201)["checkpoint"]
        self.assertEqual(call("GET", "/checkpoints")["active_checkpoint_id"], cp["checkpoint_id"])
        restored = call("POST", "/rollback", {"checkpoint_id": cp["checkpoint_id"]})
        self.assertTrue(restored["progress"]["paused"])
        self.assertEqual(restored["active_epoch"], 2)
        self.assertEqual(restored["project"]["active_checkpoint_id"], cp["checkpoint_id"])

    def test_timeout_before_protection_and_readonly_restore(self):
        import stat
        self.start()
        path = self.agent.out_dir / "readonly.txt"
        path.write_text("old")
        path.chmod(stat.S_IREAD)
        self.addCleanup(lambda: path.chmod(stat.S_IWRITE) if path.exists() else None)
        cp = self.manager.checkpoint(self.pid, {"name": "locked"})
        path.chmod(stat.S_IWRITE)
        path.write_text("current")
        path.chmod(stat.S_IREAD)
        with patch.object(self.agent, "wait_quiescent", return_value=False):
            with self.assertRaises(RuntimeError):
                self.manager.rollback(self.pid, cp["checkpoint_id"])
        self.assertEqual(path.read_text(), "current")
        self.assertEqual(self.rows()[-1], cp)
        self.manager.rollback(self.pid, cp["checkpoint_id"])
        self.assertEqual(path.read_text(), "old")
        self.assertFalse(list(path.parent.parent.glob("txn_*")))

    def test_running_resume_requires_explicit_execution(self):
        self.start()
        self.agent.process({"type": "human_op", "action": "approve"})
        self.manager.pause(self.pid)
        with patch.object(self.agent, "_dispatch_ready") as dispatch:
            result = self.manager.resume(self.pid)
            self.assertTrue(result["progress"]["execution_held"])
            dispatch.assert_not_called()
            self.agent.process({"type": "human_op", "action": "resume_all"})
            dispatch.assert_called_once()
