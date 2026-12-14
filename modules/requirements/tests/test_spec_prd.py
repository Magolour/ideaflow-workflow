"""规格流程同时输出同一快照的 PRD。"""

from __future__ import annotations

import tempfile
import unittest

from ideaflow.agents import MockAgent
from ideaflow.specflow import run


class SpecPrdTest(unittest.TestCase):
    def test_proposal_is_written_next_to_spec(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = run("做一个校园二手书交易小程序", out_dir=folder,
                         agent=MockAgent(), discuss=True, confirm="测试确认人")
            proposal = result.out_dir / "proposal.md"
            prd = result.out_dir / "prd.md"
            spec = result.out_dir / "spec.md"
            self.assertTrue(proposal.exists())
            self.assertTrue(prd.exists())
            self.assertTrue(spec.exists())
            self.assertIn("# 产品需求文档（PRD）", prd.read_text(encoding="utf-8"))
            self.assertIn("测试确认人", prd.read_text(encoding="utf-8"))
            self.assertIn("# 设计规格", spec.read_text(encoding="utf-8"))
            self.assertNotEqual(prd.read_text(encoding="utf-8"),
                                spec.read_text(encoding="utf-8"))
            self.assertNotEqual(prd.read_text(encoding="utf-8"),
                                proposal.read_text(encoding="utf-8"))
            self.assertEqual(result.files.get("prd"), "prd.md")
            self.assertTrue(result.payload["prd"]["markdown"])
            self.assertIn("产品需求文档", result.payload["prd"]["html"])

            from ideaflow.prd import trace_requirement
            linked_ids = {item["requirement_id"] for item in result.spec.acceptance}
            requirement_id = next(row["id"] for row in result.snapshot.requirements if row["id"] in linked_ids)
            trace = trace_requirement(result.spec, result.snapshot, requirement_id)
            self.assertTrue(trace["decisions"])
            self.assertTrue(trace["modules"])
            self.assertTrue(trace["acceptance"])
            self.assertTrue(trace["verification"])
            self.assertFalse(trace["stale"])
            unlinked_id = result.snapshot.requirements[0]["id"]
            unlinked = trace_requirement(result.spec, result.snapshot, unlinked_id)
            self.assertNotIn(unlinked_id, linked_ids)
            for key in ("decisions", "modules", "mapping", "acceptance"):
                self.assertEqual(unlinked[key], [])

    def test_no_default_signature(self) -> None:
        from ideaflow.contracts import ContractError
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                run("做一个校园二手书交易小程序", out_dir=folder,
                    agent=MockAgent(), discuss=True)
            self.assertEqual(caught.exception.code, "SNAPSHOT_NOT_CONFIRMED")


if __name__ == "__main__":
    unittest.main()
