import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from import_provenance import record_import  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
