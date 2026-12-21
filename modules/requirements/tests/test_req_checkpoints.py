import json
import stat
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from ideaflow import req_checkpoints, specflow
from ideaflow.agents import MockAgent
from ideaflow.server import make_server, scan_runs
from ideaflow.storage import read_json


class RequirementCheckpoints(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.target = self.base / "req_test"
        self.start()
        self.addCleanup(self.stop)

    def start(self):
        self.server = make_server("127.0.0.1", 0, self.base, quiet=True)
        self.store = self.server.job_store
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        for job in self.store.jobs_for(self.target):
            if job._worker.is_alive():
                job.cancel()
                job._worker.join(5)

    def request(self, path, status=200, **data):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            if "?" in path:
                connection.request("GET", path)
            else:
                data.setdefault("run_id", self.target.name)
                connection.request("POST", path, json.dumps(data), {"Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, status, result)
            return result
        finally:
            connection.close()

    def generate(self, waiting=False):
        return self.request("/api/generate", 202, flow="spec", confirmed_by="tester",
                            idea="做一个校园二手书交易小程序", await_answers=waiting)["job_id"]

    def wait(self, jid, state="done"):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = self.request("/api/job?id=" + jid)["job"]
            if job["state"] in (state, "done", "error", "cancelled"):
                self.assertEqual(job["state"], state, job.get("error"))
                if state == "done":
                    self.store.get(jid)._worker.join(2)
                return job
            time.sleep(.02)
        self.fail(f"job {jid} did not reach {state}")

    def history(self):
        return self.request("/api/req/checkpoints?run_id=req_test")["checkpoints"]

    def rollback(self, cid):
        return self.request("/api/req/rollback", checkpoint_id=cid)

    def test_milestones_and_reuse(self):
        self.wait(self.generate())
        stages = {row["stage"]: row["checkpoint_id"] for row in self.history()}
        self.assertTrue({"req_discussion_done", "req_snapshot_ready", "req_drafts_ready",
                         "req_spec_ready"}.issubset(stages))
        self.assertFalse(list(self.target.rglob(".req_checkpoints")))
        self.assertEqual(len(scan_runs(self.base)), 1)
        original = read_json(self.target / "snapshot.json")
        for stage in ("req_snapshot_ready", "req_drafts_ready"):
            with self.subTest(stage=stage):
                restored = self.rollback(stages[stage])
                self.assertTrue(restored["resumable"])
                self.assertIsNone(restored["run"]["spec"])
                with patch.object(specflow, "run_discussion", side_effect=AssertionError), \
                     patch.object(specflow, "synthesize", side_effect=AssertionError), \
                     patch.object(specflow, "run_race", wraps=specflow.run_race) as race, \
                     patch.object(specflow, "review_all", wraps=specflow.review_all) as review:
                    self.wait(self.request("/api/job/resume_run", 202)["job_id"])
                    self.assertEqual(race.call_count, int(stage == "req_snapshot_ready"))
                    self.assertEqual(review.call_count, race.call_count)
                self.assertEqual(read_json(self.target / "snapshot.json"), original)
                self.assertTrue((self.target / "manifest.json").exists())
        self.assertTrue(self.request("/api/job/resume_run")["already_done"])

    def test_gate_reanswer_and_roll_forward(self):
        jid = self.generate(True)
        pending = self.wait(jid, "awaiting_human")["pending_questions"]
        question = next(row["id"] for row in pending if row["blocking"])
        gate = self.history()[0]
        self.assertEqual(gate["stage"], "req_discussion_gate")
        self.request("/api/job/answer", job_id=jid, question_id=question, answer="由学生会验收", actor="tester")
        self.wait(jid)
        manual = self.request("/api/req/checkpoints", 201, name="版本一")["checkpoint"]
        self.assertEqual(manual["kind"], "manual")
        original = read_json(self.target / "spec.json")
        for name in ("discussion", "replay"):
            (self.target / name).chmod(stat.S_IREAD)
        restored = self.rollback(gate["checkpoint_id"])
        self.assertEqual(restored["job_meta"]["answers"], {})
        self.assertEqual(self.history()[-1]["kind"], "pre_rollback")
        self.wait(self.request("/api/job/resume_run", 202, answers={question: "由图书馆验收"})["job_id"])
        self.assertIn("由图书馆验收", (self.target / "snapshot.json").read_text(encoding="utf-8"))
        self.assertNotEqual(read_json(self.target / "spec.json")["snapshot_ref"], original["snapshot_ref"])
        self.assertFalse(self.rollback(restored["pre_rollback_checkpoint_id"])["resumable"])
        self.assertEqual(read_json(self.target / "spec.json"), original)

    def test_restart_with_answer_and_cached_clarification(self):
        jid = self.generate(True)
        question = self.wait(jid, "awaiting_human")["pending_questions"][0]["id"]
        job = self.store.get(jid)
        job.llm = {"api_key": "never-persist-this"}
        job.cli_profiles = {"token": "never-persist-this"}
        self.request("/api/job/pause", job_id=jid)
        self.request("/api/job/answer", job_id=jid, question_id=question, answer="图书馆", actor="tester")
        meta = self.store.checkpoints.read_job_meta(self.target.name)
        self.assertEqual(meta["answers"][question], "图书馆")
        self.assertEqual(meta["answered_questions"][0]["answer"], "图书馆")
        self.assertNotIn("never-persist-this", json.dumps(meta))
        self.assertTrue((self.target / "model_cache.json").exists())
        self.stop()
        self.start()
        calls = []
        respond = MockAgent.respond

        def track(agent, stage, *args):
            calls.append(stage)
            return respond(agent, stage, *args)

        with patch.object(MockAgent, "respond", track):
            new = self.request("/api/job/resume_run", 202)["job_id"]
            self.assertNotEqual(new, jid)
            self.wait(new)
        self.assertNotIn("clarify", calls)
        self.assertIn("diverge", calls)
        self.assertTrue(self.request("/api/job/resume_run")["already_done"])

    def test_active_cancel_and_validation(self):
        jid = self.generate(True)
        self.wait(jid, "awaiting_human")
        self.request("/api/job/pause", job_id=jid)
        self.assertTrue(self.request("/api/job/resume_run")["existing"])
        self.request("/api/req/rollback", 400, checkpoint_id="../bad")
        self.request("/api/job/resume_run", 400, run_id="..")
        self.rollback(self.history()[0]["checkpoint_id"])
        self.assertFalse(self.store.get(jid)._worker.is_alive())
        self.assertIsNone(self.store.get(jid).error)
        self.assertFalse((self.target / "spec.json").exists())

    def test_long_requirements_path_checkpoint_copy_and_restore(self):
        self.addCleanup(req_checkpoints._cleanup, self.base)

        def fs(path):
            return Path(req_checkpoints._fs_path(path))

        target = self.base / "req_long"
        nested = target / "discussion"
        long_segment = "20261220-142233-" + "完整网页端教务管理系统" * 4
        for index in range(4):
            self.assertLessEqual(len(f"{long_segment}-{index}".encode("utf-8")), 255)
            nested = nested / f"{long_segment}-{index}"
        fs(nested).mkdir(parents=True)
        marker = nested / "initial_draft_attempts.json"
        fs(marker).write_text('{"attempts": [1]}', encoding="utf-8")
        checkpoint_store = req_checkpoints.ReqCheckpointStore(self.base)
        meta = checkpoint_store.create(target.name, "manual", "长路径")
        self.assertTrue((fs(checkpoint_store.root / target.name / meta["checkpoint_id"] /
                            "files" / "discussion")).is_dir())
        fs(marker).write_text('{"attempts": [2]}', encoding="utf-8")
        restored = checkpoint_store.restore(target.name, meta["checkpoint_id"])
        self.assertTrue(restored["ok"])
        self.assertEqual(json.loads(fs(marker).read_text(encoding="utf-8")),
                         {"attempts": [1]})

    def test_restart_recovers_interrupted_swap(self):
        self.target.mkdir()
        marker = self.target / "branch.txt"
        marker.write_text("old")
        store = self.store.checkpoints
        cid = store.create(self.target.name)["checkpoint_id"]
        marker.write_text("current")
        with patch.object(req_checkpoints.ReqCheckpointStore, "_restore_job",
                          side_effect=[None, SystemExit]), self.assertRaises(SystemExit):
            store.restore(self.target.name, cid)
        self.assertEqual(marker.read_text(), "old")
        self.stop()
        self.start()
        self.assertEqual(marker.read_text(), "current")
        self.assertFalse(list(store.root.rglob("rollback.json")))
