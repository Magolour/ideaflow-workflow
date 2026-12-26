"""Unit tests for the standalone, detachable post-assembly ui_polish module."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ORCH_PY = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH_PY) not in sys.path:
    sys.path.insert(0, str(ORCH_PY))

import ui_polish  # noqa: E402


class UiPolishTest(unittest.TestCase):
    def _make_web_service(self, root: Path) -> dict:
        (root / "app.py").write_text("print('ok')\n", encoding="utf-8")
        (root / "web").mkdir(exist_ok=True)
        (root / "web" / "index.html").write_text(
            "<!doctype html><html><body><header><h1 id='title'>Demo</h1></header></body></html>",
            encoding="utf-8",
        )
        (root / "web" / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")
        return {
            "profile": {"capability": "web_service"},
            "scaffold": {
                "assembly": {"entry_file": "app.py"},
                "modules": [
                    {
                        "module_id": "MOD-M-01",
                        "file_path": "app.py",
                        "write_paths": ["app.py", "web/index.html", "web/style.css"],
                    }
                ],
            },
        }

    def test_disabled_by_env_skips_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = self._make_web_service(root)
            called = False

            def runner(**_kw):
                nonlocal called
                called = True
                return {"exit_code": 0}

            with patch.dict(os.environ, {"IDEAFLOW_UI_POLISH": "0"}):
                res = ui_polish.run_ui_polish(root, {}, build, runner=runner)
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["reason"], "disabled_by_env")
            self.assertFalse(called)

    def test_web_service_targets_only_css_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = self._make_web_service(root)
            targets = ui_polish.select_polish_targets(root, build)
            self.assertEqual(targets, ["web/style.css"])

    def test_successful_css_polish_updates_file_and_refreshes_g1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = self._make_web_service(root)

            def runner(out_dir, prompt, timeout):
                self.assertIn("web/style.css", prompt)
                (out_dir / "web" / "style.css").write_text(
                    ":root { --primary: #0f4c81; }\nheader { background: var(--primary); color: #fff; }\n",
                    encoding="utf-8",
                )
                return {"exit_code": 0}

            with patch.dict(os.environ, {"IDEAFLOW_UI_POLISH": "1"}):
                with patch.object(ui_polish.agentic_executor, "refresh_agentic_g1") as mock_g1:
                    res = ui_polish.run_ui_polish(root, {"title": "教务系统"}, build, runner=runner)
            self.assertEqual(res["status"], "passed")
            self.assertEqual(res["changed_files"], ["web/style.css"])
            mock_g1.assert_called_once_with(root.resolve())

    def test_path_violation_rolls_back_all_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = self._make_web_service(root)
            orig_css = (root / "web" / "style.css").read_bytes()
            orig_py = (root / "app.py").read_bytes()

            def rogue_runner(out_dir, prompt, timeout):
                (out_dir / "web" / "style.css").write_text("body { color: red; }\n", encoding="utf-8")
                (out_dir / "app.py").write_text("# tampered\n", encoding="utf-8")
                (out_dir / "stray.txt").write_text("bad", encoding="utf-8")
                return {"exit_code": 0}

            with patch.dict(os.environ, {"IDEAFLOW_UI_POLISH": "1"}):
                res = ui_polish.run_ui_polish(root, {}, build, runner=rogue_runner)
            self.assertEqual(res["status"], "rolled_back")
            self.assertIn("PATH_VIOLATION", res["reason"])
            self.assertEqual((root / "web" / "style.css").read_bytes(), orig_css)
            self.assertFalse((root / "stray.txt").exists())
            # protect_files or restore ensures app.py is untouched
            self.assertEqual((root / "app.py").read_bytes(), orig_py)

    def test_unbalanced_css_rolls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = self._make_web_service(root)
            orig_css = (root / "web" / "style.css").read_bytes()

            def broken_css_runner(out_dir, prompt, timeout):
                (out_dir / "web" / "style.css").write_text("body { color: red;\n", encoding="utf-8")
                return {"exit_code": 0}

            with patch.dict(os.environ, {"IDEAFLOW_UI_POLISH": "1"}):
                res = ui_polish.run_ui_polish(root, {}, build, runner=broken_css_runner)
            self.assertEqual(res["status"], "rolled_back")
            self.assertIn("花括号", res["reason"])
            self.assertEqual((root / "web" / "style.css").read_bytes(), orig_css)

    def test_static_web_html_missing_id_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orig_html = (
                "<!doctype html><html><head><style>body{margin:0}</style></head>"
                "<body><canvas id='board'></canvas><button id='startBtn'>Start</button></body></html>"
            )
            (root / "index.html").write_text(orig_html, encoding="utf-8")
            build = {
                "profile": {"capability": "static_web"},
                "scaffold": {
                    "assembly": {"entry_file": "index.html"},
                    "modules": [{"module_id": "MOD-M-01", "file_path": "index.html"}],
                },
            }

            def drop_id_runner(out_dir, prompt, timeout):
                (out_dir / "index.html").write_text(
                    "<!doctype html><html><body><canvas id='board'></canvas></body></html>",
                    encoding="utf-8",
                )
                return {"exit_code": 0}

            with patch.dict(os.environ, {"IDEAFLOW_UI_POLISH": "1"}):
                res = ui_polish.run_ui_polish(root, {}, build, runner=drop_id_runner)
            self.assertEqual(res["status"], "rolled_back")
            self.assertIn("startBtn", res["reason"])
            self.assertEqual((root / "index.html").read_text(encoding="utf-8"), orig_html)

    def test_css_braces_balanced_handles_strings_comments_and_escapes(self):
        valid_cases = [
            '.a::before { content: "{"; }',
            '.b::after { content: "}"; }',
            '.c { content: "/* example */"; }',
            '/* { } */ body { margin: 0; }',
            r'.d::before { content: "\"{"; }',
            r'.e::before { content: "\\"; }',
            r'.\{escaped\} { color: red; }',
            ".f::after { content: '}'; }",
        ]
        for css in valid_cases:
            self.assertTrue(ui_polish._css_braces_balanced(css), f"Expected valid CSS: {css}")

        invalid_cases = [
            'body { color: red;',
            'body } { color: red; }',
            '.a { content: "unclosed; }',
            "/* unclosed comment body { color: red; }",
            '.a { content: "\\"',
        ]
        for css in invalid_cases:
            self.assertFalse(ui_polish._css_braces_balanced(css), f"Expected invalid CSS: {css}")


if __name__ == "__main__":
    unittest.main()
