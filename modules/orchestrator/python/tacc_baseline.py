"""成员 3 工具：为 T-ACC 冻结测试基线（成员 6 审批后使用）。

T-ACC 的 `--baseline` 必须指向工程目录**之外**的已批准文件；本工具只负责按
`docs/testing_policy.json` 的口径生成/登记基线，审批人必须显式填写，不能自批。

用法：
    python tacc_baseline.py --workspace <工程> --cases <tests/t_acc_cases.json> \\
        --spec <spec.json> --policy docs/testing_policy.json \\
        --out <工程外目录>/BASELINE.json \\
        --approved-by human:member6 --reason "v1 冻结"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from tacc import create_baseline, save_baseline  # noqa: E402


def freeze_baseline(*, workspace: str | Path, cases: str | Path, spec: str | Path,
                    policy: str | Path, out: str | Path, approved_by: str,
                    reason: str = "") -> dict:
    root = Path(workspace).resolve()
    out_path = Path(out).resolve()
    if out_path == root or root in out_path.parents:
        raise ValueError("基线必须放在工程目录之外，工程内副本不能作为批准凭据")
    if not approved_by.strip():
        raise ValueError("必须写明审批人（如 human:member6）")
    baseline = create_baseline(
        workspace=root, cases_path=Path(cases), policy_path=Path(policy),
        spec_path=Path(spec), approved_by=approved_by.strip(), reason=reason)
    save_baseline(baseline, out_path)
    return baseline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tacc_baseline.py",
                                     description="为 T-ACC 冻结测试基线")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--cases", required=True, help="tests/t_acc_cases.json")
    parser.add_argument("--spec", required=True, help="设计规格 spec.json")
    parser.add_argument("--policy", default=str(REPO_ROOT / "docs" / "testing_policy.json"))
    parser.add_argument("--out", required=True, help="工程目录之外的基线文件路径")
    parser.add_argument("--approved-by", required=True, help="审批人，如 human:member6")
    parser.add_argument("--reason", default="", help="冻结理由")
    args = parser.parse_args(argv)
    try:
        baseline = freeze_baseline(
            workspace=args.workspace, cases=args.cases, spec=args.spec,
            policy=args.policy, out=args.out, approved_by=args.approved_by,
            reason=args.reason)
    except (OSError, ValueError) as error:
        print(f"基线冻结失败：{error}", file=sys.stderr)
        return 2
    print(f"baseline: {Path(args.out).resolve()}")
    print(f"baseline_id={baseline['baseline_id']} files={len(baseline['protected_files'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
