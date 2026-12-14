"""规格里的命令与写路径。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.spec import command_for, command_is_runnable
from ideaflow.specflow import load_case, run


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

    def test_quoted_target_and_chinese_colon(self) -> None:
        command, paths = command_for(
            '批量验收命令：python -B eval/arith_check.py --target '
            '"C:/验收/calculator/arith.py" --count 400 --seed 20261130')
        self.assertIn("--count 400", command)
        self.assertIn("eval/arith_check.py", paths)
        self.assertIn("calculator/arith.py", paths)

    def test_plain_requirement_has_no_command(self) -> None:
        self.assertEqual(command_for("学生可以查看成绩"), ("", []))

    def test_placeholder_command_is_not_runnable(self) -> None:
        command, paths = command_for("命令：`python eval/arith_check.py --target <程序路径> --count 300`")
        self.assertIn("--target", command)
        self.assertFalse(command_is_runnable(command))
        self.assertEqual(paths, ["eval/arith_check.py"])


class CalculatorProbeSampleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.result = run(load_case("calculator-probe"), confirm="test-reviewer", out_dir=cls.tmp.name,
                         agent=MockAgent(), discuss=False)
        cls.spec = json.loads((cls.result.out_dir / "spec.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_sample_keeps_full_probe_command(self) -> None:
        commands = [item for row in self.spec["modules"]
                    for item in row["acceptance_items"] if item.startswith("cmd: ")]
        self.assertTrue(any("--target arith.py --count 400 --seed 20261130" in item
                            and "eval/arith_check.py" in item for item in commands), commands)
        self.assertTrue(any(row["write_paths"] for row in self.spec["modules"]))


class SpecCommandPayloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        raw = "做一个算术练习工具。\n- 运行 python eval/arith_check.py 验证结果。\n"
        cls.result = run(raw, confirm="test-reviewer", out_dir=cls.tmp.name, agent=MockAgent(), discuss=False)
        cls.spec = json.loads((cls.result.out_dir / "spec.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_module_has_separate_command_item(self) -> None:
        modules = [row for row in self.spec["modules"]
                   if "cmd: python eval/arith_check.py" in row["acceptance_items"]]
        self.assertTrue(modules)
        # 命令必须单独成项：计划生成按“以 cmd: 开头”的验收项识别
        self.assertTrue(all(isinstance(item, str) for item in modules[0]["acceptance_items"]))
        self.assertFalse(any("cmd:" in row["criterion"] for row in self.spec["acceptance"]))

    def test_module_has_write_paths(self) -> None:
        rows = [row for row in self.spec["modules"]
                if row["write_paths"] == ["eval/arith_check.py"]]
        self.assertTrue(rows)


if __name__ == "__main__":
    unittest.main()
