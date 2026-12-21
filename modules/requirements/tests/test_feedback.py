import json
import tempfile
import unittest
from http.client import HTTPConnection
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import urlencode
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.feedback import FeedbackStore
from ideaflow.req_checkpoints import ReqCheckpointStore
from ideaflow.server import make_server
from ideaflow.spec import save_spec
from ideaflow.specflow import run
from ideaflow.storage import read_json, write_json


class FeedbackApiTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.source = run("本地登记设备并展示设备列表", ["禁止使用云服务"],
                          target_dir=self.base / "source", discuss=True)
        server = make_server("127.0.0.1", 0, self.base, quiet=True)
        self.handler = server.RequestHandlerClass
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.client = HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(self.client.close)

    def request(self, path, payload=None):
        if payload is not None:
            self.client.request("POST", path, json.dumps(payload).encode("utf-8"),
                                {"Content-Type": "application/json"})
        else:
            self.client.request("GET", path)
        response = self.client.getresponse()
        return response.status, json.load(response)

    def submit(self, target, text, *, run_id=None, expected=None):
        if expected is None:
            artifact = getattr(self.source, target["artifact"])
            expected = {"version": artifact.version, "hash": artifact.hash}
        status, preview = self.request("/api/req/suggestions", {
            "action": "analyze", "run_id": run_id or self.source.run_id, "target": target, "text": text,
            "expected": expected,
            "actor": "测试人员", "reason": "澄清演示操作",
        })
        self.assertEqual(status, 201, preview)
        self.assertEqual(preview["status"], "analyzed")
        self.assertFalse((self.base / preview["result_run_id"]).exists())
        return preview

    def apply_and_wait(self, preview):
        request = {"action": "apply", "run_id": preview["run_id"], "feedback_id": preview["id"]}
        status, result = self.request("/api/req/suggestions", request)
        self.assertEqual(status, 202, result)
        return self.wait_for_feedback(preview)

    def wait_for_feedback(self, preview):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            _, data = self.request("/api/req/suggestions?" + urlencode({"run_id": preview["run_id"]}))
            record = next(row for row in data["suggestions"] if row["id"] == preview["id"])
            if record["status"] != "running":
                return record
            sleep(0.03)
        self.fail("suggestion did not finish")

    def test_spec_suggestion_reuses_prior_stages_and_preserves_frozen_scope(self):
        original = self.source.out_dir
        module = self.source.spec.modules[0]
        preview = self.submit({"artifact": "spec", "field": "name", "id": module["id"]}, "设备登记入口")
        self.assertEqual(preview["impact"]["stage"], "spec")
        self.assertIn(module["id"], preview["impact"]["modules"])
        result = self.apply_and_wait(preview)
        self.assertEqual(result["status"], "passed", result)
        revised = self.base / result["result_run_id"]
        for name in ("snapshot.json", "review.json", "race.json", "drafts/DRAFT-A.json", "prd.md"):
            self.assertEqual((original / name).read_bytes(), (revised / name).read_bytes(), name)
        spec = read_json(revised / "spec.json")
        self.assertEqual(spec["version"], self.source.spec.version + 1)
        self.assertEqual(spec["modules"][0]["name"], preview["text"])
        self.assertEqual(spec["modules"][1:], self.source.spec.modules[1:])
        self.assertEqual(spec["acceptance"], self.source.spec.acceptance)
        self.assertEqual(spec["review"]["spec_ref"]["hash"], spec["hash"])
        original_version = f"spec.v{self.source.spec.version}.json"
        self.assertEqual((revised / original_version).read_bytes(), (original / "spec.json").read_bytes())

    def test_requirement_suggestion_publishes_new_baseline_and_preserves_clarification(self):
        original = self.source.out_dir
        before = read_json(original / "baseline.json")
        req = before["requirements"][0]
        text = req["text"] + "，在本机界面显示登记结果。"
        preview = self.submit({"artifact": "snapshot", "field": "text", "id": req["id"]}, text)
        self.assertEqual(preview["impact"]["stage"], "baseline")
        self.assertIn("divergence", preview["impact"]["reuse"])
        result = self.apply_and_wait(preview)
        self.assertEqual(result["status"], "passed", result)
        self.assertIn("gate", result["live_progress"]["completed_substages"])
        status, detail = self.request("/api/run?" + urlencode({"id": result["result_run_id"]}))
        self.assertEqual(status, 200, detail)
        self.assertEqual(detail["flow"]["feedback"]["id"], preview["id"])
        self.assertEqual(detail["spec"]["version"], result["result"]["version"])
        revised = self.base / result["result_run_id"]
        baseline = read_json(revised / "baseline.json")
        snap = read_json(revised / "snapshot.json")
        self.assertEqual(baseline["requirements"][0]["text"], text)
        self.assertEqual(baseline["version"], before["version"] + 1)
        self.assertTrue(baseline["gate"]["passed"])
        self.assertEqual(snap["publication"]["baseline_hash"], baseline["hash"])
        self.assertEqual(snap["parent_version"], self.source.snapshot.version)
        self.assertEqual(read_json(revised / "spec.json")["snapshot_ref"]["hash"], snap["hash"])
        old_board = read_json(next(original.glob("discussion/*/blackboard.json")))
        new_board = read_json(next(revised.glob("discussion/*/blackboard.json")))
        self.assertEqual(old_board["claims"], new_board["claims"])
        self.assertEqual(read_json(original / "baseline.json"), before)

    def test_spec_suggestion_that_conflicts_with_constraint_cannot_pass_gate(self):
        module = self.source.spec.modules[0]
        preview = self.submit({"artifact": "spec", "field": "responsibility", "id": module["id"]},
                              "使用云服务保存设备数据")
        result = self.apply_and_wait(preview)
        self.assertEqual(result["status"], "blocked", result)
        revised = self.base / result["result_run_id"]
        report = read_json(revised / "audit.json")
        self.assertFalse(report["passed"])
        self.assertTrue(any(row.get("evidence", {}).get("target_ref") == module["id"]
                            for row in report["issues"]))
        self.assertEqual(read_json(self.source.out_dir / "spec.json")["status"], self.source.spec.status)

    def test_revised_run_lists_its_applied_suggestions_across_versions(self):
        req = self.source.snapshot.requirements[0]
        first = self.submit({"artifact": "snapshot", "field": "text", "id": req["id"]},
                            req["text"] + "，在本机界面显示登记结果。")
        self.submit({"artifact": "spec", "field": "name", "id": self.source.spec.modules[0]["id"]},
                    "另一个入口名称")
        v2 = self.apply_and_wait(first)
        self.assertEqual(v2["status"], "passed", v2)
        current_spec = read_json(self.base / v2["result_run_id"] / "spec.json")
        second = self.submit({"artifact": "spec", "field": "name", "id": current_spec["modules"][0]["id"]},
                             "设备登记入口", run_id=v2["result_run_id"],
                             expected={key: v2["result"][key] for key in ("version", "hash")})
        v3 = self.apply_and_wait(second)
        self.assertEqual(v3["status"], "passed", v3)

        status, body = self.request("/api/req/suggestions?" + urlencode({"run_id": v3["result_run_id"]}))
        self.assertEqual(status, 200, body)
        history = {row["id"]: row for row in body["suggestions"]}
        self.assertEqual(set(history), {first["id"], second["id"]})
        self.assertEqual(history[first["id"]]["discussion"], v2["discussion"])
        self.assertEqual(history[second["id"]]["result"]["version"], v3["result"]["version"])

    def test_acceptance_suggestion_keeps_the_original_acceptance_number(self):
        req = read_json(self.source.out_dir / "baseline.json")["requirements"][0]
        accept_id = req["acceptance_ids"][0]
        text = req["acceptance"][0] + "。核对时记录实际页面显示的结果。"
        preview = self.submit({"artifact": "snapshot", "field": "acceptance", "id": req["id"],
                              "acceptance_id": accept_id}, text)
        result = self.apply_and_wait(preview)
        self.assertEqual(result["status"], "passed", result)
        root = self.base / result["result_run_id"]
        revised = read_json(root / "baseline.json")["requirements"][0]
        self.assertEqual(revised["acceptance_ids"], req["acceptance_ids"])
        self.assertEqual(revised["acceptance"][0], text)
        spec = read_json(root / "spec.json")
        acceptance = next(row for row in spec["acceptance"] if row["id"] == accept_id)
        self.assertEqual(acceptance["raw"], text)

    def test_confirming_a_stale_analysis_does_not_create_a_branch(self):
        module = self.source.spec.modules[0]
        preview = self.submit({"artifact": "spec", "field": "name", "id": module["id"]}, "设备登记入口")
        save_spec(replace(self.source.spec, version=self.source.spec.version + 1), self.source.out_dir)
        status, result = self.request("/api/req/suggestions", {"run_id": self.source.run_id,
            "action": "apply", "feedback_id": preview["id"]})
        self.assertEqual(status, 409, result)
        self.assertIn("STALE_VERSION", json.dumps(result))
        self.assertFalse((self.base / preview["result_run_id"]).exists())

    def test_acceptance_suggestion_stops_before_rewriting_other_business_rules(self):
        req = read_json(self.source.out_dir / "baseline.json")["requirements"][0]
        requirement_id, acceptance_id = req["id"], req["acceptance_ids"][0]
        target = {"artifact": "snapshot", "field": "acceptance", "id": requirement_id,
                  "acceptance_id": acceptance_id}
        preview = self.submit(target, req["acceptance"][0] + "。记下页面中实际保存的结果。")

        class CrossScopeReviewAgent(MockAgent):
            repairs = 0

            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    self.repairs += 1
                if stage == "critique" and context.get("human_feedback_scope") and role.id == "tech":
                    return {"issues": [{
                        "requirement_id": requirement_id, "field": "rules", "kind": "defect",
                        "target_refs": [f"{requirement_id}.rules"], "requirement_refs": [requirement_id],
                        "text": "登记规则缺少重复编号处理", "counterexample": "连续两次登记同一编号",
                        "consequence": "记录重复时行为不唯一", "suggestion": "确定重复编号的处理",
                        "severity": "blocking", "blocking": True,
                    }]}
                return super().respond(stage, role, context)

        agent = CrossScopeReviewAgent()
        with patch.object(self.handler, "_feedback_agent", return_value=agent):
            result = self.apply_and_wait(preview)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("所选验收项之外", result["error"])
        self.assertEqual(agent.repairs, 0)
        self.assertFalse((self.base / preview["result_run_id"]).exists())

    def test_feedback_discussion_keeps_live_verifier_and_actual_rejection(self):
        req = self.source.snapshot.requirements[0]
        replacement = req["text"] + "，完成后在列表中高亮新增设备。"
        preview = self.submit({"artifact": "snapshot", "field": "text", "id": req["id"]}, replacement)
        ready, release = Event(), Event()

        class Verifier(MockAgent):
            verified_case = None
            repairs = 0

            def respond(self, stage, role, context):
                if stage == "revise_draft":
                    self.repairs += 1
                if stage == "verify_fix" and context.get("human_feedback_scope"):
                    self.verified_case = context
                    ready.set()
                    if not release.wait(5):
                        raise RuntimeError("test did not release verifier")
                    raw = super().respond(stage, role, context)
                    raw["checks"][0].update(verified=False, note="高亮行为与当前展示规则不一致")
                    return raw
                return super().respond(stage, role, context)

        agent = Verifier()
        endpoint = "/api/req/suggestions"
        query = endpoint + "?" + urlencode({"run_id": self.source.run_id})
        with patch.object(self.handler, "_feedback_agent", return_value=agent):
            status, response = self.request(endpoint, {"action": "apply", "run_id": self.source.run_id,
                                                       "feedback_id": preview["id"]})
            self.assertEqual(status, 202, response)
            try:
                self.assertTrue(ready.wait(5))
                _, current = self.request(query)
                running = current["suggestions"][0]
                self.assertEqual(running["status"], "running")
                self.assertIn("ba", running["live_progress"]["active_roles"])
                self.assertTrue(running["discussion"]["issues"])
                self.assertFalse(running["discussion"]["reviews"])
                self.assertEqual(agent.verified_case["human_feedback_scope"]["after"], replacement)
                self.assertNotEqual(agent.verified_case["cases"][0]["issue"]["text"], preview["reason"])
            finally:
                release.set()
            result = self.wait_for_feedback(preview)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("建议未通过独立复核", result["error"])
        self.assertEqual(result["live_progress"]["active_roles"], [])
        self.assertIn("高亮行为与当前展示规则不一致",
                      [row.get("verification_note") for row in result["discussion"]["issues"]])
        self.assertEqual(agent.repairs, 0)
        self.assertFalse((self.base / preview["result_run_id"]).exists())
        record = self.base / ".req_feedback" / self.source.run_id / preview["id"] / "suggestion.json"
        result.pop("discussion")
        write_json(record, result)
        _, history = self.request(query)
        self.assertIn("高亮行为与当前展示规则不一致", [row.get("verification_note")
                      for row in history["suggestions"][0]["discussion"]["issues"]])

    def test_feedback_work_dir_stays_within_windows_path_limit(self):
        need = max(0, 100 - len(str(self.base)))
        base = self.base / ("p" * need) if need else self.base
        store = FeedbackStore(ReqCheckpointStore(base))
        result_id = f"{'req_' + 'a' * 32}-fb-{'b' * 16}"
        target, work = store._work_dir(result_id)
        segment = "20261221-035607-" + "完整网页端教务管理系统" * 2
        longest = work / "discussion" / segment / "initial_draft_attempts.json"
        legacy = (base / ".req_feedback" / result_id.split("-fb-")[0]
                  / ("FB-" + "c" * 16) / ("d" * 32) / result_id
                  / "discussion" / segment / "initial_draft_attempts.json")
        self.assertGreater(len(str(legacy)), 260)
        self.assertLessEqual(len(str(longest)), 259)
        self.assertEqual(work.name, result_id)
        self.assertEqual(target.name, result_id)
