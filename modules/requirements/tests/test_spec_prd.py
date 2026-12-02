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
                         agent=MockAgent(), discuss=True)
            prd = result.out_dir / "proposal.md"
            spec = result.out_dir / "spec.md"
            self.assertTrue(prd.exists())
            self.assertTrue(spec.exists())
            self.assertIn("# 项目提案", prd.read_text(encoding="utf-8"))
            self.assertIn("# 设计规格", spec.read_text(encoding="utf-8"))
            self.assertNotEqual(prd.read_text(encoding="utf-8"),
                                spec.read_text(encoding="utf-8"))
            self.assertEqual(result.files.get("prd"), "proposal.md")
            self.assertTrue(result.payload["prd"]["markdown"])
            self.assertIn("项目提案", result.payload["prd"]["html"])


if __name__ == "__main__":
    unittest.main()
