"""Offline acceptance checks against the orchestrator's on-disk evidence."""
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from eval import arith_check
from scripts import run_audit


class RunAuditTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = dict(instance_id="R1", mode="live", status="completed",
                          spec_version="v1", plan_id="P1", waiting_on=None, tasks=[])
        self.source = self.root / "example.py"
        self.source.write_bytes(b"answer = 42\n")

    def task(self, ident="T1", command="codegen:model", status="done"):
        aid = "ART-" + ident
        task = dict(task_id=ident, status=status, kind="code", write_paths=["example.py"],
                    evidence=[dict(artifact_id=aid, exit_code=0, command=command)])
        self.state["tasks"].append(task)
        evidence = dict(task_id=ident, artifact_id=aid, kind="code", command=command,
                        exit_code=0, content_hash=hashlib.sha256(self.source.read_bytes()).hexdigest())
        folder = self.root / "artifacts" / aid
        folder.mkdir(parents=True)
        (folder / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
        return task

    def audit(self, project=None):
        (self.root / "runtime_state.json").write_text(json.dumps({"state": self.state}))
        return run_audit.audit(self.root, project)

    def codes(self):
        return {i["code"] for i in self.audit()["issues"]}

    def test_old_snapshot_with_verifiable_file(self):
        self.task()
        self.assertEqual(self.audit()["status"], "passed")

    def test_manual_with_unrelated_file_and_green_counter(self):
        self.task(command="manual")
        self.state["generated_file_count"] = 1
        self.assertTrue({"NO_GENERATED_SOURCE", "ALL_CODE_MANUAL", "COUNT_MISMATCH"} <= self.codes())

    def test_generated_file_cannot_hide_another_manual_code_task(self):
        self.task()
        self.task("T2", "manual")
        self.state["delivery"] = {"items": [{"task_id": "T2", "acceptance": "passed"}]}
        self.assertIn("MANUAL_CODE", self.codes())

    def test_missing_and_changed_source(self):
        self.task()
        self.source.write_bytes(b"changed")
        self.assertIn("SOURCE_MISMATCH", self.codes())
        self.source.unlink()
        self.assertIn("NO_GENERATED_SOURCE", self.codes())

    def test_duplicate_generated_path(self):
        self.task()
        self.task("T2")
        self.assertIn("SHARED_SOURCE", self.codes())

    def test_only_test_source_cannot_substitute_for_core_source(self):
        self.task(command="python -V")
        test_task = self.task("T2")
        test_task["kind"] = "test"
        path = self.root / "artifacts" / "ART-T2" / "evidence.json"
        row = json.loads(path.read_text())
        row["kind"] = "test"
        path.write_text(json.dumps(row))
        self.assertIn("NO_CORE_SOURCE", self.codes())

    def test_active_queued_and_orphan_failure(self):
        for ident in ("T1", "T2", "T3"):
            self.task(ident, "manual", "failed")
        self.state.update(waiting_on=dict(gate_type="task_failed", object_id="T1"),
                          pending_gates=[dict(gate_type="task_failed", object_id="T2")])
        issues = self.audit()["issues"]
        self.assertEqual([i["task_id"] for i in issues if i["code"] == "ORPHAN_FAILED"], ["T3"])
        self.assertEqual([i["task_id"] for i in issues if i["code"] == "AWAITING_GATE"], ["T1", "T2"])

    def test_missing_task_evidence_or_incomplete_run(self):
        self.task()
        self.state["tasks"][0]["evidence"].clear()
        self.assertIn("EVIDENCE_MISSING", self.codes())
        self.state["status"] = "running"
        self.assertIn("RUN_INCOMPLETE", self.codes())

    def test_assembly_must_match_bytes(self):
        self.task()
        project = self.root / "assembled"
        project.mkdir()
        self.assertEqual(self.audit(project)["status"], "failed")
        (project / self.source.name).write_bytes(self.source.read_bytes())
        self.assertEqual(self.audit(project)["status"], "passed")

    def test_summary_cannot_override_disk(self):
        self.task()
        summary = dict(run_id="different-run", status="completed", generated_file_count=7)
        (self.root / "summary.json").write_text(json.dumps(summary))
        self.assertTrue({"SUMMARY_MISMATCH", "COUNT_MISMATCH"} <= self.codes())

    def test_unverified_delivery_count_is_visible(self):
        self.task()
        self.state["delivery"] = {"items": [{"task_id": "T1", "acceptance": "unverified"}]}
        self.assertEqual(self.audit()["unverified_count"], 1)
        self.assertIn("DELIVERY_NOT_VERIFIED", self.codes())
        self.state["unverified_count"] = 0
        self.assertIn("COUNT_MISMATCH", self.codes())

    def test_wrong_owner_and_path_escape_fail(self):
        task = self.task()
        task["task_id"] = "other"
        self.assertIn("EVIDENCE_MISSING", self.codes())
        task.update(task_id="T1", write_paths=["../example.py"])
        self.assertIn("SOURCE_MISMATCH", self.codes())

    def test_malformed_write_paths_fail_with_reason(self):
        self.task()["write_paths"] = {"unexpected": "shape"}
        self.assertIn("SOURCE_MISMATCH", self.codes())

    def test_project_hash_survives_ignored_ancestor_directory(self):
        from scripts.functional_check import sha256_tree
        normal = self.root / "normal"
        nested = self.root / ".venv" / "project"
        for directory in (normal, nested):
            directory.mkdir(parents=True)
            (directory / "app.py").write_bytes(b"answer = 42\n")
        self.assertEqual(sha256_tree(normal), sha256_tree(nested))

    def test_cli_saves_failure_for_corrupt_snapshot(self):
        (self.root / "runtime_state.json").write_text("{invalid")
        report = self.root / "audit.json"
        with contextlib.redirect_stdout(io.StringIO()):
            result = run_audit.main([str(self.root), "--revision", "test", "--json", str(report)])
        self.assertEqual(result, 1)
        self.assertEqual(json.loads(report.read_text())["issues"][0]["code"], "INVALID_INPUT")

    def test_cli_preserves_previous_report(self):
        self.task()
        self.audit()
        report = self.root / "audit.json"
        report.write_bytes(b"original evidence")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            run_audit.main([str(self.root), "--revision", "test", "--json", str(report)])
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(report.read_bytes(), b"original evidence")


class NumericCheckerTest(unittest.TestCase):
    def test_nan_never_counts_as_correct(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target.py"
            target.write_text("def evaluate(expression): return float('nan')")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                result = arith_check.main(["--target", str(target), "--count", "3"])
            self.assertEqual(result, 1)
            self.assertIn("0/3 passed", output.getvalue())
