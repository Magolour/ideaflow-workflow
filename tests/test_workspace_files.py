import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))


class WorkspaceFilesTest(unittest.TestCase):
    """产物列表只显示本次运行写入的文件，预置脚本不算产物。"""

    def test_pre_existing_files_are_hidden(self):
        from agent import RealtimeAgent

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            old_file = out / "arith_check.py"
            old_file.write_text("print(1)\n", encoding="utf-8")
            past = time.time() - 600
            os.utime(old_file, (past, past))

            agent = RealtimeAgent(out_dir=out, mock=True)
            agent.run_files_from = time.time() - 5
            fresh = out / "spec.json"
            fresh.write_text("{}", encoding="utf-8")

            paths = [row["path"] for row in agent.workspace_files()["files"]]
            self.assertIn("spec.json", paths)
            self.assertNotIn("arith_check.py", paths)

    def test_created_instance_lists_nothing(self):
        from agent import RealtimeAgent

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "external.py").write_text("print(1)\n", encoding="utf-8")
            past = time.time() - 600
            os.utime(out / "external.py", (past, past))

            agent = RealtimeAgent(out_dir=out, mock=True)
            data = agent.workspace_files()
            self.assertEqual(data["files"], [])
            self.assertEqual(data["total"], 0)


if __name__ == "__main__":
    unittest.main()
