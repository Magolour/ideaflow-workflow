from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_api_gaps import approve_plan, get_json, post_json, running_server, wait_for_progress


class GraphGateSummaryTest(unittest.TestCase):
    def test_graph_reapproval_has_no_open_wait_on_completion(self):
        with TemporaryDirectory() as temp, running_server(Path(temp), auto_exec=True) as (url, _):
            tasks = [{"task_id": f"T{i}", "name": f"Task {i}", "suggested_role": "ai"}
                     for i in range(1, 3)]
            p = post_json(url + "/api/start", tasks)["progress"]
            edited = post_json(url + "/api/graph/edit", {
                "plan_id": p["plan_id"], "plan_version": p["plan_version"],
                "actor": "human:web", "reason": "Adjust order",
                "ops": [{"op": "add_edge", "from": "T2", "to": "T1", "type": "resource"}],
            })
            self.assertEqual(edited["plan"]["version"], p["plan_version"] + 1)
            approve_plan(url)
            wait_for_progress(url, lambda p: p["status"] == "delivery_pending")
            post_json(url + "/api/events", {"type": "human_op", "action": "approve"})
            wait_for_progress(url, lambda p: p["status"] == "completed")
            waits = get_json(url + "/api/summary")["gate_waits"]
            self.assertEqual([row["gate_type"] for row in waits],
                             ["plan_approval", "plan_approval", "delivery_confirm"])
            self.assertEqual(waits[0]["actor"], "human:web")
            for row in waits:
                self.assertFalse(row.get("pending"))
                entered = datetime.fromisoformat(row["entered_at"])
                exited = datetime.fromisoformat(row["exited_at"])
                self.assertIsNotNone(entered.tzinfo)
                self.assertIsNotNone(exited.tzinfo)
                self.assertLessEqual(entered, exited)
