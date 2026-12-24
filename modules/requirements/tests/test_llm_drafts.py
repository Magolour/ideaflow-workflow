"""草案阶段接入真实 Agent：注入、覆盖校验与流程透传。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ideaflow.contracts import ContractError
from ideaflow.drafts import build_draft, run_groups
from ideaflow.snapshot import build
from ideaflow.agents import LLMAgent
from ideaflow.specflow import load_case, run

CASE = Path(__file__).resolve().parents[1] / "cases" / "campus-books.md"


def _draft_design(items, web=False):
    requirements = [item["id"] for item in items if item.get("type") == "requirement"]
    design = {
        "source": "test_agent",
        "modules": [{
            "module_key": "core",
            "name": "核心模块",
            "responsibility": "实现快照中的全部业务操作",
            "requirement_ids": list(requirements),
            "interfaces": [{
                "name": "apply",
                "operation": "执行核心业务操作",
                "caller": "用户入口",
                "parameters": [{"name": "payload", "type": "str",
                                "description": "用户输入"}],
                "returns": {"type": "str", "description": "执行结果"},
                "errors": [{"condition": "输入非法", "message": "返回明确错误提示"}],
                "requirement_ids": list(requirements),
            }],
            "write_paths": ["main.py"],
        }],
        "deliverables": {
            "entry": "main.py",
            "required": [{"category": "用户启动入口", "kind": "entry",
                          "path": "main.py"}],
        },
        "shared_resources": [],
        "design_gaps": [],
    }
    if web:
        design["modules"].append({
            "module_key": "backend",
            "name": "Web 接口后端",
            "kind": "support",
            "necessity": "为 web_service 运行能力提供 HTTP 接口边界",
            "source": "delivery_contract.capability=web_service",
            "responsibility": "处理 HTTP 请求并分发到核心模块",
            "requirement_ids": [],
            "interfaces": [{
                "name": "handle_request",
                "operation": "处理 HTTP 请求",
                "caller": "Web 入口",
                "parameters": [{"name": "method", "type": "str"},
                               {"name": "path", "type": "str"},
                               {"name": "payload", "type": "dict"}],
                "returns": {"type": "tuple[int, dict]", "description": "状态码与响应体"},
                "errors": [{"condition": "请求非法", "message": "返回错误响应"}],
                "requirement_ids": [], "acceptance_ids": [],
            }],
            "write_paths": ["web_backend.py"],
            "calls": ["core"],
        })
        design["deliverables"]["startup"] = {
            "entry_module": "core", "backend_module": "backend",
            "connection": "main.py 启动并调用 web_backend.handle_request",
        }
    return design


class FakeDraftAgent:
    name = "fake"

    def __init__(self, *, skip: str | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.bound: Path | None = None
        self.skip = skip

    def bind_run(self, path: Path) -> None:
        self.bound = Path(path)

    def respond(self, stage: str, role, context: dict) -> dict:
        self.calls.append((stage, role.id))
        if stage == "critique" and context.get("review_task") == "constraint_candidates":
            return {"role": role.id, "constraint_checks": [{
                "candidate_id": row["id"], "verdict": "consistent",
                "evidence": "候选为本版不做在线支付，模型方案文本不构成支付功能",
                "suggested_target": row.get("suggested_target", ""),
            } for row in context.get("constraint_candidates") or []]}
        if stage != "draft":
            raise AssertionError(f"unexpected stage {stage}")
        items = context["snapshot"]["items"]
        requirements = [item for item in items if item["type"] == "requirement"]
        decisions = []
        for item in requirements:
            if item["id"] == self.skip:
                continue
            decisions.append({
                "requirement_ids": [item["id"]],
                "choice": f"模型方案：{item['text']}",
                "reason": "模型判断这是最小实现",
                "cost_days": 2.0,
                "satisfies": "full",
                "risk": "低",
            })
        return {
            "decisions": decisions,
            "claims": [{"text": "模型给出的主张", "requirement_ids": [requirements[0]["id"]],
                        "evidence": "rule"}],
            "assumptions": [{"text": "学生愿意使用", "verify_by": "访谈 5 人"}],
            "risks": ["模型识别的风险"],
            "design": _draft_design(items),
        }


class DraftAgentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = build(CASE.read_text(encoding="utf-8")).confirm("产品负责人")

    def test_builds_draft_from_agent_output(self) -> None:
        agent = FakeDraftAgent()
        draft = build_draft(self.snapshot, "A", agent=agent)
        self.assertEqual(agent.calls[0][0], "draft")
        self.assertEqual(draft.decisions[0]["id"], "A-DEC-01")
        self.assertTrue(draft.decisions[0]["scope"])
        self.assertEqual(draft.claims[0]["id"], "A-01")
        self.assertGreater(draft.commit_days, 0)

    def test_missing_requirement_is_rejected(self) -> None:
        agent = FakeDraftAgent(skip="R-03")
        with self.assertRaises(ContractError) as caught:
            build_draft(self.snapshot, "A", agent=agent)
        self.assertEqual(caught.exception.code, "DRAFT_COVERAGE")

    def test_both_groups_use_agent(self) -> None:
        agent = FakeDraftAgent()
        drafts = run_groups(self.snapshot, agent=agent)
        self.assertEqual({row[1] for row in agent.calls}, {"group-A", "group-B"})
        self.assertEqual(set(drafts), {"A", "B"})

    def test_specflow_with_llm_agent_records_calls(self) -> None:
        def transport(messages, temperature, json_mode):
            payload = json.loads(messages[1]["content"])
            items = payload["context"]["snapshot"]["items"]
            requirements = [item for item in items if item["type"] == "requirement"]
            decisions = [{
                "requirement_ids": [item["id"]],
                "choice": f"模型方案：{item['text']}",
                "reason": "最小实现",
                "cost_days": 2.0,
                "satisfies": "full",
                "risk": "低",
            } for item in requirements]
            content = json.dumps({
                "decisions": decisions,
                "claims": [{"text": "模型主张", "requirement_ids": [requirements[0]["id"]],
                            "evidence": "rule"}],
                "assumptions": [{"text": "假设", "verify_by": "访谈"}],
                "risks": ["风险"],
                "design": _draft_design(items, web=True),
            }, ensure_ascii=False)
            return content, {"prompt_tokens": 12, "completion_tokens": 8}

        agent = LLMAgent(api_key="test", model="test", transport=transport)
        with tempfile.TemporaryDirectory() as folder:
            result = run(load_case("device-booking"), out_dir=folder, agent=agent, confirm="测试确认人")
            log = result.out_dir / "ai_calls.jsonl"
            self.assertTrue(log.exists())
            rows = [json.loads(line) for line in
                    log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 2)
            self.assertEqual({row["status"] for row in rows}, {"ok"})
            self.assertEqual({row["stage"] for row in rows}, {"draft"})
            self.assertTrue((result.out_dir / "spec.v1.json").exists())

    def test_specflow_passes_agent_and_binds_run(self) -> None:
        agent = FakeDraftAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run(CASE.read_text(encoding="utf-8"), out_dir=folder, agent=agent, confirm="测试确认人")
            self.assertTrue(result.out_dir.exists())
            self.assertEqual(len([row for row in agent.calls if row[0] == "draft"]), 2)
            self.assertTrue(all(row[0] in {"draft", "critique"} for row in agent.calls))
            self.assertEqual(agent.bound, result.out_dir)
            self.assertTrue((result.out_dir / "spec.v1.json").exists())


if __name__ == "__main__":
    unittest.main()
