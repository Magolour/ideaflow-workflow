import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.contracts import ContractError
from ideaflow.server import make_server
from ideaflow.specflow import (confirm_snapshot, run as run_spec,
                               snapshot_confirmation)


IDEA = "做一个简单的网页版待办清单"


class SnapshotConfirmationFlowTest(unittest.TestCase):
    def test_specflow_pauses_after_snapshot_until_human_confirms_then_resumes(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            target = base / "run-snap"
            first = run_spec(IDEA, out_dir=base, target_dir=target,
                             agent=MockAgent(), discuss=True,
                             require_snapshot_confirmation=True)
            payload = first.payload
            self.assertEqual(payload.get("status"), "awaiting_human")
            self.assertTrue(payload.get("awaiting_human_input"))
            self.assertEqual(payload.get("waiting_type"), "snapshot_confirmation")
            self.assertIn("确认后", payload.get("waiting_message") or "")
            self.assertEqual((payload.get("snapshot") or {}).get("status"), "draft")
            self.assertTrue(payload.get("snapshot"))
            self.assertTrue(payload.get("features"))
            self.assertEqual(first.snapshot.status, "draft")
            self.assertIsNone(first.snapshot.confirmed_by)
            self.assertIsNone(first.race)
            self.assertIsNone(first.spec)
            self.assertFalse((target / "drafts").exists())
            self.assertFalse((target / "race.json").exists())
            self.assertFalse((target / "prd.md").exists())
            preview = payload.get("prd_preview_markdown") or ""
            self.assertIn("PRD 草案", preview)
            self.assertIn("待人工确认", preview)
            self.assertIn("快照", preview)
            self.assertTrue(payload.get("prd_preview"))
            self.assertIsNone(snapshot_confirmation(target, first.snapshot))
            pending_checkpoint = max(
                target.glob("discussion/*/checkpoint.json"),
                key=lambda path: path.stat().st_mtime_ns, default=None)
            pending_resume = run_spec(
                IDEA, out_dir=base, target_dir=target, agent=MockAgent(), discuss=True,
                require_snapshot_confirmation=True, resume_artifacts=True,
                checkpoint=pending_checkpoint)
            self.assertEqual(pending_resume.payload.get("waiting_type"),
                             "snapshot_confirmation")
            self.assertIn("PRD 草案",
                          pending_resume.payload.get("prd_preview_markdown") or "")
            self.assertFalse((target / "prd.md").exists())

            with self.assertRaises(ContractError) as stale:
                confirm_snapshot(target, actor="human:tester",
                                 version=first.snapshot.version + 1,
                                 hash_value=first.snapshot.hash)
            self.assertEqual(stale.exception.code, "STALE_SNAPSHOT")
            with self.assertRaises(ContractError) as stale_hash:
                confirm_snapshot(target, actor="human:tester",
                                 version=first.snapshot.version,
                                 hash_value="bad-hash")
            self.assertEqual(stale_hash.exception.code, "STALE_SNAPSHOT")

            record = confirm_snapshot(
                target, actor="human:tester", reason="快照核对无误",
                version=first.snapshot.version, hash_value=first.snapshot.hash)
            self.assertTrue(record["confirmed"])
            self.assertEqual(record["actor"], "human:tester")
            self.assertEqual(record["snapshot_version"], first.snapshot.version)
            self.assertEqual(record["snapshot_hash"], first.snapshot.hash)
            self.assertEqual(snapshot_confirmation(target, first.snapshot)["actor"],
                             "human:tester")
            from ideaflow.snapshot import load as load_snapshot
            confirmed_snapshot = load_snapshot(target)
            self.assertEqual(confirmed_snapshot.status, "confirmed")
            self.assertEqual(confirmed_snapshot.confirmed_by, "human:tester")
            self.assertEqual((confirmed_snapshot.publication or {}).get("source"),
                             "human_confirmation")
            self.assertTrue((target / "prd.md").is_file())

            checkpoint = max(target.glob("discussion/*/checkpoint.json"),
                             key=lambda path: path.stat().st_mtime_ns, default=None)
            resumed = run_spec(IDEA, out_dir=base, target_dir=target,
                               agent=MockAgent(), discuss=True,
                               require_snapshot_confirmation=True,
                               resume_artifacts=True, checkpoint=checkpoint)
            self.assertIsNotNone(resumed.spec)
            self.assertEqual(resumed.spec.status, "confirmed")
            self.assertIsNotNone(resumed.race)
            self.assertEqual(sorted(resumed.race.drafts), ["A", "B"])
            self.assertTrue((target / "snapshot.json").is_file())
            self.assertTrue((target / "spec.json").is_file())


class SnapshotConfirmationServerTest(unittest.TestCase):
    def _request(self, server, method, path, payload=None):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            body = (json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    if payload is not None else None)
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def _wait_job(self, server, job_id, predicate, timeout=30):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            status, body = self._request(server, "GET", "/api/job?id=" + job_id)
            self.assertEqual(status, 200, body)
            last = body["job"]
            if predicate(last):
                return last
            time.sleep(0.05)
        self.fail(f"job did not reach expected state: {last}")

    def _start(self, base):
        server = make_server("127.0.0.1", 0, base, quiet=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        return server, thread

    @staticmethod
    def _stop(server, thread):
        server.shutdown()
        server.server_close()
        thread.join(3)

    def test_http_snapshot_confirmation_and_restart_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            run_id = "req_snap_confirm"
            server, thread = self._start(base)
            status, body = self._request(server, "POST", "/api/generate", {
                "idea": IDEA, "flow": "spec", "live": False, "backend": "mock",
                "run_id": run_id, "require_snapshot_confirmation": True,
            })
            self.assertEqual(status, 202, body)
            job_id = body["job_id"]
            waiting = self._wait_job(
                server, job_id,
                lambda row: row["state"] in {"awaiting_human", "done", "error"})
            self.assertEqual(waiting["state"], "awaiting_human", waiting.get("error"))
            self.assertEqual(waiting["waiting_type"], "snapshot_confirmation")
            self.assertEqual(waiting["waiting_state"], "awaiting_snapshot_confirmation")
            snapshot = (waiting.get("result") or {}).get("snapshot") or {}
            self.assertTrue(snapshot)
            target = base / run_id
            self.assertTrue((target / "snapshot.json").is_file())
            self.assertFalse((target / "spec.json").exists())
            self.assertFalse((target / "drafts").exists())
            self._stop(server, thread)

            restarted, restarted_thread = self._start(base)
            try:
                status, body = self._request(
                    restarted, "POST", "/api/req/confirm_snapshot", {
                        "run_id": run_id, "actor": "human:tester",
                        "reason": "重启后确认", "version": snapshot["version"],
                        "hash": snapshot["hash"],
                    })
                self.assertEqual(status, 202, body)
                self.assertTrue(body.get("resumed"))
                self.assertFalse(body.get("existing"))
                self.assertTrue(body.get("job_id"))
                self.assertTrue(body.get("confirmed"))
                final = self._wait_job(
                    restarted, body["job_id"],
                    lambda row: row["state"] in {"done", "error", "awaiting_human"})
                self.assertEqual(final["state"], "done", final.get("error"))
                self.assertTrue((target / "spec.json").is_file())
                self.assertTrue((target / "drafts").is_dir())
                marker = json.loads((target / "snapshot_confirmation.json").read_text(
                    encoding="utf-8"))
                self.assertTrue(marker["confirmed"])
                self.assertEqual(marker["actor"], "human:tester")
                self.assertEqual(marker["snapshot_hash"], snapshot["hash"])
            finally:
                self._stop(restarted, restarted_thread)


if __name__ == "__main__":
    unittest.main()
