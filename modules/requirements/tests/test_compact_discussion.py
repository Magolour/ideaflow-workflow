"""从真实故障提炼的最小场景。所有模型请求均由本地测试桩回答。"""
import json
from pathlib import Path
import tempfile
import unittest

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.convergence import integrity_issues
from ideaflow.gate_ledger import GateLedger
from ideaflow.human_gate import prepare_human_gate
from ideaflow.pipeline import run, simple_local_task, require_resolved_blockers
from ideaflow.server import ApiError, _parse_generate


IDEA = "做一个只用 Python 标准库的命令行计算器，支持加减乘除，除零要报错。"


class CompactTest(unittest.TestCase):
    def test_empty_clarification_is_valid_but_other_stages_still_validate(self):
        board = Blackboard(IDEA)
        board.add_role_output({"role": "ba", "questions": []}, role_id="ba", stage="clarify")
        for stage, payload in [("diverge", {"questions": []}), ("clarify", {}),
                               ("clarify", {"questions": [], "question_diagnostics": ["bad"]})]:
            with self.assertRaises(ContractError):
                board.add_role_output({"role": "ba", **payload}, role_id="ba", stage=stage)

    def test_candidate_omissions_and_old_ledger(self):
        board = Blackboard(IDEA)
        ids = [f"CLM-{n:03d}" for n in range(1, 13)]
        board.options = [{"id": "OPT-A", "based_on": ids}]
        board.decisions = [{"based_on": ["CLM-013"]}]
        board.reviews = [{"claim": ref, "verdict": "omitted", "note": "仅适用于候选接口"} for ref in ids]
        board.objections = [{"id": f"OBJ-{n:03d}", "target": ref, "role": "system",
                             "status": "open", "severity": "blocking", "triage": "technical_error",
                             "text": "整合复核发现主张被omitted：仅适用于候选接口"}
                            for n, ref in enumerate(ids, 16)]
        self.assertFalse(integrity_issues(board))
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger(Path(folder) / "gate.json")
            ledger.sync_items(board.objections)
            for row in board.objections:
                ledger.fail(row["id"], "旧版本误阻断")
            prepare_human_gate(board, MockAgent(), EventLog(), ledger=ledger)
            self.assertFalse(ledger.failures())
            self.assertEqual(len(board.reviews), 12)
            self.assertTrue(all(r["triage"] == "advisory" for r in board.objections))
            require_resolved_blockers(board)
        for verdict in ("distorted", "omitted"):
            board.reviews.append({"claim": "CLM-013", "verdict": verdict, "note": "正式决策错误"})
            self.assertEqual([r["claim"] for r in integrity_issues(board)], ["CLM-013"])
            board.reviews.pop()

    def test_technical_revisions_need_matching_author_decision_and_evidence(self):
        from ideaflow.human_gate import _review_recommendation
        board = Blackboard(IDEA)
        board.claims = [{"id": "CLM-001", "role": "tech", "evidence": "rule",
                         "text": "统一用 Decimal 计算。"}]
        board.decisions = [{"id": "DEC-001", "based_on": ["CLM-001"], "decider": "AI 建议",
                            "choice": "整数采用 int，小数采用 Decimal。"}]
        accepted = {"id": "OBJ-001", "target": "CLM-001", "outcome": "accept",
                    "status": "resolved", "response": {"role": "tech"},
                    "resolution": "改用 int 和 Decimal 分流。"}
        board.objections = [accepted]
        note = "DEC-001 对 int 和 Decimal 分流，增加了实现成本，换来更好的整数精度。"
        board.reviews = [{"role": "tech", "claim": "CLM-001", "verdict": "distorted", "note": note}]
        issue = {"id": "OBJ-002", "role": "system", "target": "CLM-001",
                 "text": "整合复核发现主张被distorted：" + note}
        result = _review_recommendation(board, issue)
        self.assertEqual(result["basis_ids"], ["CLM-001", "OBJ-001", "DEC-001"])
        self.assertEqual(result["resolution"], board.decisions[0]["choice"])
        board.constraints = ["只能使用 Decimal"]
        self.assertIsNone(_review_recommendation(board, issue))
        board.constraints = []
        accepted["response"]["role"] = "user"
        self.assertIsNone(_review_recommendation(board, issue))
        board.objections = []
        self.assertIsNone(_review_recommendation(board, issue))

    def test_boundary_cases_are_carried_as_suggestions_without_inventing_results(self):
        from ideaflow.snapshot import build
        board = Blackboard(IDEA)
        board.claims = [{"id": "CLM-001", "role": "tech", "evidence": "rule",
                         "text": "联调验证负数和除数 `0`、`-0`、`0.0`，标准错误并返回非零退出码。"}]
        board.decisions = [{"id": "DEC-001", "based_on": ["CLM-001"], "decider": "AI 建议",
                            "choice": "除零时输出到标准错误，返回非零退出码。"}]
        note = "DEC-001 应补入 -0 和 0.0 的验收用例，检查标准错误和非零退出码。"
        board.reviews = [{"role": "tech", "claim": "CLM-001", "verdict": "omitted", "note": note}]
        board.objections = [{"id": "OBJ-001", "target": "CLM-001", "outcome": "accept",
                              "status": "resolved", "text": "补足用例", "response": {"role": "tech"},
                              "resolution": "将 `0`、`-0`、`0.0` 作除数，检查标准错误和非零退出码。"},
                             {"id": "OBJ-002", "target": "CLM-001", "role": "system",
                              "status": "open", "severity": "blocking",
                              "text": "整合复核发现主张被omitted：" + note}]
        prepare_human_gate(board, MockAgent(), EventLog())
        require_resolved_blockers(board)
        self.assertEqual(board.objections[-1]["owner"], "system:recommendation")
        snapshot = build(IDEA, board=board, include_candidates=False)
        self.assertTrue(any(item["priority"] == "should" and "-0" in item["text"]
                            and "0.0" in item["text"] for item in snapshot.items))

    def test_real_blocker_survives_compaction_and_reports_progress(self):
        board = Blackboard(IDEA)
        board.add_question("接口输入格式是什么？", source="tech")
        board.add_question("已批准的采购预算是多少元？", source="ba", blocking=True)
        progress = []

        class Broken(MockAgent):
            live = True

            def respond(self, stage, role, context):
                return {"items": [{"id": i["id"], "action": "engineering"} for i in context["items"]]}

        prepare_human_gate(board, Broken(), EventLog(), advisory_only=True, repair_attempts=1,
                           progress=progress.append)
        self.assertEqual(board.open_questions[0]["triage"], "advisory")
        self.assertEqual(board.open_questions[1]["triage"], "technical_error")
        self.assertTrue(any("修正" in s and "1/1" in s for s in progress))
        with self.assertRaises(ContractError):
            require_resolved_blockers(board)

    def test_review_repair_can_cite_accepted_revision_without_repeating_entire_review(self):
        from ideaflow.human_gate import validate_review

        board = Blackboard(IDEA)
        board.claims = [{"id": "CLM-014", "role": "risk", "text": "帮助应包含负数与带引号的乘法示例。"}]
        board.decisions = [{"id": "DEC-002", "scope": "命令行入口", "based_on": ["CLM-014"],
                            "decider": "AI 建议", "choice": "固定位置解析并单独处理帮助。"}]
        note = ("DEC-002 已采用固定位置解析，标准错误单独输出。"
                "过去的假设涉及参数预处理，帮助中缺少负数示例，并遗漏 OBJ-007 的目标 shell 验收。")
        board.reviews = [{"role": "risk", "claim": "CLM-014", "verdict": "omitted", "note": note}]
        board.objections = [
            {"id": "OBJ-007", "role": "tech", "severity": "major", "target": "CLM-014",
             "text": "乘法示例需要终端实测。", "status": "resolved", "outcome": "accept",
             "response": {"role": "risk"}, "resolution": "在目标 shell 验收带引号的乘法示例。"},
            {"id": "OBJ-017", "role": "system", "severity": "blocking", "target": "CLM-014",
             "text": "整合复核发现主张被omitted：" + note, "status": "open"},
        ]
        choice = "帮助补充负数示例，并在目标 shell 验收带引号的乘法示例。"
        recommendation = {"id": "OBJ-017", "action": "recommend", "resolution": choice,
                          "reason": "终端会先处理参数。", "verify_by": "运行示例并检查结果及退出状态。",
                          "basis_ids": ["CLM-014", "OBJ-007", "DEC-002"]}
        calls = []

        class ReviewAgent(MockAgent):
            def respond(self, stage, role, context):
                calls.append(stage)
                item, = context["items"]
                self_test.assertEqual(set(item["review_evidence"]), {"CLM-014", "DEC-002", "OBJ-007"})
                for bad in ({"basis_ids": ["OBJ-999"]}, {"basis_ids": ["IDEA"]},
                            {"resolution": "免费提供优先售后服务。"}, {"resolution": board.decisions[0]["choice"]}):
                    with self_test.assertRaises(ContractError):
                        validate_review({"items": [{**recommendation, **bad}]}, context)
                return {"items": [recommendation]}

        self_test = self
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger(Path(folder) / "gate.json")
            ledger.sync_items([board.objections[-1]])
            ledger.fail("OBJ-017", "旧版整理失败")
            prepare_human_gate(board, ReviewAgent(), EventLog(), ledger=ledger)
            self.assertFalse(ledger.failures())
            self.assertEqual(board.objections[-1]["resolution"], choice)
            self.assertEqual(board.objections[-1]["owner"], "system:recommendation")
            self.assertEqual(calls, ["human_review"])
            require_resolved_blockers(board)

    def test_complex_and_invalid_modes(self):
        self.assertTrue(simple_local_task(IDEA))
        self.assertFalse(simple_local_task(IDEA, ["登录用户需要通过网络同步记录"]))
        self.assertFalse(simple_local_task("建设一个校园二手交易平台"))
        with self.assertRaises(ApiError):
            _parse_generate({"idea": IDEA, "discussion_mode": "broken"})

    def simulate(self, mode="auto", inline=True):
        calls, logs = [], []
        def reply(messages, *args):
            request = json.loads(messages[1]["content"])
            stage, role, ctx = (request[k] for k in ("stage", "role", "context"))
            calls.append((stage, role))
            data = {"role": role, "questions": []}
            if stage == "diverge":
                data.update(claims=[{"text": "四则运算与除零错误", "reason": "用户要求",
                                     "evidence": "fact", "assumes": []}])
            elif stage == "critique":
                data["objections"] = [] if ctx.get("compact") else [
                    {"target": next(r["id"] for r in ctx["claims"] if r["role"] != role),
                     "text": "如何验证除零？", "severity": "minor", "consequence": "报错不明确"}]
            elif stage == "respond":
                data["responses"] = [{"objection": row["id"], "position": "accept",
                                      "argument": "验证错误信息", "evidence": "rule"}
                                     for row in ctx["objections"]]
            elif stage == "synthesize":
                refs = [r["id"] for r in ctx["claims"]]
                data.update(options=[{"name": name, "based_on": refs} for name in ("传参", "交互")],
                            decisions=[{"scope": "计算", "choice": "支持四则运算和除零报错",
                                        "reason": "原文", "based_on": refs[:2]}])
            elif stage == "sign":
                data["stances"] = [{"option": o["id"], "stance": "oppose" if i else "agree",
                                    "reason": "优先传参"} for i, o in enumerate(ctx["options"])]
            elif stage != "review" and stage != "clarify":
                raise AssertionError(stage)
            if stage == "review" or (inline and "review" in ctx):
                data["reviews"] = [{"claim": r["id"], "verdict": "preserved", "note": "已覆盖"}
                                   for r in ctx.get("review", ctx)["claims"]]
            return json.dumps(data), {"prompt_tokens": 5, "completion_tokens": 2}

        with tempfile.TemporaryDirectory() as folder:
            result = run(IDEA, out_dir=folder, discussion_mode=mode, progress=logs.append,
                         agent=LLMAgent(model="local-test", transport=reply, retries=0))
            self.assertTrue(result.proposal_path.is_file())
            self.assertFalse(result.report["warnings"])
            self.assertEqual(len(result.board.reviews), 2)
            self.assertTrue(any("阶段 6/7" in s for s in logs))
            self.assertTrue(any("阶段 7/7" in s for s in logs))
            self.assertEqual(result.report["performance"]["model_calls"], len(calls))
            return calls

    def test_calculator_seven_calls(self):
        calls = self.simulate()
        self.assertEqual(len(calls), 7)
        self.assertIn(("critique", "skeptic"), calls)
        self.assertEqual({r for s, r in calls if s == "sign"}, {"tech", "ba"})

    def test_missing_combined_reviews_fall_back(self):
        self.assertEqual(len(self.simulate(inline=False)), 9)

    def test_full_keeps_all_six_authors(self):
        self.assertEqual(sum(stage == "diverge" for stage, role in self.simulate("full")), 6)
