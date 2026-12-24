"""Real Python unittest processes and the workbench's level-one repair route."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests import test_workbench_tacc_wiring as wiring
import agent
import execution_loop
from win_process import hidden_process_kwargs


class CandidateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.module = {"file_path": "value.py", "test_file": "test_value.py"}
        self.source = self.root / "value.py"
        self.test = self.root / "test_value.py"
        self.source.write_bytes(b"VALUE = 0\n")
        self.test.write_bytes(b"import unittest, value\nclass Check(unittest.TestCase):\n"
                              b"    def test_value(self): self.assertEqual(value.VALUE, 1)\n")
        for name in ("spec.json", "scaffold_contract.json", "other.py"):
            (self.root / name).write_bytes(b"{}")
        self.original = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def test_restored_mode_and_unknown_process(self):
        app = agent.RealtimeAgent(self.root, upload_path=self.root / "input")
        self.addCleanup(app.close)
        app.tasks = {"T": {"task_id": "T", "execution": {"process_state": "active"}}}
        app._execution_mode = "agentic"
        state = app.export_state()
        app._execution_mode = None
        with patch.dict(os.environ, IDEAFLOW_EXECUTION_MODE="legacy"):
            app.restore_state(state)
            self.assertEqual(app._execution_mode, "agentic")
            with self.assertRaisesRegex(ValueError, "PROCESS_STATE_UNKNOWN"):
                app._execute_task(app.tasks["T"])
            with self.assertRaisesRegex(ValueError, "PROCESS_STATE_UNKNOWN"):
                app._begin_attempt(app.tasks["T"])
            self.assertEqual(app.tasks["T"]["execution"]["process_state"], "unknown")
            app.tasks.clear()
            app.codegen = app._prepare_revision = True
            app.spec = {"status": "confirmed", "modules": [1], "acceptance": [1]}
            with patch("agent.workbench_tacc.read", return_value=app.spec), \
                    patch("agent.agentic_executor.prepare_agentic", side_effect=ValueError("stop")) as prepare:
                app._prepare_project()
                prepare.assert_called_once()

    def verify(self, code=b"VALUE = 1\n", extra=None, timeout=10):
        def repair(work):
            self.assertNotEqual(work.resolve(), self.root.resolve())
            (work / "value.py").write_bytes(code)
            if extra:
                extra(work)
            return {"changed": True}

        result = execution_loop.verify_candidate_repair(
            self.root, self.module, repair, round_no=1, timeout=timeout)
        if not result["committed"]:
            self.assertFalse(result["changed"])
        return result

    def test_commit_only_verified_source(self):
        before = set(self.root.iterdir())
        with patch("execution_loop.os.replace", wraps=os.replace) as replace:
            result = self.verify()
        self.assertTrue(result["committed"], result)
        self.assertEqual(result["original_hash"], self.original)
        self.assertEqual(result["candidate_hash"], agent._file_hash(self.source))
        self.assertEqual(self.source.read_bytes(), b"VALUE = 1\n")
        self.assertEqual(set(self.root.iterdir()), before)
        replace.assert_called_once()
        src, dst = map(Path, replace.call_args.args)
        self.assertEqual(src.parent, dst.parent)
        self.assertEqual(dst.resolve(), self.source.resolve())

    def test_failure_preserves_source(self):
        result = self.verify(b"VALUE = 2\n")
        self.assertIn("AssertionError", result["detail"])
        self.assertEqual(result["unit_test_exit_code"], 1)
        self.assertEqual(agent._file_hash(self.source), self.original)

    def test_test_mutation(self):
        result = self.verify(extra=lambda w: (w / self.test.name).unlink())
        self.assertFalse(result["tests_unchanged"])
        self.assertIn(self.test.name, result["detail"])
        self.assertIsNone(result["unit_test_exit_code"])
        self.assertEqual(agent._file_hash(self.source), self.original)

    def test_scope_and_frozen_contracts(self):
        for name in ("other.py", "new.py", "spec.json", "scaffold_contract.json"):
            with self.subTest(name=name):
                result = self.verify(extra=lambda w: (w / name).write_bytes(b"#"))
                self.assertIn(name, result["detail"])
                self.assertEqual(agent._file_hash(self.source), self.original)

    def test_runtime_mutation(self):
        for name in ("test_value.py", "spec.json", "other.py", "value.py"):
            result = self.verify(f"VALUE = 1\nfrom pathlib import Path\nPath('{name}').unlink()\n".encode())
            self.assertEqual(result["unit_test_exit_code"], 0)
            self.assertIn(name, result["detail"])
            self.assertEqual(agent._file_hash(self.source), self.original)

    def test_timeout_stops_descendant(self):
        result = self.verify(b"import subprocess, sys, time\n"
                             b"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                             b"print('child', p.pid, flush=True)\ntime.sleep(30)\n", timeout=1.5)
        self.assertIn("TIMEOUT", result["detail"])
        pid = int(result["detail"].split("child ")[1].split()[0])
        if os.name == "nt":
            import _winapi
            try:
                handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            except OSError as exc:
                self.assertEqual(exc.winerror, 87)  # PID no longer exists
            else:
                try:
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 0), 0)
                finally:
                    _winapi.CloseHandle(handle)
        else:
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True)
            self.assertTrue(not state.stdout.strip() or state.stdout.strip().startswith(b"Z"))
        self.assertEqual(agent._file_hash(self.source), self.original)

    def test_zero_and_skipped_are_not_success(self):
        for source, marker in [(b"", "Ran 0 tests"),
                               (self.test.read_bytes().replace(b"    def", b"    @unittest.skip('x')\n    def"),
                                "skipped=1")]:
            self.test.write_bytes(source)
            result = self.verify()
            self.assertEqual(result["unit_test_exit_code"], 0)
            self.assertIn(marker, result["detail"])
            self.assertEqual(agent._file_hash(self.source), self.original)

    def test_concurrent_writer(self):
        result = self.verify(extra=lambda w: self.source.write_bytes(b"# external"))
        self.assertIn("CONFLICT", result["detail"])
        self.assertEqual(self.source.read_bytes(), b"# external")

    def test_path_escape(self):
        self.module["file_path"] = "../outside.py"
        self.assertIn("UNSAFE_PATH", self.verify()["detail"])

    def test_windows_short_path_workspace_is_accepted(self):
        if os.name != "nt":
            return
        import ctypes
        buffer = ctypes.create_unicode_buffer(1024)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(self.root), buffer, 1024)
        if not length:
            return
        short_root = Path(buffer.value)

        def repair(work):
            (work / "value.py").write_bytes(b"VALUE = 1\n")
            return {"changed": True}

        result = execution_loop.verify_candidate_repair(
            short_root, self.module, repair, round_no=1, timeout=10)
        self.assertTrue(result["committed"], result)
        self.assertEqual(self.source.read_bytes(), b"VALUE = 1\n")

    def test_directory_link_is_rejected_before_repair(self):
        folder = self.root / "real"
        folder.mkdir()
        link = self.root / "linked"
        if os.name == "nt":
            subprocess.run([os.environ["ComSpec"], "/d", "/c", "mklink", "/J", "linked", "real"],
                           cwd=self.root, check=True, capture_output=True, **hidden_process_kwargs())
        else:
            link.symlink_to(folder, target_is_directory=True)
        result = self.verify(extra=lambda work: self.fail("repair reached linked workspace"))
        self.assertIn("UNSAFE_PATH", result["detail"])


class AgentTest(unittest.TestCase):
    def exercise(self, reply, enabled="1"):
        fixture = wiring.WiringTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        base = fixture.a.provider
        calls = []

        def provider(system, user, request_id=None):
            if request_id.startswith("repair:"):
                calls.append(request_id)
                if isinstance(reply, Exception):
                    raise reply
                if reply:
                    return reply
                request_id = "codegen:MOD-M-01"
            answer = base(system, user, request_id=request_id)
            if request_id == "codegen:MOD-M-01":
                return {"code": answer["code"] + "\nraise ValueError('broken')\n"}
            return answer

        fixture.a.provider = provider
        with patch.dict(os.environ, IDEAFLOW_CANDIDATE_REPAIR=enabled):
            fixture.run_plan()
        task = fixture.a.tasks["T1T"]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(fixture.a.waiting_on["gate_type"], "task_failed")
        return fixture.a, task, calls

    def test_duplicate_failure_stops(self):
        app, task, calls = self.exercise(None)
        self.assertEqual(len(calls), 2)
        evidence = app._latest_evidence(task)
        self.assertIn("无进展", evidence["stdout_tail"])
        self.assertTrue(evidence["candidate_repair"]["failure_fingerprint"])

    def test_permanent_provider_failure(self):
        for code in ("CLI_AUTH_REQUIRED", "CLI_QUOTA_EXHAUSTED"):
            app, task, calls = self.exercise(agent.CLIError(code, "repair", "stop"))
            self.assertEqual(len(calls), 1)
            self.assertTrue(app.global_paused)
            self.assertIn(code, task["last_error"])

    def test_proposal_needs_approval(self):
        proposal = {"reason": "改签名", "changes": "增加参数"}
        app, task, calls = self.exercise({"proposal": proposal})
        self.assertEqual(len(calls), 1)
        self.assertEqual(task["_repair_proposal"]["proposal"], proposal)
        self.assertEqual(app._latest_evidence(task)["candidate_repair"]["status"], "proposal")

    def test_disabled_keeps_legacy_route(self):
        with patch("execution_loop.verify_candidate_repair") as verify:
            app, task, calls = self.exercise({"proposal": {"reason": "review", "changes": "args"}}, "0")
        verify.assert_not_called()
        self.assertIn("_repair_proposal", task)
        self.assertNotIn("candidate_repair", app._latest_evidence(task))

    def test_canonical_safe_root_allows_non_symlink_short_path_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp).resolve()
            # 模拟 Windows 8.3 短路径（如 RUNNER~1 vs runneradmin）：无符号链接且 samefile 为真时允许通过
            canonical = execution_loop._canonical_safe_root(str(real_dir).lower() if os.name == "nt" else real_dir)
            self.assertEqual(canonical, real_dir)
            # 若任意祖先存在 reparse point / symlink，仍必须拒绝
            with patch.object(Path, "resolve", return_value=real_dir.parent / "different"), \
                    patch("os.path.samefile", return_value=False):
                with self.assertRaisesRegex(ValueError, "UNSAFE_PATH"):
                    execution_loop._canonical_safe_root(real_dir)
