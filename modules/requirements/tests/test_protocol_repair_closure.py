"""协议与恢复闭环回归：设计补齐、验收对照、复用绑定、导出正文与状态分类。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.acceptance import parse_acceptance
from ideaflow.audit import audit_spec
from ideaflow.contracts import ContractError
from ideaflow.drafts import (DESIGN_PROTOCOL_VERSION, build_draft, run_groups)
from ideaflow.features import (features_fingerprint, load_existing_features,
                               normalize_features, synthesize)
from ideaflow.race import (Race, load_race, race_binding_problems, retry_failed,
                           run_race, save_race)
from ideaflow.reviews import review_all, reviews_binding_problems
from ideaflow.revisions import upstream_compliance_problems
from ideaflow.snapshot import Snapshot, build, load, save
from ideaflow.spec import build_spec, spec_binding_problems
from ideaflow.spec_doc import export_spec, verify_export
from ideaflow.specflow import audit_stop_status, classify_stop
from tests.test_closed_loop_baseline import baseline, requirement


def _design(requirement_ids):
    return {
        "source": "test_agent",
        "modules": [{
            "module_key": "core",
            "name": "核心模块",
            "responsibility": "实现快照中的全部业务操作",
            "requirement_ids": list(requirement_ids),
            "interfaces": [{
                "name": "apply",
                "operation": "执行核心业务操作",
                "caller": "用户入口",
                "parameters": [{"name": "payload", "type": "str", "description": "用户输入"}],
                "returns": {"type": "str", "description": "执行结果"},
                "errors": [{"condition": "输入非法", "message": "返回明确错误提示"}],
                "requirement_ids": list(requirement_ids),
            }],
            "write_paths": ["main.py"],
        }],
        "deliverables": {
            "entry": "main.py",
            "required": [{"category": "用户启动入口", "kind": "entry", "path": "main.py"}],
        },
        "shared_resources": [],
        "design_gaps": [],
    }


def _snapshot(acceptance=None, *, idea="做一个加法计算器"):
    req = requirement(acceptance=acceptance or ["输入：1+2 → 预期：输出 3"])
    b = baseline(idea=idea, requirements=[req])
    b.publish()
    return b, b.to_snapshot(idea).confirm("测试负责人")


class DraftDesignProtocolTest(unittest.TestCase):
    def test_drafts_without_design_are_ineligible_and_return_repair_tasks(self):
        b, snapshot = _snapshot()
        drafts = run_groups(snapshot)
        for draft in drafts.values():
            draft.design = {}
        reviews = review_all(snapshot, drafts)
        self.assertFalse(reviews["verdict"]["eligible"])
        self.assertIsNone(reviews["verdict"]["base_draft"])
        self.assertEqual(reviews["verdict"]["ineligible_drafts"], ["DRAFT-A", "DRAFT-B"])
        self.assertTrue(reviews["verdict"]["design_repair_tasks"])
        self.assertEqual({task["draft_id"] for task in reviews["design_repair_tasks"]},
                         {"DRAFT-A", "DRAFT-B"})
        self.assertTrue(all(not row["eligible"] for row in reviews["drafts"].values()))

    def test_missing_design_is_repaired_without_changing_decisions_or_estimate(self):
        b, snapshot = _snapshot()
        requirements = [row["id"] for row in snapshot.requirements]
        calls = []

        class RepairAgent:
            name = "repair-agent"

            def respond(self, stage, role, context):
                calls.append((stage, context.get("draft_task")))
                if context.get("draft_task") == "design_repair":
                    return {"design": _design(requirements),
                            "decisions": [{"requirement_ids": requirements,
                                           "choice": "被模型擅自改写的决定"}]}
                return {
                    "decisions": [{
                        "requirement_ids": [row], "choice": "保留原决定",
                        "reason": "最小实现", "cost_days": 2.0,
                        "satisfies": "full", "risk": "低",
                    } for row in requirements],
                    "claims": [{"text": "保留主张", "requirement_ids": requirements[:1],
                                "evidence": "rule"}],
                    "assumptions": [{"text": "假设", "verify_by": "验证"}],
                    "risks": ["风险"],
                }

        draft = build_draft(snapshot, "A", agent=RepairAgent())
        self.assertEqual(calls, [("draft", None), ("draft", "design_repair")])
        self.assertEqual(draft.decisions[0]["choice"], "保留原决定")
        self.assertTrue(draft.design["modules"])
        self.assertEqual(draft.protocol_version, DESIGN_PROTOCOL_VERSION)

        class BrokenAgent(RepairAgent):
            def respond(self, stage, role, context):
                if context.get("draft_task") == "design_repair":
                    return {"note": "没有 design"}
                return super().respond(stage, role, context)

        with self.assertRaises(ContractError) as caught:
            build_draft(snapshot, "A", agent=BrokenAgent())
        self.assertEqual(caught.exception.code, "DRAFT_DESIGN_INCOMPLETE")
        detail = caught.exception.detail or {}
        self.assertEqual(detail.get("stage"), "design_pending")
        self.assertTrue(detail.get("design_repair_tasks"))
        self.assertTrue(detail.get("preserved", {}).get("decisions"))


class AcceptanceProtocolTest(unittest.TestCase):
    def test_labeled_acceptance_enters_spec_with_precondition_action_and_expected(self):
        text = "前提：已登录；操作：点击保存；预期：显示保存成功"
        b, snapshot = _snapshot([text])
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        row = spec.acceptance[0]
        self.assertEqual(row["parse_status"], "structured")
        self.assertIn("已登录", row["preconditions"])
        self.assertEqual(row["action"], "点击保存")
        self.assertEqual(row["expected"], "显示保存成功")
        self.assertEqual(row["raw"], text)
        audit = audit_spec(spec, snapshot)
        self.assertFalse([item for item in audit["issues"]
                          if item["type"].startswith("ACCEPTANCE")])

    def test_self_comparison_and_multi_acceptance_compare_by_stable_id(self):
        acceptances = [
            "前提：已登录；操作：点击保存；预期：显示保存成功",
            "前提：已登录；操作：点击删除；预期：显示删除确认",
        ]
        b, snapshot = _snapshot(acceptances)
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        self.assertEqual(len(spec.acceptance), 2)
        self.assertEqual(upstream_compliance_problems(spec, snapshot, before=spec), [])

        modified = copy.deepcopy(spec)
        modified.acceptance[1]["expected"] = "直接删除且不提示"
        problems = upstream_compliance_problems(modified, snapshot, before=spec)
        changed_ids = {row["id"] for row in spec.acceptance}
        self.assertEqual(len(problems), 1)
        self.assertIn(spec.acceptance[1]["id"], problems[0])
        self.assertIn("预期", problems[0])
        self.assertFalse(any(spec.acceptance[0]["id"] in problem for problem in problems))
        self.assertEqual(changed_ids, {row["id"] for row in spec.acceptance})

        removed = copy.deepcopy(spec)
        removed.acceptance = [removed.acceptance[0]]
        deleted = upstream_compliance_problems(removed, snapshot, before=spec)
        self.assertTrue(any(spec.acceptance[1]["id"] in problem
                            and "删除" in problem for problem in deleted))

    def test_legacy_arrow_and_split_formats_share_one_parser(self):
        for text in ("输入：点击保存 → 预期：显示保存成功",
                     "点击保存 → 显示保存成功",
                     "前提：已登录；操作：点击保存；预期：显示保存成功"):
            parsed = parse_acceptance(text)
            self.assertEqual(parsed["parse_status"], "structured", text)
            self.assertTrue(parsed["action"] and parsed["expected"])


class RaceRecoveryTest(unittest.TestCase):
    def test_successful_group_saved_immediately_and_retry_only_failed_group(self):
        b, snapshot = _snapshot()
        requirements = [row["id"] for row in snapshot.requirements]
        class Agent:
            name = "race-agent"

            def __init__(self):
                self.calls = []

            def respond(self, stage, role, context):
                self.calls.append(role.id)
                items = [row["id"] for row in context["snapshot"]["items"]
                         if row.get("type") == "requirement"]
                return {
                    "decisions": [{
                        "requirement_ids": [row], "choice": f"实现{row}",
                        "reason": "最小实现", "cost_days": 2.0,
                        "satisfies": "full", "risk": "低",
                    } for row in items],
                    "claims": [{"text": "主张", "requirement_ids": requirements[:1],
                                "evidence": "rule"}],
                    "assumptions": [], "risks": [],
                    "design": _design(requirements),
                }

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            save(snapshot, root)
            agent = Agent()
            race = run_race(snapshot, fail_groups={"B": 1}, max_attempts=1,
                            agent=agent, directory=root)
            self.assertEqual(race.failed_groups, ["B"])
            self.assertEqual(agent.calls, ["group-A"])
            self.assertTrue((root / "drafts" / "DRAFT-A.json").is_file())
            self.assertTrue((root / "race.json").is_file())
            a_hash = race.groups["A"].draft_hash

            retry_agent = Agent()
            after = retry_failed(root, max_attempts=1, agent=retry_agent)
            self.assertEqual(after.groups["A"].draft_hash, a_hash)
            self.assertEqual(after.groups["A"].attempts, 1)
            self.assertEqual(after.groups["B"].state, "done")
            # 新 agent 收到的调用只针对失败组。
            self.assertEqual(retry_agent.calls, ["group-B"])
            self.assertEqual(agent.calls, ["group-A"])

    def test_retry_reloads_features_module_boundary_and_snapshot(self):
        b, snapshot = _snapshot()
        requirements = [row["id"] for row in snapshot.requirements]
        features = {"snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                                     "version": snapshot.version},
                    "features": [{
                        "id": "F-01", "name": "成绩模块", "description": "实现核心业务",
                        "requirement_refs": requirements,
                        "source_refs": requirements, "inferred": False,
                        "priority": "high", "module_key": "grade",
                        "module_name": "成绩模块",
                    }]}

        class CaptureAgent:
            name = "capture"

            def __init__(self):
                self.contexts = []

            def respond(self, stage, role, context):
                self.contexts.append(copy.deepcopy(context))
                items = [row["id"] for row in context["snapshot"]["items"]
                         if row.get("type") == "requirement"]
                return {
                    "decisions": [{
                        "requirement_ids": [row], "choice": "实现核心业务",
                        "reason": "最小实现", "cost_days": 2.0,
                        "satisfies": "full", "risk": "低",
                    } for row in items],
                    "claims": [{"text": "主张", "requirement_ids": requirements[:1],
                                "evidence": "rule"}],
                    "assumptions": [], "risks": [],
                    "design": _design(requirements),
                }

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            save(snapshot, root)
            race = run_race(snapshot, fail_groups={"B": 1}, max_attempts=1,
                            features=features, directory=root)
            save_race(race, root)
            (root / "features.json").write_text(
                json.dumps(features, ensure_ascii=False), encoding="utf-8")
            (root / "features_state.json").write_text(json.dumps({
                "stage": "features", "status": "validated",
                "features_hash": features_fingerprint(features),
                "source": {"snapshot_id": snapshot.snapshot_id,
                           "snapshot_version": snapshot.version,
                           "snapshot_hash": snapshot.hash},
            }, ensure_ascii=False), encoding="utf-8")
            agent = CaptureAgent()
            after = retry_failed(root, max_attempts=1, agent=agent)
            self.assertEqual(after.groups["B"].state, "done")
            self.assertEqual(len(agent.contexts), 1)
            context = agent.contexts[0]
            self.assertEqual(context["features"][0]["module_key"], "grade")
            self.assertEqual(context["features"][0]["module_name"], "成绩模块")
            self.assertEqual(context["snapshot"]["hash"], snapshot.hash)
            self.assertEqual(context.get("group"), "B")


class ReuseIdentityTest(unittest.TestCase):
    def test_feature_content_change_with_same_snapshot_is_not_reused(self):
        b, snapshot = _snapshot()

        class Agent:
            name = "features"

            def respond(self, stage, role, context):
                requirement_id = snapshot.requirements[0]["id"]
                return {"features": [{
                    "name": "加法计算", "description": "计算两数之和",
                    "requirement_refs": [requirement_id],
                    "source_refs": [requirement_id],
                    "inferred": False, "priority": "high",
                    "module_key": "calc", "module_name": "计算模块",
                }]}

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            synthesize("做一个加法计算器", snapshot, None, Agent(), root)
            self.assertIsNotNone(load_existing_features(root, snapshot, None))
            path = root / "features.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["features"][0]["description"] = "被改过的功能描述"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            self.assertIsNone(load_existing_features(root, snapshot, None))

    def test_review_binding_detects_same_version_draft_content_change(self):
        b, snapshot = _snapshot()
        drafts = run_groups(snapshot)
        race = Race(snapshot.snapshot_id, snapshot.version, snapshot.hash,
                    {group: race_group for group, race_group in []},
                    features_fingerprint="", protocol_version=DESIGN_PROTOCOL_VERSION)
        race.groups = {group: type("State", (), {
            "group": group, "state": "done", "attempts": 1,
            "draft_hash": draft.hash, "error": None, "duration_ms": 0,
            "started_at": None, "finished_at": None,
        })() for group, draft in drafts.items()}
        race.drafts = drafts
        reviews = review_all(snapshot, drafts)
        self.assertEqual(reviews_binding_problems(reviews, race, snapshot), [])
        drafts["A"].decisions[0]["choice"] = "同版本但内容被改"
        problems = reviews_binding_problems(reviews, race, snapshot)
        self.assertTrue(any("内容哈希已变化" in problem for problem in problems))

    def test_feature_bdec_reference_still_uses_evidence_not_requirement(self):
        b, snapshot = _snapshot()
        context = {
            "snapshot": snapshot.to_json(),
            "reference_catalog": [
                {"id": "R-01", "type": "requirement", "content": "计算两数之和",
                 "allowed_fields": ["requirement_refs"]},
                {"id": "BDEC-001", "type": "behavior_decision", "content": "显示两位小数",
                 "allowed_fields": ["evidence_refs"]},
            ],
        }
        bad = {"features": [{
            "name": "加法计算", "description": "显示结果",
            "requirement_refs": ["BDEC-001"], "inferred": False, "priority": "high",
        }]}
        with self.assertRaises(ContractError) as caught:
            normalize_features(bad, context)
        self.assertEqual(caught.exception.code, "FEATURE_REF_TYPE")
        self.assertIn("引用类型不适用", caught.exception.message)
        good = {"features": [{
            "name": "加法计算", "description": "显示结果",
            "requirement_refs": ["R-01"], "evidence_refs": ["BDEC-001"],
            "inferred": False, "priority": "high",
        }]}
        normalized = normalize_features(good, context)["features"][0]
        self.assertEqual(normalized["requirement_refs"], ["R-01"])
        self.assertEqual(normalized["evidence_refs"], ["BDEC-001"])


class SnapshotAndExportBindingTest(unittest.TestCase):
    def test_delivery_contract_change_changes_snapshot_hash_and_invalidates_downstream(self):
        b = baseline(requirements=[requirement()])
        b.publish()
        first = b.to_snapshot("做一个加法计算器").confirm("测试负责人")
        drafts = run_groups(first)
        race = run_race(first)
        spec = build_spec(first, race.drafts, review_all(first, race.drafts))
        self.assertEqual(spec_binding_problems(spec, first, drafts=race.drafts), [])

        second = copy.deepcopy(first)
        second.product["delivery_contract"]["entry"] = "changed.py"
        self.assertNotEqual(first.hash, second.hash)
        self.assertTrue(race_binding_problems(race, second))
        self.assertTrue(spec_binding_problems(spec, second, drafts=race.drafts))
        self.assertNotEqual(spec.snapshot_hash, second.hash)

    def test_legacy_snapshot_hash_is_read_only_compatible(self):
        b = baseline(requirements=[requirement()])
        b.publish()
        snapshot = b.to_snapshot("做一个加法计算器").confirm("测试负责人")
        payload = snapshot.to_json()
        legacy_payload = {**payload, "hash": None, "hash_version": 1}
        legacy_payload.pop("acceptance_protocol_version", None)
        legacy = Snapshot.from_json(legacy_payload)
        legacy_hash = legacy.hash
        loaded = Snapshot.from_json({**legacy_payload, "hash": legacy_hash})
        self.assertEqual(loaded.hash_version, 1)
        self.assertEqual(loaded.hash, legacy_hash)
        self.assertNotEqual(legacy_hash, snapshot.hash)

    def test_handoff_body_tamper_fails_even_when_source_header_unchanged(self):
        b, snapshot = _snapshot()
        drafts = run_groups(snapshot)
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            export_spec(spec, snapshot, root)
            self.assertTrue(verify_export(root, spec.version)["ok"])
            path = root / "handoff.global.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["acceptance_index"][0]["criterion"] = "被篡改的验收"
            path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            check = verify_export(root, spec.version)
            self.assertFalse(check["ok"])
            self.assertFalse(check["checks"]["handoff_body_matches"])
            self.assertTrue(check["checks"]["handoff_source_matches"])

            export_spec(spec, snapshot, root)
            module_path = root / "handoff.modules.json"
            module_doc = json.loads(module_path.read_text(encoding="utf-8"))
            module_doc["modules"][0]["module"]["interfaces"][0]["operation"] = "被篡改接口"
            module_path.write_text(json.dumps(module_doc, ensure_ascii=False), encoding="utf-8")
            check2 = verify_export(root, spec.version)
            self.assertFalse(check2["ok"])
            self.assertFalse(check2["checks"]["handoff_body_matches"])


class StopStatusTest(unittest.TestCase):
    def test_stop_states_are_distinct_and_classified(self):
        self.assertEqual(classify_stop("DRAFT_DESIGN_INCOMPLETE")["stop_status"],
                         "design_pending")
        self.assertEqual(classify_stop("GROUP_FAILED", {
            "design_repair_tasks": [{"issue": "缺少接口"}]})["stop_status"],
            "design_pending")
        self.assertEqual(classify_stop("GROUP_FAILED", {
            "failed_groups": [{"code": "CLI_AUTH_REQUIRED"}]})["stop_status"],
            "provider_error")
        self.assertEqual(classify_stop("FROZEN_ACCEPTANCE_MISSING")["stop_status"],
                         "acceptance_conversion_failed")
        self.assertEqual(classify_stop("SOURCE_BINDING_MISMATCH")["stop_status"],
                         "source_invalid")
        self.assertEqual(classify_stop("EXPORT_NOT_FOUND")["stop_status"],
                         "export_corrupt")
        self.assertEqual(classify_stop("AWAITING_CONFIRMATION")["stop_status"],
                         "awaiting_confirmation")
        self.assertEqual(audit_stop_status({"issues": [{
            "type": "INTERFACE_PLACEHOLDER", "severity": "blocking"}]}),
            "design_pending")
        self.assertEqual(audit_stop_status({"issues": [{
            "type": "ACCEPTANCE_NOT_MEASURABLE", "severity": "blocking"}]}),
            "acceptance_conversion_failed")
        self.assertEqual(audit_stop_status({"issues": [{
            "type": "COVERAGE_MISSING_DECISION", "severity": "blocking"}]}),
            "verification_failed")


if __name__ == "__main__":
    unittest.main()


class SpecFlowDesignStopTest(unittest.TestCase):
    def test_missing_design_stops_as_design_pending_and_persists_recovery(self):
        from ideaflow.agents import MockAgent
        from ideaflow.specflow import run as run_spec

        class NoDesignAgent:
            name = "no-design"

            def __init__(self):
                self.delegate = MockAgent()

            def respond(self, stage, role, context):
                if stage == "draft":
                    items = [row["id"] for row in context["snapshot"]["items"]
                             if row.get("type") == "requirement"]
                    return {
                        "decisions": [{
                            "requirement_ids": [row], "choice": "实现需求",
                            "reason": "最小实现", "cost_days": 2.0,
                            "satisfies": "full", "risk": "低",
                        } for row in items],
                        "claims": [{"text": "主张", "requirement_ids": items[:1],
                                    "evidence": "rule"}],
                        "assumptions": [], "risks": [],
                    }
                return self.delegate.respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                run_spec("做一个简单的校园二手书交易小程序",
                         out_dir=folder, agent=NoDesignAgent(), confirm="测试")
            self.assertEqual(caught.exception.code, "GROUP_FAILED")
            root = Path(folder)
            run_dir = next(root.glob("*-spec-*"))
            flow = json.loads((run_dir / "flow.json").read_text(encoding="utf-8"))
            self.assertEqual(flow["status"], "error")
            self.assertEqual(flow["stop_reason"], "design_pending")
            self.assertEqual(flow["stop_status"], "design_pending")
            self.assertEqual(flow["failed_stage"], "draft")
            self.assertTrue(flow["design_repair_tasks"])
            self.assertIn("design_repair_tasks.json", [path.name for path in run_dir.iterdir()])
            race = load_race(run_dir)
            self.assertEqual(race.failed_groups, ["A", "B"])
            self.assertEqual(race.groups["A"].attempts, 1)


