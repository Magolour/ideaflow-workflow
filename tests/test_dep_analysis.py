import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import agent as agent_module  # noqa: E402
from agent import analyze  # noqa: E402

TASKS = [
    {"task_id": "T1", "name": "持久化", "kind": "code", "deliverable": "store.py", "depends_on": []},
    {"task_id": "T1T", "name": "测试：持久化", "kind": "test", "deliverable": "测试记录", "depends_on": ["T1"]},
    {"task_id": "T2", "name": "列表", "kind": "code", "deliverable": "list.py", "depends_on": []},
]


class AnalyzeDependenciesTest(unittest.TestCase):
    """计划自带依赖时，编排阶段自动补充跨模块依赖；模型不可用则回退。"""

    def test_merges_model_edges_on_top_of_planned(self):
        payload = {"edges": [{"from": "T1", "to": "T2", "reason": "列表依赖持久化"}],
                   "summary": "补一条"}
        with mock.patch.object(agent_module, "chat_json", return_value=payload):
            edges, summary = analyze(TASKS, mock=False)
        pairs = {(edge["from"], edge["to"]) for edge in edges}
        self.assertIn(("T1", "T1T"), pairs)   # 计划自带
        self.assertIn(("T1", "T2"), pairs)    # 模型补充
        self.assertIn("模型补充", summary)

    def test_model_failure_falls_back_to_planned(self):
        with mock.patch.object(agent_module, "chat_json", side_effect=SystemExit("无 key")):
            edges, summary = analyze(TASKS, mock=False)
        self.assertEqual([(e["from"], e["to"]) for e in edges], [("T1", "T1T")])
        self.assertIn("不可用", summary)

    def test_mock_does_not_call_model(self):
        with mock.patch.object(agent_module, "chat_json",
                               side_effect=AssertionError("不应该调用模型")):
            edges, summary = analyze(TASKS, mock=True)
        self.assertEqual(len(edges), 1)
        self.assertIn("未调用模型", summary)

    def test_entry_offline_disables_analysis(self):
        with mock.patch.object(agent_module, "chat_json",
                               side_effect=AssertionError("离线模式不应该调用模型")):
            edges, summary = analyze(TASKS, mock=False, use_model=False)
        self.assertEqual([(e["from"], e["to"]) for e in edges], [("T1", "T1T")])
        self.assertIn("未调用模型", summary)

    def test_switch_can_disable_auto_analysis(self):
        with mock.patch.dict(os.environ, {"IDE_FLOW_DEPS": "0"}), \
                mock.patch.object(agent_module, "chat_json",
                                  side_effect=AssertionError("不应该调用模型")):
            edges, summary = analyze(TASKS, mock=False)
        self.assertEqual(len(edges), 1)

    def test_single_task_skips_model_and_provider(self):
        single = [{"task_id": "T1", "name": "Web 单页", "kind": "code",
                   "deliverable": "index.html", "depends_on": []}]
        called = {"n": 0}

        def boom(*_args, **_kwargs):
            called["n"] += 1
            raise AssertionError("单任务清单不应调用模型/CLI 做依赖分析")

        with mock.patch.object(agent_module, "chat_json", side_effect=boom):
            edges, summary = analyze(single, mock=False, use_model=True, provider=boom)
        self.assertEqual(edges, [])
        self.assertEqual(called["n"], 0)
        self.assertIn("单任务", summary)

    def test_single_task_self_dependency_still_rejected(self):
        single_cycle = [{"task_id": "T1", "name": "自环", "kind": "code",
                         "deliverable": "index.html", "depends_on": ["T1"]}]
        with self.assertRaises(ValueError):
            analyze(single_cycle, mock=False, use_model=True)

    def test_start_records_last_error_when_graph_build_fails(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ag = agent_module.RealtimeAgent(tmp_path, mock=True,
                                            upload_path=tmp_path / "uploaded.json")
            ag.auto_deps = False
            payload = {
                "tasks": [
                    {"task_id": "T1", "name": "单页", "deliverable": "index.html",
                     "depends_on": [], "acceptance_items": ["可离线打开"]},
                ]
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                with mock.patch.object(ag, "_build_plan_graph",
                                       side_effect=RuntimeError("CLI_INVALID_DAG: test boom")):
                    with self.assertRaises(RuntimeError):
                        ag.start(payload, raw)
                self.assertIn("CLI_INVALID_DAG: test boom", ag.last_error)
                saved = json.loads((tmp_path / "runtime_state.json").read_text(encoding="utf-8"))
                self.assertIn("CLI_INVALID_DAG: test boom",
                              (saved.get("state") or {}).get("last_error", ""))
            finally:
                ag.close()


if __name__ == "__main__":
    unittest.main()
