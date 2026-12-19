import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from import_provenance import record_import, update_verification_scopes  # noqa: E402


class ImportProvenanceTest(unittest.TestCase):
    def test_records_input_hash_and_flags_placeholder_refs(self):
        raw = json.dumps({"spec_id": "SPEC-X", "version": 1}, ensure_ascii=False)
        spec = {
            "spec_id": "SPEC-X", "version": 1, "hash": "a" * 64,
            "snapshot_ref": {"snapshot_id": "S", "version": 1, "hash": "d" * 64},
            "review_ref": {"file": "review.json", "hash": "e" * 64},
        }
        with tempfile.TemporaryDirectory() as tmp:
            payload = record_import(tmp, spec, raw)
            self.assertEqual(payload["source"], "entry2_import")
            self.assertEqual(payload["input_sha256"],
                             hashlib.sha256(raw.encode("utf-8")).hexdigest())
            self.assertTrue(payload["snapshot_ref_placeholder"])
            self.assertTrue(payload["review_ref_placeholder"])
            self.assertFalse(payload["upstream_evidence_verified"])
            saved = json.loads((Path(tmp) / "import_provenance.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["input_sha256"], payload["input_sha256"])

    def test_does_not_invent_verified_upstream_history(self):
        spec = {
            "spec_id": "SPEC-Y", "version": 1, "hash": "9f2c" * 16,
            "snapshot_ref": {"snapshot_id": "S", "version": 1, "hash": "0123456789abcdef" * 4},
            "review_ref": {"file": "review.json", "hash": "fedcba9876543210" * 4},
        }
        with tempfile.TemporaryDirectory() as tmp:
            payload = record_import(tmp, spec, b"{}")
            self.assertFalse(payload["snapshot_ref_placeholder"])
            self.assertFalse(payload["review_ref_placeholder"])
            self.assertTrue(payload["upstream_evidence_verified"])


class HashScopeProvenanceTest(unittest.TestCase):
    def test_records_four_hash_scopes_and_marks_missing_evidence_unverified(self):
        import spec_gate
        spec = {
            "spec_id": "SPEC-Z", "version": 1,
            "acceptance": [{"id": "ACC-01", "requirement_id": "R-01",
                            "input": "in", "expected": "out"}],
        }
        spec["hash"] = spec_gate.spec_body_hash(spec)
        raw = json.dumps(spec, ensure_ascii=False)
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            (workspace / "main.py").write_text("print('ok')\n", encoding="utf-8")
            report = Path(tmp) / "acceptance_report.json"
            payload = record_import(tmp, spec, raw, workspace=workspace)
            scopes = payload["hash_scopes"]
            self.assertEqual(set(scopes), {"spec", "acceptance", "workspace", "report"})
            self.assertTrue(scopes["spec"]["verified"])
            self.assertTrue(scopes["spec"]["matches_declared"])
            self.assertTrue(scopes["acceptance"]["verified"])
            self.assertTrue(scopes["workspace"]["verified"])
            self.assertFalse(scopes["report"]["verified"])
            self.assertEqual(scopes["report"]["status"], "not_recorded")
            self.assertIn("hash_scope:report", payload["unverified_sources"])
            self.assertEqual(payload["provenance_status"], "legacy_unverified")
            report.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
            updated = update_verification_scopes(tmp, workspace=workspace, report_path=report)
            self.assertTrue(updated["hash_scopes"]["report"]["verified"])
            self.assertEqual(updated["hash_scopes"]["report"]["value"],
                             hashlib.sha256(report.read_bytes()).hexdigest())
            self.assertNotIn("hash_scope:report", updated["unverified_sources"])

    def test_spec_hash_mismatch_and_legacy_sidecar_are_not_faked(self):
        spec = {
            "spec_id": "SPEC-M", "version": 1, "acceptance": [{"id": "ACC-01"}],
            "hash": "a" * 64,
            "snapshot_ref": {"snapshot_id": "S", "version": 1,
                             "hash": "0123456789abcdef" * 4},
            "review_ref": {"file": "r.json", "hash": "fedcba9876543210" * 4},
        }
        with tempfile.TemporaryDirectory() as tmp:
            payload = record_import(tmp, spec, b"{}")
            self.assertFalse(payload["hash_scopes"]["spec"]["verified"])
            self.assertEqual(payload["hash_scopes"]["spec"]["status"], "hash_mismatch")
            self.assertIn("hash_scope:spec", payload["unverified_sources"])
            self.assertTrue(payload["upstream_evidence_verified"])
            self.assertEqual(payload["provenance_status"], "legacy_unverified")
        with tempfile.TemporaryDirectory() as tmp:
            legacy = {"schema_version": 1, "input_sha256": "f" * 64,
                      "snapshot_ref_placeholder": False, "review_ref_placeholder": False}
            (Path(tmp) / "import_provenance.json").write_text(
                json.dumps(legacy), encoding="utf-8")
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            report = Path(tmp) / "report.json"
            report.write_text("{}", encoding="utf-8")
            updated = update_verification_scopes(tmp, workspace=workspace, report_path=report)
            self.assertFalse(updated["hash_scopes"]["spec"]["verified"])
            self.assertEqual(updated["hash_scopes"]["spec"]["status"], "legacy_unverified")
            self.assertTrue(updated["hash_scopes"]["workspace"]["verified"])
            self.assertTrue(updated["hash_scopes"]["report"]["verified"])
            self.assertIn("hash_scope:spec", updated["unverified_sources"])
            self.assertEqual(updated["provenance_status"], "legacy_unverified")


if __name__ == "__main__":
    unittest.main()
