"""执行侧产物的契约校验与边界用例（T-02 / T-09 / T-10）。"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))

from test_api_gaps import (  # noqa: E402
    ROOT, approve_plan, get_json, post_json, running_server, wait_for_progress,
)

V2 = ROOT / "contracts" / "v2"


def load(name: str) -> dict:
    return json.loads((V2 / name).read_text(encoding="utf-8"))


def _schemas() -> dict:
    api = yaml.safe_load((V2 / "openapi.yaml").read_text(encoding="utf-8"))
    by_file = {path.name: load(path.name) for path in V2.glob("*.json")}
    by_file.update(api["components"]["schemas"])
    return by_file


def _inline(node, by_file):
    if isinstance(node, dict):
        if "$ref" in node:
            ref = node["$ref"]
            if ref.startswith("#/components/schemas/"):
                return _inline(by_file[ref.rsplit("/", 1)[-1]], by_file)
            file_name, _, fragment = ref.partition("#")
            target = by_file[file_name]
            for part in [p for p in fragment.split("/") if p]:
                target = target[part]
            return _inline(target, by_file)
        return {key: _inline(value, by_file) for key, value in node.items()}
    if isinstance(node, list):
        return [_inline(item, by_file) for item in node]
    return node


def validate(name: str, payload) -> list[str]:
    by_file = _schemas()
    target = by_file[name] if name in by_file else load(name)
    validator = Draft202012Validator(_inline(target, by_file))
    return [f"{list(error.absolute_path)} {error.message}"
            for error in validator.iter_errors(payload)]


COMMAND_TASK = {
    "tasks": [{
        "task_id": "T1", "name": "执行命令", "deliverable": "输出",
        "acceptance_items": ['cmd: python -c "print(42)"'],
        "suggested_role": "ai", "priority": "high",
    }]
}


class ArtifactContractTest(unittest.TestCase):
    """真实跑出来的产物必须过对应契约，防止实现与契约悄悄分叉。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_evidence_summary_and_replay_match_contracts(self):
        with running_server(self.out) as (base, _):
            progress = post_json(f"{base}/api/start", COMMAND_TASK)["progress"]
            approve_plan(base)
            wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
            delivery = get_json(f"{base}/api/progress")
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester"})
            wait_for_progress(base, lambda p: p["status"] == "completed")
            summary = get_json(f"{base}/api/summary")
            last = get_json(f"{base}/api/progress?since=0&limit=1000")["next_since"]
            replay = get_json(f"{base}/api/replay?seq={last}")

        self.assertEqual(delivery["delivery"]["items"][0]["acceptance"], "passed")

        evidences = sorted(self.out.glob("artifacts/*/evidence.json"))
        self.assertTrue(evidences, "没有生成 evidence.json")
        for path in evidences:
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([], validate("evidence.schema.json", payload), str(path))

        self.assertEqual([], validate("summary.schema.json", summary))
        self.assertEqual([], validate("Progress", replay["state"]))
        # 回放也要带命令原文，否则前端只能显示“无命令”，复盘会失真
        replay_evidence = replay["state"]["tasks"][0]["evidence"][0]
        self.assertIn("print(42)", replay_evidence["command"])
        self.assertIn("42", replay_evidence["stdout_tail"])


class ReplayBoundaryTest(unittest.TestCase):
    """回放接口的参数边界。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def error_of(self, base, seq):
        import urllib.error

        try:
            get_json(f"{base}/api/replay?seq={seq}")
        except urllib.error.HTTPError as error:
            with error as response:
                return response.code, json.load(response).get("error")
        return 200, None

    def test_seq_boundaries(self):
        with running_server(self.out) as (base, _):
            post_json(f"{base}/api/start", COMMAND_TASK)
            paged = get_json(f"{base}/api/progress?since=0&limit=1000")
            last = paged["next_since"]
            self.assertEqual(get_json(f"{base}/api/replay?seq=0")["state"]["status"], "created")
            self.assertEqual(get_json(f"{base}/api/replay?seq={last}")["state"]["status"],
                             get_json(f"{base}/api/progress")["status"])
            for seq in (last + 1, -1, "abc"):
                code, error = self.error_of(base, seq)
                self.assertEqual(code, 400, f"seq={seq} 应返回 400")
                self.assertTrue(error, f"seq={seq} 应带 error")


class WritePathGuardTest(unittest.TestCase):
    """执行器必须拦住越界写入。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_write_outside_write_paths_fails(self):
        tasks = {"tasks": [{
            "task_id": "T1", "name": "越界写", "deliverable": "无",
            "acceptance_items": ['cmd: python -c "open(\'forbidden.txt\',\'w\').write(\'1\')"'],
            "suggested_role": "ai", "priority": "high",
            "write_paths": ["allowed.txt"],
        }]}
        with running_server(self.out) as (base, _):
            progress = post_json(f"{base}/api/start", tasks)["progress"]
            approve_plan(base)
            state = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "failed")
        self.assertEqual(state["tasks"][0]["evidence"][0]["exit_code"], -1)


class RerunEvidenceTest(unittest.TestCase):
    """重跑后摘要只留最新一条，旧证据落盘归档。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_rerun_keeps_single_latest_summary(self):
        helper = self.out / "helper.py"
        helper.write_text(
            "import pathlib, sys\n"
            "flag = pathlib.Path('flag.txt')\n"
            "if not flag.exists():\n"
            "    flag.write_text('1')\n"
            "    sys.exit(1)\n"
            "print('ok')\n",
            encoding="utf-8")
        tasks = {"tasks": [{
            "task_id": "T1", "name": "先失败后成功", "deliverable": "输出",
            "acceptance_items": ["cmd: python helper.py"],
            "suggested_role": "ai", "priority": "high",
            "write_paths": ["flag.txt"],
        }]}
        with running_server(self.out) as (base, _):
            progress = post_json(f"{base}/api/start", tasks)["progress"]
            approve_plan(base)
            failed = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "failed")
            artifact_id = failed["tasks"][0]["evidence"][0]["artifact_id"]
            post_json(f"{base}/api/events", {"type": "change", "change_id": "CR-RETRY",
                                             "reopen": ["T1"], "summary": "修复后重跑"})
            done = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "done")

        evidence = done["tasks"][0]["evidence"]
        self.assertEqual(len(evidence), 1, "摘要只应保留最新一条")
        self.assertEqual(evidence[0]["artifact_id"], artifact_id)
        self.assertEqual(evidence[0]["exit_code"], 0)
        folder = self.out / "artifacts" / artifact_id
        self.assertTrue((folder / "evidence.v1.json").exists(), "旧证据应归档")
        latest = json.loads((folder / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["exit_code"], 0)


class BlockedSummaryTest(unittest.TestCase):
    """交付驳回后实例进入 blocked，summary 仍应可读。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_blocked_instance_has_summary(self):
        with running_server(self.out) as (base, _):
            progress = post_json(f"{base}/api/start", COMMAND_TASK)["progress"]
            approve_plan(base)
            wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
            post_json(f"{base}/api/events", {"type": "human_op", "action": "reject",
                                             "reason": "验收不通过", "operator": "tester"})
            state = wait_for_progress(base, lambda p: p["status"] == "blocked")
            summary = get_json(f"{base}/api/summary")
        self.assertEqual(summary["status"], "blocked")
        self.assertEqual(state["delivery"]["status"], "rejected")
        self.assertEqual([], validate("summary.schema.json", summary))


if __name__ == "__main__":
    unittest.main()