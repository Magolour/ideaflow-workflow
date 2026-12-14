"""本地假 CLI 及其子进程，不读取真实凭据或访问模型。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from ideaflow.cli_agent import _call, _parse_profile
from ideaflow.contracts import ContractError
from ideaflow.server import make_server, JobStore


def alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes as c
    api = c.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.restype = c.c_void_p
    handle = api.OpenProcess(0x100000, False, pid)
    if not handle:
        if c.get_last_error() == 87:
            return False
        raise c.WinError(c.get_last_error())
    try:
        return api.WaitForSingleObject(c.c_void_p(handle), 0) == 258
    finally:
        api.CloseHandle(c.c_void_p(handle))


class ProcessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        worker = self.root / "fake.py"
        worker.write_text(
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "req = json.load(sys.stdin.buffer)\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(20)'])\n"
            "Path(sys.argv[1], str(os.getpid())+'.pid').write_text(str(child.pid))\n"
            "print('secret-error', file=sys.stderr, flush=True)\n"
            "print('secret-output', flush=True)\n"
            "time.sleep(20)\n", encoding="utf8")
        self.command = [sys.executable, str(worker), str(self.root)]

    def pids(self):
        return [pid for f in self.root.glob("*.pid") for pid in (int(f.stem), int(f.read_text()))]

    def test_timeout_kills_descendants(self):
        profile = _parse_profile({"command": self.command, "timeout": 1.5})
        with self.assertRaises(ContractError) as error:
            _call(profile, [], stage="clarify", role="ba", temperature=0)
        self.assertEqual(error.exception.code, "CLI_TIMEOUT")
        self.assertEqual(len(self.pids()), 2)
        self.assertFalse(any(map(alive, self.pids())))

    def test_cancel_paused_and_human_wait(self):
        store = JobStore(self.root)
        for paused in (True, False):
            job = store.create(idea="测试", constraints=[], answers={}, flow="spec", backend="cli",
                               threshold=.7, max_rounds=1)
            job.state = "running"
            job.set_paused(paused)
            def wait():
                try:
                    if paused:
                        job.wait_if_paused()
                    else:
                        job.wait_for_answers([{"id": "q", "blocking": True}])
                except ContractError as error:
                    store._fail(job, error.code, error.message, error.path)
            thread = threading.Thread(target=wait, daemon=True)
            thread.start()
            store.cancel(job)
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(job.state, "stopped")
            self.assertFalse(job.pending_questions)

    def test_unconfirmed_exit_never_reports_stopped(self):
        store = JobStore(self.root)
        job = store.create(idea="测试", constraints=[], answers={}, flow="spec", backend="cli",
                           threshold=.7, max_rounds=1)
        store.cancel(job)
        job.cli_control.failed_cleanup.set()
        store._finish(job, "stopped")
        self.assertEqual(job.state, "error")
        self.assertEqual(job.error["code"], "CLI_CLEANUP_FAILED")
        with self.assertRaises(ContractError) as error:
            store.retry(job)
        self.assertEqual(error.exception.code, "CLI_CLEANUP_FAILED")

    def test_http_cancel_isolated_and_streamed(self):
        config = self.root / "config.json"
        config.write_text(json.dumps({"default": {"command": self.command, "timeout": 12}}))
        server = make_server("127.0.0.1", 0, self.root, quiet=True)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def api(path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            req = Request(f"http://127.0.0.1:{server.server_port}/api/" + path,
                          data=data, headers={"Content-Type": "application/json"})
            with urlopen(req, timeout=3) as response:
                return json.load(response)

        def until(jid, predicate):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                job = api("job?id=" + jid)["job"]
                if predicate(job):
                    return job
                time.sleep(.05)
            self.fail(str(job))

        with patch.dict(os.environ, {"IDEAFLOW_CLI_CONFIG": str(config)}):
            for i in range(2):
                jid = api("generate", {"backend": "cli", "idea": "做一个标准库计算器",
                                       "flow": "spec", "await_answers": True})["job_id"]
                job = until(jid, lambda j: any(r["stdout_bytes"] and r["stderr_bytes"]
                                               for r in j["cli_active"]))
                self.assertNotIn("secret-", str(job))
                self.assertEqual(job["cli_active"][0]["role"], "ba")
                if i == 0:
                    first = jid
                    pids = self.pids()
            self.assertEqual(len(self.pids()), 4)
            for target in (first, jid):
                api("job/cancel", {"job_id": target})
                job = until(target, lambda j: j["state"] == "stopped")
                self.assertFalse(job["cli_active"])
                self.assertFalse(job.get("result"))
                self.assertFalse(any(map(alive, pids)))
                if target == first:
                    self.assertTrue(all(map(alive, set(self.pids()) - set(pids))))
            self.assertFalse(any(map(alive, self.pids())))
