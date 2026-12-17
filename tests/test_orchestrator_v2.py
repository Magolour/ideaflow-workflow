import io
import json
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_api_gaps import ROOT, get_json, post_json, running_server, wait_for_progress  # noqa: E402

sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))
sys.path.insert(0, str(ROOT))

from agent import RealtimeAgent  # noqa: E402
from scripts import run_audit  # noqa: E402
from plan_adapter import plan_from_spec  # noqa: E402
from plan_review import review_plan  # noqa: E402

SPEC = json.loads((ROOT / "contracts" / "examples" / "spec.normal.json")
                  .read_text(encoding="utf-8"))


def codes(review: dict) -> set[str]:
    return {row["code"] for row in review["issues"]}


class WorkspaceDownloadTest(unittest.TestCase):
    def test_download_and_proxy(self):
        from modules.visualization import server as viz

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with tempfile.TemporaryDirectory() as tmp, running_server(Path(tmp)) as (base, agent), \
                patch.object(viz.Config, "orchestrator", base), \
                ThreadingHTTPServer(("127.0.0.1", 0), viz.Handler) as proxy:
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            try:
                root = Path(tmp).resolve()
                self.assertEqual(get_json(base + "/api/workspace")["root_dir"], str(root))
                urls = [host + "/api/workspace/download" for host in
                        (base, f"http://127.0.0.1:{proxy.server_port}")]
                for name in (".env", ".llm_config.json", "events.jsonl", "runtime_state.json",
                             "saves/x", "replay/x", "artifacts/x", "archive/x", "requirements/x",
                             "src/__pycache__/x", ".git/config", "src/.env", "plan-test.json"):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"private")
                for link, target in (("alias", ".env"), ("linked_dir", "saves")):
                    try:
                        (root / link).symlink_to(root / target, target_is_directory=target == "saves")
                    except OSError:
                        # Windows 可能未授予创建符号链接的权限。
                        break
                for url in urls:
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        opener.open(url, timeout=5)
                    with caught.exception as error:
                        self.assertEqual(error.code, 404)
                        self.assertEqual(json.load(error), {"error": "NO_DELIVERY_FILES",
                                                           "message": "当前工作区暂无可下载的成品文件"})
                agent.run_files_from = time.time()
                files = {"main.py": b"pass", "src/util.py": b"# util", "README.md": b"# Demo",
                         "app_manifest.json": b'{"app_name":"../Demo_1!"}'}
                for name, data in files.items():
                    (root / name).write_bytes(data)
                self.assertEqual(get_json(base + "/api/workspace")["root_dir"], str(root))
                for url in urls:
                    with opener.open(url, timeout=5) as response:
                        body = response.read()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["Content-Type"], "application/zip")
                        self.assertEqual(int(response.headers["Content-Length"]), len(body))
                        self.assertEqual(response.headers["Content-Disposition"],
                                         'attachment; filename="ideaflow-Demo_1-delivery.zip"')
                        with zipfile.ZipFile(io.BytesIO(body)) as archive:
                            self.assertEqual({n: archive.read(n) for n in archive.namelist()}, files)
                (root / "app_manifest.json").unlink()
                self.assertEqual(agent.export_workspace_zip()[0],
                                 f"ideaflow-{agent.instance_id}-delivery.zip")
            finally:
                proxy.shutdown()


class PlanGenerationTest(unittest.TestCase):
    """T-16：默认给 code 任务追加测试任务，并在评审里检查覆盖。"""

    def test_default_plan_appends_test_tasks(self):
        plan = plan_from_spec(json.loads(json.dumps(SPEC)))
        kinds = [(task["task_id"], task.get("kind")) for task in plan["tasks"]]
        self.assertIn(("T1", "code"), kinds)
        self.assertIn(("T1T", "test"), kinds)
        test_task = next(task for task in plan["tasks"] if task["task_id"] == "T1T")
        self.assertEqual(test_task["depends_on"], ["T1"])

    def test_missing_test_task_is_reported(self):
        plan = plan_from_spec(json.loads(json.dumps(SPEC)))
        plan["tasks"] = [task for task in plan["tasks"] if task["task_id"] != "T1T"]
        review = review_plan(SPEC, plan)
        self.assertIn("TEST_MISSING", codes(review))
        missing = next(row for row in review["issues"] if row["code"] == "TEST_MISSING")
        self.assertEqual(missing["task_id"], "T1")

    def test_oversized_module_reports_task_split(self):
        spec = json.loads(json.dumps(SPEC))
        spec["modules"][0]["estimate_days"] = 6
        plan = plan_from_spec(spec)
        review = review_plan(spec, plan)
        self.assertIn("TASK_SPLIT", codes(review))
        split = next(row for row in review["issues"] if row["code"] == "TASK_SPLIT")
        self.assertIn("6", split["message"])


class GraphEditTest(unittest.TestCase):
    """T-05：图编辑的五类非法输入与合法编辑后的版本推进。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def start(self, base):
        body = post_json(f"{base}/api/start", json.loads(json.dumps(SPEC)))
        return body["progress"]

    def edit(self, base, progress, ops, version=None):
        payload = {
            "plan_id": progress["plan_id"],
            "plan_version": progress["plan_version"] if version is None else version,
            "ops": ops,
            "actor": "tester",
            "reason": "用例",
        }
        try:
            return post_json(f"{base}/api/graph/edit", payload), 200
        except Exception as error:  # HTTPError
            import urllib.error

            if isinstance(error, urllib.error.HTTPError):
                with error as response:
                    return json.load(response), response.code
            raise

    def test_duplicate_edge_is_rejected_with_both_ends(self):
        with running_server(self.out) as (base, _):
            progress = self.start(base)
            body, code = self.edit(base, progress, [
                {"op": "add_edge", "from": "T1", "to": "T1T", "type": "force"}])
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "GRAPH_EDGE_EXISTS")
        self.assertEqual(body["details"], {"from": "T1", "to": "T1T"})

    def test_cycle_is_rejected(self):
        with running_server(self.out) as (base, _):
            progress = self.start(base)
            # T1 → T1T 已存在，再加 T1T → T1 即构成环
            body, code = self.edit(base, progress, [
                {"op": "add_edge", "from": "T1T", "to": "T1", "type": "force"}])
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "GRAPH_CYCLE")

    def test_stale_plan_version_is_rejected(self):
        with running_server(self.out) as (base, _):
            progress = self.start(base)
            body, code = self.edit(base, progress, [
                {"op": "del_edge", "from": "T1", "to": "T1T"}], version=progress["plan_version"] + 3)
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "PLAN_VERSION_STALE")

    def test_valid_edit_bumps_version_and_regates(self):
        with running_server(self.out) as (base, _):
            progress = self.start(base)
            body, code = self.edit(base, progress, [
                {"op": "del_edge", "from": "T1", "to": "T1T"}])
            after = get_json(f"{base}/api/progress")
        self.assertEqual(code, 200)
        self.assertEqual(body["plan"]["version"], progress["plan_version"] + 1)
        self.assertEqual(after["plan_version"], progress["plan_version"] + 1)
        self.assertEqual(after["waiting_on"]["gate_type"], "plan_approval")
        self.assertEqual(after["running"], 0)


class LifecycleTest(unittest.TestCase):
    """T-03/T-04：任务时间戳与暂停。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_recheck_gate_accepts_retry_and_approve(self):
        for gate in ("t_acc_input_error", "scaffold_failed"):
            for action in ("retry", "approve"):
                agent = RealtimeAgent(out_dir=self.out, upload_path=self.out / "uploaded.json")
                with self.subTest(gate=gate, action=action), \
                        patch.object(agent, "_prepare_project") as prepare, \
                        patch.object(agent, "_dispatch_ready") as dispatch:
                    agent._open_gate(gate, "T1", "check failed")
                    agent._human_op({"action": action})
                    self.assertFalse(agent.pending_gates)
                    self.assertEqual(agent.status, "running")
                    self.assertEqual(prepare.call_count, int(gate == "scaffold_failed"))
                    dispatch.assert_called_once_with()

    def test_load_and_delete_save_with_readonly_entries(self):
        agent = RealtimeAgent(out_dir=self.out, upload_path=self.out / "uploaded.json")
        marker = self.out / "marker.txt"
        marker.write_bytes(b"saved")
        save_id = agent.create_save({"name": "readonly", "req_job_id": "job"})["save_id"]
        saved = self.out / "saves" / save_id
        (saved / "files" / marker.name).chmod(stat.S_IREAD)
        marker.write_bytes(b"changed")
        copy_run = agent._copy_run

        def readonly_stage(source, target):
            copy_run(source, target)
            if os.name == "nt":
                target.chmod(stat.S_IREAD)

        with patch.object(agent, "_copy_run", side_effect=readonly_stage):
            agent.load_save(save_id)
        self.assertEqual(marker.read_bytes(), b"saved")
        self.assertFalse(list(saved.parent.glob(".restore-*")))
        agent.delete_save(save_id)
        self.assertFalse(saved.exists())

    def test_tasks_carry_ordered_timestamps(self):
        # Mock 不生成源码，给默认语法检查提供真实文件。
        (self.out / "t1.py").write_text("READY = True\n", encoding="utf-8")
        with running_server(self.out, auto_exec=True) as (base, _):
            body = post_json(f"{base}/api/start", json.loads(json.dumps(SPEC)))
            progress = body["progress"]
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester",
                                             "plan_id": progress["plan_id"],
                                             "plan_version": progress["plan_version"]})
            state = wait_for_progress(base, lambda row: row["status"] == "delivery_pending")
        for task in state["tasks"]:
            self.assertTrue(task.get("started_at"), f"{task['task_id']} 缺 started_at")
            self.assertTrue(task.get("finished_at"), f"{task['task_id']} 缺 finished_at")
            self.assertLessEqual(task["started_at"], task["finished_at"])

    def test_codegen_file_count_matches_saved_evidence_and_audit(self):
        agent = RealtimeAgent(out_dir=self.out, upload_path=self.out / "uploaded.json")
        agent.auto_deps = False
        agent.start({"tasks": [
            {"task_id": "T1", "name": "Generate source with legacy empty paths", "write_paths": []},
            {"task_id": "T2", "name": "Generate source in a directory", "write_paths": ["src/"]},
        ]}, b"{}")

        with patch.dict("os.environ", {"IDE_FLOW_CODEGEN": "1"}), \
                patch("agent.chat_json", return_value={"code": "VALUE = 42", "notes": ""}):
            for task in agent.tasks.values():
                agent._run_task_with_command(task)
        agent.save()

        expected = {"t1.py", "src/t2.py"}
        for name in expected:
            self.assertTrue((self.out / name).is_file(), name)
        saved = json.loads(agent.state_path.read_text(encoding="utf-8"))["state"]
        audit = run_audit.audit(self.out)
        self.assertEqual({row["path"] for row in audit["generated_files"]}, expected)
        self.assertEqual(saved["generated_file_count"], len(expected))
        self.assertEqual(agent.snapshot()["generated_file_count"], len(expected))
        self.assertNotIn("COUNT_MISMATCH", {row["code"] for row in audit["issues"]})

        (self.out / "src" / "unrelated.py").write_text("OTHER = 1\n", encoding="utf-8")
        (self.out / "src" / "t2.py").write_text("VALUE = 0\n", encoding="utf-8")
        agent.save()
        self.assertEqual(agent.snapshot()["generated_file_count"], 1)
        changed = run_audit.audit(self.out)
        self.assertIn("SOURCE_MISMATCH", {row["code"] for row in changed["issues"]})
        self.assertNotIn("COUNT_MISMATCH", {row["code"] for row in changed["issues"]})

    def test_paused_task_is_not_dispatched(self):
        with running_server(self.out) as (base, _):
            body = post_json(f"{base}/api/start", json.loads(json.dumps(SPEC)))
            progress = body["progress"]
            post_json(f"{base}/api/events", {"type": "human_op", "action": "pause",
                                             "task_id": "T1", "operator": "tester"})
            post_json(f"{base}/api/events", {"type": "human_op", "action": "approve",
                                             "operator": "tester",
                                             "plan_id": progress["plan_id"],
                                             "plan_version": progress["plan_version"]})
            time.sleep(1.2)
            state = get_json(f"{base}/api/progress")
        task = next(row for row in state["tasks"] if row["task_id"] == "T1")
        self.assertEqual(task["status"], "pending", "暂停的任务不应被派发")


if __name__ == "__main__":
    unittest.main()
