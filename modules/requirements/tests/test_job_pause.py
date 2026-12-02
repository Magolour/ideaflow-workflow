import tempfile
import threading
import unittest
from ideaflow.pipeline import run
from ideaflow.server import Job


class JobPauseTest(unittest.TestCase):
    def test_pipeline_waits_then_completes(self):
        job = Job("test", "Build a catalogue", [], {}, 1, 0.7, state="running")
        entered = threading.Event()
        completed = threading.Event()

        def wait():
            entered.set()
            job.pause_event.wait()

        with tempfile.TemporaryDirectory() as folder:
            def worker():
                run(job.idea, out_dir=folder, max_rounds=1, wait_if_paused=wait)
                completed.set()

            job.set_paused(True)
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(job.view()["paused"])
                self.assertFalse(completed.is_set())
            finally:
                job.set_paused(False)
                thread.join(5)
            self.assertFalse(job.view()["paused"])
            self.assertTrue(completed.is_set())
