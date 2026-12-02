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


if __name__ == "__main__":
    unittest.main()
