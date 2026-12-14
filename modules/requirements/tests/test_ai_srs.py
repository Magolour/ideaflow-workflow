from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from ideaflow.audit import audit_spec
from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.constraints import constraint_rules
from ideaflow.drafts import run_groups
from ideaflow.reviews import review_all
from ideaflow.snapshot import build
from ideaflow.spec import Spec, build_spec
from ideaflow.spec_doc import export_spec, render_spec_markdown
from ideaflow.spec_review import finalize_review
from ideaflow.human_gate import prepare_human_gate
from ideaflow.pipeline import require_resolved_blockers
from ideaflow.contracts import ContractError


def example(raw="导出库存清单。", *, board=None):
    snapshot = build(raw, board=board, ai_srs=True).confirm("测试")
    drafts = run_groups(snapshot)
    refs = [r["id"] for r in snapshot.requirements]
    features = {"features": [{
        "name": "导出库存", "description": "按库存编号导出名称",
        "source_refs": refs[:1], "inferred": False,
        "interfaces": [{"name": "export_inventory", "caller": "库存服务",
                        "input": "库存编号列表", "output": "含编号及名称的 CSV"}],
        "acceptance_cases": [{"input": "库存 A01 的名称为纸张，导出 A01",
                              "expected": "CSV 数据行是 A01,纸张",
                              "requirement_ids": refs[:1]}],
    }]}
    return snapshot, build_spec(snapshot, drafts, review_all(snapshot, drafts),
                                features=features, ai_srs=True)


class AiSrsTest(unittest.TestCase):
    def test_passed_profile_can_roundtrip_and_render(self):
        snapshot, spec = example()
        audit = audit_spec(spec, snapshot)
        self.assertTrue(audit["passed"], audit["issues"])
        self.assertEqual(len(audit["checks"]["quality"]["dimensions"]), 10)
        self.assertEqual(Spec.from_json(spec.to_json()).hash, spec.hash)
        reviewed = finalize_review(spec, snapshot, audit, "test")
        self.assertEqual(reviewed.status, "confirmed")
        markdown = render_spec_markdown(reviewed, snapshot)
        expected = [
            "## 1 背景与问题定义",
            "## 2 目标用户与使用场景",
            "## 3 项目目标与非目标",
            "## 4 功能需求与优先级",
            "## 5 业务流程与业务规则",
            "## 6 总体系统架构",
            "## 7 功能模块及职责",
            "## 8 模块接口、输入输出与数据结构",
            "## 9 非功能需求与技术约束",
            "## 10 可验证的验收标准",
            "## 11 风险、估算与未决问题",
            "## 12 用户需求清单",
            "## 13 数据结构设计",
            "## 14 API 接口设计",
            "## 15 核心业务流程",
            "## 16 异常处理",
            "## 17 安全与权限设计",
            "## 18 测试与验收计划",
            "## 附录 A 需求追溯矩阵",
            "## 附录 版本信息",
        ]
        self.assertEqual([line for line in markdown.splitlines() if line.startswith("## ")], expected)
        self.assertIn("| 需求 | 内容 | 决策 | 模块 | 验收 |", markdown)
        self.assertIn("| R-01 | 导出库存清单 | P1 |", markdown)
        self.assertIn("### 规格质量审查", markdown)
        self.assertIn("A01,纸张", markdown)

    def test_standard_export_preserves_sample_json_contract(self):
        snapshot, spec = example()
        spec = finalize_review(spec, snapshot, audit_spec(spec, snapshot), "test")
        with TemporaryDirectory() as directory:
            files = export_spec(spec, snapshot, directory)
            payload = json.loads((Path(directory) / files["json"]).read_text(encoding="utf-8"))
            sample_fields = {
                "spec_id", "version", "snapshot_ref", "review_ref", "architecture",
                "base_draft", "decisions", "modules", "mapping", "acceptance", "non_goals",
                "open_items", "not_adopted", "effort", "hash", "status", "created_at",
                "revisions", "escalation", "review",
            }
            self.assertLessEqual(sample_fields, set(payload))
            self.assertEqual(payload["srs"]["profile"], "ai-srs/v1")
            self.assertEqual(payload["hash"], payload["review"]["spec_ref"]["hash"])
            self.assertIn("同版机读文件", files["markdown_text"])

    def test_feature_mode_cannot_skip_original_requirement(self):
        snapshot, spec = example("导出库存清单。查询库存变动。")
        audit = audit_spec(spec, snapshot)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["checks"]["coverage"]["requirements"], 2)
        self.assertTrue(any(row["type"] == "COVERAGE_MISSING_DECISION"
                            and "R-02" in row["requirement_ids"] for row in audit["issues"]))

    def test_generic_interface_and_acceptance_cannot_pass(self):
        snapshot, spec = example()
        spec = deepcopy(spec)
        spec.modules[0]["interfaces"][0]["name"] = "handle01"
        spec.acceptance[0].pop("cases")
        audit = audit_spec(spec, snapshot)
        self.assertFalse(audit["passed"])
        self.assertEqual(audit["checks"]["quality"]["dimensions"]["Q-05"]["score"], 0)

    def test_resolved_human_rule_supersedes_opposite_requirement(self):
        board = SimpleNamespace(
            version=2, objections=[], options=[],
            open_questions=[{"id": "Q-007", "owner": "human", "resolution": "不支持自动同步"}])
        snapshot = build("支持自动同步。", board=board, ai_srs=True)
        old, new = [r for r in snapshot.items if r["type"] == "requirement"]
        self.assertEqual(old["superseded_by"], new["id"])
        self.assertEqual(snapshot.requirements, [new])
        self.assertEqual(new["source"]["source_id"], "Q-007")

    def test_duplicate_and_conflicting_active_rules(self):
        snapshot, spec = example("支持自动同步。\n需求：支持自动同步！\n约束：不支持自动同步。")
        audit = audit_spec(spec, snapshot)
        self.assertEqual(len(snapshot.requirements), 1)
        self.assertIn("SRS_REQUIREMENT_CONTRADICTION", {row["type"] for row in audit["issues"]})
        self.assertFalse(audit["passed"])

    def test_double_negation_compatibility_and_actual_violation(self):
        expected = [{"polarity": "negative", "subject": "第三方依赖"}]
        self.assertEqual(constraint_rules("不做 不引入第三方依赖"), expected)
        snapshot, spec = example("导出库存清单。\n约束：不做 不引入第三方依赖")
        spec.modules[0]["responsibility"] = "不引入第三方依赖"
        spec.decisions[0]["choice"] = "不引入第三方依赖"
        audit = audit_spec(spec, snapshot)
        self.assertTrue(audit["passed"], audit["issues"])
        spec.modules[0]["responsibility"] = "引入第三方依赖"
        audit = audit_spec(spec, snapshot)
        self.assertIn("CONSTRAINT_VIOLATION", {row["type"] for row in audit["issues"]})
        self.assertFalse(audit["passed"])

    def test_high_overall_score_cannot_bypass_single_dimension(self):
        snapshot, spec = example("导出库存清单。\n约束：必须符合内部数据保留政策。")
        audit = audit_spec(spec, snapshot)
        quality = audit["checks"]["quality"]
        self.assertGreaterEqual(quality["score"], 80)
        self.assertIn("Q-06", quality["below_minimum"])
        self.assertFalse(audit["passed"])
        self.assertEqual(finalize_review(spec, snapshot, audit, "test").status, "blocked")

    def test_internal_question_does_not_become_manual_fallback(self):
        board = Blackboard("维护库存清单")
        row = board.add_question("内部实现应该采用哪种数据结构？", source="critique",
                                 blocking=True)
        prepare_human_gate(board, MockAgent(), EventLog(), keep_internal_blockers=True)
        self.assertFalse(row.get("human_ready"))
        self.assertIsNone(row.get("resolution"))
        with self.assertRaises(ContractError) as exc:
            require_resolved_blockers(board)
        self.assertEqual(exc.exception.code, "UNRESOLVED_BLOCKING")
