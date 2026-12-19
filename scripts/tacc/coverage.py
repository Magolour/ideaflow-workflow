"""T-ACC coverage: planned / executed / passed by ACC and scenario.

场景覆盖绑定到真实执行测试 ID：同一个测试不能仅靠改 case 的 category
就同时冒充正常、边界、异常三个场景。
"""

from __future__ import annotations

from typing import Any

CATEGORIES = ("normal", "boundary", "error")


def evaluate(cases: list[dict[str, Any]], results: list[dict[str, Any]],
             *, required: list[str], core: list[str],
             required_categories: tuple[str, ...] = CATEGORIES,
             categories_by_acceptance: dict[str, Any] | None = None) -> dict[str, Any]:
    by_case = {row["case_id"]: row for row in results}
    planned = {(acc, case["category"]) for case in cases
               for acc in case["acceptance_ids"]}
    passed: set[tuple[str, str]] = set()
    owner: dict[tuple[str, str], str] = {}
    executed = 0
    passed_cases = 0
    for case in cases:
        result = by_case.get(case["case_id"]) or {}
        if result.get("exec_complete"):
            executed += 1
        if result.get("status") != "passed":
            continue
        passed_cases += 1
        test_ids = result.get("resolved_test_ids") or [case["test_ref"]]
        for acc in case["acceptance_ids"]:
            for test_id in test_ids:
                key = (acc, str(test_id))
                previous = owner.get(key)
                if previous is not None and previous != case["category"]:
                    continue
                owner[key] = case["category"]
                passed.add((acc, case["category"]))
    covered = sorted({acc for acc, _ in passed})
    missing = [acc for acc in required if acc not in covered]
    missing_scenarios = []
    for acc in core:
        applicable = ((categories_by_acceptance or {}).get(acc)
                      or required_categories)
        for category in applicable:
            if (acc, category) not in passed:
                missing_scenarios.append(f"{acc}:{category}")
    return {
        "required_acceptance_ids": list(required),
        "core_acceptance_ids": list(core),
        "covered_acceptance_ids": covered,
        "missing_acceptance_ids": missing,
        "required_cases": len(cases),
        "executed_cases": executed,
        "passed_cases": passed_cases,
        "missing_scenarios": missing_scenarios,
        "planned_scenarios": len(planned),
    }


def is_complete(coverage: dict[str, Any]) -> bool:
    return (not coverage.get("missing_acceptance_ids")
            and not coverage.get("missing_scenarios")
            and int(coverage.get("required_cases") or 0) > 0
            and int(coverage.get("executed_cases") or 0) == int(coverage.get("required_cases") or 0)
            and int(coverage.get("passed_cases") or 0) == int(coverage.get("required_cases") or 0))
