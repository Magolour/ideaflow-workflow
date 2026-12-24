"""Freeze a trusted T-ACC baseline outside the workspace.

Members 4/6 run this once before healing starts.  The result is a
non-overwritable version file that run_t_acc reads via --baseline.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from tacc import create_baseline, save_baseline  # noqa: E402
from tacc.baseline import upgrade_baseline

DEFAULT_POLICY = ROOT / "docs" / "testing_policy.json"


def _fail(message: str) -> int:
    print(f"freeze_baseline: {message}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="冻结 T-ACC 可信基线（工程目录外）")
    parser.add_argument("--workspace", required=True, help="被测工程目录")
    parser.add_argument("--spec", help="本次规格文件，默认 workspace/spec.json")
    parser.add_argument("--out", help="基线输出路径，必须在工程目录外")
    parser.add_argument("--parent-baseline", help="上一版可信基线")
    parser.add_argument("--cases", default=None,
                        help="case 映射，默认 workspace/tests/t_acc_cases.json")
    parser.add_argument("--policy", default=str(DEFAULT_POLICY), help="测试考纲 JSON")
    parser.add_argument("--approved-by", default="", help="批准人，例如 human:成员4")
    parser.add_argument("--reason", default="", help="批准理由")
    parser.add_argument("--policy-version", choices=("legacy", "v2"), default="legacy")
    parser.add_argument("--capability", choices=("cli", "static_web", "web_service"))
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).resolve()
    spec = Path(args.spec).resolve() if args.spec else workspace / 'spec.json'
    policy = Path(args.policy).resolve()
    if args.parent_baseline:
        try:
            parent = Path(args.parent_baseline).resolve()
            baseline = upgrade_baseline(workspace, parent_baseline_path=parent,
                                        approved_by=args.approved_by, reason=args.reason,
                                        cases_path=args.cases, out_path=args.out,
                                        spec_path=args.spec, policy_path=policy, legacy_same_spec=True)
            target = Path(args.out).resolve() if args.out else parent.with_name(
                f"baseline-v{baseline['version']}.json")
            print(json.dumps(dict(path=str(target), **baseline), ensure_ascii=False))
            return 0
        except (OSError, ValueError, KeyError, TypeError) as error:
            return _fail(str(error))
    if not args.out:
        return _fail('首次冻结需要 --out')
    out = Path(args.out).resolve()
    cases = (Path(args.cases).resolve() if args.cases
             else workspace / "tests" / "t_acc_cases.json")

    if not workspace.is_dir():
        return _fail(f"工程目录不存在：{workspace}")
    if not args.approved_by.strip():
        return _fail("--approved-by 不能为空")
    if out == workspace or workspace in out.parents:
        return _fail("基线必须放在工程目录之外，工程内副本不能作为批准凭据")
    if out.exists():
        return _fail(f"基线已存在，拒绝覆盖：{out}（新版本请使用新路径）")
    for label, path in (("spec", spec), ("policy", policy), ("cases", cases)):
        if not path.is_file():
            return _fail(f"缺少{label}：{path}")

    try:
        baseline = create_baseline(
            workspace=workspace, cases_path=cases, policy_path=policy,
            spec_path=spec, approved_by=args.approved_by.strip(),
            reason=args.reason, policy_version=args.policy_version, capability=args.capability)
        save_baseline(baseline, out)
    except (OSError, ValueError) as error:
        return _fail(f"冻结失败：{type(error).__name__}: {error}")

    print(json.dumps({
        "baseline_id": baseline["baseline_id"],
        "version": baseline["version"],
        "path": str(out),
        "protected_files": len(baseline["protected_files"]),
        "approved_by": baseline["approval"]["approved_by"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
