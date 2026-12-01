"""规格里的命令与写路径。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.spec import command_for
from ideaflow.specflow import run


class CommandExtractionTest(unittest.TestCase):
    def test_python_command_and_path(self) -> None:
        command, paths = command_for("运行 python eval/arith_check.py 验证结果")
        self.assertEqual(command, "python eval/arith_check.py")
        self.assertEqual(paths, ["eval/arith_check.py"])

    def test_pytest_command_in_backticks(self) -> None:
        command, paths = command_for("执行 `pytest tests/test_add.py`")
        self.assertEqual(command, "pytest tests/test_add.py")
        self.assertEqual(paths, ["tests/test_add.py"])

    def test_path_without_command_defaults_to_python(self) -> None:
        command, paths = command_for("生成 eval/arith_check.py")
        self.assertEqual(command, "python eval/arith_check.py")
        self.assertEqual(paths, ["eval/arith_check.py"])

    def test_plain_requirement_has_no_command(self) -> None:
        self.assertEqual(command_for("学生可以查看成绩"), ("", []))


class SpecCommandPayloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        raw = "做一个算术练习工具。\n- 运行 python eval/arith_check.py 验证结果。\n"
        cls.result = run(raw, out_dir=cls.tmp.name, agent=MockAgent(), discuss=False)
        cls.spec = json.loads((cls.result.out_dir / "spec.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_acceptance_contains_cmd(self) -> None:
        rows = [row for row in self.spec["acceptance"]
                if "cmd: python eval/arith_check.py" in row["criterion"]]
        self.assertTrue(rows)

    def test_module_has_write_paths(self) -> None:
        rows = [row for row in self.spec["modules"]
                if row["write_paths"] == ["eval/arith_check.py"]]
        self.assertTrue(rows)
        self.assertIn("cmd: python eval/arith_check.py", rows[0]["acceptance_items"][0])


if __name__ == "__main__":
    unittest.main()
