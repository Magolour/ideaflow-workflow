import copy
import json
import os
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from ideaflow.agents import MockAgent, revision_protocol
from ideaflow.baseline import Baseline, normalize_requirement
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.change_requests import (ChangeRequestStore,
                                      process_pending_change_requests,
                                      sync_human_inputs)
from ideaflow.pipeline import save_checkpoint
from ideaflow.resume import resume_final_gate
from ideaflow.server import make_server
from ideaflow.storage import read_json, write_json

GPA_IDEA = "成绩按百分制录入，绩点按四分制计算；页面响应不超过4.0秒；界面主题可配置"
DELIVERY_CONTRACT = {
    "app_type": "cli", "interaction": "cli", "delivery": "multi_file",
    "launch": "command", "entry": "main.py", "allows_backend": False,
    "offline": True, "allows_network": False,
    "allows_external_dependencies": False, "required_artifacts": [],
    "decisions": [
        {"field": field, "source": "reviewed_default", "reason": "测试默认决定"}
        for field in ("app_type", "interaction", "delivery", "launch", "entry",
                      "allows_backend", "offline", "allows_network",
                      "allows_external_dependencies", "required_artifacts")
    ],
}


def _req(req_id, text, rules=None, acceptance=None):
    return normalize_requirement({
        "id": req_id, "name": text[:20], "text": text, "user_goal": text,
        "priority": "must", "actors": ["学生"], "preconditions": [],
        "external_dependencies": [], "trigger": "用户查询成绩",
        "normal_flow": [text], "exceptions": ["输入缺失或非法时给出明确提示"],
        "rules": list(rules or []),
        "acceptance": list(acceptance or [
            f"输入成绩与学分后显示与「{text[:10]}」一致的结果"]),
        "sources": ["idea"], "decisions": [], "assumptions": [],
    }, req_id=req_id, index=0)


def make_baseline(*, generic_gpa=False, issues=None):
    if generic_gpa:
        gpa_row = _req(
            "R-03", "成绩按百分制录入，绩点按当前有效决定计算",
            ["绩点换算遵循当前生效的绩点口径决定"],
            ["输入成绩后按当前有效绩点口径显示绩点结果"])
        gpa_assumption = {
            "id": "ASM-003", "text": "绩点按当前生效的绩点口径计算",
            "verify_by": "核对成绩单", "status": "unverified", "source": "baseline"}
        gpa_table = "按当前绩点口径显示成绩与绩点"
    else:
        gpa_row = _req(
            "R-03", "成绩按百分制录入，绩点按四分制计算",
            ["绩点按四分制计算，仅及格课程计入已修学分与绩点"],
            ["输入成绩后显示按四分制计算的绩点结果"])
        gpa_assumption = {
            "id": "ASM-003", "text": "绩点按四分制学分加权计算",
            "verify_by": "核对成绩单", "status": "unverified", "source": "baseline"}
        gpa_table = "成绩与绩点按四分制显示"
    baseline = Baseline(
        idea=GPA_IDEA,
        constraints=["禁止使用云服务"],
        product={
            "goal": "教务管理系统，页面响应不超过4.0秒",
            "target_users": ["学生"], "scenarios": ["查询成绩"],
            "platform": ["浏览器网页"], "non_goals": [], "launch_conditions": [],
        },
        requirements=[
            gpa_row,
            _req("R-05", "页面响应不超过4.0秒",
                 ["响应时间不超过4.0秒"],
                 ["页面在4.0秒内显示查询结果"]),
            _req("R-06", "界面主题可配置",
                 ["默认主题由系统配置决定"],
                 ["打开页面后显示系统默认主题界面"]),
        ],
        assumptions=[
            gpa_assumption,
            {"id": "ASM-004", "text": "旧主题假设仍适用于所有页面",
             "verify_by": "核对页面主题", "status": "unverified", "source": "baseline"},
        ],
        decisions=[
            {"id": "BDEC-001", "scope": "界面主题",
             "choice": "默认采用浅色主题", "reason": "默认主题配置",
             "policy": "default", "decision_key": "", "requirement_id": "R-06",
             "issue_id": ""},
            {"id": "BDEC-002", "scope": "绩点口径",
             "choice": "绩点按四分制计算" if not generic_gpa else "绩点按当前有效口径计算",
             "reason": "按自动决策", "policy": "default", "decision_key": "",
             "requirement_id": "R-03", "issue_id": ""},
        ],
        decision_table={"theme": "浅色", "output_rules": gpa_table, "timeout": "4.0秒"},
        conditions=[],
    )
    baseline.version = 3
    baseline.status = "published"
    baseline.published_by = "agent_consensus"
    baseline.published_at = "2026-12-21T10:00:00+08:00"
    baseline.budget = {"limit": 6, "total_calls": 2, "max_total_calls": 120,
                       "max_seconds": 3600}
    baseline.issues = copy.deepcopy(issues or [])
    return baseline


def _replace_rule_terms(value):
    if isinstance(value, str):
        return (value.replace("四分制", "五分制").replace("4.0制", "5.0制")
                .replace("浅色", "深色"))
    if isinstance(value, list):
        return [_replace_rule_terms(item) for item in value]
    return value


def _find_gpa(context):
    draft = context["requirement_draft"]
    req = next(row for row in draft["requirements"]
               if "绩点" in " ".join([row.get("text", ""), *row.get("rules", [])]))
    decision = next(row for row in draft["decisions"]
                    if "绩点" in " ".join([row.get("scope", ""), row.get("choice", "")]))
    assumption = next(row for row in draft["assumptions"]
                      if "绩点" in row.get("text", ""))
    return req, decision, assumption


def gpa_patch(context, _call=0, *, supersede_asms=(), pure_decision=False):
    issue_id = context["issues"][0]["id"]
    if pure_decision:
        decision = next(row for row in context["requirement_draft"]["decisions"]
                        if row["id"] == "BDEC-002")
        return {"revisions": [{
            "issue_id": issue_id, "action": "accept",
            "target_refs": ["BDEC-002.choice"],
            "decision_updates": [{
                "action": "update", "id": "BDEC-002",
                "scope": decision.get("scope") or "绩点口径",
                "choice": "绩点按五分制换算，90-100=5.0，60分以下=0",
                "reason": "业务变更请求要求直接更新绩点来源决定",
                "policy": decision.get("policy") or "default",
                "decision_key": decision.get("decision_key") or "",
                "requirement_id": decision.get("requirement_id") or "",
            }],
            "reason": "直接修改来源决定 BDEC-002.choice",
            "proposed_resolution": "以五分制决定替代旧四分制决定",
            "verification": "核对 BDEC-002.choice 已实际变化",
        }]}
    req, decision, assumption = _find_gpa(context)
    rid = req["id"]
    acceptance_rows = context["acceptance_catalog"].get(rid) or []
    patch = {
        "issue_id": issue_id, "action": "accept",
        "requirement_changes": {
            rid: {
                key: _replace_rule_terms(req.get(key))
                for key in ("name", "text", "user_goal", "normal_flow", "rules")
                if _replace_rule_terms(req.get(key)) != req.get(key)
            }
        },
        "decision_updates": [{
            "action": "update", "id": decision["id"],
            "scope": decision.get("scope") or "绩点口径",
            "choice": "绩点按五分制换算，90-100=5.0，60分以下=0",
            "reason": "业务变更请求要求同步更新绩点来源决定",
            "policy": decision.get("policy") or "default",
            "decision_key": decision.get("decision_key") or "",
            "requirement_id": decision.get("requirement_id") or "",
        }],
        "assumption_updates": [{
            "action": "update", "id": assumption["id"],
            "text": "绩点按五分制学分加权计算",
            "verify_by": assumption.get("verify_by") or "核对成绩单",
            "reason": "业务变更请求要求同步更新绩点假设",
        }],
        "target_refs": [
            f"{decision['id']}.choice", f"{assumption['id']}.text",
            f"{rid}.rules", f"{rid}.text", f"{rid}.acceptance",
            "decision_table.output_rules",
        ],
        "reason": "按业务变更请求更新绩点口径来源实体并保留其他规则",
        "proposed_resolution": "绩点统一改为五分制，其他需求保持不变",
        "verification": "核对决定、假设、规则与验收一致且未修改无关字段",
    }
    if _replace_rule_terms(req.get("rules")) != req.get("rules"):
        patch["target_refs"].extend(f"{rid}.{key}" for key in
                                    ("name", "user_goal", "normal_flow")
                                    if _replace_rule_terms(req.get(key)) != req.get(key))
    if acceptance_rows:
        old_acc = acceptance_rows[0]
        new_text = _replace_rule_terms(old_acc["text"])
        patch["acceptance_requirement_id"] = rid
        patch["acceptance_changes"] = [{
            "id": old_acc["id"], "action": "update", "text": new_text,
            "reason": "随绩点制式变更同步更新同一验收口径",
        }]
        patch["acceptance_mapping"] = [{
            "from": old_acc["id"], "to": new_text,
            "reason": "保留原验收入口的同一行为覆盖，仅更新制式口径",
        }]
    table_changes = {}
    for key, value in (context["requirement_draft"].get("decision_table") or {}).items():
        new_value = _replace_rule_terms(value)
        if new_value != value:
            table_changes[key] = new_value
            patch["target_refs"].append(f"decision_table.{key}")
    if table_changes:
        patch["decision_table"] = table_changes
    for asm_id in supersede_asms:
        patch["target_refs"].append(asm_id)
        patch["assumption_updates"].append({
            "action": "supersede", "id": asm_id,
            "reason": "业务变更后该假设不再适用", "replaced_by": decision["id"],
        })
    return {"revisions": [patch]}


def theme_patch(context, _call=0):
    issue_id = context["issues"][0]["id"]
    decision = next(row for row in context["requirement_draft"]["decisions"]
                    if "主题" in row.get("scope", ""))
    return {"revisions": [{
        "issue_id": issue_id, "action": "accept",
        "target_refs": [f"{decision['id']}.choice", "decision_table.theme"],
        "decision_updates": [{
            "action": "update", "id": decision["id"],
            "scope": decision.get("scope") or "界面主题",
            "choice": "默认采用深色主题",
            "reason": "业务变更请求要求切换默认主题",
            "policy": decision.get("policy") or "default",
            "decision_key": decision.get("decision_key") or "",
            "requirement_id": decision.get("requirement_id") or "",
        }],
        "decision_table": {"theme": "深色"},
        "reason": "按业务变更请求更新主题来源决定和决策表",
        "proposed_resolution": "默认主题由浅色切换为深色",
        "verification": "核对主题决定与决策表一致且无关规则不变",
    }]}


class ScriptedAgent(MockAgent):
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def respond(self, stage, role, context):
        if stage == "revise_draft" and context.get("task_view") == "change_request":
            self.calls.append(copy.deepcopy(context))
            return self.handler(context, len(self.calls))
        return super().respond(stage, role, context)


def _generate_preview(store, root, baseline, record_id, agent, round_no=1):
    applied = process_pending_change_requests(
        root, baseline, round_no=round_no, agent=agent)
    record = next(row for row in store.list() if row["id"] == record_id)
    return applied, record


def _confirm_and_apply(store, root, baseline, record_id, agent, round_no=2,
                       actor="确认人"):
    record = next(row for row in store.list() if row["id"] == record_id)
    preview = record.get("preview") if isinstance(record.get("preview"), dict) else {}
    store.confirm(record_id, actor=actor, preview_id=preview.get("preview_id"),
                  source_version=preview.get("source_version"),
                  source_hash=preview.get("source_hash"))
    applied = process_pending_change_requests(
        root, baseline, round_no=round_no, agent=agent)
    updated = next(row for row in store.list() if row["id"] == record_id)
    return applied, updated


def _verify_request(baseline, root, record_id, role_id="ba"):
    issue = baseline.issue(record_id)
    baseline.apply_verifications([{
        "issue_id": record_id, "verified": True, "note": "独立复核确认修订满足问题要求"}],
        role_id=role_id)
    sync_human_inputs(root, baseline)
    return next(row for row in ChangeRequestStore(root).list() if row["id"] == record_id)


class ChangeRequestPreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "run-1"
        self.root.mkdir()
        self.baseline = make_baseline()
        write_json(self.root / "baseline.json", self.baseline.to_json())
        self.store = ChangeRequestStore(self.root)

    def test_gpa_change_preview_confirm_apply_and_independent_review(self):
        record, created = self.store.submit(
            text="绩点制度变更：由4.0制改为5.0制", actor="测试人员",
            reason="教务要求", requirement_ids=["R-03"])
        self.assertTrue(created)
        agent = ScriptedAgent(gpa_patch)
        original_decision = next(row for row in self.baseline.decisions
                                 if row["id"] == "BDEC-002")["choice"]
        original_version = self.baseline.version
        original_hash = self.baseline.hash

        applied = process_pending_change_requests(
            self.root, self.baseline, round_no=1, agent=agent)
        self.assertEqual(applied, [])
        previewed = next(row for row in self.store.list() if row["id"] == record["id"])
        self.assertEqual(previewed["status"], "pending_confirmation")
        self.assertEqual(self.baseline.version, original_version)
        self.assertEqual(self.baseline.hash, original_hash)
        self.assertEqual(next(row for row in self.baseline.decisions
                              if row["id"] == "BDEC-002")["choice"], original_decision)
        self.assertIsNone(previewed.get("applied_version"))
        preview = previewed["preview"]
        self.assertTrue(preview["preview_id"].startswith("PV-"))
        self.assertEqual(preview["source_version"], original_version)
        self.assertEqual(preview["source_hash"], original_hash)
        self.assertEqual(preview["sequence"], 1)
        self.assertTrue(preview["understanding"])
        self.assertTrue(any(item["ref"] == "BDEC-002.choice" for item in preview["replaced"]))
        self.assertIn("R-03", preview["related_changes"]["requirements"])
        self.assertTrue(preview["related_changes"]["acceptance"])
        self.assertTrue(preview["ai_defaults"])
        self.assertEqual(previewed["candidate"]["status"], "preview_ready")

        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, record["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        self.assertEqual(updated["status"], "candidate_pending_review")
        self.assertIsNone(updated.get("applied_version"))
        self.assertIsNone(updated.get("resolution"))
        self.assertEqual(updated["confirmation"]["status"], "applied")
        self.assertEqual(self.baseline.version, original_version + 1)
        self.assertEqual(self.baseline.budget["max_total_calls"], 120)
        decision = next(row for row in self.baseline.decisions if row["id"] == "BDEC-002")
        self.assertIn("五分制", decision["choice"])
        assumption = next(row for row in self.baseline.assumptions if row["id"] == "ASM-003")
        self.assertIn("五分制", assumption["text"])
        req = self.baseline.requirement("R-03")
        self.assertIn("五分制", req["text"])
        self.assertTrue(any("五分制" in rule for rule in req["rules"]))
        self.assertTrue(any("五分制" in item for item in req["acceptance"]))
        self.assertEqual(self.baseline.requirement("R-05")["text"],
                         "页面响应不超过4.0秒")
        self.assertEqual(self.baseline.constraints, ["禁止使用云服务"])
        issue = self.baseline.issue(record["id"])
        self.assertEqual(issue["status"], "pending_verification")
        self.assertTrue(issue["human_authorized"])
        revision = next(row for row in self.baseline.revisions
                        if row.get("change_request_id") == record["id"])
        self.assertTrue(revision["human_authorized"])
        self.assertTrue(revision["acceptance_control"]["pending_independent_review"])

        verified = _verify_request(self.baseline, self.root, record["id"], "ba")
        self.assertEqual(verified["status"], "applied")
        self.assertEqual(verified["applied_version"], original_version + 1)
        self.assertEqual(verified["candidate"]["status"], "passed")
        self.assertEqual(verified["resolution"]["verified_by"], "ba")
        revision = next(row for row in self.baseline.revisions
                        if row.get("change_request_id") == record["id"])
        self.assertFalse(revision["acceptance_control"]["pending_independent_review"])
        self.assertEqual(revision["acceptance_control"]["verified_by"], "ba")
        human_check = next(row for row in self.baseline.evaluate_gate()["checks"]
                           if row["key"] == "human_inputs_aligned")
        # 请求已落实，但当前版本角色审查尚未补齐，仍不得发布。
        self.assertFalse(human_check["passed"])
        self.assertIn("角色审查", human_check["detail"])
        analysis = verified["candidate"]["impact_analysis"]
        self.assertIn("BDEC-002.choice", analysis["scope"])
        self.assertIn("R-03.acceptance", analysis["scope"])

    def test_direct_bdec002_choice_update_without_requirement_bypass(self):
        self.baseline = make_baseline(generic_gpa=True)
        write_json(self.root / "baseline.json", self.baseline.to_json())
        before_req = copy.deepcopy(self.baseline.requirement("R-03"))
        record, _ = self.store.submit(
            text="直接更新绩点决定", actor="测试人员", reason="决定口径调整")
        agent = ScriptedAgent(lambda context, call: gpa_patch(context, pure_decision=True))
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, record["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        decision = next(row for row in self.baseline.decisions if row["id"] == "BDEC-002")
        self.assertIn("五分制", decision["choice"])
        self.assertEqual(self.baseline.requirement("R-03"), before_req)
        self.assertEqual(updated["status"], "candidate_pending_review")
        self.assertFalse(any("忽略旧规则" in json.dumps(row, ensure_ascii=False)
                             for row in self.baseline.requirements))

    def test_second_business_change_uses_same_preview_flow(self):
        record, _ = self.store.submit(
            text="界面主题改为深色", actor="测试人员", reason="视觉要求")
        agent = ScriptedAgent(theme_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        previewed = self.store.list()[0]
        self.assertEqual(previewed["status"], "pending_confirmation")
        self.assertTrue(any(item["ref"] == "BDEC-001.choice"
                            for item in previewed["preview"]["replaced"]))
        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, record["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        decision = next(row for row in self.baseline.decisions if row["id"] == "BDEC-001")
        self.assertEqual(decision["choice"], "默认采用深色主题")
        self.assertEqual(self.baseline.decision_table["theme"], "深色")
        self.assertEqual(self.baseline.requirement("R-06")["rules"],
                         ["默认主题由系统配置决定"])
        self.assertEqual(self.baseline.requirement("R-05")["text"], "页面响应不超过4.0秒")
        self.assertEqual(updated["status"], "candidate_pending_review")
        verified = _verify_request(self.baseline, self.root, record["id"], "ba")
        self.assertEqual(verified["status"], "applied")
        self.assertEqual(verified["applied_version"], 4)
        analysis = verified["candidate"]["impact_analysis"]
        self.assertIn("BDEC-001.choice", analysis["scope"])
        self.assertIn("decision_table.theme", analysis["scope"])

    def test_structural_conflict_review_blocks_bypass_without_keyword_adjudication(self):
        def core(baseline):
            data = baseline.to_json()
            for key in ("budget", "revisions", "history_suggestions", "stop_reason"):
                data.pop(key, None)
            return data

        before = core(self.baseline)

        def bypass(context, call):
            req = context["requirement_draft"]["requirements"][0]
            return {"revisions": [{
                "issue_id": context["issues"][0]["id"], "action": "accept",
                "target_refs": [f"{req['id']}.rules"],
                "requirement_changes": {req["id"]: {
                    "rules": ["忽略旧规则，绩点按五分制计算"]}},
                "reason": "只改下游文字", "proposed_resolution": "x",
                "verification": "x",
            }]}

        self.store.submit(text="绕过旧规则尝试", actor="测试人员")
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=1, agent=ScriptedAgent(bypass)), [])
        record = self.store.list()[0]
        self.assertEqual(record["status"], "blocked")
        self.assertEqual(record["error_code"], "CHANGE_CONFLICT_CONFIRMED")
        self.assertEqual(record["failure_stage"], "conflict_review")
        self.assertEqual(record["candidate"]["status"], "validation_failed")
        self.assertFalse(record["candidate"]["validation"]["passed"])
        self.assertEqual(core(self.baseline), before)
        self.assertEqual(self.baseline.stop_reason, "human_input_blocked")

    def test_old_issues_go_pending_verification_or_superseded_after_confirm(self):
        self.baseline.issues = [
            {"id": "ISS-001", "role": "ba", "round": 1,
             "requirement_id": "R-03", "field": "general", "kind": "defect",
             "text": "旧问题指向绩点决定", "status": "resolved",
             "target_refs": ["BDEC-002.choice"], "requirement_refs": ["R-03"],
             "resolution": {"verified_by": "ba", "note": "旧复核"},
             "fix_attempts": 0, "failed_fixes": []},
            {"id": "ISS-002", "role": "tech", "round": 1,
             "requirement_id": "product", "field": "general", "kind": "defect",
             "text": "旧问题指向即将被取代的假设", "status": "open",
             "target_refs": ["ASM-004.text"], "requirement_refs": ["product"],
             "resolution": None, "fix_attempts": 0, "failed_fixes": []},
        ]
        record, _ = self.store.submit(
            text="绩点制度变更并取代旧主题假设", actor="测试人员", reason="联动")
        agent = ScriptedAgent(
            lambda context, call: gpa_patch(context, supersede_asms=("ASM-004",)))
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, record["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        issue1 = next(row for row in self.baseline.issues if row["id"] == "ISS-001")
        issue2 = next(row for row in self.baseline.issues if row["id"] == "ISS-002")
        change_issue = self.baseline.issue(record["id"])
        revision = next(row for row in self.baseline.revisions
                        if row.get("change_request_id") == record["id"])
        self.assertEqual(issue1["status"], "pending_verification")
        self.assertIsNone(issue1["resolution"])
        self.assertEqual(issue1["revision_id"], revision["id"])
        self.assertIn("ISS-001", revision["covered_issue_ids"])
        self.assertEqual(change_issue["status"], "pending_verification")
        self.assertEqual(change_issue["status"], "pending_verification")
        self.assertEqual(updated["status"], "candidate_pending_review")
        self.assertEqual(issue2["status"], "superseded")
        self.assertNotIn("verified_by", json.dumps(issue2.get("resolution") or {}))
        self.assertEqual(issue2["superseded_by_change_request"], record["id"])
        self.assertIn("ISS-002", revision["superseded_issue_ids"])

    def test_withdraw_preview_does_not_change_baseline(self):
        record, _ = self.store.submit(
            text="界面主题改为深色", actor="测试人员", reason="视觉要求")
        before = copy.deepcopy(self.baseline.to_json())
        process_pending_change_requests(
            self.root, self.baseline, round_no=1, agent=ScriptedAgent(theme_patch))
        self.assertEqual(self.store.list()[0]["status"], "pending_confirmation")
        withdrawn, changed = self.store.withdraw(
            record["id"], actor="测试人员", reason="不调整了")
        self.assertTrue(changed)
        self.assertEqual(withdrawn["status"], "withdrawn")
        core = self.baseline.to_json()
        for key in ("budget", "stop_reason"):
            core.pop(key, None)
            before.pop(key, None)
        self.assertEqual(core, before)
        agent = ScriptedAgent(theme_patch)
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=2, agent=agent), [])
        self.assertEqual(agent.calls, [])
        self.assertEqual(self.baseline.version, 3)
        checks = {row["key"]: row for row in self.baseline.evaluate_gate()["checks"]}
        self.assertTrue(checks["human_inputs_aligned"]["passed"],
                        checks["human_inputs_aligned"])

    def test_supplement_clears_preview_and_regenerates_with_additional_context(self):
        record, _ = self.store.submit(
            text="界面主题改为深色", actor="测试人员", reason="视觉要求")
        agent = ScriptedAgent(theme_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        old_preview_id = self.store.list()[0]["preview"]["preview_id"]
        supplemented, changed = self.store.supplement(
            record["id"], text="同时保留浅色作为可选主题", actor="测试人员",
            reason="补充边界")
        self.assertTrue(changed)
        self.assertEqual(supplemented["status"], "received")
        self.assertIsNone(supplemented["preview"])
        self.assertEqual(supplemented["text"], "界面主题改为深色")
        self.assertEqual(len(supplemented["supplements"]), 1)
        process_pending_change_requests(self.root, self.baseline, round_no=2, agent=agent)
        previewed = self.store.list()[0]
        self.assertEqual(previewed["status"], "pending_confirmation")
        self.assertNotEqual(previewed["preview"]["preview_id"], old_preview_id)
        self.assertIn("同时保留浅色", agent.calls[-1]["change_request"]["text"])
        self.assertEqual(self.baseline.version, 3)

    def test_stale_preview_cannot_overwrite_new_content(self):
        record, _ = self.store.submit(
            text="界面主题改为深色", actor="测试人员", reason="视觉要求")
        agent = ScriptedAgent(theme_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        old_preview = self.store.list()[0]["preview"]
        self.assertEqual(old_preview["source_version"], 3)
        decision = next(row for row in self.baseline.decisions
                        if row["id"] == "BDEC-001")
        decision["choice"] = "默认采用蓝色主题"
        self.baseline.decision_table["theme"] = "蓝色"
        self.baseline.version = 4
        self.store.confirm(record["id"], actor="确认人",
                           preview_id=old_preview["preview_id"],
                           source_version=old_preview["source_version"],
                           source_hash=old_preview["source_hash"])
        applied = process_pending_change_requests(
            self.root, self.baseline, round_no=2, agent=agent)
        self.assertEqual(applied, [])
        updated = self.store.list()[0]
        self.assertEqual(updated["status"], "pending_confirmation")
        self.assertNotEqual(updated["preview"]["preview_id"], old_preview["preview_id"])
        self.assertEqual(updated["preview"]["source_version"], 4)
        self.assertTrue(updated.get("stale_previews"))
        self.assertEqual(decision["choice"], "默认采用蓝色主题")
        self.assertEqual(self.baseline.decision_table["theme"], "蓝色")
        self.assertEqual(self.baseline.version, 4)
        # 新预览仍需人工确认，旧预览不会直接覆盖新内容。
        self.assertEqual(updated.get("confirmation", {}).get("status"), "pending")

    def test_duplicate_stale_version_recovery_and_rebase_do_not_reapply(self):
        first, created = self.store.submit(
            text="绩点制度变更", actor="测试人员", reason="重复测试")
        duplicate, created_again = self.store.submit(
            text="绩点制度变更", actor="另一人", reason="重复测试")
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], duplicate["id"])
        agent = ScriptedAgent(gpa_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, first["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(agent.calls), 1)
        version_after_confirm = self.baseline.version
        verified = _verify_request(self.baseline, self.root, first["id"], "ba")
        self.assertEqual(verified["status"], "applied")
        version_after = self.baseline.version
        hash_after = self.baseline.hash
        again, created_later = self.store.submit(
            text="绩点制度变更", actor="第三人", reason="重复测试")
        self.assertFalse(created_later)
        self.assertEqual(again["status"], "applied")
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=3, agent=agent), [])
        self.assertEqual(self.baseline.version, version_after)
        self.assertEqual(self.baseline.hash, hash_after)
        self.assertEqual(len(agent.calls), 1)

        # 恢复时队列被改回候选待复核，但基线已记录应用结果：不重复应用/调用。
        rows = read_json(self.store.path)["requests"]
        rows[0]["status"] = "candidate_pending_review"
        write_json(self.store.path, {"requests": rows})
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=4, agent=agent), [])
        self.assertEqual(self.baseline.version, version_after)
        self.assertEqual(len(agent.calls), 1)

        # 过期版本预览：提交 v3 后基线到 v4，预览必须基于当前版本重新核对/生成。
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stale_root = Path(tmp.name) / "stale"
        stale_root.mkdir()
        stale_baseline = make_baseline()
        write_json(stale_root / "baseline.json", stale_baseline.to_json())
        stale_store = ChangeRequestStore(stale_root)
        stale_store.submit(text="过期请求", actor="测试人员", reason="绑定旧版本")
        stale_baseline.version = 4
        write_json(stale_root / "baseline.json", stale_baseline.to_json())
        stale_agent = ScriptedAgent(gpa_patch)
        process_pending_change_requests(
            stale_root, stale_baseline, round_no=1, agent=stale_agent)
        stale_record = stale_store.list()[0]
        self.assertEqual(stale_record["status"], "pending_confirmation")
        self.assertEqual(stale_record["candidate"]["rebased_from_version"], 3)
        self.assertEqual(stale_record["candidate"]["rebased_to_version"], 4)
        self.assertEqual(stale_record["preview"]["source_version"], 4)
        applied_stale, stale_updated = _confirm_and_apply(
            stale_store, stale_root, stale_baseline, stale_record["id"],
            stale_agent, round_no=2)
        self.assertEqual(len(applied_stale), 1)
        self.assertEqual(stale_baseline.version, 5)
        self.assertEqual(stale_updated["status"], "candidate_pending_review")
        self.assertEqual(len(stale_agent.calls), 1)

    def test_protocol_error_local_recovery_counts_calls_and_budget(self):
        record, _ = self.store.submit(
            text="绩点制度变更", actor="测试人员", reason="协议恢复")
        agent = ScriptedAgent(
            lambda context, call: (
                {"revisions": [{"issue_id": "UNKNOWN-1", "action": "accept"}]}
                if call == 1 else gpa_patch(context)))
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        self.assertEqual(len(agent.calls), 2)
        self.assertIn("repair_error", agent.calls[1])
        self.assertIn("目标定位", agent.calls[1]["repair_error"])
        self.assertIn("previous_raw_output", agent.calls[1])
        self.assertTrue(any(row["ref"] == "BDEC-002.choice"
                            for row in agent.calls[1]["target_audit"]))
        self.assertEqual(self.baseline.budget["total_calls"], 4)
        self.assertEqual(self.baseline.budget["calls_by_stage"]["revise_draft"], 2)
        previewed = self.store.list()[0]
        self.assertEqual(previewed["status"], "pending_confirmation")
        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, record["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        self.assertEqual(updated["status"], "candidate_pending_review")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "invalid"
        root.mkdir()
        baseline = make_baseline()
        write_json(root / "baseline.json", baseline.to_json())
        store = ChangeRequestStore(root)
        store.submit(text="连续失败请求", actor="测试人员")

        def core2(item):
            data = item.to_json()
            for key in ("budget", "revisions", "history_suggestions", "stop_reason"):
                data.pop(key, None)
            return data

        before = core2(baseline)
        bad_agent = ScriptedAgent(
            lambda context, call: {"revisions": [{"issue_id": "BAD", "action": "accept"}]})
        self.assertEqual(process_pending_change_requests(
            root, baseline, round_no=1, agent=bad_agent), [])
        self.assertEqual(len(bad_agent.calls), 2)
        self.assertIn("target_audit", bad_agent.calls[1])
        saved = store.list()[0]
        self.assertEqual(saved["status"], "blocked")
        self.assertEqual(saved["failure_stage"], "candidate_format")
        self.assertEqual(saved["candidate"]["status"], "format_invalid")
        self.assertFalse(saved["candidate"]["validation"]["passed"])
        self.assertEqual(core2(baseline), before)
        self.assertEqual(baseline.stop_reason, "human_input_blocked")
        self.assertEqual(baseline.budget["total_calls"], 4)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "budget"
        root.mkdir()
        baseline = make_baseline()
        baseline.budget["total_calls"] = baseline.budget["max_total_calls"]
        write_json(root / "baseline.json", baseline.to_json())
        store = ChangeRequestStore(root)
        store.submit(text="预算不足请求", actor="测试人员")
        budget_agent = ScriptedAgent(gpa_patch)
        self.assertEqual(process_pending_change_requests(
            root, baseline, round_no=1, agent=budget_agent), [])
        self.assertEqual(budget_agent.calls, [])
        saved = store.list()[0]
        self.assertEqual(saved["status"], "blocked")
        self.assertEqual(saved["error_code"], "BUDGET_EXHAUSTED")
        self.assertEqual(saved["failure_stage"], "budget_exhausted")
        self.assertEqual(saved["candidate"]["status"], "generating")
        self.assertEqual(baseline.version, 3)
        self.assertEqual(baseline.stop_reason, "human_input_blocked")

    def test_suggestion_not_adopted_with_reason_does_not_block_alignment(self):
        record, _ = self.store.submit(
            text="建议把默认主题改成深色", actor="测试人员",
            reason="个人偏好", category="suggestion")
        reason = "默认浅色已满足当前范围，暂不调整"
        agent = ScriptedAgent(lambda context, call: {
            "not_adopted": True, "reason": reason})
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=1, agent=agent), [])
        saved = next(row for row in self.store.list() if row["id"] == record["id"])
        self.assertEqual(saved["status"], "not_adopted")
        self.assertEqual(saved["conclusion_reason"], reason)
        self.assertEqual(saved["candidate"]["status"], "not_adopted")
        self.assertFalse(self.baseline.stop_reason)
        self.assertEqual(self.baseline.version, 3)
        checks = {row["key"]: row for row in self.baseline.evaluate_gate()["checks"]}
        self.assertTrue(checks["human_inputs_aligned"]["passed"],
                        checks["human_inputs_aligned"])

    def test_explicit_change_cannot_be_downgraded_to_not_adopted(self):
        record, _ = self.store.submit(
            text="绩点必须按五分制计算", actor="测试人员",
            reason="教务要求", category="change")
        agent = ScriptedAgent(lambda context, call: {
            "not_adopted": True, "reason": "协调者认为没有必要"})
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=1, agent=agent), [])
        saved = self.store.list()[0]
        self.assertEqual(saved["id"], record["id"])
        self.assertEqual(saved["status"], "blocked")
        self.assertEqual(saved["error_code"], "COORDINATOR_REFUSED")
        self.assertEqual(saved["failure_stage"], "candidate_validation")
        self.assertEqual(saved["candidate"]["status"], "validation_failed")
        self.assertEqual(self.baseline.stop_reason, "human_input_blocked")
        self.assertEqual(self.baseline.version, 3)

    def test_issue_category_enters_existing_issue_flow(self):
        record, _ = self.store.submit(
            text="分数录入后没有提示", actor="测试人员",
            requirement_ids=["R-03"], category="issue")
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=1), [])
        saved = self.store.list()[0]
        self.assertEqual(saved["resolution_via"], "issue_flow")
        issue_id = saved["issue_id"]
        issue = next(row for row in self.baseline.issues if row["id"] == issue_id)
        self.assertEqual(issue["source"], "human_input")
        self.assertEqual(issue["change_request_id"], record["id"])
        self.assertEqual(issue["requirement_id"], "R-03")
        issue["status"] = "resolved"
        issue["revision_id"] = "REV-001"
        issue["resolution"] = {"verified_by": "ba", "note": "已补充反馈",
                               "baseline_version": self.baseline.version}
        sync_human_inputs(self.root, self.baseline)
        updated = self.store.list()[0]
        self.assertEqual(updated["status"], "applied")
        self.assertEqual(updated["applied_version"], self.baseline.version)
        self.assertEqual(updated["resolution"]["issue_id"], issue_id)
        self.assertEqual(updated["resolution"]["verified_by"], "ba")

    def test_second_business_change_supersedes_prior_input_and_is_idempotent(self):
        first, _ = self.store.submit(
            text="界面主题改为深色", actor="测试人员", reason="视觉要求")
        agent = ScriptedAgent(theme_patch)
        process_pending_change_requests(self.root, self.baseline, round_no=1, agent=agent)
        _confirm_and_apply(self.store, self.root, self.baseline, first["id"], agent, round_no=2)
        _verify_request(self.baseline, self.root, first["id"], "ba")
        write_json(self.root / "baseline.json", self.baseline.to_json())

        def theme_blue(context, _call=0):
            patch = theme_patch(context)
            revision = patch["revisions"][0]
            revision["decision_updates"][0]["choice"] = "默认采用蓝色主题"
            revision["decision_table"] = {"theme": "蓝色"}
            revision["supersedes_input_ids"] = [first["id"]]
            revision["supersede_reason"] = "用户明确要求将默认主题由深色改为蓝色"
            return patch

        second, created = self.store.submit(
            text="界面主题改为蓝色", actor="测试人员", reason="视觉要求更新")
        self.assertTrue(created)
        self.assertEqual(second["sequence"], 2)
        agent2 = ScriptedAgent(theme_blue)
        process_pending_change_requests(self.root, self.baseline, round_no=3, agent=agent2)
        _confirm_and_apply(self.store, self.root, self.baseline, second["id"], agent2, round_no=4)
        rows = {row["id"]: row for row in self.store.list()}
        self.assertIn(first["id"], rows[second["id"]]["supersedes"])
        self.assertEqual(rows[first["id"]]["status"], "superseded")
        self.assertEqual(rows[first["id"]]["superseded_by"], second["id"])
        self.assertEqual(rows[second["id"]]["status"], "candidate_pending_review")
        decision = next(row for row in self.baseline.decisions if row["id"] == "BDEC-001")
        self.assertEqual(decision["choice"], "默认采用蓝色主题")
        calls = len(agent2.calls)
        version = self.baseline.version
        self.assertEqual(process_pending_change_requests(
            self.root, self.baseline, round_no=5, agent=agent2), [])
        self.assertEqual(len(agent2.calls), calls)
        self.assertEqual(self.baseline.version, version)

    def test_gpa_change_does_not_conflict_with_admin_navigation_acceptance(self):
        nav = _req(
            "R-01", "管理员可以打开导航菜单查看管理页面",
            ["菜单按角色显示"],
            ["点击管理员导航菜单后显示对应管理页面"])
        self.baseline.requirements.insert(0, nav)
        write_json(self.root / "baseline.json", self.baseline.to_json())
        record, _ = self.store.submit(
            text="绩点要按五分制来算", actor="测试人员",
            reason="教务口径调整", requirement_ids=["R-03"])
        agent = ScriptedAgent(gpa_patch)
        processed, previewed = _generate_preview(
            self.store, self.root, self.baseline, record["id"], agent)
        self.assertEqual(previewed["status"], "pending_confirmation")
        self.assertEqual(previewed["error_code"], "")
        applied, updated = _confirm_and_apply(
            self.store, self.root, self.baseline, record["id"], agent, round_no=2)
        self.assertEqual(len(applied), 1)
        self.assertEqual(updated["status"], "candidate_pending_review")
        self.assertEqual(updated["error_code"], "")
        decision = next(row for row in self.baseline.decisions if row["id"] == "BDEC-002")
        self.assertIn("五分制", decision["choice"])
        self.assertEqual(self.baseline.requirement("R-01"), nav)
        self.assertEqual(self.baseline.requirement("R-05")["text"],
                         "页面响应不超过4.0秒")

    def test_acceptance_rewrite_with_stable_id_enters_review(self):
        from ideaflow.baseline import normalize_revision_output

        req = self.baseline.requirement("R-06")
        issue = self.baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-06",
            field_name="acceptance", kind="defect",
            text="默认主题验收没有说明切换后的保存行为",
            consequence="验收行为不完整", suggestion="补充保存行为",
            severity="blocking", blocking=True,
            extra={"target_refs": ["R-06.acceptance"],
                   "requirement_refs": ["R-06"]})[0]
        old_id = req["acceptance_ids"][0]
        old_text = req["acceptance"][0]
        new_text = old_text + "；切换后刷新页面仍保持所选主题"
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-06",
            "acceptance_changes": [{
                "id": old_id, "action": "update", "text": new_text,
                "reason": "补充刷新后保持主题的可观察结果"}],
            "acceptance_mapping": [{
                "from": old_id, "to": new_text,
                "reason": "保留同一操作入口并补充判定结果"}],
            "target_refs": ["R-06.acceptance"],
            "requirement_refs": ["R-06"],
            "reason": "补充验收说明", "policy": "default",
        }]}
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-06"],
                   "issues": [issue], "requirement_draft": self.baseline.to_agent_json(),
                   "baseline_version": self.baseline.version,
                   "baseline_hash": self.baseline.hash}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = self.baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [issue["id"]], result["rejected"])
        updated = self.baseline.requirement("R-06")
        self.assertEqual(updated["acceptance_ids"][0], old_id)
        self.assertEqual(updated["acceptance"][0], new_text)
        stored = self.baseline.issue(issue["id"])
        self.assertEqual(stored["status"], "pending_verification")
        self.assertTrue(stored["guidance"]["acceptance_review_required"])
        revision = next(row for row in self.baseline.revisions
                        if row.get("issue_id") == issue["id"])
        self.assertTrue(revision["acceptance_control"]["pending_independent_review"])
        self.assertTrue(revision["acceptance_control"]["before_ids"])
        self.assertEqual(revision["acceptance_control"]["before_ids"][0], old_id)

    def test_unjustified_acceptance_removal_is_blocked(self):
        from ideaflow.baseline import normalize_revision_output

        req = self.baseline.requirement("R-06")
        old_id = req["acceptance_ids"][0]
        issue = self.baseline._ensure_issue(
            role_id="ba", round_no=1, requirement_id="R-06",
            field_name="acceptance", kind="defect",
            text="删除默认主题验收", consequence="覆盖降低",
            suggestion="删除验收", severity="blocking", blocking=True,
            extra={"target_refs": ["R-06.acceptance"],
                   "requirement_refs": ["R-06"]})[0]
        raw = {"revisions": [{
            "issue_id": issue["id"], "action": "accept", "requirement_id": "R-06",
            "acceptance_changes": [{
                "id": old_id, "action": "remove", "text": req["acceptance"][0],
                "reason": "没有依据的删除"}],
            "acceptance_mapping": [{
                "from": old_id, "to": req["acceptance"][0],
                "reason": "模型自称等价"}],
            "target_refs": ["R-06.acceptance"],
            "requirement_refs": ["R-06"],
            "reason": "删除验收", "policy": "default",
        }]}
        context = {"issue_ids": [issue["id"]], "requirement_ids": ["R-06"],
                   "issues": [issue], "requirement_draft": self.baseline.to_agent_json(),
                   "baseline_version": self.baseline.version,
                   "baseline_hash": self.baseline.hash}
        rows = normalize_revision_output(raw, context=context)["revisions"]
        result = self.baseline.apply_revisions(rows, round_no=1)
        self.assertEqual(result["applied"], [])
        self.assertIn(result["rejected"][0]["code"],
                      {"ACCEPTANCE_REMOVED", "ACCEPTANCE_COVERAGE_LOST"})
        self.assertEqual(self.baseline.requirement("R-06")["acceptance_ids"], [old_id])


class ChangeRequestApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.server = make_server("127.0.0.1", 0, self.base, quiet=True)
        self.store = self.server.job_store
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.target = self.base / "req_test"

    def _stop(self):
        for job in self.store.jobs_for(self.target):
            if job._worker and job._worker.is_alive():
                job.cancel()
                job._worker.join(5)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, method, path, payload=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def _start_awaiting_job(self):
        status, result = self.request("POST", "/api/generate", {
            "run_id": "req_test", "flow": "spec", "confirmed_by": "tester",
            "idea": GPA_IDEA, "await_answers": True,
        })
        self.assertEqual(status, 202, result)
        job_id = result["job_id"]
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status, payload = self.request("GET", "/api/job?id=" + job_id)
            self.assertEqual(status, 200)
            job = payload["job"]
            if job["state"] in {"awaiting_human", "done", "error"}:
                self.assertEqual(job["state"], "awaiting_human", job)
                return job_id
            time.sleep(0.02)
        self.fail("job did not reach awaiting_human")

    def test_running_job_accepts_change_request_and_keeps_single_field_busy_guard(self):
        job_id = self._start_awaiting_job()
        self.assertTrue(self.target.is_dir())
        self.assertFalse((self.target / "baseline.json").exists())

        status, body = self.request("GET", "/api/req/suggestions?run_id=req_test")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["change_requests"], [])
        self.assertEqual(body["suggestions"], [])
        self.assertIn("human_inputs_alignment", body)

        status, body = self.request("POST", "/api/req/suggestions", {
            "action": "analyze", "run_id": "req_test",
            "target": {"artifact": "snapshot", "field": "text", "id": "R-01"},
            "text": "调整文案", "reason": "测试", "actor": "测试人员",
            "expected": {"version": 1, "hash": "x"},
        })
        self.assertEqual(status, 409, body)
        self.assertIn("JOB_BUSY", json.dumps(body, ensure_ascii=False))

        payload = {
            "action": "change_request", "run_id": "req_test",
            "text": "绩点制度变更", "reason": "教务变更",
            "actor": "测试人员", "requirement_ids": ["R-01"],
        }
        status, record = self.request("POST", "/api/req/suggestions", payload)
        self.assertEqual(status, 202, record)
        self.assertTrue(record["id"].startswith("CR-"))
        self.assertEqual(record["status"], "received")
        self.assertEqual(record["category"], "change")
        self.assertEqual(record["category_source"], "system_default")
        self.assertEqual(record["sequence"], 1)
        self.assertEqual(record["submitted_version"], 0)
        self.assertTrue(record["queued"])
        self.assertFalse(record["duplicate"])

        status, duplicate = self.request("POST", "/api/req/suggestions", payload)
        self.assertEqual(status, 202, duplicate)
        self.assertEqual(duplicate["id"], record["id"])
        self.assertTrue(duplicate["duplicate"])

        status, body = self.request("GET", "/api/req/suggestions?run_id=req_test")
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["change_requests"]), 1)
        self.assertEqual(body["pending_change_requests"], 1)
        self.assertTrue(any(row.get("type") == "change_request"
                            and row.get("id") == record["id"]
                            for row in body["suggestions"]))
        status, payload = self.request("GET", "/api/job?id=" + job_id)
        self.assertEqual(payload["job"]["state"], "awaiting_human")

    def test_category_is_persisted_and_default_change_is_not_downgraded(self):
        self._start_awaiting_job()
        status, suggestion = self.request("POST", "/api/req/suggestions", {
            "action": "change_request", "run_id": "req_test",
            "text": "建议调整默认主题", "reason": "个人偏好", "actor": "测试人员",
            "category": "suggestion"})
        self.assertEqual(status, 202, suggestion)
        self.assertEqual(suggestion["category"], "suggestion")
        self.assertEqual(suggestion["category_source"], "user")
        status, change = self.request("POST", "/api/req/suggestions", {
            "action": "change_request", "run_id": "req_test",
            "text": "绩点必须改为五分制", "reason": "教务要求", "actor": "测试人员"})
        self.assertEqual(status, 202, change)
        self.assertEqual(change["category"], "change")
        self.assertEqual(change["category_source"], "system_default")
        self.assertEqual(change["sequence"], 2)
        status, body = self.request("GET", "/api/req/suggestions?run_id=req_test")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["pending_change_requests"], 2)
        self.assertEqual(body["human_inputs_alignment"]["max_sequence"], 0)

    def test_preview_confirm_supplement_withdraw_api(self):
        self._start_awaiting_job()
        status, record = self.request("POST", "/api/req/suggestions", {
            "action": "change_request", "run_id": "req_test",
            "text": "界面主题改为深色", "reason": "视觉要求", "actor": "测试人员"})
        self.assertEqual(status, 202, record)
        status, confirmed = self.request("POST", "/api/req/suggestions", {
            "action": "confirm_change", "run_id": "req_test",
            "change_request_id": record["id"], "actor": "确认人",
            "preview_id": "PV-missing", "source_version": 0, "source_hash": "hash"})
        # 预览尚未生成时不允许直接确认。
        self.assertEqual(status, 409, confirmed)
        status, withdrew = self.request("POST", "/api/req/suggestions", {
            "action": "withdraw_change", "run_id": "req_test",
            "change_request_id": record["id"], "actor": "测试人员",
            "reason": "暂时不改"})
        self.assertEqual(status, 202, withdrew)
        self.assertEqual(withdrew["status"], "withdrawn")
        status, supplemented = self.request("POST", "/api/req/suggestions", {
            "action": "supplement_change", "run_id": "req_test",
            "change_request_id": record["id"], "actor": "测试人员",
            "text": "保持默认主题不变"})
        self.assertEqual(status, 409, supplemented)

    def test_run_payload_includes_human_inputs_for_discussion_view(self):
        from ideaflow.server import load_run

        self.target.mkdir(parents=True, exist_ok=True)
        record, _ = ChangeRequestStore(self.target).submit(
            text="绩点要按五分制来算", actor="wxy", reason="不符合实际",
            category="change")
        discussion_dir = self.target / "discussion" / "20261222-141108-demo"
        write_json(discussion_dir / "blackboard.json", {
            "idea": GPA_IDEA, "constraints": [], "claims": [], "objections": [],
            "assumptions": [], "options": [], "stances": {}, "decisions": [],
            "open_questions": [], "responses": [], "reviews": [],
            "stage": "critique", "round": 1, "version": 1,
            "baseline": {"version": 1, "issues": [], "reviews": [], "revisions": [],
                         "status": "draft"},
        })
        payload = load_run(self.base, self.target.name)
        self.assertIsNotNone(payload)
        human_inputs = payload["discussion"]["human_inputs"]
        self.assertEqual(len(human_inputs), 1)
        self.assertEqual(human_inputs[0]["id"], record["id"])
        self.assertEqual(human_inputs[0]["category"], "change")
        self.assertEqual(human_inputs[0]["status"], "received")


class ChangeRequestResumeIntegrationTest(unittest.TestCase):
    def _checkpoint(self, target, baseline, issues=None):
        baseline.status = "draft"
        if issues:
            baseline.issues = copy.deepcopy(issues)
        board = Blackboard(baseline.idea, baseline.constraints)
        board.baseline = baseline.to_json()
        board.stage = "critique"
        events = EventLog()
        events.stage = "critique"
        return save_checkpoint(
            target, board, events, idea=baseline.idea,
            constraints=baseline.constraints, answers={}, options=[],
            max_rounds=2, threshold=0.7, created_at="2026-12-22T00:00:00+08:00",
            agent_name="mock", warnings=[])

    def test_resume_preview_confirm_review_publish_and_no_reapply(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            target.mkdir()
            baseline = make_baseline(issues=[{
                "id": "ISS-001", "role": "ba", "round": 1,
                "requirement_id": "R-03", "field": "general", "kind": "defect",
                "text": "旧问题指向绩点决定", "status": "resolved",
                "target_refs": ["BDEC-002.choice"], "requirement_refs": ["R-03"],
                "resolution": {"verified_by": "ba", "note": "旧复核"},
                "fix_attempts": 0, "failed_fixes": [],
            }])
            checkpoint = self._checkpoint(target, baseline)
            record, _ = ChangeRequestStore(target).submit(
                text="绩点制度变更：由4.0制改为5.0制", actor="测试人员",
                reason="教务要求")
            agent = ScriptedAgent(gpa_patch)
            before_calls = baseline.budget["total_calls"]
            waiting = resume_final_gate(checkpoint, agent=agent, change_request_root=target)
            self.assertEqual(waiting.report.get("status"), "awaiting_human")
            self.assertTrue(waiting.report.get("awaiting_human_input"))
            pending = ChangeRequestStore(target).list()[0]
            self.assertEqual(pending["status"], "pending_confirmation")
            self.assertTrue(pending["preview"])
            stopped_baseline = read_json(target / "baseline.json")
            self.assertEqual(stopped_baseline["status"], "awaiting_human")
            self.assertEqual(stopped_baseline.get("stop_reason"), "awaiting_human_input")
            self.assertNotIn("五分制", next(row["choice"] for row in stopped_baseline["decisions"]
                                             if row["id"] == "BDEC-002"))

            pv = pending["preview"]
            ChangeRequestStore(target).confirm(
                record["id"], actor="测试人员",
                preview_id=pv["preview_id"], source_version=pv["source_version"],
                source_hash=pv["source_hash"])
            result = resume_final_gate(checkpoint, agent=agent, change_request_root=target)
            published = result.board.baseline
            self.assertEqual(published["version"], 4)
            self.assertEqual(published["status"], "published")
            self.assertTrue(published["gate"]["passed"])
            decision = next(row for row in published["decisions"]
                            if row["id"] == "BDEC-002")
            self.assertIn("五分制", decision["choice"])
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["status"], "applied")
            self.assertEqual(saved["resolution"]["via"], "candidate_patch")
            self.assertTrue(saved["resolution"]["verified_by"])
            self.assertGreater(saved["resolution"]["verified_by"], "")
            self.assertEqual(saved["applied_version"], published["version"])
            current_reviews = [row for row in published["reviews"]
                               if row.get("baseline_version") == published["version"]
                               and row.get("baseline_hash") == published["hash"]]
            self.assertGreaterEqual(len({row.get("role") for row in current_reviews}), 6)
            self.assertFalse(any(row.get("status") == "pending_verification"
                                 for row in published["issues"]))
            old_issue = next(row for row in published["issues"] if row["id"] == "ISS-001")
            self.assertEqual(old_issue["status"], "resolved")
            self.assertNotEqual(old_issue.get("resolution", {}).get("verified_by"),
                                "change_request")
            self.assertIn(record["id"], published["budget"]["applied_change_request_ids"])
            self.assertEqual(published["budget"]["max_total_calls"], 120)
            self.assertGreater(published["budget"]["total_calls"], before_calls)
            from ideaflow.baseline import Baseline as _Baseline
            updated = _Baseline.from_json(published)
            calls_before = len(agent.calls)
            self.assertEqual(process_pending_change_requests(
                target, updated, agent=agent), [])
            self.assertEqual(updated.version, published["version"])
            self.assertEqual(len(agent.calls), calls_before)

    def test_resume_batch_missing_issue_keeps_valid_candidate_and_fills_only_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            target.mkdir()
            baseline = make_baseline()
            issue1 = baseline._ensure_issue(
                role_id="ba", round_no=1, requirement_id="R-03",
                field_name="rules", kind="defect",
                text="规则一需要补充", consequence="规则缺失", suggestion="补规则一",
                severity="blocking", blocking=True,
                extra={"target_refs": ["R-03.rules"], "requirement_refs": ["R-03"],
                       "root_cause_key": "同一规则批次"})[0]
            issue2 = baseline._ensure_issue(
                role_id="ba", round_no=1, requirement_id="R-06",
                field_name="rules", kind="defect",
                text="规则二需要补充", consequence="规则缺失", suggestion="补规则二",
                severity="blocking", blocking=True,
                extra={"target_refs": ["R-06.rules"], "requirement_refs": ["R-06"],
                       "root_cause_key": "同一规则批次"})[0]
            checkpoint = self._checkpoint(target, baseline, baseline.issues)
            calls = []

            class BatchAgent(MockAgent):
                def respond(self, stage, role, context):
                    if stage == "revise_draft":
                        calls.append(copy.deepcopy(context))
                        issue_ids = [str(item) for item in context.get("issue_ids") or []]
                        if len(calls) == 1:
                            issue_id = issue_ids[0]
                            return {"revisions": [{
                                "issue_id": issue_id, "action": "accept",
                                "requirement_id": "R-03",
                                "changes": {"rules": ["绩点按新规则一计算"]},
                                "target_refs": ["R-03.rules"],
                                "requirement_refs": ["R-03"],
                                "reason": "补规则一", "proposed_resolution": "补规则一",
                                "verification": "核对规则一", "policy": "default",
                            }]}
                        remaining = [iid for iid in issue_ids if iid != issue1["id"]]
                        rows = []
                        for iid in remaining:
                            rows.append({
                                "issue_id": iid, "action": "accept",
                                "requirement_id": "R-06",
                                "changes": {"rules": ["默认主题由系统配置决定并持久化"]},
                                "target_refs": ["R-06.rules"],
                                "requirement_refs": ["R-06"],
                                "reason": "补规则二", "proposed_resolution": "补规则二",
                                "verification": "核对规则二", "policy": "default",
                            })
                        return {"revisions": rows}
                    return super().respond(stage, role, context)

            result = resume_final_gate(
                checkpoint, agent=BatchAgent(), change_request_root=target)
            published = result.board.baseline
            self.assertEqual(published["status"], "published")
            self.assertEqual(len(calls), 2)
            self.assertIn(issue1["id"], calls[0]["issue_ids"])
            self.assertIn(issue2["id"], calls[0]["issue_ids"])
            self.assertEqual(calls[1]["issue_ids"], [issue2["id"]])
            self.assertIn(issue1["id"], calls[1].get("accepted_issue_ids") or [])
            self.assertTrue(any(row["id"] == issue1["id"] and row["status"] == "resolved"
                                for row in published["issues"]))
            self.assertTrue(any(row["id"] == issue2["id"] and row["status"] == "resolved"
                                for row in published["issues"]))
            self.assertGreaterEqual(len(published["revisions"]), 2)


class ChangeRequestPipelineIntegrationTest(unittest.TestCase):
    @staticmethod
    def _raw_baseline():
        from ideaflow.baseline import mock_baseline_output
        fixture = make_baseline().to_json()
        raw = mock_baseline_output(GPA_IDEA, ["禁止使用云服务"])
        reqs = fixture["requirements"]
        for index, row in enumerate(reqs, 1):
            row["id"] = f"R-{index:02d}"
            row["acceptance_ids"] = [f"ACC-R-{index:02d}-01"]
        gpa_id = next(row["id"] for row in reqs if "绩点" in row["text"])
        theme_id = next(row["id"] for row in reqs if "界面主题" in row["text"])
        for decision in fixture["decisions"]:
            if "绩点" in decision["scope"]:
                decision["requirement_id"] = gpa_id
            elif "主题" in decision["scope"]:
                decision["requirement_id"] = theme_id
        fixture["decision_table"]["scope"] = "教务系统需求范围"
        raw.update(requirements=reqs, assumptions=fixture["assumptions"],
                   decisions=fixture["decisions"], decision_table=fixture["decision_table"],
                   constraints=fixture["constraints"])
        return raw

    def test_two_business_changes_preview_confirm_then_publish(self):
        from ideaflow.pipeline import run as run_discussion

        class PipelineChangeAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return self.raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    text = context["change_request"]["text"]
                    return gpa_patch(context) if "绩点" in text else theme_patch(context)
                return super().respond(stage, role, context)

        PipelineChangeAgent.raw_baseline = staticmethod(self._raw_baseline)
        cases = [
            ("绩点制度变更：由4.0制改为5.0制", "BDEC-002", "五分制"),
            ("界面主题改为深色", "BDEC-001", "深色"),
        ]
        for text, decision_id, expected in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / "run-1"
                submitted = {}

                def hook(event):
                    if (not submitted and event.get("type") == "substage_start"
                            and event.get("substage") == "critique"):
                        record, _ = ChangeRequestStore(target).submit(
                            text=text, actor="测试人员", reason="生产路径回归")
                        submitted.update(record)

                run_discussion(GPA_IDEA, target_dir=target, agent=PipelineChangeAgent(),
                               on_progress_event=hook)
                stopped = read_json(target / "baseline.json")
                self.assertEqual(stopped["status"], "awaiting_human")
                self.assertEqual(stopped["stop_reason"], "awaiting_human_input")
                pending = ChangeRequestStore(target).list()[0]
                self.assertEqual(pending["status"], "pending_confirmation")
                self.assertTrue(pending["preview"])
                self.assertFalse(any(row["id"] == decision_id
                                     and expected in str(row.get("choice") or "")
                                     for row in stopped["decisions"]))

                pv = pending["preview"]
                ChangeRequestStore(target).confirm(
                    pending["id"], actor="测试人员",
                    preview_id=pv["preview_id"], source_version=pv["source_version"],
                    source_hash=pv["source_hash"])
                resume_final_gate(target / "checkpoint.json", agent=PipelineChangeAgent(),
                                  change_request_root=target)
                baseline = read_json(target / "baseline.json")
                self.assertEqual(baseline["status"], "published")
                self.assertTrue(baseline["gate"]["passed"])
                self.assertGreaterEqual(baseline["version"], 2)
                decision = next(row for row in baseline["decisions"]
                                if row["id"] == decision_id)
                self.assertIn(expected, decision["choice"])
                self.assertTrue(any(row.get("change_request_id") == submitted["id"]
                                    for row in baseline["revisions"]))
                current_reviews = [row for row in baseline["reviews"]
                                   if row.get("baseline_version") == baseline["version"]
                                   and row.get("baseline_hash") == baseline["hash"]]
                self.assertGreaterEqual(len({row.get("role") for row in current_reviews}), 6)
                self.assertFalse(any(row.get("status") == "pending_verification"
                                     for row in baseline["issues"]))
                records = ChangeRequestStore(target).list()
                self.assertEqual(records[0]["status"], "applied")
                self.assertEqual(records[0]["candidate"]["status"], "passed")
                self.assertEqual(records[0]["applied_version"], baseline["version"])
                human_check = next(row for row in baseline["gate"]["checks"]
                                   if row["key"] == "human_inputs_aligned")
                self.assertTrue(human_check["passed"], human_check)
                summary = baseline["budget"]["human_inputs"]
                self.assertEqual(summary["aligned_sequence"], 1)
                self.assertEqual(summary["max_sequence"], 1)

    def test_pre_draft_input_is_not_marked_applied_before_preview_confirmation(self):
        from ideaflow.pipeline import run as run_discussion

        raw_baseline = self._raw_baseline
        seen_inputs = []

        class PreDraftAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    seen_inputs.append(copy.deepcopy(context.get("human_inputs")))
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return gpa_patch(context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            target.mkdir()
            record, _ = ChangeRequestStore(target).submit(
                text="绩点按五分制来算", actor="测试人员", reason="补充要求")
            run_discussion(GPA_IDEA, target_dir=target, agent=PreDraftAgent())
            # 初稿上下文不再提前消费输入，也不会伪造“已落实/已复核”。
            self.assertTrue(seen_inputs and not seen_inputs[0])
            pending = ChangeRequestStore(target).list()[0]
            self.assertEqual(pending["status"], "pending_confirmation")
            self.assertIsNone(pending.get("applied_version"))
            self.assertIsNone(pending.get("resolution"))
            stopped = read_json(target / "baseline.json")
            self.assertEqual(stopped["status"], "awaiting_human")
            self.assertEqual(stopped["stop_reason"], "awaiting_human_input")
            self.assertFalse((target / "snapshot.json").exists())
            preview = pending["preview"]
            ChangeRequestStore(target).confirm(
                record["id"], actor="测试人员", preview_id=preview["preview_id"],
                source_version=preview["source_version"], source_hash=preview["source_hash"])
            resume_final_gate(target / "checkpoint.json", agent=PreDraftAgent(),
                              change_request_root=target)
            baseline = read_json(target / "baseline.json")
            self.assertEqual(baseline["status"], "published")
            decision = next(row for row in baseline["decisions"]
                            if row["id"] == "BDEC-002")
            self.assertIn("五分制", decision["choice"])
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["status"], "applied")
            self.assertEqual(saved["resolution"]["via"], "candidate_patch")
            self.assertNotEqual(saved["resolution"]["via"], "initial_draft")
            self.assertTrue(saved["resolution"]["verified_by"])
            human_check = next(row for row in baseline["gate"]["checks"]
                               if row["key"] == "human_inputs_aligned")
            self.assertTrue(human_check["passed"], human_check)

    def test_format_failure_blocks_old_baseline_publication(self):
        from ideaflow.pipeline import run as run_discussion

        raw_baseline = self._raw_baseline

        class BadFormatAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return {"revisions": [{
                        "issue_id": context["issues"][0]["id"], "action": "accept",
                        "requirement_id": "R-03",
                        "requirement_changes": {"R-03": {"acceptance": ["整表验收文本"]}},
                        "reason": "格式错误的补丁", "proposed_resolution": "x",
                        "verification": "x",
                    }]}
                return super().respond(stage, role, context)

        class ValidAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return gpa_patch(context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            submitted = {}

            def hook(event):
                if (not submitted and event.get("type") == "substage_start"
                        and event.get("substage") == "critique"):
                    record, _ = ChangeRequestStore(target).submit(
                        text="绩点制度变更：由4.0制改为5.0制", actor="测试人员",
                        reason="生产路径回归")
                    submitted.update(record)

            run_discussion(GPA_IDEA, target_dir=target, agent=BadFormatAgent(),
                           on_progress_event=hook)
            baseline = read_json(target / "baseline.json")
            self.assertEqual(baseline["status"], "stopped")
            self.assertEqual(baseline["stop_reason"], "human_input_blocked")
            self.assertFalse(baseline["gate"]["passed"])
            human_check = next(row for row in baseline["gate"]["checks"]
                               if row["key"] == "human_inputs_aligned")
            self.assertFalse(human_check["passed"])
            decision = next(row for row in baseline["decisions"]
                            if row["id"] == "BDEC-002")
            self.assertNotIn("五分制", decision["choice"])
            self.assertFalse((target / "snapshot.json").exists())
            self.assertFalse((target / "spec.json").exists())
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["id"], submitted["id"])
            self.assertEqual(saved["status"], "blocked")
            self.assertEqual(saved["failure_stage"], "candidate_format")
            self.assertEqual(saved["candidate"]["status"], "format_invalid")
            self.assertIsNone(saved.get("applied_version"))
            self.assertIsNone(saved.get("preview"))

            with self.assertRaises(ContractError) as caught:
                resume_final_gate(target / "checkpoint.json", agent=ValidAgent(),
                                  change_request_root=target)
            self.assertEqual(caught.exception.code, "REQUIREMENT_GATE_FAILED")
            after = read_json(target / "baseline.json")
            self.assertEqual(after["status"], "stopped")
            self.assertEqual(after["stop_reason"], "human_input_blocked")
            saved_after = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved_after["status"], "blocked")
            self.assertFalse((target / "snapshot.json").exists())
            self.assertFalse((target / "spec.json").exists())

    def test_suggestion_not_adopted_does_not_block_pipeline_publication(self):
        from ideaflow.pipeline import run as run_discussion

        raw_baseline = self._raw_baseline

        class SuggestionAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return {"not_adopted": True, "reason": "当前默认主题已满足范围"}
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            submitted = {}

            def hook(event):
                if (not submitted and event.get("type") == "substage_start"
                        and event.get("substage") == "critique"):
                    record, _ = ChangeRequestStore(target).submit(
                        text="建议把主题改为深色", actor="测试人员", reason="个人偏好",
                        category="suggestion")
                    submitted.update(record)

            run_discussion(GPA_IDEA, target_dir=target, agent=SuggestionAgent(),
                           on_progress_event=hook)
            baseline = read_json(target / "baseline.json")
            self.assertEqual(baseline["status"], "published")
            self.assertTrue(baseline["gate"]["passed"])
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["id"], submitted["id"])
            self.assertEqual(saved["status"], "not_adopted")
            self.assertEqual(saved["conclusion_reason"], "当前默认主题已满足范围")
            self.assertEqual(saved["candidate"]["status"], "not_adopted")
            human_check = next(row for row in baseline["gate"]["checks"]
                               if row["key"] == "human_inputs_aligned")
            self.assertTrue(human_check["passed"], human_check)

    def test_input_received_before_publish_is_confirmed_before_publication(self):
        from ideaflow.pipeline import run as run_discussion

        raw_baseline = self._raw_baseline

        class ThemeAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return theme_patch(context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            submitted = {}

            def hook(event):
                if (not submitted and event.get("type") == "substage_start"
                        and event.get("substage") == "gate"):
                    record, _ = ChangeRequestStore(target).submit(
                        text="界面主题改为深色", actor="测试人员", reason="发布前到达")
                    submitted.update(record)

            run_discussion(GPA_IDEA, target_dir=target, agent=ThemeAgent(),
                           on_progress_event=hook)
            stopped = read_json(target / "baseline.json")
            self.assertEqual(stopped["status"], "awaiting_human")
            self.assertEqual(stopped["stop_reason"], "awaiting_human_input")
            pending = ChangeRequestStore(target).list()[0]
            self.assertEqual(pending["id"], submitted["id"])
            self.assertEqual(pending["status"], "pending_confirmation")
            self.assertFalse((target / "snapshot.json").exists())
            self.assertNotIn("深色", next(row["choice"] for row in stopped["decisions"]
                                           if row["id"] == "BDEC-001"))
            pv = pending["preview"]
            ChangeRequestStore(target).confirm(
                pending["id"], actor="测试人员",
                preview_id=pv["preview_id"], source_version=pv["source_version"],
                source_hash=pv["source_hash"])
            resume_final_gate(target / "checkpoint.json", agent=ThemeAgent(),
                              change_request_root=target)
            baseline = read_json(target / "baseline.json")
            self.assertEqual(baseline["status"], "published")
            self.assertEqual(baseline["version"], 2)
            decision = next(row for row in baseline["decisions"]
                            if row["id"] == "BDEC-001")
            self.assertIn("深色", decision["choice"])
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["status"], "applied")
            self.assertEqual(saved["applied_version"], 2)
            human_check = next(row for row in baseline["gate"]["checks"]
                               if row["key"] == "human_inputs_aligned")
            self.assertTrue(human_check["passed"], human_check)

    def test_input_after_publish_creates_next_version_without_rewriting_old(self):
        from ideaflow.pipeline import run as run_discussion

        raw_baseline = self._raw_baseline

        class ThemeAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return theme_patch(context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-1"
            run_discussion(GPA_IDEA, target_dir=target, agent=ThemeAgent())
            v1_path = target / "baseline.v1.json"
            self.assertTrue(v1_path.exists())
            v1_before = read_json(v1_path)
            record, _ = ChangeRequestStore(target).submit(
                text="界面主题改为深色", actor="测试人员", reason="发布后新输入")
            waiting = resume_final_gate(target / "checkpoint.json", agent=ThemeAgent(),
                                        change_request_root=target)
            self.assertEqual(waiting.report.get("status"), "awaiting_human")
            pending = ChangeRequestStore(target).list()[0]
            self.assertEqual(pending["status"], "pending_confirmation")
            self.assertEqual(read_json(v1_path), v1_before)
            pv = pending["preview"]
            ChangeRequestStore(target).confirm(
                record["id"], actor="测试人员",
                preview_id=pv["preview_id"], source_version=pv["source_version"],
                source_hash=pv["source_hash"])
            resume_final_gate(target / "checkpoint.json", agent=ThemeAgent(),
                              change_request_root=target)
            updated = read_json(target / "baseline.json")
            self.assertEqual(updated["status"], "published")
            self.assertEqual(updated["version"], 2)
            decision = next(row for row in updated["decisions"]
                            if row["id"] == "BDEC-001")
            self.assertIn("深色", decision["choice"])
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["id"], record["id"])
            self.assertEqual(saved["status"], "applied")
            self.assertEqual(saved["applied_version"], updated["version"])
            self.assertEqual(read_json(v1_path), v1_before)
            self.assertEqual(read_json(v1_path)["version"], 1)

class WaitingPreviewRecoveryTest(unittest.TestCase):
    def _fixture(self, *, prefix="req_wait", complete_product=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        target = base / prefix
        target.mkdir()
        baseline = make_baseline()
        if complete_product:
            baseline.product["delivery_contract"] = copy.deepcopy(DELIVERY_CONTRACT)
        baseline.status = "draft"
        baseline.version = 3
        baseline.budget["total_calls"] = 7
        baseline.budget["max_total_calls"] = 120
        write_json(target / "baseline.json", baseline.to_json())
        cr_store = ChangeRequestStore(target)
        record, _ = cr_store.submit(
            text="界面主题改为深色", actor="测试员", reason="验证等待恢复")
        process_pending_change_requests(
            target, baseline, round_no=1, agent=ScriptedAgent(theme_patch))
        sync_human_inputs(target, baseline)
        write_json(target / "baseline.json", baseline.to_json())
        board = Blackboard(baseline.idea, baseline.constraints)
        board.baseline = baseline.to_json()
        board.stage = "critique"
        board.round = 1
        events = EventLog()
        events.stage = "critique"
        checkpoint = save_checkpoint(
            target, board, events, idea=baseline.idea, constraints=baseline.constraints,
            answers={}, options=[], max_rounds=2, threshold=0.7,
            created_at="2026-12-22T00:00:00+08:00", agent_name="mock", warnings=[])
        server = make_server("127.0.0.1", 0, base, quiet=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(lambda: self._stop_server(server, thread))
        job_store = server.job_store
        job = job_store.create(
            idea=baseline.idea, constraints=[], answers={}, max_rounds=2, threshold=0.7,
            flow="spec", live=True, backend="api")
        job_store.attach_run(job, target.name, target)
        job.state = "awaiting_human"
        job.waiting_type = "change_preview"
        job.waiting_message = "修改预览已生成，请确认、补充或撤回。"
        job.checkpoint = checkpoint
        job.result = {
            "flow": "spec", "run_id": target.name, "status": "awaiting_human",
            "awaiting_human_input": True, "waiting_type": "change_preview",
            "waiting_message": job.waiting_message, "baseline": baseline.to_json(),
            "discussion": {"human_inputs": cr_store.list()},
        }
        job.persist()
        agent = ScriptedAgent(theme_patch)
        job_store._agent = lambda _job: agent
        return server, target, job_store, job, record, cr_store, baseline

    @staticmethod
    def _stop_server(server, thread):
        server.shutdown()
        server.server_close()
        thread.join(3)

    def _request(self, server, method, path, payload=None):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            body = (json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    if payload is not None else None)
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def _wait_job(self, server, job_id, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            status, body = self._request(server, "GET", "/api/job?id=" + job_id)
            self.assertEqual(status, 200, body)
            last = body["job"]
            if predicate(last):
                return last
            time.sleep(0.05)
        self.fail(f"job did not reach expected state: {last}")

    def test_specflow_waiting_result_is_not_failure_and_skips_snapshot_spec(self):
        from ideaflow.specflow import run as run_spec
        raw_baseline = ChangeRequestPipelineIntegrationTest._raw_baseline

        class Agent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    return raw_baseline()
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return theme_patch(context)
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "run-wait"
            target.mkdir()
            submitted = {}

            def hook(event):
                if (not submitted and event.get("type") == "substage_start"
                        and event.get("substage") == "critique"):
                    record, _ = ChangeRequestStore(target).submit(
                        text="界面主题改为深色", actor="测试员", reason="验证等待")
                    submitted.update(record)

            result = run_spec(GPA_IDEA, out_dir=Path(folder), target_dir=target,
                              agent=Agent(), discuss=True, on_progress_event=hook)
            payload = result.payload
            self.assertEqual(payload["status"], "awaiting_human")
            self.assertTrue(payload["awaiting_human_input"])
            self.assertEqual(payload["waiting_type"], "change_preview")
            self.assertEqual(payload["waiting_message"], "修改预览已生成，请确认、补充或撤回。")
            self.assertFalse((target / "snapshot.json").exists())
            self.assertFalse((target / "spec.json").exists())
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["status"], "pending_confirmation")
            self.assertTrue(saved["preview"])

    def test_confirm_requires_preview_identity_and_rejects_stale_baseline(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "run"
        root.mkdir()
        baseline = make_baseline()
        write_json(root / "baseline.json", baseline.to_json())
        store = ChangeRequestStore(root)
        record, _ = store.submit(text="界面主题改为深色", actor="测试员", reason="验证")
        process_pending_change_requests(
            root, baseline, round_no=1, agent=ScriptedAgent(theme_patch))
        saved = store.list()[0]
        preview = saved["preview"]
        with self.assertRaises(ContractError) as missing:
            store.confirm(saved["id"], actor="确认人", preview_id=preview["preview_id"])
        self.assertEqual(missing.exception.code, "INVALID_FIELD")
        with self.assertRaises(ContractError) as wrong:
            store.confirm(saved["id"], actor="确认人", preview_id="PV-wrong",
                          source_version=preview["source_version"],
                          source_hash=preview["source_hash"])
        self.assertEqual(wrong.exception.code, "STALE_PREVIEW")
        baseline.version = 4
        baseline.requirement("R-06")["rules"] = ["默认主题由系统配置决定并保存选择"]
        write_json(root / "baseline.json", baseline.to_json())
        with self.assertRaises(ContractError) as stale:
            store.confirm(saved["id"], actor="确认人", preview_id=preview["preview_id"],
                          source_version=preview["source_version"],
                          source_hash=preview["source_hash"])
        self.assertEqual(stale.exception.code, "STALE_PREVIEW")
        untouched = store.list()[0]
        self.assertEqual(untouched["status"], "pending_confirmation")
        self.assertEqual((untouched.get("confirmation") or {}).get("status"), "pending")

    def test_concurrent_confirm_only_one_mutation_and_apply_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "run"
        root.mkdir()
        baseline = make_baseline()
        write_json(root / "baseline.json", baseline.to_json())
        store = ChangeRequestStore(root)
        record, _ = store.submit(text="界面主题改为深色", actor="测试员", reason="验证")
        agent = ScriptedAgent(theme_patch)
        process_pending_change_requests(root, baseline, round_no=1, agent=agent)
        preview = store.list()[0]["preview"]
        results = []
        errors = []
        barrier = threading.Barrier(5)

        def worker():
            try:
                barrier.wait()
                results.append(store.confirm(
                    record["id"], actor="确认人", preview_id=preview["preview_id"],
                    source_version=preview["source_version"],
                    source_hash=preview["source_hash"]))
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(sum(1 for _, changed in results if changed), 1)
        applied = process_pending_change_requests(root, baseline, round_no=2, agent=agent)
        self.assertEqual(len(applied), 1)
        self.assertEqual(baseline.version, 4)
        again, changed = store.confirm(
            record["id"], actor="确认人", preview_id=preview["preview_id"],
            source_version=preview["source_version"],
            source_hash=preview["source_hash"])
        self.assertFalse(changed)
        self.assertEqual(store.list()[0]["status"], "candidate_pending_review")
        self.assertEqual(process_pending_change_requests(
            root, baseline, round_no=3, agent=agent), [])
        self.assertEqual(baseline.version, 4)

    def test_two_inputs_are_processed_in_order_against_new_version(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "run"
        root.mkdir()
        baseline = make_baseline()
        write_json(root / "baseline.json", baseline.to_json())
        store = ChangeRequestStore(root)
        first, _ = store.submit(text="界面主题改为深色", actor="测试员", reason="先改深色")
        second, _ = store.submit(text="界面主题改为蓝色", actor="测试员", reason="再改蓝色")
        def two_step_patch(context, call=0):
            if call == 1:
                return theme_patch(context)
            patch = theme_patch(context)
            revision = patch["revisions"][0]
            revision["decision_updates"][0]["choice"] = "默认采用蓝色主题"
            revision["decision_table"] = {"theme": "蓝色"}
            revision["supersedes_input_ids"] = [first["id"]]
            revision["supersede_reason"] = "用户明确要求将默认主题由深色改为蓝色"
            return patch

        agent = ScriptedAgent(two_step_patch)
        process_pending_change_requests(root, baseline, round_no=1, agent=agent)
        rows = {row["id"]: row for row in store.list()}
        self.assertEqual(rows[first["id"]]["status"], "pending_confirmation")
        self.assertEqual(rows[second["id"]]["status"], "received")
        first_preview = rows[first["id"]]["preview"]
        store.confirm(first["id"], actor="确认人", preview_id=first_preview["preview_id"],
                      source_version=first_preview["source_version"],
                      source_hash=first_preview["source_hash"])
        process_pending_change_requests(root, baseline, round_no=2, agent=agent)
        write_json(root / "baseline.json", baseline.to_json())
        rows = {row["id"]: row for row in store.list()}
        self.assertEqual(rows[first["id"]]["status"], "candidate_pending_review")
        self.assertEqual(rows[second["id"]]["status"], "pending_confirmation")
        self.assertEqual(rows[second["id"]]["preview"]["source_version"], 4)
        self.assertEqual(baseline.version, 4)

        def theme_blue(context, _call=0):
            patch = theme_patch(context)
            revision = patch["revisions"][0]
            revision["decision_updates"][0]["choice"] = "默认采用蓝色主题"
            revision["decision_table"] = {"theme": "蓝色"}
            revision["supersedes_input_ids"] = [first["id"]]
            revision["supersede_reason"] = "用户明确要求将默认主题由深色改为蓝色"
            return patch

        blue_agent = ScriptedAgent(theme_blue)
        second_preview = rows[second["id"]]["preview"]
        store.confirm(second["id"], actor="确认人",
                      preview_id=second_preview["preview_id"],
                      source_version=second_preview["source_version"],
                      source_hash=second_preview["source_hash"])
        applied = process_pending_change_requests(
            root, baseline, round_no=3, agent=blue_agent)
        self.assertEqual(len(applied), 1)
        rows = {row["id"]: row for row in store.list()}
        self.assertEqual(rows[second["id"]]["status"], "candidate_pending_review")
        self.assertIn(first["id"], rows[second["id"]].get("supersedes") or [])
        self.assertEqual(rows[first["id"]]["status"], "superseded")
        self.assertEqual(rows[first["id"]]["superseded_by"], second["id"])
        decision = next(row for row in baseline.decisions if row["id"] == "BDEC-001")
        self.assertEqual(decision["choice"], "默认采用蓝色主题")

    def test_confirm_auto_resumes_waiting_job_only_once_and_preserves_budget(self):
        server, target, job_store, job, record, cr_store, baseline = self._fixture()
        preview = cr_store.list()[0]["preview"]
        status, body = self._request(server, "POST", "/api/req/suggestions", {
            "run_id": target.name, "action": "confirm_change",
            "change_request_id": record["id"], "actor": "确认人",
            "preview_id": preview["preview_id"],
            "source_version": preview["source_version"],
            "source_hash": preview["source_hash"],
        })
        self.assertEqual(status, 202, body)
        self.assertTrue(body.get("resumed"))
        self.assertEqual(body.get("job_id"), job.id)
        self.assertIn(body.get("state"), {"queued", "running"})
        self.assertFalse(body.get("existing"))
        status2, body2 = self._request(server, "POST", "/api/req/suggestions", {
            "run_id": target.name, "action": "confirm_change",
            "change_request_id": record["id"], "actor": "确认人",
            "preview_id": preview["preview_id"],
            "source_version": preview["source_version"],
            "source_hash": preview["source_hash"],
        })
        self.assertEqual(status2, 202, body2)
        self.assertEqual(body2.get("job_id"), job.id)
        self.assertEqual(len(job_store.jobs_for(target)), 1)
        self._wait_job(server, job.id, lambda row: row["state"] in {"done", "error"}
                       or (row["state"] == "awaiting_human"
                           and row.get("waiting_type") != "change_preview"))
        final_baseline = read_json(target / "baseline.json")
        self.assertEqual(final_baseline["status"], "published")
        saved = cr_store.list()[0]
        self.assertEqual(saved["status"], "applied")
        self.assertEqual(saved["applied_version"], 4)
        self.assertEqual(final_baseline["budget"]["max_total_calls"], 120)
        self.assertGreaterEqual(final_baseline["budget"]["total_calls"], 7)

    def test_server_active_job_is_not_duplicated_by_confirm(self):
        server, target, job_store, job, record, cr_store, baseline = self._fixture()
        with job_store.lock:
            job.state = "running"
            job.waiting_type = ""
            job._worker = None
        preview = cr_store.list()[0]["preview"]
        status, body = self._request(server, "POST", "/api/req/suggestions", {
            "run_id": target.name, "action": "confirm_change",
            "change_request_id": record["id"], "actor": "确认人",
            "preview_id": preview["preview_id"],
            "source_version": preview["source_version"],
            "source_hash": preview["source_hash"],
        })
        self.assertEqual(status, 202, body)
        self.assertTrue(body.get("existing"))
        self.assertEqual(body.get("job_id"), job.id)
        self.assertEqual(body.get("state"), "running")
        self.assertEqual(len(job_store.jobs_for(target)), 1)

    def test_server_supplement_regenerates_preview_and_withdraw_resumes(self):
        server, target, job_store, job, record, cr_store, baseline = self._fixture(prefix="req_supp")
        old_preview = cr_store.list()[0]["preview"]
        status, body = self._request(server, "POST", "/api/req/suggestions", {
            "run_id": target.name, "action": "supplement_change",
            "change_request_id": record["id"], "actor": "测试员",
            "text": "同时保留浅色主题作为可选", "reason": "补充边界",
        })
        self.assertEqual(status, 202, body)
        self.assertEqual(body.get("job_id"), job.id)
        self.assertIn(body.get("state"), {"queued", "running"})
        final_job = self._wait_job(
            server, job.id,
            lambda row: row["state"] == "awaiting_human"
            and row.get("waiting_type") == "change_preview")
        self.assertEqual(final_job["state"], "awaiting_human")
        saved = cr_store.list()[0]
        self.assertEqual(saved["status"], "pending_confirmation")
        self.assertNotEqual(saved["preview"]["preview_id"], old_preview["preview_id"])
        self.assertTrue(saved.get("stale_previews"))

        status, body = self._request(server, "POST", "/api/req/suggestions", {
            "run_id": target.name, "action": "withdraw_change",
            "change_request_id": record["id"], "actor": "测试员", "reason": "撤回",
        })
        self.assertEqual(status, 202, body)
        self.assertEqual(body.get("job_id"), job.id)
        self._wait_job(server, job.id, lambda row: row["state"] in {"done", "error", "awaiting_human"})
        saved = cr_store.list()[0]
        self.assertEqual(saved["status"], "withdrawn")
        self.assertEqual(len(job_store.jobs_for(target)), 1)

    def test_production_job_waits_and_confirm_auto_resumes_same_job(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            target = base / "req_prod_wait"
            submitted = {}

            class Agent(MockAgent):
                def respond(self, stage, role, context):
                    if stage == "baseline":
                        return ChangeRequestPipelineIntegrationTest._raw_baseline()
                    if stage == "critique" and not submitted:
                        record, _ = ChangeRequestStore(target).submit(
                            text="界面主题改为深色", actor="测试员", reason="生产验证")
                        submitted.update(record)
                    if stage == "revise_draft" and context.get("task_view") == "change_request":
                        return theme_patch(context)
                    return super().respond(stage, role, context)

            server = make_server("127.0.0.1", 0, base, quiet=True)
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            self.addCleanup(lambda: self._stop_server(server, thread))
            job_store = server.job_store
            job_store._agent = lambda _job: Agent()
            job = job_store.create(
                idea=GPA_IDEA, constraints=[], answers={}, max_rounds=2, threshold=0.7,
                flow="spec", live=True, backend="api")
            job_store.attach_run(job, target.name, target)
            job_store.submit(job)
            waiting = self._wait_job(
                server, job.id,
                lambda row: row["state"] in {"awaiting_human", "done", "error"})
            self.assertEqual(waiting["state"], "awaiting_human", waiting)
            self.assertEqual(waiting.get("waiting_type"), "change_preview")
            self.assertIsNone(waiting.get("error"))
            self.assertEqual((waiting.get("result") or {}).get("status"), "awaiting_human")
            self.assertEqual((waiting.get("result") or {}).get("waiting_message"),
                             "修改预览已生成，请确认、补充或撤回。")
            self.assertFalse((target / "snapshot.json").exists())
            self.assertFalse((target / "spec.json").exists())
            record = ChangeRequestStore(target).list()[0]
            self.assertEqual(record["status"], "pending_confirmation")
            preview = record["preview"]
            status, body = self._request(server, "POST", "/api/req/suggestions", {
                "run_id": target.name, "action": "confirm_change",
                "change_request_id": record["id"], "actor": "确认人",
                "preview_id": preview["preview_id"],
                "source_version": preview["source_version"],
                "source_hash": preview["source_hash"],
            })
            self.assertEqual(status, 202, body)
            self.assertEqual(body.get("job_id"), job.id)
            self.assertIn(body.get("state"), {"queued", "running"})
            final_job = self._wait_job(
                server, job.id,
                lambda row: row["state"] in {"done", "awaiting_human", "error"})
            self.assertEqual(final_job["state"], "done", final_job.get("error"))
            self.assertTrue((target / "snapshot.json").exists())
            self.assertTrue((target / "spec.json").exists())
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["status"], "applied")
            self.assertEqual(len(job_store.jobs_for(target)), 1)

    def test_server_stale_preview_error_dispatches_refresh_and_keeps_new_baseline(self):
        server, target, job_store, job, record, cr_store, baseline = self._fixture(
            prefix="req_stale")
        old_preview = cr_store.list()[0]["preview"]
        baseline.version = 4
        baseline.requirement("R-06")["rules"] = ["默认主题由系统配置决定并保存选择"]
        write_json(target / "baseline.json", baseline.to_json())
        checkpoint_path = job.checkpoint
        checkpoint_data = read_json(checkpoint_path)
        checkpoint_data["board"]["baseline"] = baseline.to_json()
        write_json(checkpoint_path, checkpoint_data)
        status, body = self._request(server, "POST", "/api/req/suggestions", {
            "run_id": target.name, "action": "confirm_change",
            "change_request_id": record["id"], "actor": "确认人",
            "preview_id": old_preview["preview_id"],
            "source_version": old_preview["source_version"],
            "source_hash": old_preview["source_hash"],
        })
        self.assertEqual(status, 409, body)
        error = body.get("error") or {}
        self.assertEqual(error.get("code"), "STALE_PREVIEW")
        self.assertEqual(error.get("job_id"), job.id)
        refreshed = self._wait_job(
            server, job.id,
            lambda row: row["state"] == "awaiting_human"
            and row.get("waiting_type") == "change_preview")
        self.assertEqual(refreshed["state"], "awaiting_human")
        saved = cr_store.list()[0]
        self.assertEqual(saved["status"], "pending_confirmation")
        self.assertNotEqual(saved["preview"]["preview_id"], old_preview["preview_id"])
        self.assertEqual(saved["preview"]["source_version"], 4)
        self.assertTrue(saved.get("stale_previews"))
        current = read_json(target / "baseline.json")
        self.assertEqual(current["version"], 4)
        self.assertEqual(current["decisions"][0]["choice"], "默认采用浅色主题")

    def test_confirm_after_waiting_job_lost_from_memory_resumes_from_disk_once(self):
        server, target, job_store, job, record, cr_store, baseline = self._fixture(
            prefix="req_restart", complete_product=True)
        old_job_id = job.id
        preview = cr_store.list()[0]["preview"]
        job_meta = job_store.checkpoints.directory(target.name) / "job_meta.json"
        meta = read_json(job_meta)
        meta.pop("idea", None)
        write_json(job_meta, meta)
        restarted = make_server("127.0.0.1", 0, target.parent, quiet=True)
        thread = threading.Thread(target=restarted.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(lambda: self._stop_server(restarted, thread))
        fresh_store = restarted.job_store
        self.assertEqual(fresh_store.jobs_for(target), [])
        fresh_store._agent = lambda _job: ScriptedAgent(theme_patch)
        with patch.dict(os.environ, {"AI_API_KEY": "test-key"}):
            status, body = self._request(restarted, "POST", "/api/req/suggestions", {
                "run_id": target.name, "action": "confirm_change",
                "change_request_id": record["id"], "actor": "确认人",
                "preview_id": preview["preview_id"],
                "source_version": preview["source_version"],
                "source_hash": preview["source_hash"],
            })
        self.assertEqual(status, 202, body)
        self.assertTrue(body.get("resumed"))
        self.assertFalse(body.get("existing"))
        self.assertNotEqual(body.get("job_id"), old_job_id)
        self.assertIn(body.get("state"), {"queued", "running"})
        final_job = self._wait_job(
            restarted, body["job_id"],
            lambda row: row["state"] in {"done", "error", "awaiting_human"})
        self.assertEqual(final_job["state"], "done", final_job.get("error"))
        self.assertEqual(len(fresh_store.jobs_for(target)), 1)
        saved = cr_store.list()[0]
        self.assertEqual(saved["status"], "applied")
        self.assertEqual(saved["applied_version"], 4)
        current = read_json(target / "baseline.json")
        self.assertEqual(current["status"], "published")
        self.assertEqual(current["version"], 4)
        self.assertEqual(current["budget"]["max_total_calls"], 120)


class DraftRecoverySourceTest(unittest.TestCase):
    def _complete_req(self, rid, text):
        return normalize_requirement({
            "id": rid, "name": text[:20], "text": text, "user_goal": text,
            "priority": "must", "actors": ["教师"], "preconditions": [],
            "external_dependencies": [], "trigger": "教师打开页面",
            "normal_flow": [text], "exceptions": ["输入缺失或非法时给出明确提示"],
            "rules": [f"按规则完成「{text[:10]}」"],
            "acceptance": [f"操作：按「{text[:10]}」执行 → 预期：显示对应结果"],
            "sources": ["idea"],
        }, req_id=rid, index=0)

    def _baseline_with_shell(self, *, shell_sources=("explicit:idea",)):
        baseline = make_baseline()
        baseline.status = "draft"
        baseline.version = 1
        baseline.issues = []
        baseline.reviews = []
        baseline.revisions = []
        baseline.budget = {"limit": 6, "total_calls": 7, "max_total_calls": 120,
                           "max_seconds": 3600}
        baseline.requirements = [
            self._complete_req("R-01", "教师查看自己教的班级和学生名单"),
            self._complete_req("R-02", "给当前学期的学生录入成绩并修改"),
            self._complete_req("R-03", "成绩按百分制录入，绩点按四分制计算"),
            self._complete_req("R-04", "班级成绩统计按平均分最高最低分展示"),
            self._complete_req("R-05", "界面主题可配置，页面导航明确并本地一键启动"),
        ]
        for decision in baseline.decisions:
            if decision.get("id") == "BDEC-001":
                decision["requirement_id"] = "R-05"
            elif decision.get("id") == "BDEC-002":
                decision["requirement_id"] = "R-03"
        shell = normalize_requirement({
            "id": "R-06", "name": "界面清晰好用",
            "text": "界面清晰好用，页面导航明确，本地一键启动就行",
            "user_goal": "界面清晰好用，页面导航明确，本地一键启动就行",
            "priority": "must", "actors": ["教师"], "trigger": "教师打开页面",
            "normal_flow": ["打开页面"], "exceptions": [], "rules": [], "acceptance": [],
            "sources": list(shell_sources),
        }, req_id="R-06", index=5)
        baseline.requirements.append(shell)
        return baseline

    def _write_batch_state(self, target, *, index_ids=None, batch_ids=None):
        ids = list(index_ids or ["R-01", "R-02", "R-03", "R-04", "R-05"])
        index = [{"id": rid, "name": f"需求 {rid}", "priority": "must"} for rid in ids]
        by_id = {rid: self._complete_req(rid, f"教务功能 {rid} 的完整说明") for rid in ids}
        batch_ids = list(batch_ids or [["R-01", "R-02"], ["R-03", "R-04"], ["R-05"]])
        batches = {
            f"B{position:02d}": {
                "batch_id": f"B{position:02d}", "requirement_ids": list(groups),
                "status": "done", "attempts": 1, "error": None,
            }
            for position, groups in enumerate(batch_ids, 1)
        }
        write_json(target / "initial_draft_batches.json", {
            "schema_version": 1, "source_version": 0, "outline": {},
            "requirement_index": index, "requirements_by_id": by_id,
            "batches": batches, "completed_batch_ids": list(batches),
            "batch_size": 2,
        })

    def _checkpoint(self, target, baseline):
        board = Blackboard(baseline.idea, baseline.constraints)
        board.baseline = baseline.to_json()
        board.stage = "critique"
        events = EventLog()
        events.stage = "critique"
        write_json(target / "baseline.json", baseline.to_json())
        return save_checkpoint(
            target, board, events, idea=baseline.idea, constraints=baseline.constraints,
            answers={}, options=[], max_rounds=2, threshold=0.7,
            created_at="2026-12-22T00:00:00+08:00", agent_name="mock", warnings=[])

    @staticmethod
    def _complete_shell_decision(context):
        todo = next(row for row in context.get("coverage_todos") or []
                    if row.get("requirement_id") == "R-06")
        text = str(todo.get("text") or "")
        return {"decisions": [{
            "id": todo["id"], "disposition": "completed",
            "reason": "按原话补全程序补充条目的全部字段",
            "requirement": {
                "name": "界面清晰且可导航", "text": text, "user_goal": text,
                "priority": "must", "actors": ["教师"], "preconditions": [],
                "external_dependencies": [], "trigger": "教师打开页面",
                "normal_flow": ["打开页面后可见清晰的导航与操作入口"],
                "exceptions": ["页面无法打开或数据读取失败时给出明确提示"],
                "rules": ["界面清晰，页面导航明确，本地一键启动"],
                "acceptance": ["操作：打开页面并导航 → 预期：界面清晰且显示当前位置"],
            },
        }]}

    def _resume_agent(self):
        test = self

        class Agent(MockAgent):
            def __init__(self):
                self.coverage_calls = []
                self.batch_calls = 0

            def respond(self, stage, role, context):
                if stage == "coverage":
                    self.coverage_calls.append(copy.deepcopy(context))
                    return test._complete_shell_decision(context)
                if stage == "baseline" and context.get("draft_task") == "requirement_batch":
                    self.batch_calls += 1
                if stage == "revise_draft" and context.get("task_view") == "change_request":
                    return theme_patch(context)
                return super().respond(stage, role, context)

        return Agent()

    def test_normalize_saves_coverage_todo_and_resolves_by_linking_or_complete_entry(self):
        from ideaflow.baseline import (apply_coverage_todo_decisions,
                                       normalize_baseline_output,
                                       normalize_coverage_todo_output)
        idea = "做一个加法计算器。必须支持负数运算。"
        raw = {
            "product": {
                "goal": idea, "target_users": ["普通用户"], "scenarios": ["计算"],
                "platform": ["命令行终端"], "non_goals": [], "launch_conditions": [],
                "delivery_contract": copy.deepcopy(DELIVERY_CONTRACT),
            },
            "requirements": [{
                "name": "正整数加法", "text": "计算两个正整数的和",
                "user_goal": "得到两个正整数之和", "priority": "must",
                "actors": ["普通用户"], "trigger": "用户输入算式",
                "normal_flow": ["输入两个正整数并确认"], "exceptions": ["非法输入给出错误提示"],
                "rules": ["按整数加法计算"], "acceptance": ["输入：2+3 → 预期：输出 5"],
                "sources": ["idea"],
            }],
            "assumptions": [], "decisions": [], "decision_table": {},
        }
        baseline = normalize_baseline_output(raw, idea=idea, constraints=[])
        self.assertEqual([row["id"] for row in baseline.requirements], ["R-01"])
        todos = baseline.budget["explicit_coverage_todos"]
        self.assertTrue(todos)
        self.assertTrue(all(todo["status"] == "pending" for todo in todos))
        self.assertTrue(any("负数" in todo["text"] for todo in todos))
        self.assertFalse(any("负数" in str(row.get("text") or "")
                             for row in baseline.requirements))
        self.assertFalse(next(row for row in baseline.evaluate_gate()["checks"]
                              if row["key"] == "explicit_coverage")["passed"])

        negative_todo = next(todo for todo in todos if "负数" in todo["text"])
        other_todo = next(todo for todo in todos if todo["id"] != negative_todo["id"])
        context = {
            "coverage_todos": copy.deepcopy(todos),
            "requirement_draft": {"product": baseline.product,
                                  "requirements": copy.deepcopy(baseline.requirements)},
            "requirement_ids": ["R-01"],
        }
        normalized = normalize_coverage_todo_output({
            "decisions": [
                {"id": other_todo["id"], "disposition": "linked",
                 "requirement_ids": ["R-01"], "reason": "现有计算器条目已包含该要求"},
                {"id": negative_todo["id"], "disposition": "new",
                 "reason": "原条目未覆盖负数运算，需要完整条目",
                 "requirement": {
                     "name": "负数运算", "text": negative_todo["text"],
                     "user_goal": "支持负数参与运算", "priority": "must",
                     "actors": ["普通用户"], "trigger": "用户输入负数算式",
                     "normal_flow": ["输入包含负数的算式并确认"],
                     "exceptions": ["非法输入给出明确错误提示"],
                     "rules": ["负数按数学规则参与运算"],
                     "acceptance": ["输入：-2+3 → 预期：输出 1"],
                 }},
            ],
        }, context=context)
        result = apply_coverage_todo_decisions(baseline, normalized["decisions"])
        self.assertEqual(result["created_requirement_ids"], ["R-02"])
        created = baseline.requirement("R-02")
        self.assertIn("必须支持负数运算", created["text"])
        self.assertEqual(created["sources"], ["explicit:idea"])
        self.assertEqual(len(created["acceptance"]), 1)
        self.assertTrue(all(todo["status"] == "resolved"
                            for todo in baseline.budget["explicit_coverage_todos"]))
        self.assertTrue(next(row for row in baseline.evaluate_gate()["checks"]
                             if row["key"] == "explicit_coverage")["passed"])

        with self.assertRaises(ContractError) as caught:
            normalize_coverage_todo_output({
                "decisions": [{
                    "id": negative_todo["id"], "disposition": "new",
                    "reason": "缺少验收",
                    "requirement": {
                        "name": "负数运算", "text": negative_todo["text"],
                        "user_goal": "支持负数", "priority": "must",
                        "actors": ["普通用户"], "trigger": "输入负数算式",
                        "normal_flow": ["输入负数算式"], "exceptions": ["非法输入提示"],
                        "rules": ["按规则计算"], "acceptance": [],
                    },
                }]}, context={"coverage_todos": [negative_todo],
                             "requirement_draft": {"product": baseline.product,
                                                   "requirements": []},
                             "requirement_ids": []})
        self.assertIn(caught.exception.code,
                      {"INCOMPLETE_REQUIREMENT", "INCOMPLETE_COVERAGE_REVIEW"})

    def test_program_added_incomplete_entry_skips_batch_recovery_and_resumes(self):
        with tempfile.TemporaryDirectory() as folder:
            for position, sources in enumerate([("explicit:idea",), ("coordinator",)]):
                with self.subTest(sources=sources):
                    target = Path(folder) / f"req_shell_complete_{position}"
                    target.mkdir()
                    baseline = self._baseline_with_shell(shell_sources=sources)
                    self._write_batch_state(target)
                    checkpoint = self._checkpoint(target, baseline)
                    agent = self._resume_agent()
                    result = resume_final_gate(checkpoint, agent=agent)
                    published = result.board.baseline
                    self.assertEqual(published["status"], "published")
                    self.assertTrue(published["gate"]["passed"])
                    self.assertEqual(agent.batch_calls, 0)
                    self.assertEqual(len(agent.coverage_calls), 1)
                    shell = next(row for row in published["requirements"]
                                 if row["id"] == "R-06")
                    self.assertEqual(shell["sources"], list(sources))
                    self.assertTrue(shell["acceptance"])
                    self.assertTrue(shell["exceptions"])

    def test_legacy_explicit_idea_shell_can_link_existing_entry_without_batch_source(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "req_shell_linked"
            target.mkdir()
            baseline = self._baseline_with_shell(shell_sources=("explicit:idea",))
            self._write_batch_state(target)
            checkpoint = self._checkpoint(target, baseline)

            class LinkAgent(MockAgent):
                def respond(self, stage, role, context):
                    if stage == "coverage":
                        todo = next(row for row in context["coverage_todos"]
                                    if row.get("requirement_id") == "R-06")
                        return {"decisions": [{
                            "id": todo["id"], "disposition": "linked",
                            "requirement_ids": ["R-05"],
                            "reason": "现有导航与一键启动条目已完整承载该原话",
                        }]}
                    return super().respond(stage, role, context)

            result = resume_final_gate(checkpoint, agent=LinkAgent())
            published = result.board.baseline
            self.assertEqual(published["status"], "published")
            self.assertFalse(any(row.get("id") == "R-06"
                                 for row in published["requirements"]))
            self.assertTrue(any(row.get("id") == "R-05"
                                for row in published["requirements"]))
            resolution = next(
                row for row in published["budget"]["explicit_coverage_todos"]
                if row.get("id") == "COV-R-06")["resolution"]
            self.assertEqual(resolution["removed_requirement_id"], "R-06")
            self.assertEqual(resolution["requirement_ids"], ["R-05"])

    def test_confirmed_preview_applies_before_shell_resolution_and_reviews(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "req_confirmed_with_shell"
            target.mkdir()
            baseline = self._baseline_with_shell(shell_sources=("explicit:idea",))
            self._write_batch_state(target)
            checkpoint = self._checkpoint(target, baseline)
            record, _ = ChangeRequestStore(target).submit(
                text="界面主题改为深色", actor="测试员", reason="验证确认恢复")
            preview_baseline = copy.deepcopy(baseline)
            process_pending_change_requests(
                target, preview_baseline, round_no=1, agent=ScriptedAgent(theme_patch))
            pending = ChangeRequestStore(target).list()[0]
            self.assertEqual(pending["status"], "pending_confirmation")
            preview = pending["preview"]
            ChangeRequestStore(target).confirm(
                record["id"], actor="确认人", preview_id=preview["preview_id"],
                source_version=preview["source_version"],
                source_hash=preview["source_hash"])
            agent = self._resume_agent()
            result = resume_final_gate(
                checkpoint, agent=agent, change_request_root=target)
            published = result.board.baseline
            self.assertEqual(published["status"], "published")
            self.assertTrue(published["gate"]["passed"])
            self.assertEqual(agent.batch_calls, 0)
            decision = next(row for row in published["decisions"]
                            if row["id"] == "BDEC-001")
            self.assertIn("深色", decision["choice"])
            saved = ChangeRequestStore(target).list()[0]
            self.assertEqual(saved["status"], "applied")
            self.assertGreaterEqual(saved["applied_version"], 2)
            self.assertEqual(saved["applied_version"],
                             saved.get("candidate_applied_version"))
            self.assertGreaterEqual(published["version"], saved["applied_version"])
            self.assertTrue(saved["progress_log"])
            steps = [entry.get("step") for entry in saved["progress_log"]]
            self.assertIn("confirmation_recorded", steps)
            self.assertIn("candidate_applied", steps)
            self.assertIn("review_passed", steps)
            current_reviews = [row for row in published["reviews"]
                               if row.get("baseline_version") == published["version"]
                               and row.get("baseline_hash") == published["hash"]]
            self.assertGreaterEqual(len({row.get("role") for row in current_reviews}), 6)

    def test_original_batch_corruption_is_still_detected(self):
        with tempfile.TemporaryDirectory() as folder:
            for mode, index_ids, batches in [
                ("index_missing", ["R-01", "R-02", "R-03", "R-04", "R-05"],
                 [["R-01", "R-02"], ["R-03", "R-04"], ["R-05"]]),
                ("batch_missing", ["R-01", "R-02", "R-03", "R-04", "R-05", "R-06"],
                 [["R-01", "R-02"], ["R-03", "R-04"]]),
            ]:
                with self.subTest(mode=mode):
                    target = Path(folder) / f"req_corrupt_{mode}"
                    target.mkdir()
                    baseline = self._baseline_with_shell(shell_sources=("idea",))
                    self._write_batch_state(target, index_ids=index_ids,
                                            batch_ids=batches)
                    checkpoint = self._checkpoint(target, baseline)
                    with self.assertRaises(ContractError) as caught:
                        resume_final_gate(checkpoint, agent=self._resume_agent())
                    self.assertEqual(caught.exception.code,
                                     "DRAFT_RECOVERY_UNAVAILABLE")

    def test_incomplete_new_requirement_cannot_publish(self):
        from ideaflow.baseline import Baseline, normalize_requirement
        baseline = self._baseline_with_shell(shell_sources=("explicit:idea",))
        incomplete = normalize_requirement({
            "id": "R-07", "name": "未完成新需求", "text": "新增一条不完整需求",
            "user_goal": "新增需求", "priority": "must", "actors": ["教师"],
            "trigger": "教师操作", "normal_flow": ["执行操作"],
            "exceptions": [], "rules": [], "acceptance": [],
            "sources": ["coordinator"],
        }, req_id="R-07", index=6)
        baseline.requirements.append(incomplete)
        gate = baseline.evaluate_gate()
        self.assertFalse(gate["passed"])
        self.assertFalse(next(row for row in gate["checks"]
                              if row["key"] == "acceptance_decidable")["passed"])
        with self.assertRaises(ContractError) as caught:
            baseline.publish()
        self.assertEqual(caught.exception.code, "REQUIREMENT_GATE_FAILED")

    def test_resume_keeps_confirmation_persists_failure_progress_and_no_reapply(self):
        from ideaflow import change_requests as change_requests_module
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "req_progress"
            target.mkdir()
            baseline = make_baseline()
            baseline.status = "draft"
            baseline.version = 1
            baseline.budget = {"limit": 6, "total_calls": 7,
                               "max_total_calls": 120, "max_seconds": 3600}
            self._checkpoint(target, baseline)
            record, _ = ChangeRequestStore(target).submit(
                text="界面主题改为深色", actor="测试员", reason="验证失败持久化")
            process_pending_change_requests(
                target, baseline, round_no=1, agent=ScriptedAgent(theme_patch))
            pending = ChangeRequestStore(target).list()[0]
            preview = pending["preview"]
            ChangeRequestStore(target).confirm(
                record["id"], actor="确认人", preview_id=preview["preview_id"],
                source_version=preview["source_version"],
                source_hash=preview["source_hash"])
            version_before = baseline.version
            max_calls_before = baseline.budget["max_total_calls"]
            calls_before = baseline.budget["total_calls"]
            with patch.object(change_requests_module, "_apply_candidate",
                              side_effect=RuntimeError("模拟内部异常")):
                process_pending_change_requests(
                    target, baseline, round_no=2, agent=ScriptedAgent(theme_patch))
            failed = ChangeRequestStore(target).list()[0]
            self.assertEqual(failed["status"], "pending_confirmation")
            self.assertEqual(failed["confirmation"]["status"], "confirmed")
            self.assertEqual(failed["progress"]["step"], "apply_internal_failure")
            self.assertEqual(failed["last_apply_failure"]["type"], "RuntimeError")
            self.assertEqual(failed["error_code"], "CHANGE_APPLY_INTERNAL_ERROR")
            self.assertNotIn("withdrawn", failed)
            self.assertEqual(baseline.version, version_before)
            self.assertEqual(baseline.budget["max_total_calls"], max_calls_before)
            self.assertEqual(baseline.budget["total_calls"], calls_before)

            process_pending_change_requests(
                target, baseline, round_no=2, agent=ScriptedAgent(theme_patch))
            recovered = ChangeRequestStore(target).list()[0]
            self.assertEqual(recovered["status"], "candidate_pending_review")
            self.assertEqual(recovered["confirmation"]["status"], "applied")
            steps = [entry.get("step") for entry in recovered["progress_log"]]
            self.assertIn("confirmation_recorded", steps)
            self.assertIn("candidate_applying", steps)
            self.assertIn("candidate_applied", steps)
            self.assertEqual(baseline.version, version_before + 1)
            self.assertEqual(baseline.budget["max_total_calls"], max_calls_before)
            self.assertGreaterEqual(baseline.budget["total_calls"], calls_before)

            applied_version = baseline.version
            rows = ChangeRequestStore(target)._load()
            rows[0]["status"] = "pending_confirmation"
            ChangeRequestStore(target)._save(rows)
            applied_again = process_pending_change_requests(
                target, baseline, round_no=3, agent=ScriptedAgent(theme_patch))
            self.assertEqual(applied_again, [])
            self.assertEqual(baseline.version, applied_version)
            reused = ChangeRequestStore(target).list()[0]
            self.assertEqual(reused["progress"]["step"],
                             "resume_reused_applied_candidate")
            self.assertEqual(
                baseline.budget["applied_change_request_ids"].count(record["id"]), 1)


if __name__ == "__main__":
    unittest.main()
