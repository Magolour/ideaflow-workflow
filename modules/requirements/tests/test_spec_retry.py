"""失败重试：模型输出缓存复用、同目录恢复与可恢复性判定。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run as run_discussion
from ideaflow.server import JobStore
from ideaflow.specflow import run as run_spec

CASE = "做一个校园二手书交易小程序"


class CountingAgent:
    """记录调用次数，其余行为完全交给被代理的 Agent。"""

    name = "counting"

    def __init__(self, delegate: MockAgent) -> None:
        self.delegate = delegate
        self.calls: list[tuple[str, str]] = []
        self.bound: Path | None = None

    def bind_run(self, path: Path) -> None:
        self.bound = Path(path)

    def respond(self, stage: str, role, context: dict):
        self.calls.append((stage, getattr(role, "id", "")))
        return self.delegate.respond(stage, role, context)


class CacheReplayTest(unittest.TestCase):
    def test_second_run_replays_cached_roles_without_calling_agent(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "model_cache.json"
            first = CountingAgent(MockAgent())
            run_discussion(CASE, out_dir=folder, agent=first, cache_path=cache)
            self.assertTrue(cache.is_file())
            self.assertGreater(len(first.calls), 0)

            second = CountingAgent(MockAgent())
            run_discussion(CASE, out_dir=folder, agent=second, cache_path=cache)
            self.assertEqual(second.calls, [])

    def test_cache_only_commits_outputs_that_pass_contract(self) -> None:
        class Broken(MockAgent):
            def respond(self, stage, role, context):
                if stage == "diverge":
                    return {"claims": [], "assumptions": []}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "model_cache.json"
            run_discussion(CASE, out_dir=folder, agent=Broken(), cache_path=cache)
            text = cache.read_text(encoding="utf-8") if cache.exists() else "{}"
            self.assertNotIn("diverge", text)


class SameDirectoryRetryTest(unittest.TestCase):
    def test_retry_writes_into_the_same_run_directory(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            first = run_spec(CASE, out_dir=folder, agent=MockAgent(), confirm="测试确认人")
            created = first.out_dir
            self.assertTrue((created / "spec.v1.json").exists())

            second = run_spec(CASE, out_dir=folder, agent=MockAgent(), confirm="测试确认人",
                              target_dir=created, cache_path=created / "model_cache.json")
            self.assertEqual(second.out_dir, created)
            self.assertTrue((created / "spec.json").exists())
            self.assertEqual(len(list(created.parent.glob(created.name + "*"))), 1)


class SynthesisFailureRetryTest(unittest.TestCase):
    """发散/批判/签署成功、整合阶段失败：重试只补跑失败阶段。"""

    def test_retry_skips_roles_already_cached(self) -> None:
        class Flaky(MockAgent):
            name = "flaky"

            def __init__(self) -> None:
                self.failed = False

            def respond(self, stage, role, context):
                if stage == "synthesize" and not self.failed:
                    self.failed = True
                    raise ContractError("MOCK_DISCONNECT", "模拟模型断流", "transport")
                return super().respond(stage, role, context)

        class Recorder(MockAgent):
            name = "recorder"

            def __init__(self) -> None:
                self.stages: list[str] = []

            def respond(self, stage, role, context):
                self.stages.append(stage)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            first = Flaky()
            with self.assertRaises(ContractError):
                run_spec(CASE, out_dir=folder, discuss=True, agent=first, confirm="测试确认人")
            run_dir = next(Path(folder).glob("*-spec-*"))
            cache = run_dir / "model_cache.json"
            self.assertTrue(cache.is_file())

            second = Recorder()
            result = run_spec(CASE, out_dir=folder, discuss=True, agent=second, confirm="测试确认人",
                              target_dir=run_dir, cache_path=cache)
            self.assertTrue((run_dir / "spec.json").exists())
            self.assertEqual(result.out_dir, run_dir)
            for stage in ("clarify", "diverge", "critique", "respond"):
                self.assertNotIn(stage, second.stages)
            self.assertIn("synthesize", second.stages)


class RetryGuardTest(unittest.TestCase):
    def test_retry_rejects_job_without_cache_or_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            job = store.create(idea=CASE, constraints=[], answers={},
                               max_rounds=2, threshold=0.7, flow="spec", confirmed_by="测试确认人")
            job.state = "error"
            job.run_dir = Path(folder) / "missing-run"
            with self.assertRaises(ContractError) as caught:
                store.retry(job)
            self.assertEqual(caught.exception.code, "NO_CHECKPOINT")

    def test_retry_accepts_spec_job_with_model_cache(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            job = store.create(idea=CASE, constraints=[], answers={},
                               max_rounds=2, threshold=0.7, flow="spec", confirmed_by="测试确认人")
            job.state = "error"
            job.run_dir = Path(folder) / "run"
            job.run_dir.mkdir()
            (job.run_dir / "model_cache.json").write_text("{}", encoding="utf-8")
            self.assertIsNotNone(store._retry_cache(job))

    def test_proposal_job_needs_checkpoint_even_with_cache(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            job = store.create(idea=CASE, constraints=[], answers={},
                               max_rounds=2, threshold=0.7, flow="proposal")
            job.state = "error"
            job.run_dir = Path(folder) / "run"
            job.run_dir.mkdir()
            (job.run_dir / "model_cache.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ContractError) as caught:
                store.retry(job)
            self.assertEqual(caught.exception.code, "NO_CHECKPOINT")


class SpecJobRetryTest(unittest.TestCase):
    """规格任务失败后从同一 job 重试：缓存复用 + 同目录产出 spec.json。"""

    def test_e1_07_retry_only_failed_final_items(self):
        from unittest.mock import patch
        from ideaflow.pipeline import save_checkpoint

        injected = []
        reviewed = []
        prompts = []

        def checkpoint(target, board, events, **kwargs):
            if not injected:
                for text in ('是否允许导出订单？', '是否允许删除订单？'):
                    injected.append(board.add_question(text, source='review', blocking=True)['id'])
            return save_checkpoint(target, board, events, **kwargs)

        def answer(items):
            prompts.append([item['text'] for item in items])
            return {item['id']: '允许' for item in items}

        class Reviewer(MockAgent):
            broken = True

            def respond(self, stage, role, context):
                if stage != 'human_review' or not injected:
                    return super().respond(stage, role, context)
                reviewed.extend(item['id'] for item in context['items'])
                return {'items': [dict(id=item['id'], action='human', questions=[dict(text=item['text'])])
                                  for item in context['items'] if not self.broken or item['id'] != injected[-1]]}

        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            job = store.create(idea=CASE, constraints=[], answers={}, max_rounds=2, threshold=0.7,
                               flow='spec', live=True, confirmed_by='测试确认人', await_answers=True)
            agent = Reviewer()
            with patch.object(store, '_agent', return_value=agent), patch.object(job, 'wait_for_answers', answer):
                with patch('ideaflow.pipeline.save_checkpoint', checkpoint):
                    store._execute(job)
                self.assertEqual(job.error['code'], 'TECHNICAL_ERROR', job.error)
                target = job.run_dir
                with patch('ideaflow.specflow.run_discussion', side_effect=AssertionError('重放讨论')):
                    for broken in (True, False):
                        reviewed.clear()
                        prompts.clear()
                        agent.broken = broken
                        store.retry(job)
                        deadline = time.monotonic() + 20
                        while job.state == 'running' and time.monotonic() < deadline:
                            time.sleep(0.05)
                        self.assertEqual(reviewed, [injected[-1]])
                        if broken:
                            self.assertEqual(job.error['code'], 'TECHNICAL_ERROR')
                            self.assertFalse(prompts)
                self.assertEqual(job.state, 'done', job.error)
                self.assertEqual(prompts, [['是否允许删除订单？']])
                self.assertEqual(job.run_dir, target)
                self.assertTrue((target / 'spec.json').is_file())
                self.assertTrue((target / 'review.json').is_file())

    def test_failed_spec_job_retries_into_same_run_dir(self) -> None:
        from unittest.mock import patch

        from ideaflow.human_gate import prepare_human_gate as real_prepare

        calls = {"count": 0}

        def flaky_prepare(board, agent, events, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise ContractError("CONTRACT_REPAIR_FAILED",
                                    "模拟内部整理失败", "question")
            return real_prepare(board, agent, events, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            job = store.create(idea=CASE, constraints=[], answers={},
                               max_rounds=2, threshold=0.7, flow="spec", confirmed_by="测试确认人")
            with patch("ideaflow.pipeline.prepare_human_gate", side_effect=flaky_prepare):
                store._execute(job)

            self.assertEqual(job.state, "error")
            self.assertIsNotNone(job.run_dir)
            self.assertTrue((job.run_dir / "model_cache.json").is_file())
            failed_dir = job.run_dir

            store.retry(job)
            deadline = time.time() + 20
            while job.state == "running" and time.time() < deadline:
                time.sleep(0.05)

            self.assertEqual(job.state, "done", job.error)
            self.assertEqual(job.run_dir, failed_dir)
            self.assertTrue((failed_dir / "spec.json").exists())


if __name__ == "__main__":
    unittest.main()
