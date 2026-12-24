"""正式恢复入口闭环回归：r4 夹具 + /api/job/resume_run + 可记录测试 agent。"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from ideaflow import server as server_module
from ideaflow.drafts import Draft
from ideaflow.features import features_fingerprint, inherit_features_for_derived_snapshot
from ideaflow.race import GroupState, Race
from ideaflow.reviews import review_all
from ideaflow.server import make_server
from ideaflow.snapshot import Snapshot
from ideaflow.spec import Spec, load_spec, save_spec
from ideaflow.spec_doc import verify_export
from ideaflow.storage import read_json, write_json, write_text

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "r4_replay"
IDEA = "做一个本地运行的完整网页端教务管理系统"


class RecordingResumeAgent:
    """只响应恢复链需要的阶段；任何额外模型调用都会暴露在 stages 里。"""

    name = "recording-resume"

    def __init__(self, *, review_verdict: str = "consistent") -> None:
        self.stages: list[str] = []
        self.normalize_contexts: list[dict] = []
        self.repair_contexts: list[dict] = []
        self.critique_contexts: list[dict] = []
        self.review_verdict = review_verdict

    def bind_run(self, path) -> None:
        self.run_dir = Path(path)

    def respond(self, stage: str, role, context: dict) -> dict:
        self.stages.append(stage)
        if stage == "acceptance_normalize":
            self.normalize_contexts.append(deepcopy(context))
            rows = []
            for item in context.get("items") or []:
                raw = str(item["raw"])
                segments = [part.strip() for part in raw.split("→") if part.strip()]
                preconditions, action, expected = "", "", ""
                if len(segments) >= 3:
                    preconditions, action, expected = (segments[0], segments[1],
                                                       " → ".join(segments[2:]))
                elif len(segments) == 2:
                    if segments[0].startswith("前提："):
                        head = segments[0][len("前提："):].strip()
                        if "访问名单页面或接口" in head:
                            preconditions = head.replace("访问名单页面或接口", "").strip("、， ")
                            action = "访问名单页面或接口"
                        else:
                            action = head
                        expected = segments[1]
                    else:
                        action, expected = segments
                else:
                    raise AssertionError(f"测试夹具出现不可拆分原文：{raw}")
                rows.append({
                    "acceptance_id": item["acceptance_id"], "raw": raw,
                    "preconditions": preconditions, "action": action,
                    "expected": expected,
                    "steps": [part for part in (preconditions, action, expected) if part],
                })
            return {"items": rows}
        if stage == "acceptance_review":
            consistent = self.review_verdict == "consistent"
            return {"items": [{
                "acceptance_id": item["acceptance_id"],
                "verdict": "consistent" if consistent else "inconsistent",
                "reason": "前提、动作、预期与原文步骤一致" if consistent else "动作与原文字面不一致",
            } for item in context.get("items") or []]}
        if stage == "draft" and str(context.get("draft_task") or "") == "design_repair":
            repair = deepcopy(context["design_repair"])
            self.repair_contexts.append(repair)
            design = repair["previous_design"]
            for task in repair.get("tasks") or []:
                issue = str(task.get("issue") or "")
                if task.get("type") == "SHARED_RESOURCE_INTERFACE_INVALID" or "共享资源" in issue:
                    for resource in design.get("shared_resources") or []:
                        owner_key = str(resource.get("owner_module") or "")
                        owner = next((m for m in design.get("modules") or []
                                      if m.get("module_key") == owner_key
                                      or m.get("name") == owner_key), None)
                        if owner is None:
                            continue
                        names = [str(i.get("name")) for i in owner.get("interfaces") or []
                                 if i.get("name")]
                        if names:
                            resource["access_interface"] = " / ".join(f"{name}()" for name in names)
                            source = resource.get("contract") or resource.get("contract_definition")
                            if isinstance(source, dict) and source:
                                resource["contract_definition"] = deepcopy(source)
                if task.get("type") == "REQUIREMENT_DETAIL_UNBOUND":
                    for target in task.get("target_modules") or []:
                        module = next((m for m in design.get("modules") or []
                                       if m.get("module_key") == target.get("module_key")), None)
                        if module is None:
                            continue
                        for interface in module.get("interfaces") or []:
                            if interface.get("name") in {"get_class_students", "save_grade",
                                                         "get_student_grades"}:
                                returns = interface.setdefault("returns", {})
                                description = str(returns.get("description") or "")
                                returns["description"] = (
                                    description + "；stats.score_bands 为分数段分布："
                                    "[0,60)、[60,70)、[70,80)、[80,90)、[90,100] 各区间人数，"
                                    "每个有效成绩只进入一个区间，未录成绩和空班级返回空 bands，"
                                    "退课或改分后按现存记录重算")
            return {"design": design}
        if stage == "critique" and str(context.get("review_task") or "") == "constraint_candidates":
            self.critique_contexts.append(deepcopy(context))
            checks = []
            for candidate in context.get("constraint_candidates") or []:
                checks.append({
                    "candidate_id": candidate["id"], "verdict": "consistent",
                    "evidence": "设计决策保留原约束边界，未引入被禁止依赖或功能",
                    "suggested_target": candidate.get("suggested_target")
                    or candidate.get("target_ref") or candidate["id"],
                })
            return {"constraint_checks": checks}
        raise AssertionError(f"恢复链出现非必要模型阶段：{stage}")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_finished_r4_run(base: Path, name: str = "r4") -> Path:
    target = base / name
    target.mkdir(parents=True)
    for source in ("snapshot.json", "features.json"):
        shutil.copy2(FIXTURE / source, target / source)
    shutil.copytree(FIXTURE / "drafts", target / "drafts")
    snapshot = read_json(target / "snapshot.json")
    features = read_json(target / "features.json")
    fingerprint = features_fingerprint(features)
    publication = snapshot.get("publication") or {}
    features_state = {
        "stage": "features", "run_id": name, "status": "validated", "attempt": 1,
        "source": {"snapshot_id": snapshot["snapshot_id"],
                   "snapshot_version": snapshot["version"],
                   "snapshot_hash": snapshot["hash"],
                   "baseline_id": publication.get("baseline_id"),
                   "baseline_version": publication.get("baseline_version"),
                   "baseline_hash": publication.get("baseline_hash")},
        "features_hash": fingerprint,
    }
    write_json(target / "features_state.json", features_state)
    drafts = {group: Draft.from_json(read_json(target / "drafts" / f"DRAFT-{group}.json"))
              for group in ("A", "B")}
    race = Race(
        snapshot_id=snapshot["snapshot_id"], snapshot_version=snapshot["version"],
        snapshot_hash=snapshot["hash"],
        groups={group: GroupState(group=group, state="done", attempts=1,
                                  draft_hash=draft.hash)
                for group, draft in drafts.items()},
        features_fingerprint=fingerprint,
        protocol_version=drafts["A"].protocol_version,
    )
    write_json(target / "race.json", race.to_json())
    old_snapshot = Snapshot.from_json(snapshot)
    write_json(target / "review.json", review_all(old_snapshot, drafts))
    old_spec = Spec(
        spec_id="SPEC-001", version=1, status="confirmed",
        snapshot_id=snapshot["snapshot_id"], snapshot_version=snapshot["version"],
        snapshot_hash=snapshot["hash"], architecture="分层模块化",
        base_draft="DRAFT-B", decisions=[], modules=[], mapping=[], acceptance=[],
        non_goals=[], open_items=[], not_adopted=[],
        effort={"commit_days": 1.0}, review_ref={"status": "approved"},
        review={"status": "approved", "snapshot_ref": {
            "snapshot_id": snapshot["snapshot_id"], "version": snapshot["version"],
            "hash": snapshot["hash"]}},
    )
    save_spec(old_spec, target)
    baseline = {
        "baseline_id": publication.get("baseline_id"), "version": snapshot["version"],
        "hash": publication.get("baseline_hash"), "status": "published",
        "gate": publication.get("gate") or {"passed": True}, "idea": IDEA,
        "reviews": [],
    }
    write_json(target / "baseline.json", baseline)
    write_json(target / "flow.json", {
        "run_id": name, "flow": "spec", "status": "confirmed",
        "stop_reason": "", "stop_status": "", "failure_class": "",
        "failed_stage": "", "valid_upstream": ["discussion", "snapshot", "features",
                                               "drafts", "review"],
        "design_repair_tasks": [], "spec": {"id": old_spec.spec_id, "version": 1,
                                            "hash": old_spec.hash},
        "created_at": "2026-12-23T22:53:40+08:00",
    })
    discussion = target / "discussion" / "20261223-141030-讨论"
    write_json(discussion / "run.json", {"gate": {"passed": True}, "stop_reason": ""})
    write_json(discussion / "blackboard.json", {
        "idea": IDEA, "constraints": [], "baseline": baseline,
        "claims": [], "options": [], "open_questions": [], "reviews": [],
    })
    _write_text(discussion / "proposal.md", "# 讨论纪要\n")
    _write_text(target / "proposal.md", "# 讨论纪要\n")
    return target


class ResumeRecoveryApiTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.target = build_finished_r4_run(self.base)
        self.agent = RecordingResumeAgent()
        self.server = make_server("127.0.0.1", 0, self.base, quiet=True)
        self.store = self.server.job_store
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(self.stop)
        self.patch = patch.object(server_module, "LLMAgent",
                                  side_effect=lambda **kwargs: self.agent)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for job in list(self.store._jobs.values()):
            if job._worker is not None and job._worker.is_alive():
                job.cancel()
                job._worker.join(5)

    def request(self, path: str, status: int = 200, **data) -> dict:
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        try:
            if "?" in path:
                connection.request("GET", path)
            else:
                data.setdefault("run_id", self.target.name)
                connection.request("POST", path, json.dumps(data),
                                   {"Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, status, result)
            return result
        finally:
            connection.close()

    def wait(self, job_id: str, state: str = "done") -> dict:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = self.request(f"/api/job?id={job_id}", 200)["job"]
            if job["state"] in (state, "done", "error", "cancelled"):
                self.assertEqual(job["state"], state, job.get("error"))
                if state == "done":
                    self.store.get(job_id)._worker.join(5)
                return job
            time.sleep(.02)
        self.fail(f"job {job_id} 未到 {state}")

    def repair_body(self) -> dict:
        return {
            "repair": {"tasks": ["acceptance_normalize", "shared_interface", "score_bands"]},
            "backend": "api", "live": True,
            "llm": {"api_key": "test", "model": "test-model"},
        }

    def test_resume_run_repairs_r4_from_production_entry(self) -> None:
        original_snapshot = (self.target / "snapshot.json").read_text(encoding="utf-8")
        original_spec = (self.target / "spec.json").read_text(encoding="utf-8")
        original_review = read_json(self.target / "review.json")
        response = self.request("/api/job/resume_run", 202, **self.repair_body())
        self.assertTrue(response["resumed"])
        self.assertTrue(response.get("new_attempt"))
        self.assertEqual(response["parent_run_id"], self.target.name)
        attempt = self.base / response["run_id"]
        self.assertNotEqual(attempt, self.target)
        self.wait(response["job_id"])

        self.assertEqual(self.agent.stages[0], "acceptance_normalize")
        self.assertEqual(self.agent.stages[1], "acceptance_review")
        self.assertNotIn("clarify", self.agent.stages)
        self.assertNotIn("diverge", self.agent.stages)
        self.assertNotIn("features", self.agent.stages)
        self.assertEqual(self.agent.stages.count("acceptance_normalize"), 1)
        self.assertEqual(self.agent.stages.count("acceptance_review"), 1)
        self.assertTrue(all(stage in {"acceptance_normalize", "acceptance_review",
                                      "draft", "critique"} for stage in self.agent.stages))
        self.assertEqual(len(self.agent.normalize_contexts), 1)
        pending = self.agent.normalize_contexts[0]["items"]
        self.assertEqual(len(pending), 8)
        self.assertTrue({row["acceptance_id"] for row in pending}.issuperset({
            "ACC-R-03-01", "ACC-R-04-01", "ACC-R-08-06"}))
        # 设计修复只针对已有草案的缺口；语义复核只针对约束候选。
        self.assertEqual(len(self.agent.repair_contexts), 2)
        self.assertTrue(all(task.get("type") != "DRAFT_DESIGN_MISSING"
                            for repair in self.agent.repair_contexts
                            for task in repair.get("tasks") or []))
        self.assertTrue(self.agent.critique_contexts)
        self.assertTrue(all(context.get("review_task") == "constraint_candidates"
                            for context in self.agent.critique_contexts))

        new_snapshot = Snapshot.from_json(read_json(attempt / "snapshot.json"))
        old_snapshot = Snapshot.from_json(json.loads(original_snapshot))
        self.assertGreater(new_snapshot.version, old_snapshot.version)
        self.assertTrue(new_snapshot.inherits_from(old_snapshot))
        self.assertEqual(new_snapshot.status, "confirmed")
        self.assertEqual(new_snapshot.parent_version, old_snapshot.version)
        normalization_history = next(
            row for row in new_snapshot.history
            if row.get("derivation") == "acceptance_normalization")
        self.assertEqual(len(normalization_history["review"]), 8)
        self.assertTrue(all(row["verdict"] == "consistent"
                            for row in normalization_history["review"]))
        # 原文、ACC 编号与 40 条验收完整保留
        old_pairs = [(item["id"], item["type"], tuple(item.get("acceptance") or []),
                      tuple(item.get("acceptance_ids") or [])
                      if item["type"] == "requirement" else ())
                     for item in old_snapshot.items]
        new_pairs = [(item["id"], item["type"], tuple(item.get("acceptance") or []),
                      tuple(item.get("acceptance_ids") or [])
                      if item["type"] == "requirement" else ())
                     for item in new_snapshot.items]
        self.assertEqual(old_pairs, new_pairs)
        self.assertEqual(len(new_snapshot.requirements), 10)
        self.assertEqual(sum(len(item.get("acceptance") or [])
                             for item in new_snapshot.requirements), 40)
        statuses = [sem["parse_status"] for item in new_snapshot.items
                    for sem in item.get("acceptance_semantics") or []]
        self.assertNotIn("needs_normalization", statuses)
        self.assertEqual(normalization_history["acceptance_protocol_version"], 3)
        self.assertEqual(normalization_history["source_protocol_version"], 2)
        self.assertEqual(normalization_history["parent_hash"], old_snapshot.hash)

        # features 与草案按派生版本继承，不重新调用模型
        features = read_json(attempt / "features.json")
        self.assertEqual(features["snapshot_ref"]["version"], new_snapshot.version)
        self.assertEqual(features["derived_from"]["model_called"], False)
        self.assertEqual(features_fingerprint(features),
                         read_json(attempt / "features_state.json")["features_hash"])
        self.assertTrue((attempt / "features.v5.json").is_file())
        for group in ("A", "B"):
            inherited = read_json(attempt / "drafts" / f"DRAFT-{group}.json")
            self.assertEqual(inherited["snapshot_ref"]["version"], new_snapshot.version)
            self.assertEqual(inherited["derived_from"]["model_called"], False)
            self.assertTrue((attempt / "drafts" / f"DRAFT-{group}.v5.json").is_file())
        # 旧评审/旧规格未沿用，规格版本已递增并重新生成
        new_review = read_json(attempt / "review.json")
        self.assertEqual(new_review["snapshot_ref"]["version"], new_snapshot.version)
        self.assertNotEqual(new_review, original_review)
        new_spec = load_spec(attempt)
        self.assertEqual(new_spec.version, 2)
        self.assertEqual(new_spec.status, "confirmed")
        self.assertEqual(new_spec.snapshot_version, new_snapshot.version)
        self.assertEqual(read_json(attempt / "spec.v1.json")["snapshot_ref"]["version"], 5)
        self.assertNotEqual(read_json(attempt / "spec.v1.json"),
                            new_spec.to_json())
        self.assertTrue((attempt / "spec.v2.json").is_file())
        self.assertTrue(verify_export(attempt, new_spec.version)["ok"])
        handoff = read_json(attempt / "handoff.global.json")
        self.assertEqual(handoff["source"]["snapshot_version"], new_snapshot.version)
        resources = [row for row in handoff.get("shared_resources") or []
                     if row.get("id") == "sqlite_db"]
        self.assertTrue(resources)
        self.assertTrue(resources[0].get("contract_definition"))
        module_handoff = read_json(attempt / "handoff.modules.json")
        module_resources = [resource for module in module_handoff.get("modules") or []
                            for resource in module.get("shared_resources") or []
                            if resource.get("id") == "sqlite_db"]
        self.assertTrue(module_resources)
        self.assertTrue(all(resource.get("contract_definition")
                            for resource in module_resources))
        # 原运行目录完全保留，attempt 记录父来源
        self.assertEqual((self.target / "snapshot.json").read_text(encoding="utf-8"),
                         original_snapshot)
        self.assertEqual((self.target / "spec.json").read_text(encoding="utf-8"), original_spec)
        attempt_meta = read_json(attempt / "attempt.json")
        self.assertEqual(attempt_meta["parent_run_id"], self.target.name)
        self.assertEqual(attempt_meta["source_snapshot_ref"]["hash"], old_snapshot.hash)

        # 重复恢复不重复归一化：普通幂等与同请求幂等
        stages_before = list(self.agent.stages)
        repeated = self.request("/api/job/resume_run", 200, **self.repair_body())
        self.assertTrue(repeated["already_done"])
        self.assertEqual(repeated["run_id"], attempt.name)
        self.assertEqual(self.agent.stages, stages_before)
        plain = self.request("/api/job/resume_run", 200)
        self.assertTrue(plain["already_done"])
        self.assertEqual(plain["run_id"], self.target.name)
        self.assertEqual(self.agent.stages, stages_before)

    def test_normalization_review_failure_does_not_write_new_version(self) -> None:
        failing = RecordingResumeAgent(review_verdict="inconsistent")
        with patch.object(server_module, "LLMAgent",
                          side_effect=lambda **kwargs: failing):
            response = self.request("/api/job/resume_run", 202, **self.repair_body())
            job = self.wait(response["job_id"], state="error")
        self.assertEqual(job["error"]["code"], "ACCEPTANCE_REVIEW_FAILED")
        self.assertEqual(read_json(self.target / "snapshot.json")["version"], 5)
        self.assertFalse((self.base / response["run_id"] / "snapshot.v6.json").exists())
        self.assertFalse((self.base / response["run_id"] / "snapshot.v7.json").exists())


class ControlledInheritanceGuardTest(unittest.TestCase):
    def test_business_or_delivery_change_blocks_inheritance(self) -> None:
        snapshot = Snapshot.from_json(read_json(FIXTURE / "snapshot.json"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copy2(FIXTURE / "features.json", root / "features.json")
            features = read_json(root / "features.json")
            write_json(root / "features_state.json", {
                "stage": "features", "status": "validated",
                "source": {"snapshot_id": snapshot.snapshot_id,
                           "snapshot_version": snapshot.version,
                           "snapshot_hash": snapshot.hash},
                "features_hash": features_fingerprint(features),
            })
            derived = snapshot.migrate_acceptance()
            self.assertTrue(derived.inherits_from(snapshot))
            self.assertIsNotNone(inherit_features_for_derived_snapshot(
                root, snapshot, derived, None))

            changed_text = snapshot.migrate_acceptance()
            changed_text.items[0]["text"] = "被改写的业务正文"
            changed_text.items[1]["text"] = "被改写的约束正文"
            self.assertFalse(changed_text.inherits_from(snapshot))
            self.assertIsNone(inherit_features_for_derived_snapshot(
                root, snapshot, changed_text, None))

            changed_delivery = snapshot.migrate_acceptance()
            product = deepcopy(changed_delivery.product or {})
            contract = deepcopy(product.get("delivery_contract") or {})
            contract["delivery"] = "改为单文件静态页面"
            product["delivery_contract"] = contract
            changed_delivery.product = product
            self.assertFalse(changed_delivery.inherits_from(snapshot))
            self.assertIsNone(inherit_features_for_derived_snapshot(
                root, snapshot, changed_delivery, None))


if __name__ == "__main__":
    unittest.main()
