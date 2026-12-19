import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))


class ResetKeepsWorkerTest(unittest.TestCase):
    """重置不能替换队列对象：工作线程阻塞在旧 queue.get() 上，换了就没人消费。"""

    def test_reset_reuses_the_same_queue(self):
        from agent import RealtimeAgent

        with tempfile.TemporaryDirectory() as tmp:
            agent = RealtimeAgent(out_dir=Path(tmp), mock=True)
            agent.started = True
            agent.codegen = False
            agent.auto_deps = False
            queue_before = agent.queue
            result = agent.reset()
            self.assertTrue(result["reset"])
            self.assertIs(agent.queue, queue_before)
            self.assertFalse(agent.started)
            self.assertTrue(agent.codegen)
            self.assertTrue(agent.auto_deps)
            self.assertIsNone(agent._auto_thread, "重置后必须允许下一轮重新启动自动执行器")

    def test_reset_without_instance_is_noop(self):
        from agent import RealtimeAgent

        with tempfile.TemporaryDirectory() as tmp:
            agent = RealtimeAgent(out_dir=Path(tmp), mock=True)
            result = agent.reset()
            self.assertFalse(result["reset"])

    def test_reset_archives_stale_generated_files(self):
        from agent import RealtimeAgent

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "arith_check.py").write_text("print('old')\n", encoding="utf-8")
            (out / ".llm_config.json").write_text("{}", encoding="utf-8")
            agent = RealtimeAgent(out_dir=out, mock=True)
            result = agent.reset()
            self.assertTrue(result["reset"])
            self.assertFalse((out / "arith_check.py").exists())
            self.assertTrue((out / ".llm_config.json").exists())
            archived = Path(result["archived_to"])
            self.assertTrue((archived / "arith_check.py").is_file())


if __name__ == "__main__":
    unittest.main()
