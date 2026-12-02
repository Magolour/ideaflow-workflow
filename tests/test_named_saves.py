import json
import tempfile
import unittest
import urllib.error
from urllib.request import Request
from pathlib import Path

from test_api_gaps import _OPENER, approve_plan, get_json, post_json, running_server, wait_for_progress


class NamedSaveTest(unittest.TestCase):
    def test_round_trips_at_review_pause_and_completion(self):
        with tempfile.TemporaryDirectory() as temp, running_server(Path(temp)) as (url, agent):
            tasks = [{"task_id": "T1", "name": "Inspect", "suggested_role": "ai"},
                     {"task_id": "T2", "name": "Finish", "suggested_role": "ai",
                      "depends_on": ["T1"]}]
            post_json(url + "/api/start", tasks)
            Path(temp, "work.txt").write_text("workspace")
            Path(temp, ".env").write_text("ignore")

            def action(name, **fields):
                return post_json(url + "/api/events", {"type": "human_op", "action": name, **fields})

            def round_trip(name, expected_status, expected_paused):
                before = get_json(url + "/api/progress")
                archived = post_json(url + "/api/saves", {"name": name, "req_run_id": "requirements-1"})
                save = archived["meta"]
                replay_url = url + "/api/replay?seq=0"
                initial = get_json(replay_url)
                self.assertFalse(Path(temp, "saves", save["save_id"], "files", ".env").exists())
                post_json(url + "/api/reset", {})
                restored = post_json(url + "/api/saves/load", {"save_id": save["save_id"]})
                self.assertEqual(restored["meta"]["req_run_id"], "requirements-1")
                p = restored["progress"]
                self.assertEqual(p["status"], expected_status)
                self.assertEqual(p["paused"], expected_paused)
                self.assertEqual(agent.global_paused, expected_paused)
                for field in ("tasks", "waiting_on", "decisions", "layers", "paused_tasks"):
                    self.assertEqual(p[field], before[field], field)
                self.assertEqual(get_json(url + "/api/progress")["edges"], before["edges"])
                self.assertEqual(get_json(replay_url), initial)
                self.assertEqual(Path(temp, "work.txt").read_text(), "workspace")
                return p

            review = round_trip("before review", "waiting_human", False)
            self.assertEqual(review["waiting_on"]["gate_type"], "plan_approval")
            approve_plan(url)
            round_trip("running", "running", True)
            action("resume_all")
            wait_for_progress(url, lambda p: not p["paused"])
            action("pause_all")
            round_trip("paused", "running", True)
            action("resume_all")
            wait_for_progress(url, lambda p: not p["paused"])
            for tid in ("T1", "T2"):
                post_json(url + "/api/events", {"type": "ai_report", "task_id": tid, "result": "done"})
                wait_for_progress(url, lambda p: any(t["task_id"] == tid and t["status"] == "done"
                                                     for t in p["tasks"]))
            wait_for_progress(url, lambda p: p["status"] == "delivery_pending")
            action("approve")
            wait_for_progress(url, lambda p: p["status"] == "completed")
            round_trip("done", "completed", False)
            saves = get_json(url + "/api/saves")["saves"]
            self.assertEqual(len(saves), 4)
            with _OPENER.open(Request(url + "/api/saves?id=" + saves[0]["save_id"], method="DELETE")) as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(len(get_json(url + "/api/saves")["saves"]), 3)

    def test_load_refuses_path_traversal(self):
        with tempfile.TemporaryDirectory() as temp, running_server(Path(temp)) as (url, _):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                post_json(url + "/api/saves/load", {"save_id": "../etc"})
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("error", json.load(caught.exception))
            request = Request(url + "/api/saves?id=..%2Fetc", method="DELETE")
            with self.assertRaises(urllib.error.HTTPError) as deleted:
                _OPENER.open(request)
            self.assertEqual(deleted.exception.code, 400)
            deleted.exception.close()
