import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "requirements"))

from ideaflow.contracts import ContractError  # noqa: E402
from ideaflow.spec_edit import edit_spec_item  # noqa: E402
from ideaflow.specflow import load_case, run  # noqa: E402


class SpecItemEditTest(unittest.TestCase):
    """PATCH /api/spec/item 的行为：只改需求条目、升版留旧版、陈旧写入拒绝。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.result = run(load_case("campus-books"), confirm="test-reviewer", out_dir=self.tmp.name)
        self.dir = Path(self.result.out_dir)
        self.spec = json.loads((self.dir / "spec.json").read_text(encoding="utf-8"))
        self.snapshot_version = (self.spec.get("snapshot_version")
                                 or self.spec["snapshot_ref"]["version"])

    def snapshot(self) -> dict:
        path = self.dir / f"snapshot.v{self.snapshot_version}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_unknown_item_is_rejected(self):
        with self.assertRaises(ContractError) as raised:
            edit_spec_item(self.dir, item_id="R-99", text="不存在", actor="tester")
        self.assertEqual(raised.exception.code, "UNKNOWN_ITEM")

    def test_stale_version_keeps_state(self):
        with self.assertRaises(ContractError) as raised:
            edit_spec_item(self.dir, item_id="R-01", text="改了",
                           actor="tester",
                           expected_version=self.spec["version"] + 5)
        self.assertEqual(raised.exception.code, "STALE_VERSION")
        after = json.loads((self.dir / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(after["version"], self.spec["version"])

    def test_constraint_items_are_editable(self):
        constraint = next(row["id"] for row in self.snapshot()["items"]
                          if row["type"] == "constraint")
        result = edit_spec_item(self.dir, item_id=constraint,
                                text="改成可核对的新约束", actor="tester")
        self.assertEqual(result["item"]["id"], constraint)
        self.assertGreaterEqual(result["version"], self.spec["version"] + 1)

    def test_edit_bumps_versions_and_keeps_old(self):
        before = self.spec["version"]
        result = edit_spec_item(
            self.dir, item_id="R-01",
            text="学生可以发布二手教材，并在挂单时填写版次与成色",
            actor="tester",
            expected_version=before, expected_hash=self.spec["hash"])
        self.assertEqual(result["version"], before + 1)
        self.assertGreater(result["snapshot_version"], self.snapshot_version)
        self.assertTrue((self.dir / f"spec.v{before}.json").exists(), "旧版本必须保留")
        after = json.loads((self.dir / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(after["status"], result["status"])
        self.assertTrue(any(row.get("action") == "edit_item"
                            for row in after.get("revisions") or []))
        edited = next(row["text"] for row in self.snapshot_after()["items"]
                      if row["id"] == "R-01")
        self.assertIn("版次", edited)

    def snapshot_after(self) -> dict:
        spec = json.loads((self.dir / "spec.json").read_text(encoding="utf-8"))
        version = spec.get("snapshot_version") or spec["snapshot_ref"]["version"]
        path = self.dir / f"snapshot.v{version}.json"
        return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
