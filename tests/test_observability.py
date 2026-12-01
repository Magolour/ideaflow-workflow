import json
import sys
import unittest
import urllib.error
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(TESTS))

from test_api_gaps import get_json, post_json, running_server, wait_for_progress  # noqa: E402

sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from jsonschema import Draft202012Validator  # noqa: E402


def _approve_plan(base: str, progress: dict) -> None:
    post_json(f"{base}/api/events", {
        "type": "human_op", "action": "approve", "operator": "tester",
        "plan_id": progress["plan_id"], "plan_version": progress["plan_version"],
    })


def _http_error(url: str) -> tuple[int, dict]:
    try:
        get_json(url)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.load(exc)
    raise AssertionError(f"预期 HTTP 错误：{url}")


class EvidenceTest(unittest.TestCase):
    def test_manual_evidence_is_unverified(self):
        out = self._out()
        with running_server(out, auto_exec=True) as (base, _):
            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "写接口", "deliverable": "接口清单",
                "acceptance_items": ["可用"], "suggested_role": "ai", "priority": "high",
            }]})["progress"]
            _approve_plan(base, started)
            state = wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
        task = state["tasks"][0]
        self.assertEqual(task["status"], "done")
        self.assertEqual(len(task["evidence"]), 1)
        evidence = task["evidence"][0]
        self.assertEqual(evidence["exit_code"], -1)
        artifact = out / "artifacts" / evidence["artifact_id"] / "evidence.json"
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        schema = json.loads((ROOT / "contracts" / "v2" / "evidence.schema.json")
                            .read_text(encoding="utf-8"))
        enums = json.loads((ROOT / "contracts" / "v2" / "enums.schema.json")
                           .read_text(encoding="utf-8"))
        schema = _inline(schema, {"enums.schema.json": enums})
        Draft202012Validator(schema).validate(payload)
        self.assertEqual(payload["command"], "manual")
        self.assertEqual(payload["exit_code"], -1)
        self.assertEqual(state["delivery"]["items"][0]["acceptance"], "unverified")

    def test_progress_exposes_evidence_command_and_output(self):
        out = self._out("progress")
        with running_server(out) as (base, _):
            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "真实命令", "deliverable": "输出",
                "acceptance_items": ['cmd: python -c "print(\'ok\')"'],
                "suggested_role": "ai", "priority": "high",
            }]})["progress"]
            _approve_plan(base, started)
            wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
            progress = get_json(f"{base}/api/progress")
        evidence = progress["tasks"][0]["evidence"][0]
        self.assertNotEqual(evidence["command"], "manual")
        self.assertIn("ok", evidence["stdout_tail"])

    def test_real_command_is_passed(self):
        out = self._out("real")
        with running_server(out) as (base, _):
            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "真实命令", "deliverable": "输出",
                "acceptance_items": ['cmd: python -c "print(\'ok\')"'],
                "suggested_role": "ai", "priority": "high",
            }]})["progress"]
            _approve_plan(base, started)
            state = wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
        task = state["tasks"][0]
        self.assertEqual(task["evidence"][0]["exit_code"], 0)
        artifact = out / "artifacts" / task["evidence"][0]["artifact_id"] / "evidence.json"
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        self.assertNotEqual(payload["command"], "manual")
        self.assertEqual(state["delivery"]["items"][0]["acceptance"], "passed")

    def test_failed_command_and_unverified_human_task(self):
        out = self._out("failed")
        with running_server(out) as (base, _):
            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "失败命令", "deliverable": "失败",
                "acceptance_items": ['cmd: python -c "import sys; sys.exit(3)"'],
                "suggested_role": "ai", "priority": "high", "write_paths": [],
            }]})["progress"]
            _approve_plan(base, started)
            state = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "failed")
        evidence = state["tasks"][0]["evidence"][0]
        self.assertEqual(evidence["exit_code"], 3)
        payload = json.loads((out / "artifacts" / evidence["artifact_id"]
                              / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["exit_code"], 3)

        with running_server(self._out("unverified")) as (base, _):

            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "确认验收", "deliverable": "记录",
                "acceptance_items": ["人工确认"], "suggested_role": "human",
                "priority": "high",
            }]})["progress"]
            _approve_plan(base, started)
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester"})
            state = wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
        self.assertEqual(state["tasks"][0]["evidence"], [])
        self.assertEqual(state["delivery"]["items"][0]["acceptance"], "unverified")

    def test_rerun_uses_latest_evidence_and_archives_old(self):
        out = self._out("rerun")
        out.mkdir(parents=True, exist_ok=True)
        (out / "helper.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "p = Path('flag.txt')\n"
            "if not p.exists():\n"
            "    p.write_text('fail')\n"
            "    raise SystemExit(1)\n"
            "if p.read_text() == 'fail':\n"
            "    p.write_text('ok')\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        with running_server(out) as (base, _):
            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "可重跑命令", "deliverable": "结果",
                "acceptance_items": ["cmd: python helper.py"],
                "suggested_role": "ai", "priority": "high",
                "write_paths": ["flag.txt"],
            }]})["progress"]
            _approve_plan(base, started)
            failed = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "failed")
            artifact_id = failed["tasks"][0]["evidence"][0]["artifact_id"]
            self.assertGreater(failed["tasks"][0]["evidence"][0]["exit_code"], 0)
            post_json(f"{base}/api/events", {
                "type": "change", "change_id": "CR-RETRY", "reopen": ["T1"],
                "summary": "修复后重跑",
            })
            wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "done")
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester"})
            pending = wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
            self.assertEqual(pending["delivery"]["items"][0]["acceptance"], "passed")
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester"})
            completed = wait_for_progress(base, lambda p: p["status"] == "completed")
            summary = get_json(f"{base}/api/summary")
        self.assertEqual(completed["tasks"][0]["evidence"][0]["exit_code"], 0)
        self.assertTrue((out / "artifacts" / artifact_id / "evidence.v1.json").exists())
        latest = json.loads((out / "artifacts" / artifact_id / "evidence.json")
                            .read_text(encoding="utf-8"))
        self.assertEqual(latest["exit_code"], 0)
        self.assertEqual(summary["failures"], [])

    def test_missing_command_records_minus_one(self):
        out = self._out("missing")
        with running_server(out) as (base, _):
            started = post_json(f"{base}/api/start", {"tasks": [{
                "task_id": "T1", "name": "不存在命令", "deliverable": "无",
                "acceptance_items": ["cmd: not-a-real-command-xyz"],
                "suggested_role": "ai", "priority": "high",
            }]})["progress"]
            _approve_plan(base, started)
            state = wait_for_progress(base, lambda p: p["tasks"][0]["status"] == "failed")
        self.assertEqual(state["tasks"][0]["evidence"][0]["exit_code"], -1)

    def _out(self, name: str = "evidence"):
        return self.out / name

    def setUp(self):
        import tempfile
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.out = Path(self._temp.name)
        self._dirs = []

    def tearDown(self):
        self._temp.cleanup()


def _inline(node, by_file):
    if isinstance(node, dict):
        if "$ref" in node:
            prefix, _, fragment = node["$ref"].partition("#")
            target = by_file[prefix] if prefix else node
            for part in [p for p in fragment.split("/") if p]:
                target = target[part]
            return _inline(target, by_file)
        return {key: _inline(value, by_file) for key, value in node.items()}
    if isinstance(node, list):
        return [_inline(value, by_file) for value in node]
    return node


class ReplaySummaryTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.out = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def _run_to_pending(self, base):
        started = post_json(f"{base}/api/start", {"tasks": [{
            "task_id": "T1", "name": "写接口", "deliverable": "接口清单",
            "acceptance_items": ["可用"], "suggested_role": "ai", "priority": "high",
        }]})["progress"]
        _approve_plan(base, started)
        return wait_for_progress(base, lambda p: p["status"] == "delivery_pending")

    def test_replay_matches_runtime_state_and_delivery_boundary(self):
        with running_server(self.out, auto_exec=True) as (base, _):
            state = self._run_to_pending(base)
            self.assertTrue(state["phase"])
            # 当前 progress 不带 seq；从事件流取最大序号
            events = get_json(f"{base}/api/progress?since=0&limit=1000")["event_log"]
            seq = events[-1]["seq"]
            replay = get_json(f"{base}/api/replay?seq={seq}")
            runtime = json.loads((self.out / "runtime_state.json").read_text(encoding="utf-8"))
            self.assertEqual(replay["state"], runtime["state"])
            self.assertEqual(replay["edges"], runtime["edges"])
            delivery_seq = next(row["seq"] for row in events
                                if row["action"] == "delivery_created")
            before = get_json(f"{base}/api/replay?seq={delivery_seq - 1}")
            after = get_json(f"{base}/api/replay?seq={delivery_seq}")
            self.assertIsNone(before["state"]["delivery"])
            self.assertIsNotNone(after["state"]["delivery"])
            self.assertEqual(after["state"]["decisions"], json.loads(
                (self.out / "runtime_state.json").read_text(encoding="utf-8"))["state"]["decisions"])

            code, body = _http_error(f"{base}/api/replay?seq=-1")
            self.assertEqual((code, body["error"]), (400, "SEQ_OUT_OF_RANGE"))
            code, body = _http_error(f"{base}/api/replay?seq={seq + 1}")
            self.assertEqual((code, body["error"]), (400, "SEQ_OUT_OF_RANGE"))

    def test_summary_waits_for_terminal_and_writes_not_applicable_coverage(self):
        with running_server(self.out, auto_exec=True) as (base, _):
            self._run_to_pending(base)
            code, body = _http_error(f"{base}/api/summary")
            self.assertEqual((code, body["error"]), (409, "NOT_TERMINAL"))
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester"})
            state = wait_for_progress(base, lambda p: p["status"] == "completed")
            summary = get_json(f"{base}/api/summary")
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["coverage"], "not_applicable")
        self.assertIn("duration", summary)
        self.assertIn("gate_waits", summary)
        self.assertIn("rework", summary)
        self.assertIn("failures", summary)
        self.assertEqual(json.loads((self.out / "summary.json").read_text(encoding="utf-8")),
                         summary)
        self.assertTrue(state["delivery"]["status"] == "confirmed")
        schema = json.loads((ROOT / "contracts" / "v2" / "summary.schema.json")
                            .read_text(encoding="utf-8"))
        enums = json.loads((ROOT / "contracts" / "v2" / "enums.schema.json")
                           .read_text(encoding="utf-8"))
        validator = Draft202012Validator(_inline(schema, {"enums.schema.json": enums}))
        validator.validate(summary)
        validator.validate(json.loads((self.out / "summary.json").read_text(encoding="utf-8")))

    def test_summary_coverage_object_matches_schema(self):
        spec = json.loads((ROOT / "contracts" / "examples" / "spec.normal.json")
                          .read_text(encoding="utf-8"))
        with running_server(self.out, auto_exec=True) as (base, _):
            started = post_json(f"{base}/api/start", spec)["progress"]
            _approve_plan(base, started)
            wait_for_progress(base, lambda p: p["status"] == "delivery_pending")
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester"})
            wait_for_progress(base, lambda p: p["status"] == "completed")
            summary = get_json(f"{base}/api/summary")
        self.assertIsInstance(summary["coverage"], dict)
        self.assertEqual(summary["coverage"]["requirements"], 1)
        self.assertEqual(summary["coverage"]["with_evidence"], 0,
                         "manual 证据不能计入已验证覆盖")
        schema = json.loads((ROOT / "contracts" / "v2" / "summary.schema.json")
                            .read_text(encoding="utf-8"))
        enums = json.loads((ROOT / "contracts" / "v2" / "enums.schema.json")
                           .read_text(encoding="utf-8"))
        Draft202012Validator(_inline(schema, {"enums.schema.json": enums})).validate(summary)


if __name__ == "__main__":
    unittest.main()
