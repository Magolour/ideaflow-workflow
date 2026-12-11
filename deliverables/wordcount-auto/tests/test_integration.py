"""由 IdeaFlow 阶段 3 自动装配生成的跨模块集成测试。

覆盖入口 main.py 对全部上游模块的调用链，
并用产品画像里的使用示例做端到端断言（空目录里可直接 unittest 跑）。
"""
from __future__ import annotations

import ast
import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import main as entry  # noqa: E402
from textstats.tokenizer import split_words  # noqa: E402
from textstats.stats import summarize  # noqa: E402
from textstats.formatting import format_summary  # noqa: E402

EXAMPLES = [{'argv': ['Hello world'], 'stdout': 'words=2 chars=11', 'stderr': '', 'exit_code': 0}, {'argv': ['IdeaFlow rocks'], 'stdout': 'words=2 chars=14', 'stderr': '', 'exit_code': 0}, {'argv': [''], 'stdout': 'words=0 chars=0', 'stderr': '', 'exit_code': 0}, {'argv': ['Hello, world! 2026'], 'stdout': 'words=3 chars=18', 'stderr': '', 'exit_code': 0}, {'argv': [], 'stdout': '', 'stderr': 'error: missing text', 'exit_code': 2}]
MUST_IMPORTS = ['split_words', 'summarize', 'format_summary']


class IntegrationTest(unittest.TestCase):
    """入口调用链 + 上游模块覆盖 + 端到端使用示例。"""

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entry.main(list(argv))
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_entry_imports_and_calls_upstream_modules(self):
        source = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {alias.name for node in ast.walk(tree)
                    if isinstance(node, ast.ImportFrom) for alias in node.names}
        called = {node.func.id for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
        for name in MUST_IMPORTS:
            self.assertIn(name, imported)
            self.assertIn(name, called)

    def test_upstream_modules_are_importable(self):
        for module in [{'import_path': 'textstats.tokenizer', 'exports': ['split_words']}, {'import_path': 'textstats.stats', 'exports': ['summarize']}, {'import_path': 'textstats.formatting', 'exports': ['format_summary']}]:
            imported = __import__(module["import_path"], fromlist=module["exports"])
            for name in module["exports"]:
                self.assertTrue(callable(getattr(imported, name)), name)

    def test_cli_usage_examples(self):
        for example in EXAMPLES:
            code, out, err = self.run_cli(example["argv"])
            self.assertEqual(example["exit_code"], code, example)
            if example["stdout"]:
                self.assertEqual(example["stdout"], out, example)
            if example["stderr"]:
                self.assertEqual(example["stderr"], err, example)

    def test_entry_runs_as_subprocess(self):
        example = EXAMPLES[0]
        proc = subprocess.run(
            [sys.executable, "main.py", *example["argv"]],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(example["exit_code"], proc.returncode, proc.stderr)
        if example["stdout"]:
            self.assertEqual(example["stdout"], proc.stdout.strip())


if __name__ == "__main__":
    unittest.main()
