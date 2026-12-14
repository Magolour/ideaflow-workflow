"""只重放最终门：用已保存的黑板验证整理行为，不重跑整场讨论。

用法（在仓库根目录）：
    python modules/requirements/probe_gate.py --run "modules/requirements/runs/<run_id>" --live
    python modules/requirements/probe_gate.py --run "<run_id>"            # 离线模板

输出：逐条目的字段、覆盖状态和失败原因；不修改原运行目录。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for entry in (str(HERE), str(ROOT / "modules"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import llm_profiles  # noqa: E402
from ideaflow.agents import LLMAgent, MockAgent  # noqa: E402
from ideaflow.blackboard import Blackboard, EventLog  # noqa: E402
from ideaflow.gate_ledger import GateLedger  # noqa: E402
from ideaflow.human_gate import prepare_human_gate  # noqa: E402


def requirements_runtime(root: Path) -> dict:
    data = llm_profiles.load(root / "output" / ".llm_config.json",
                             root / "modules/orchestrator/python/.env")
    return llm_profiles.resolve(data, "requirements")


def find_board(run_dir: Path) -> Path:
    direct = run_dir / "blackboard.json"
    if direct.is_file():
        return direct
    candidates = sorted((run_dir / "discussion").glob("*/blackboard.json"))
    if not candidates:
        raise SystemExit(f"找不到黑板：{run_dir}")
    return max(candidates, key=lambda path: path.stat().st_size)


def live_agent(audit_dir: Path) -> LLMAgent:
    config = requirements_runtime(ROOT)
    if not config.get("default"):
        raise SystemExit("没有配置需求模块模型，先在工作台「模型配置」里选一个")
    return LLMAgent(**config["default"], role_configs=config["roles"],
                    audit_path=audit_dir / "ai_calls.jsonl")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True, help="运行目录或黑板路径")
    parser.add_argument("--live", action="store_true", help="用真实模型，默认离线模板")
    parser.add_argument("--limit", type=int, default=0, help="只检查前 N 个待整理条目")
    parser.add_argument("--only", default="", help="只检查指定编号，逗号分隔")
    parser.add_argument("--ledger", default="", help="账本输出路径，默认临时文件")
    args = parser.parse_args()

    run_dir = Path(args.run)
    board_path = run_dir if run_dir.is_file() else find_board(run_dir)
    data = json.loads(board_path.read_text(encoding="utf-8"))
    board = Blackboard.from_snapshot(data)
    board.stage = "guard"

    ledger_path = Path(args.ledger) if args.ledger else Path(
        tempfile.mkdtemp(prefix="gate-probe-")) / "gate_ledger.json"
    ledger = GateLedger(ledger_path)
    events = EventLog()

    with tempfile.TemporaryDirectory(prefix="gate-probe-audit-") as audit:
        agent = live_agent(Path(audit)) if args.live else MockAgent()
        if args.only:
            keep = {item.strip() for item in args.only.split(",") if item.strip()}
            board.open_questions = [row for row in board.open_questions
                                    if row["id"] in keep or not row.get("blocking")]
            board.objections = [row for row in board.objections
                                if row["id"] in keep or row.get("severity") != "blocking"]
        elif args.limit > 0:
            blocking = [row for row in board.open_questions + board.objections
                        if (row.get("blocking") or row.get("severity") == "blocking")
                        and not row.get("resolution")]
            keep = {row["id"] for row in blocking[:args.limit]}
            board.open_questions = [row for row in board.open_questions
                                    if row["id"] in keep or not row.get("blocking")]
            board.objections = [row for row in board.objections
                                if row["id"] in keep or row.get("severity") != "blocking"]
        prepare_human_gate(board, agent, events, ledger=ledger, final=True)
        calls = 0
        log = Path(audit) / "ai_calls.jsonl"
        if log.is_file():
            calls = len([line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()])

    summary = ledger.summary()
    print(f"黑板：{board_path}")
    print(f"模型：{'真实模型' if args.live else '离线模板'}，调用 {calls} 次")
    print(f"账本：{ledger_path}")
    print(f"条目 {summary['items']}｜已覆盖 {summary['covered']}｜待答 {summary['pending']}｜"
          f"失败 {summary['failed']}｜未拆解片段 {summary['unmapped']}")
    for item in ledger.data["items"].values():
        fields = item.get("fields", [])
        covered = sum(1 for field in fields if field.get("coverage"))
        state = "失败" if item.get("failure") else (
            "已覆盖" if ledger.is_covered(item["id"]) else "待确认")
        print(f"\n[{item['id']}] {state} 字段 {covered}/{len(fields)}")
        print(f"  {item.get('text', '')[:70]}")
        for field in fields:
            mark = "✓" if field.get("coverage") else "·"
            cover = field.get("coverage") or {}
            tail = f"（{cover.get('kind')}：{(cover.get('value') or '')[:30]}）" if cover else ""
            print(f"  {mark} {field.get('text', '')[:50]}{tail}")
        if item.get("failure"):
            print(f"  ! {item['failure'].get('reason', '')}")
    for failure in ledger.failures():
        print(f"失败 {failure['item_id']}（第 {failure['attempts']} 次）：{failure['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
