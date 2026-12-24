"""Workbench approval, scaffolded execution, independent gate attempts and read-only reports."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPECS = ROOT / "cases/specs"
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))
import agent
import cli_provider
from build_project import TranscriptProvider
from t_acc_pipeline import control_root


class WiringTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "project"
        self.a = agent.RealtimeAgent(self.out, auto_exec=True, upload_path=self.root / "input")
        self.a.auto_deps = False
        self.a.provider = TranscriptProvider(SPECS / "wordcount.transcript.json")
        self.raw = (SPECS / "wordcount.spec.json").read_bytes()
        env = patch.dict(os.environ, IDEAFLOW_EXECUTION_MODE="legacy")
        env.start()
        self.addCleanup(env.stop)

    def test_invalid_categories_stop_before_profile(self):
        import testgen
        import workbench_tacc

        for categories, reason in [(['normal'], 'CATEGORY_REASON_MISSING'),
                                   (['unknown'], 'BAD_CATEGORY_APPLICABILITY')]:
            with self.subTest(reason=reason):
                spec = json.loads(self.raw)
                spec['acceptance'][-1]['categories'] = categories
                provider = Mock(side_effect=AssertionError('unexpected profile call'))
                with self.assertRaises(testgen.TestgenError) as caught:
                    workbench_tacc.prepare(self.out, spec, provider, use_paired=False)
                provider.assert_not_called()
                self.assertEqual(caught.exception.reason, reason)
                self.assertTrue(workbench_tacc.permanent(caught.exception))

    def test_utf8_command_output(self):
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / 'echo.py').write_text("import sys; print('错误：请输入非空表达式', file=sys.stderr)", encoding='utf8')
        with patch.dict('os.environ', PYTHONIOENCODING='ascii', PYTHONUTF8='0'):
            evidence = self.a._execute_command({'kind': 'code'}, 'python echo.py')
        self.assertIn('错误：请输入非空表达式', evidence['stdout_tail'])

    def test_gbk_command_output_decoded(self):
        raw = "不是内部或外部命令".encode("gbk")
        with patch.object(agent.locale, "getpreferredencoding", return_value="gbk"):
            self.assertEqual(agent._decode_output(raw), "不是内部或外部命令")

    def test_command_timeout_kills_child_tree(self):
        import subprocess
        import time
        self.out.mkdir(parents=True, exist_ok=True)
        script = ("import subprocess, sys, time; "
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']); "
                  "time.sleep(5)")
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            agent._run_command_capture([sys.executable, "-c", script],
                                       env=dict(agent.os.environ), cwd=self.out, timeout=0.8)
        self.assertLess(time.monotonic() - started, 4)

    def test_proposal_retry_realigns_without_accepting_failure(self):
        base = self.a.provider
        calls = []

        def provider(system, user, request_id=None):
            calls.append(request_id)
            if request_id == 'repair:MOD-M-01:1':
                return {'proposal': {'reason': '签名有误', 'changes': '增加参数'}}
            if request_id == 'codegen:MOD-M-01':
                reply = base(system, user, request_id=request_id)
                return {'code': reply['code'] + "\nraise ValueError('broken')\n"}
            if request_id.startswith('repair:MOD-M-01:approved-'):
                self.assertIn('增加参数', user)
                return base(system, user, request_id='codegen:MOD-M-01')
            return base(system, user, request_id=request_id)

        self.a.provider = provider
        self.run_plan()
        task = self.a.tasks['T1T']
        self.assertEqual(task['status'], 'failed')
        with self.a.lock, patch.object(self.a, '_start_auto_executor'):
            self.a.process({'type': 'human_op', 'action': 'approve', 'task_id': 'T1T'})
            self.assertEqual(self.a._latest_evidence(task)['exit_code'], 0)
        self.assertEqual(task['status'], 'done')
        self.assertEqual(calls.count('repair:MOD-M-01:1'), 1)
        self.assertEqual(cli_provider.request_role(calls[-1]), 'repair')
        self.assertRegex(calls[-1], r'^repair:MOD-M-01:approved-.+')

    def test_prepare_retries_conflicting_calls_before_writing(self):
        import workbench_tacc

        profile = workbench_tacc.read(SPECS / 'wordcount.app.json')
        cases = profile['modules']['M-01']['unit_tests']
        cases.append(dict(cases[0], name='conflicting_words', expect=[]))
        seen = []

        def provider(system, user, request_id):
            seen.append(request_id)
            if request_id == 'profile:retry':
                error = json.loads(user)['validation_error']
                for text in ('words_are_lowercased', 'conflicting_words', 'Hello, world!'):
                    self.assertIn(text, error)
                self.assertIn('setup_calls', system)
                self.assertFalse((self.out / 'app_manifest.json').exists())
                cases.pop()
            return profile

        workbench_tacc.prepare(self.out, json.loads(self.raw), provider, use_paired=False)
        self.assertEqual(seen, ['profile', 'profile:retry'])

    def test_module_command_isolates_real_subprocess(self):
        folder = self.out / "unit tests"
        folder.mkdir(parents=True)
        contract = {"modules": [{"module_id": "MOD-A", "test_file": "unit tests/test_alpha.py"}],
                    "testing": {"unit_command": ["python", "-B", "-m", "unittest", "discover",
                                                 "-s", "unit tests", "-p", "test_*.py"]}}
        (self.out / "scaffold_contract.json").write_text(json.dumps(contract), encoding="utf8")
        for name in ("test_other.py", "test_integration.py"):
            (folder / name).write_text("raise RuntimeError('unrelated')", encoding="utf8")
        target = folder / "test_alpha.py"
        target.write_text("import unittest\nclass A(unittest.TestCase):\n"
                          "    def test_alpha(self): self.assertEqual(2, 2)", encoding="utf8")
        task = {"kind": "test", "design_refs": ["A"]}
        result = self.a._execute_command(task, self.a._effective_command(task))
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("test_alpha.py", result["command"])
        self.assertIn("Ran 1 test", result["stdout_tail"])
        target.unlink()
        missing = self.a._execute_command(task, self.a._effective_command(task))
        self.assertNotEqual(missing["exit_code"], 0)
        other = {"kind": "test"}
        full = self.a._execute_command(other, self.a._effective_command(other))
        self.assertNotEqual(full["exit_code"], 0)
        self.assertIn("unrelated", full["stdout_tail"])

    def run_plan(self):
        self.a.start(json.loads(self.raw), self.raw)
        self.assertFalse((self.out / "scaffold_contract.json").exists())
        with self.a.lock, patch.object(self.a, "_start_auto_executor"):
            self.a.process({"type": "human_op", "action": "approve"})
            for _ in range(20):
                task = next((t for t in self.a.tasks.values() if t["status"] == "running"), None)
                if not task:
                    break
                self.a.process({"type": "ai_report", "result": "done", "task_id": task["task_id"]})

    @patch("agent.run_t_acc", return_value={"status": "passed", "exit_code": 0})
    def test_gate_sees_source_changes_after_assembly(self, gate):
        def check_latest(root, **kwargs):
            from assembly import verify_g1_manifest
            self.assertEqual([], verify_g1_manifest(root))
            return {"status": "passed", "exit_code": 0}

        def probe(root):
            with (root / "main.py").open("a", encoding="utf-8") as stream:
                stream.write("\n# late repair\n")
            return {"status": "passed"}

        gate.side_effect = check_latest
        with patch("agent.probe_manifest", side_effect=probe):
            self.run_plan()
        gate.assert_called_once()

    @patch("agent.run_t_acc", return_value={"status": "passed", "exit_code": 0})
    def test_spec_builds_project_and_runs_tests(self, gate):
        self.run_plan()
        for name in ("scaffold_contract.json", "app_manifest.json", "requirements.lock",
                     "tests/test_integration.py", "tests/t_acc_cases.json", "README.md"):
            self.assertTrue((self.out / name).is_file(), name)
        contract = json.loads((self.out / "scaffold_contract.json").read_bytes())
        self.assertTrue((self.out / contract["assembly"]["entry_file"]).is_file())
        for module in contract["modules"]:
            self.assertTrue((self.out / module["test_file"]).is_file())
        for task in self.a.tasks.values():
            if task["kind"] == "test":
                evidence = self.a._latest_evidence(task)
                self.assertIn("unittest", evidence["command"])
                self.assertIn("Ran ", evidence["stdout_tail"])
                self.assertEqual(evidence["exit_code"], 0)
        self.assertEqual(gate.call_args.kwargs["spec_path"], self.out / "spec.json")
        self.assertEqual(gate.call_args.kwargs["baseline"]["status"], "frozen")
        self.assertEqual(self.a.status, "delivery_pending")
        from assembly import verify_g1_manifest
        from scaffold_contract import require_valid
        manifest = json.loads((self.out / "app_manifest.json").read_bytes())
        self.assertEqual(manifest["stage"], "verified")
        self.assertTrue(manifest["verification"]["verified_at"])
        require_valid(manifest, "app-manifest.schema.json", "成品清单")
        self.assertEqual(verify_g1_manifest(self.out), [])

    @patch.object(agent.RealtimeAgent, "emit")
    def test_discovery_verifies_direct_code_only(self, _emit):
        self.a.tasks = {}
        for key, kind in (("src", "code"), ("review", "review"), ("suite", "test")):
            task = {"task_id": key, "name": key, "status": "done", "kind": kind}
            self.a.tasks[key] = task
            self.a._record_evidence(task, {
                "command": {"src": "codegen:model", "review": "manual",
                            "suite": "python -m unittest discover -s tests -p test_*.py -v"}[key],
                "exit_code": -1 if key == "review" else 0,
            })
        src, review, suite = self.a.tasks.values()
        src["write_paths"] = ["lib/source.py"]
        suite["depends_on"] = ["src", "review"]
        self.assertEqual(self.a._acceptance_verifier(src), "suite")
        self.assertEqual(self.a._acceptance_for_task(review), "unverified")
        stats = self.a._progress_stats()
        self.assertEqual(stats["manual_placeholder_count"], 1)
        self.assertEqual(stats["unverified_count"], 1)
        suite["_latest_evidence"]["exit_code"] = 1
        self.assertIsNone(self.a._acceptance_verifier(src))

    def attempt(self, out, *, attempt, **kwargs):
        folder = control_root(out) / "attempts" / f"attempt-{attempt:02d}"
        folder.mkdir(parents=True)
        report = folder / "acceptance_report.json"
        report.write_text(json.dumps({"status": "failed", "exit_code": 1, "attempt": attempt}))
        meta = {"attempt_dir": str(folder), "report_path": str(report), "attempt": attempt,
                "exit_code": 1, "status": "failed", "repair_eligible": True}
        (folder / "pipeline.json").write_text(json.dumps(meta))
        return meta

    def terminal_plan(self):
        self.a.auto_execute = True
        self.a.started = True
        self.a.tasks = {"T1": {"task_id": "T1", "status": "done", "name": "one", "priority": 1, "deliverable": "a",
                                 "acceptance_items": [], "attempts": 0, "suggested_role": "ai"}}
        self.a.order = ["T1"]

    def test_repair_uses_isolated_copy_and_new_attempt(self):
        def gate(out, *, attempt, **kwargs):
            if attempt == 2:
                return {"status": "passed", "exit_code": 0}
            meta = self.attempt(out, attempt=attempt)
            shutil.copytree(out, Path(meta["attempt_dir"]) / "app")
            return meta

        def repair(**options):
            self.assertEqual(options["max_rounds"], 1)
            self.assertFalse(options["rerun_tacc_gate"])
            self.assertEqual(options["spec_path"], self.out / "spec.json")
            entry = options["scaffold"]["assembly"]["entry_file"]
            self.assertNotEqual(options["workspace"], self.out)
            path = options["workspace"] / entry
            path.write_bytes(path.read_bytes() + b"# fixed")
            return {"status": "repaired"}

        with patch("agent.run_t_acc", side_effect=gate), \
                patch("workbench_tacc.tacc_repair.repair_from_report", side_effect=repair) as bridge:
            self.run_plan()
            bridge.assert_called_once()
            self.assertEqual(self.a.status, "delivery_pending")
            entry = self.a._build["scaffold"]["assembly"]["entry_file"]
            original = control_root(self.out) / "attempts/attempt-01/app" / entry
            self.assertEqual((self.out / entry).read_bytes(), original.read_bytes() + b"# fixed")

    def test_attempt_limit_and_blocked(self):
        self.terminal_plan()
        with self.a.lock, patch("agent.run_t_acc", side_effect=self.attempt) as gate, \
                patch.object(self.a, "_repair_attempt",
                             side_effect=[{"status": "repaired"}, {"status": "blocked",
                                                                   "detail": "TEST_MUTATION"}]) as repair:
            self.a._maybe_complete()
            self.assertEqual(repair.call_count, 2)
            self.assertEqual(gate.call_count, 2)
            self.assertEqual(self.a.status, "waiting_human")
            self.assertIn("TEST_MUTATION", str(self.a.pending_gates))
            self.assertIsNone(self.a.delivery)

    def test_exhausted_repairs_stop_before_delivery(self):
        self.terminal_plan()
        with self.a.lock, patch("agent.run_t_acc", side_effect=self.attempt) as gate, \
                patch.object(self.a, "_repair_attempt", return_value={"status": "repaired"}) as repair:
            self.a._maybe_complete()
            self.assertEqual(repair.call_count, 2)
            self.assertEqual([c.kwargs["attempt"] for c in gate.call_args_list], [1, 2, 3])
            self.assertEqual(self.a.waiting_on["gate_type"], "t_acc_failed")
            self.assertIsNone(self.a.delivery)
            self.assertEqual(self.a.tacc_report()["report"]["attempt"], 3)

    def test_input_error_requires_new_gate_before_delivery(self):
        self.terminal_plan()
        with self.a.lock, patch("agent.run_t_acc", side_effect=[
                {"status": "input_error", "exit_code": 2},
                {"status": "internal_error", "exit_code": 3},
                {"status": "passed", "exit_code": 0}]), patch.object(self.a, "_repair_attempt") as repair:
            self.a._maybe_complete()
            for gate in ("t_acc_input_error", "t_acc_internal_error"):
                self.assertEqual(self.a.waiting_on["gate_type"], gate)
                self.assertIsNone(self.a.delivery)
                self.a.process({"type": "human_op", "action": "approve"})
            repair.assert_not_called()
            self.assertEqual(self.a.status, "delivery_pending")

    def test_latest_report_is_read_only_and_bound_to_run(self):
        self.attempt(self.out, attempt=1)
        latest = self.attempt(self.out, attempt=2)
        self.a.delivery_checks = {"t_acc": latest}
        result = self.a.tacc_report()
        self.assertEqual(result["report"], json.loads(Path(latest["report_path"]).read_bytes()))
        self.assertEqual(result["pipeline"]["attempt"], 2)
        self.assertFalse((self.out / "acceptance_report.json").exists())
        self.a.delivery_checks = None
        self.assertIsNone(self.a.tacc_report()["report"])

    @patch("agent.run_t_acc", return_value={"status": "passed", "exit_code": 0})
    def test_level1_module_repair_runs_without_cli_backend(self, _gate):
        base = TranscriptProvider(SPECS / "wordcount.transcript.json")
        calls = []

        def provider(system, user, request_id=None):
            calls.append(request_id)
            if request_id == "codegen:MOD-M-01":
                reply = base(system, user, request_id="codegen:MOD-M-01")
                return {
                    "code": reply["code"] + "\nraise TypeError('illegal char %r at %d' % (0,))\n",
                    "notes": "intentional bug for level-1 repair",
                }
            if request_id == "repair:MOD-M-01:1":
                reply = base(system, user, request_id="codegen:MOD-M-01")
                return {"code": reply["code"], "notes": "fixed tokenizer"}
            return base(system, user, request_id=request_id)

        self.a.provider = provider
        self.assertIsNone(self.a._cli)
        self.run_plan()
        self.assertIn("repair:MOD-M-01:1", calls)
        self.assertEqual(self.a.status, "delivery_pending")
        self.assertEqual(self.a.tasks["T1T"]["status"], "done")
        self.assertEqual(self.a.tasks["T1T"]["repair_round"], 1)
        src = self.a.tasks["T1"]
        target = self.out / agent.codegen_target_path(src)
        self.assertEqual(self.a._latest_evidence(src)["content_hash"], agent._file_hash(target))
        src.pop("_latest_evidence")
        total = len(self.a._build["scaffold"]["modules"])
        self.assertEqual(self.a._progress_stats()["generated_file_count"], total)
        target.write_bytes(target.read_bytes() + b"# unrelated edit")
        self.assertEqual(self.a._progress_stats()["generated_file_count"], total - 1)

    def test_failure_summary_skips_caret_and_truncated_lines(self):
        caret_tail = (
            "^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\n"
            "TypeError: not enough arguments for format string\n"
            "----------------------------------------------------------------------\n"
            "Ran 5 tests in 0.002s\n\n"
            "FAILED (errors=1)\n"
        )
        self.assertEqual(
            agent.RealtimeAgent._summarize_failure_output(caret_tail),
            "TypeError: not enough arguments for format string",
        )
        truncated_tail = (
            'gal character %r at position %d" % (current_index)\n'
            "  File \"src/calccore/parser.py\", line 42, in parse_expression\n"
            "    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\n"
            "FAILED (failures=2, errors=1)\n"
        )
        self.assertEqual(
            agent.RealtimeAgent._summarize_failure_output(truncated_tail),
            "FAILED (failures=2, errors=1)",
        )

    def test_prepare_repairs_manifest_cases_and_scenario_reuse_before_writing(self):
        import workbench_tacc

        raw = (SPECS / "wordcount.app.json").read_text(encoding="utf-8")
        for problem, message in [
            ("manifest", "ScaffoldError: SCHEMA_INVALID"),
            ("command", ".execution.command[3]"),
            ("oracle", ".oracle_ref:"),
            ("reuse", "TestgenError: SCENARIO_REUSED"),
            ("symbol", "TestgenError: UNDEFINED_SYMBOL"),
            ("weak", "TestgenError: WEAK_TEST"),
        ]:
            with self.subTest(problem=problem):
                bad = json.loads(raw)
                cases = bad["external_cases"]
                if problem == "manifest":
                    bad["health_check"]["expected_stdout_contains"] = ["a", "b"]
                elif problem == "oracle":
                    cases[0]["oracle_ref"] = ""
                elif problem in ("symbol", "weak"):
                    bad["modules"]["M-01"]["unit_tests"][0]["call"] = (
                        "split_words(summarize('a'))" if problem == "symbol" else "split_words('a').exit_code")
                elif problem == "command":
                    cases[0]["execution"]["command"] = ["python", "main.py", "x", 123]
                else:
                    cases[1]["test_ref"] = cases[0]["test_ref"]
                out = self.out / problem
                calls = []

                def provider(system, user, request_id):
                    calls.append(request_id)
                    if request_id == "profile":
                        return bad
                    self.assertFalse((out / "app_manifest.json").exists())
                    repair = json.loads(user)
                    self.assertIn(message, repair["validation_error"])
                    if problem == "manifest":
                        self.assertIn("$.health_check.expected_stdout_contains", repair["validation_error"])
                    for token in ("oracle_ref", "expected_stdout_contains", "expected_exit_codes",
                                  "execution.command", "(export, category)"):
                        self.assertIn(token, system)
                        self.assertIn(token, repair["requirement"])
                    good = json.loads(raw)
                    good["health_check"]["expected_stdout_contains"] = ["ok\n"]
                    return good

                workbench_tacc.prepare(out, json.loads(self.raw), provider, use_paired=False)
                self.assertEqual(calls, ["profile", "profile:retry"])
                manifest = workbench_tacc.read(out / "app_manifest.json")
                self.assertEqual(manifest["health_check"]["expected_stdout_contains"], "ok\n")

    def test_prepare_retries_missing_exception_export_before_planning(self):
        import workbench_tacc

        spec = json.loads(self.raw)
        spec["modules"][2]["interfaces"].append("describe_failure(exc)")
        profile = workbench_tacc.read(SPECS / "wordcount.app.json")
        tests = profile["modules"]["M-03"]["unit_tests"]
        for category in ("normal", "boundary", "error"):
            tests.append(dict(category=category, name="failure_" + category, export="describe_failure",
                              call="describe_failure(TypeError())", expect="invalid", acc=["ACC-03"]))
        seen = []
        self.out.mkdir(exist_ok=True)

        def provider(system, user, request_id):
            seen.append(request_id)
            if request_id == "profile:retry":
                repair = json.loads(user)
                self.assertIn("SHELL_ENTRY", repair["validation_error"])
                self.assertIn("MOD-M-03.describe_failure", repair["validation_error"])
                self.assertIn("cli.exceptions", repair["requirement"])
                self.assertFalse((self.out / "app_manifest.json").exists())
                profile["cli"]["exceptions"] = [
                    dict(exception="TypeError", module="M-03", function="describe_failure")]
            return profile

        with patch.object(workbench_tacc.testgen, "plan_unit_tests",
                          wraps=workbench_tacc.testgen.plan_unit_tests) as plan:
            workbench_tacc.prepare(self.out, spec, provider, use_paired=False)
            plan.assert_called_once()
        self.assertEqual(seen, ["profile", "profile:retry"])

    def test_prepare_normalizes_python_flags_and_retries_invalid_profile(self):
        import workbench_tacc

        self.assertEqual(
            workbench_tacc._normalize_entry_command(["python", "-B", "main.py", "1 + 2"], "main.py"),
            ["python", "main.py", "1 + 2"],
        )
        self.assertEqual(
            workbench_tacc._normalize_entry_command(["python3", "./main.py", "hi"], "main.py"),
            ["python", "main.py", "hi"],
        )
        self.assertEqual(
            workbench_tacc._normalize_entry_command(["python", "-B", "eval/check.py"], "main.py"),
            ["python", "-B", "eval/check.py"],
        )

        spec = json.loads((SPECS / "wordcount.spec.json").read_text(encoding="utf-8"))
        good = json.loads((SPECS / "wordcount.app.json").read_text(encoding="utf-8"))
        bad = json.loads(json.dumps(good))
        bad["external_cases"][0]["execution"]["command"] = ["python", "eval/external.py"]
        good["health_check"]["command"] = ["python", "-B", "./main.py", "hello world"]
        seen = []

        def provider(system, user, request_id=None):
            seen.append(request_id)
            return bad if len(seen) == 1 else good

        out = self.out / "prepare-retry"
        out.mkdir()
        build = workbench_tacc.prepare(out, spec, provider, use_paired=False)
        self.assertEqual(seen, ["profile", "profile:retry"])
        self.assertEqual(build["profile"]["health_check"]["command"][:2], ["python", "main.py"])
        self.assertTrue((out / "scaffold_contract.json").is_file())

    def test_profile_retry_emits_validation_error_and_merges_targeted_patch(self):
        import workbench_tacc

        spec = json.loads((SPECS / "wordcount.spec.json").read_text(encoding="utf-8"))
        good = json.loads((SPECS / "wordcount.app.json").read_text(encoding="utf-8"))
        mod_keys = sorted(good["modules"].keys())
        target_key, other_key = mod_keys[1], mod_keys[0]
        bad = json.loads(json.dumps(good))
        bad["modules"][target_key]["unit_tests"][0]["call"] = "def broken("
        retries = []
        retry_payloads = []

        def provider(system, user, request_id=None):
            if request_id == "profile":
                return bad
            retry_payloads.append(json.loads(user))
            return {"patch": {"modules": {target_key: good["modules"][target_key]}}}

        out = self.out / "prepare-patch-retry"
        out.mkdir()
        build = workbench_tacc.prepare(
            out, spec, provider, use_paired=False,
            on_retry=lambda attempt, err, scope: retries.append((attempt, err, scope)),
        )
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0][0], 1)
        self.assertIn(target_key, retries[0][1])
        self.assertIn(target_key, retries[0][2])
        self.assertEqual(len(retry_payloads), 1)
        excerpt = retry_payloads[0]["previous_excerpt"]
        self.assertIn(target_key, excerpt.get("modules", {}))
        self.assertNotIn(other_key, excerpt.get("modules", {}))
        self.assertEqual(
            build["profile"]["modules"][other_key],
            good["modules"][other_key],
        )
        self.assertEqual(
            build["profile"]["modules"][target_key],
            good["modules"][target_key],
        )

    def test_merge_profile_patch_preserves_untouched_web_sections(self):
        import workbench_tacc

        previous = {
            "app_name": "教务系统",
            "app_type": "web",
            "modules": {
                "MOD-M-01": {"unit_tests": [{"name": "ok1"}]},
                "MOD-M-02": {"unit_tests": [{"name": "ok2"}]},
            },
            "web": {
                "backend": "MOD-M-06",
                "assets": [{"path": "web/index.html"}],
                "checks": [{"id": "bad"}],
            },
        }
        merged = workbench_tacc._merge_profile_patch(
            previous, {"patch": {"web": {"checks": [{"id": "good"}]}}}
        )
        self.assertEqual(merged["web"]["backend"], "MOD-M-06")
        self.assertEqual(merged["web"]["assets"], [{"path": "web/index.html"}])
        self.assertEqual(merged["web"]["checks"], [{"id": "good"}])
        self.assertEqual(merged["modules"], previous["modules"])

    def test_merge_profile_patch_aligns_mod_prefix_with_existing_short_key(self):
        import workbench_tacc

        previous = {
            "modules": {
                "M-01": {"unit_tests": [{"name": "missing_acc"}]},
                "M-02": {"unit_tests": [{"name": "keep"}]},
            }
        }
        merged = workbench_tacc._merge_profile_patch(
            previous,
            {"patch": {"modules": {"MOD-M-01": {"unit_tests": [{"name": "fixed", "acc": ["ACC-01"]}]}}}},
        )
        self.assertNotIn("MOD-M-01", merged["modules"])
        self.assertEqual(merged["modules"]["M-01"]["unit_tests"][0]["acc"], ["ACC-01"])
        self.assertEqual(merged["modules"]["M-02"], previous["modules"]["M-02"])

        previous_prefixed = {"modules": {"MOD-M-01": {"unit_tests": [{"name": "old"}]}}}
        merged2 = workbench_tacc._merge_profile_patch(
            previous_prefixed,
            {"modules": {"M-01": {"unit_tests": [{"name": "new", "acc": ["ACC-01"]}]}}},
        )
        self.assertNotIn("M-01", merged2["modules"])
        self.assertEqual(merged2["modules"]["MOD-M-01"]["unit_tests"][0]["name"], "new")

    def test_testgen_accepts_string_acc_and_acceptance_ids_alias(self):
        import testgen

        scaffold_module = {
            "module_id": "MOD-M-01",
            "exports": [{"name": "ping", "kind": "function", "signature": "ping(x: str) -> str"}],
        }
        profile = {
            "modules": {
                "MOD-M-01": {
                    "unit_tests": [
                        {"category": "normal", "name": "n1", "export": "ping",
                         "call": "ping('a')", "expect": "a", "acc": "ACC-01"},
                        {"category": "boundary", "name": "b1", "export": "ping",
                         "call": "ping('')", "expect": "", "acceptance_ids": ["ACC-01"]},
                        {"category": "error", "name": "e1", "export": "ping",
                         "call": "ping('bad')", "raises": "ValueError", "acceptance_ids": "ACC-01"},
                    ]
                }
            }
        }
        plan = testgen._module_plan("M-01", scaffold_module, profile, ["ACC-01"])
        self.assertEqual([c["acc"] for c in plan["cases"]], [["ACC-01"], ["ACC-01"], ["ACC-01"]])

        profile["modules"]["MOD-M-01"]["unit_tests"][0].pop("acc")
        with self.assertRaisesRegex(testgen.TestgenError, "缺少 acc"):
            testgen._module_plan("M-01", scaffold_module, profile, ["ACC-01"])

    def test_build_unit_test_source_wraps_long_calls_and_passes_style_gate(self):
        import style_gate
        import testgen

        module = {
            "module_id": "MOD-M-10",
            "file_path": "web_backend.py",
            "import_path": "web_backend",
            "test_file": "tests/test_web_backend.py",
            "responsibility": "Web 接口路由分发与参数校验",
            "exports": [
                {"name": "handle_request", "kind": "function",
                 "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]"},
            ],
            "allowed_imports": [],
        }
        long_call = (
            "handle_request('POST', '/api/admin/courses', "
            "{'course_code': 'CS-2026-ADV-001', 'course_name': '分布式系统设计与工程实践', "
            "'teacher_id': 'teacher_zhang_001', 'room': '教学楼C6-302', 'credits': 4})"
        )
        long_expect = [
            201,
            {
                "status": "created",
                "course_code": "CS-2026-ADV-001",
                "message": "课程创建成功，已在2025-2026学年第一学期排课列表中生效并可供学生浏览与选课",
            },
        ]
        plan = {
            "revision": 1,
            "cases": [
                {"method": "test_normal_create", "export": "handle_request",
                 "category": "normal", "call": long_call, "expect": long_expect,
                 "acc": ["ACC-01"], "setup_calls": [long_call]},
                {"method": "test_boundary_empty", "export": "handle_request",
                 "category": "boundary", "call": "handle_request('POST', '/api/admin/courses', {})",
                 "expect": [400, {"error": "课程编号与名称不能为空"}], "acc": ["ACC-01"]},
                {"method": "test_error_raises", "export": "handle_request",
                 "category": "error", "call": long_call, "raises": "ValueError",
                 "message": "排课时间冲突：当前教师或教室在同一时间槽已被占用，请更换时间槽或教室",
                 "acc": ["ACC-01"]},
            ],
        }
        source = testgen.build_unit_test_source(module, plan)
        for lineno, line in enumerate(source.splitlines(), start=1):
            self.assertLessEqual(len(line), style_gate.MAX_LINE_LENGTH, f"line {lineno}: {line}")
        testgen.require_unit_test_quality(source, module, plan)

    def test_testgen_normalizes_multiline_calls_and_aggregates_multi_module_errors(self):
        import testgen

        scaffold_module = {
            "module_id": "MOD-M-01",
            "exports": [{"name": "ping", "kind": "function", "signature": "ping(x: str) -> str"}],
        }
        profile = {
            "modules": {
                "M-01": {
                    "unit_tests": [
                        {"category": "normal", "name": "n1", "export": "ping",
                         "call": "ping(\n    'ok'\n)", "expect": "ok", "acc": ["ACC-01"],
                         "setup_calls": ["ping(\n    'init'\n)", {"call": "ping('seed')"}, ""]},
                        {"category": "boundary", "name": "b1", "export": "ping",
                         "call": "ping('')", "expect": "", "acc": ["ACC-01"]},
                        {"category": "error", "name": "e1", "export": "ping",
                         "call": "ping('bad')", "raises": "ValueError", "acc": ["ACC-01"]},
                    ]
                }
            }
        }
        plan = testgen._module_plan("M-01", scaffold_module, profile, ["ACC-01"])
        self.assertEqual(plan["cases"][0]["call"], "ping('ok')")
        self.assertEqual(plan["cases"][0]["setup_calls"], ["ping('init')", "ping('seed')"])

        # Multi-statement setup_calls must still be rejected.
        profile["modules"]["M-01"]["unit_tests"][0]["setup_calls"] = ["ping('a')\nping('b')"]
        with self.assertRaisesRegex(testgen.TestgenError, "必须是单行调用"):
            testgen._module_plan("M-01", scaffold_module, profile, ["ACC-01"])

        # plan_unit_tests should aggregate errors across multiple modules at once.
        spec = {
            "acceptance": [{"id": "ACC-01", "requirement_id": "R-01", "module_ids": ["M-01", "M-02"]}],
            "modules": [
                {"id": "M-01", "requirement_ids": ["R-01"]},
                {"id": "M-02", "requirement_ids": ["R-01"]},
            ],
        }
        scaffold = {
            "revision": 1,
            "modules": [
                {"module_id": "MOD-M-01", "language": "python",
                 "exports": [{"name": "f1", "kind": "function", "signature": "f1() -> int"}]},
                {"module_id": "MOD-M-02", "language": "python",
                 "exports": [{"name": "f2", "kind": "function", "signature": "f2() -> int"}]},
            ],
        }
        with self.assertRaises(testgen.TestgenError) as caught:
            testgen.plan_unit_tests(spec, scaffold, {"modules": {}})
        self.assertIn("共 2 个模块单测有误", str(caught.exception))
        self.assertIn("M-01", str(caught.exception))
        self.assertIn("M-02", str(caught.exception))

    def test_prepare_project_emits_profile_validation_failed_event(self):
        spec = json.loads((SPECS / "wordcount.spec.json").read_text(encoding="utf-8"))
        good = json.loads((SPECS / "wordcount.app.json").read_text(encoding="utf-8"))
        target_key = sorted(good["modules"].keys())[1]
        bad = json.loads(json.dumps(good))
        bad["modules"][target_key]["unit_tests"] = []

        def provider(system, user, request_id=None):
            if request_id == "profile":
                return bad
            if request_id == "profile:retry":
                return {"patch": {"modules": {target_key: good["modules"][target_key]}}}
            return good

        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        self.a.spec = spec
        self.a.plan_id = "PLAN-TEST-001"
        self.a.provider = provider
        with patch("workbench_tacc._paired_profile", return_value=None):
            self.a._prepare_project()
        events = [e for e in self.a.log if e.get("action") == "profile_validation_failed"]
        self.assertEqual(len(events), 1, self.a.log)
        self.assertIn("ACC-02", events[0]["detail"])
        self.assertIn(target_key, events[0]["detail"])
        self.assertIsNotNone(self.a._build)

    def test_large_spec_allows_up_to_four_converging_profile_retries_and_stops_on_stall(self):
        import workbench_tacc

        spec = json.loads((SPECS / "jiaowu.spec.json").read_text(encoding="utf-8"))
        scaffold_modules = workbench_tacc.scaffold_contract.build_scaffold_contract(spec)["modules"]
        self.assertEqual(workbench_tacc._profile_retry_limit(spec, scaffold_modules), 4)
        small_spec = json.loads((SPECS / "wordcount.spec.json").read_text(encoding="utf-8"))
        small_mods = workbench_tacc.scaffold_contract.build_scaffold_contract(small_spec)["modules"]
        self.assertEqual(workbench_tacc._profile_retry_limit(small_spec, small_mods), 2)

        # Simulate a large spec converging on the 3rd retry (attempt index 3 -> profile:retry:3)
        seen = []

        def provider(system, user, request_id=None):
            seen.append(request_id)
            return {"app_type": "web", "app_name": "jw", "summary": "jw", "web": {}}

        errors = [
            ValueError("err round 1 (128 mismatches)"),
            ValueError("err round 2 (7 mismatches)"),
            ValueError("err round 3 (1 mismatch)"),
            None,
        ]
        call_idx = {"n": 0}

        def fake_validate(s, p, pol):
            idx = call_idx["n"]
            call_idx["n"] += 1
            if errors[idx] is not None:
                raise errors[idx]
            return ({"created_at": "2026-12-21T00:00:00Z", "modules": scaffold_modules}, {}, {})

        out = self.out / "large-retry-converge"
        out.mkdir()
        with patch.object(workbench_tacc, "_validate_profile_and_plan", side_effect=fake_validate), \
                patch.object(workbench_tacc.scaffold_contract, "write_stage1"):
            workbench_tacc.prepare(out, spec, provider, use_paired=False)
        self.assertEqual(seen, ["profile", "profile:retry", "profile:retry:2", "profile:retry:3"])

        # Same error repeating after attempt 2 should stop early instead of burning remaining retries.
        stalled_seen = []

        def stalled_provider(system, user, request_id=None):
            stalled_seen.append(request_id)
            return {"app_type": "web", "app_name": "jw", "summary": "jw", "web": {}}

        out2 = self.out / "large-retry-stall"
        out2.mkdir()
        with patch.object(workbench_tacc, "_validate_profile_and_plan",
                          side_effect=ValueError("same stuck error")), \
                self.assertRaisesRegex(ValueError, "same stuck error"):
            workbench_tacc.prepare(out2, spec, stalled_provider, use_paired=False)
        self.assertEqual(stalled_seen, ["profile", "profile:retry", "profile:retry:2"])

