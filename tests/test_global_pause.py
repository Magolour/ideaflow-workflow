import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_api_gaps import approve_plan, post_json, running_server, wait_for_progress


class GlobalPauseTest(unittest.TestCase):
    def test_pause_during_command_stops_next_dispatch(self):
        entered = threading.Event()
        finish = threading.Event()

        with tempfile.TemporaryDirectory() as folder, running_server(Path(folder), auto_exec=True) as (url, agent):
            original = agent._execute_task

            def execute(task, **kwargs):
                if task["task_id"] == "T1":
                    released = agent._release_lock_if_owned(agent.lock)
                    try:
                        entered.set()
                        self.assertTrue(finish.wait(5))
                    finally:
                        if released:
                            agent.lock.acquire()
                return original(task, **kwargs)

            def action(name):
                return post_json(url + "/api/events", {"type": "human_op", "action": name})

            tasks = [{"task_id": f"T{i}", "name": f"Task {i}", "suggested_role": "ai",
                      "acceptance_items": ['cmd: python -c "print(1)"']} for i in (1, 2)]
            with patch.object(agent, "_execute_task", execute):
                post_json(url + "/api/start", tasks)
                try:
                    approve_plan(url)
                    self.assertTrue(entered.wait(5))
                    action("pause_all")
                    self.assertTrue(wait_for_progress(url, lambda p: p["paused"])["paused"])
                finally:
                    finish.set()
                paused = wait_for_progress(url, lambda p: p["done"] == 1)
                self.assertTrue(paused["paused"])
                self.assertEqual(paused["tasks"][1]["status"], "pending")
                action("resume_all")
                complete = wait_for_progress(url, lambda p: p["status"] == "delivery_pending")
                self.assertFalse(complete["paused"])
                self.assertEqual(complete["done"], 2)
