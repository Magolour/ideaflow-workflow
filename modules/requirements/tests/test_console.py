"""控制台数据接口：运行列表与单次运行聚合。"""

from __future__ import annotations

import json
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

from ideaflow.demo import run_case
from ideaflow.server import load_run, make_server, resolve_history_run, scan_local_runs, scan_runs


class ConsoleDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        run = self.base / "20260101-000000-spec-demo"
        (run / "discussion" / "d1").mkdir(parents=True)
        (run / "spec.json").write_text(json.dumps({
            "spec_id": "SPEC-001", "version": 1, "status": "awaiting_human",
            "modules": [{"id": "M-01", "name": "登录"}],
        }), encoding="utf-8")
        (run / "snapshot.json").write_text(json.dumps({
            "source": {"raw_text": "做一个登录页"}, "items": [],
        }), encoding="utf-8")
        (run / "features.json").write_text(json.dumps({
            "features": [{"id": "F-01", "name": "登录"}],
        }), encoding="utf-8")
        (run / "discussion" / "d1" / "blackboard.json").write_text(json.dumps({
            "claims": [{"id": "CLM-001", "role": "ba", "text": "先做登录"}],
            "objections": [],
        }), encoding="utf-8")
        (run / "discussion" / "d1" / "events.jsonl").write_text(
            json.dumps({"seq": 1, "actor": "system", "action": "run_created"}) + "\n",
            encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_scan_runs_reads_summary(self) -> None:
        rows = scan_runs(self.base)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["idea"], "做一个登录页")
        self.assertEqual(rows[0]["features"], 1)
        self.assertEqual(rows[0]["modules"], 1)
        self.assertEqual(rows[0]["status"], "awaiting_human")

    def test_load_run_aggregates_files(self) -> None:
        run_id = scan_runs(self.base)[0]["id"]
        payload = load_run(self.base, run_id)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["spec"]["spec_id"], "SPEC-001")
        self.assertEqual(payload["features"]["features"][0]["name"], "登录")
        self.assertEqual(payload["board"]["claims"][0]["id"], "CLM-001")
        self.assertEqual(payload["events"][0]["seq"], 1)
        self.assertIsNone(payload["tradeoffs"])

    def test_disk_tradeoffs_match_live_result(self):
        folder = self.base / "comparison"
        result = run_case(out_dir=folder)
        (folder / "tradeoffs.json").unlink()
        payload = load_run(self.base, folder.name)
        self.assertTrue(payload["tradeoffs"]["items"])
        self.assertEqual(payload["tradeoffs"], result.tradeoffs)

        with make_server("127.0.0.1", 0, self.base, quiet=True) as server:
            thread = Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            client = HTTPConnection(*server.server_address, timeout=5)
            try:
                for path in (f"/api/run/{folder.name}", f"/api/run?id={folder.name}"):
                    client.request("GET", path)
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["tradeoffs"], result.tradeoffs)
            finally:
                client.close()
                server.shutdown()
                thread.join()

        draft = next((folder / "drafts").glob("*.json"))
        group = json.loads(draft.read_text(encoding="utf-8"))["group"]
        draft.write_text(json.dumps({"group": group}), encoding="utf-8")
        self.assertIsNone(load_run(self.base, folder.name)["tradeoffs"])
        draft.unlink()
        self.assertIsNone(load_run(self.base, folder.name)["tradeoffs"])

    def test_unknown_or_unsafe_run_is_rejected(self) -> None:
        self.assertIsNone(load_run(self.base, "missing"))
        self.assertIsNone(load_run(self.base, "../etc"))


class LocalHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.base = self.repo / "output" / "current" / "requirements"
        self.base.mkdir(parents=True)

    @staticmethod
    def make_run(root: Path, name: str, idea: str) -> Path:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "spec.json").write_text(json.dumps({
            "spec_id": "SPEC-" + name, "version": 1, "status": "confirmed", "modules": [],
        }, ensure_ascii=False), encoding="utf-8")
        (folder / "snapshot.json").write_text(json.dumps({
            "source": {"raw_text": idea}, "items": [],
        }, ensure_ascii=False), encoding="utf-8")
        return folder

    def test_lists_runs_from_all_local_stores_and_opens_remote_run(self) -> None:
        current = self.make_run(self.base, "20261219-100000-spec-current", "当前工程运行")
        old_root = self.repo / "output" / "old-demo" / "requirements"
        old = self.make_run(old_root, "20261219-090000-spec-old", "旧输出目录运行")
        module_root = self.repo / "modules" / "requirements" / "runs"
        module_run = self.make_run(module_root, "20261219-080000-spec-module", "默认运行目录")
        rows = scan_local_runs(self.base, repo_root=self.repo)
        self.assertEqual({row["id"] for row in rows}, {current.name, old.name, module_run.name})
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id[old.name]["root"], "output/old-demo/requirements")
        self.assertEqual(by_id[old.name]["idea"], "旧输出目录运行")
        self.assertEqual(resolve_history_run(self.base, old.name, repo_root=self.repo), old.resolve())
        self.assertIsNone(resolve_history_run(self.base, "../etc", repo_root=self.repo))

        with make_server("127.0.0.1", 0, self.base, quiet=True,
                         history_repo_root=self.repo) as server:
            thread = Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            client = HTTPConnection(*server.server_address, timeout=5)
            try:
                client.request("GET", "/api/runs")
                response = client.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual({row["id"] for row in body["runs"]},
                                 {current.name, old.name, module_run.name})
                client.request("GET", "/api/run?id=" + old.name)
                response = client.getresponse()
                payload = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual(payload["id"], old.name)
                self.assertEqual(payload["spec"]["spec_id"], "SPEC-" + old.name)
                client.request("DELETE", "/api/run?id=" + old.name)
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                response.read()
                self.assertFalse(old.exists())
            finally:
                client.close()
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
