"""W-02 验收：签核、同版评审、反向追溯和可执行场景。"""
import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.audit import audit_spec
from ideaflow.contracts import ContractError
from ideaflow.reviews import review_all
from ideaflow.specflow import run


class SpecPrdTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_no_implicit_signer(self):
        for actor in (None, "", "   "):
            with self.assertRaises(ContractError):
                run("学生查询图书", out_dir=self.root, confirm=actor)
        self.assertFalse(list(self.root.rglob("prd.md")))
        self.assertFalse(list(self.root.rglob("spec.json")))

    def test_minutes_are_separate(self):
        result = run("做一个校园二手书交易小程序", out_dir=self.root,
                     confirm="  林同学 ", discuss=True)
        self.assertEqual(result.files["prd"], "prd.md")
        self.assertIn("# 项目提案", (result.out_dir / "proposal.md").read_text("utf-8"))
        prd = (result.out_dir / "prd.md").read_text("utf-8")
        self.assertEqual(prd, result.payload["prd"]["markdown"])
        self.assertNotIn("项目提案", prd)
        self.assertIn("林同学", prd)
        self.assertIn(result.snapshot.confirmed_at, prd)
        self.assertEqual(result.reviews["prd_ref"], result.spec.prd_ref)
        self.assertEqual(prd, (result.out_dir / result.spec.prd_ref["file"]).read_text("utf-8"))
        for row in result.reviews["drafts"].values():
            self.assertTrue(row["acceptance_checks"])
        result.snapshot.version += 1
        with self.assertRaises(ContractError):
            review_all(result.snapshot, result.race.drafts)

    def test_signed_examples_and_paths(self):
        idea = ("需求：学生查询库存 python stock.py A01，验收：输入 A01 → 预期：余量 7\n"
                "需求：管理员查询库存 python stock.py A02，验收：输入 A02 → 预期：余量 0")
        result = run(idea, out_dir=self.root, confirm="林同学")
        spec = result.spec.to_json()
        self.assertTrue(result.audits[-1]["passed"], result.audits)
        paths = [p.casefold() for m in spec["modules"] for p in m["write_paths"]]
        self.assertEqual(paths.count("stock.py"), 1)
        self.assertTrue(all(m["write_paths"] for m in spec["modules"]))
        self.assertEqual(spec["acceptance"][0]["cases"][0], {"input": "A01", "expected": "余量 7"})
        self.assertEqual(spec["user_journeys"][1]["expected_outcome"], "余量 0")
        for mapping in spec["mapping"]:
            self.assertTrue(mapping["verification"])
            for key in mapping["acceptance_ids"]:
                self.assertIn(key, (result.out_dir / "prd.md").read_text("utf-8"))
                self.assertIn(key, result.payload["markdown"])
        result.spec.acceptance[0]["cases"][0]["expected"] = "符合预期"
        self.assertFalse(audit_spec(result.spec, result.snapshot)["passed"])

    def test_edits_cannot_inherit_a_signature(self):
        from ideaflow.spec_edit import edit_spec_item
        from ideaflow.confirm import confirm_spec
        result = run("学生查询库存", out_dir=self.root, confirm="甲")
        path = result.out_dir
        original = (path / "prd.v1.md").read_bytes()
        edit_spec_item(path, item_id="R-01", text="学生查询设备，验收：输入 A02 → 预期：待借", actor="乙")
        snapshot = json.loads((path / "snapshot.json").read_text("utf-8"))
        self.assertIsNone(snapshot.get("confirmed_by"))
        self.assertEqual(snapshot["status"], "draft")
        with self.assertRaises(ContractError):
            confirm_spec(path, actor="human:web", reason="旧工作台默认值")
        confirm_spec(path, actor="丙", reason="复核新需求")
        self.assertEqual((path / "prd.v1.md").read_bytes(), original)
        latest = json.loads((path / "spec.json").read_text("utf-8"))
        self.assertEqual(latest["prd_ref"]["confirmed_by"], "丙")
        self.assertEqual(latest["prd_ref"]["version"], 2)
        self.assertEqual(latest["user_journeys"][0]["expected_outcome"], "待借")
        self.assertEqual((path / "prd.v2.md").read_bytes(), (path / "prd.md").read_bytes())

    def test_repeated_write_paths_and_double_negation(self):
        from ideaflow.spec import _dedupe_module_write_paths
        modules = [{"id": "M-01", "write_paths": ["app/Main.ts", "lib/a.js"]},
                   {"id": "M-02", "write_paths": ["./app/main.ts", "lib\\a.js"]}]
        _dedupe_module_write_paths(modules)
        self.assertEqual(modules[0]["write_paths"], ["app/Main.ts", "lib/a.js"])
        self.assertEqual(modules[1]["write_paths"], ["src/module_02.js"])
        result = run("学生查询库存", constraints=["不做 不引入第三方依赖"],
                     out_dir=self.root, confirm="甲")
        result.spec.decisions[0]["choice"] = "不引入第三方依赖"
        self.assertTrue(audit_spec(result.spec, result.snapshot)["passed"])
        result.spec.decisions[0]["choice"] += "；引入第三方依赖"
        self.assertIn("CONSTRAINT_VIOLATION", [issue["type"] for issue in
                      audit_spec(result.spec, result.snapshot)["issues"]])

    def test_manifest_format_is_identical(self):
        directory = Path(__file__).resolve().parents[3] / "contracts/v2"
        def journeys(name):
            return json.loads((directory / f"{name}.schema.json").read_text("utf-8"))["properties"]["user_journeys"]
        self.assertEqual(journeys("spec"), journeys("app-manifest"))
