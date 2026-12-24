"""解析编排的四种启动输入，并调用需求模块或规格适配器。"""

from copy import deepcopy
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from plan_adapter import plan_from_spec, plan_from_spec_llm
from spec_gate import SpecGateError, attach_local_review, validate_spec_review
from spec_gate import validate_spec_upgrade_continuity
from spec_markdown import spec_from_markdown
import stage_context
import testgen


@dataclass
class StartEntry:
    tasks: list[dict]
    spec_version: str
    list_version: str
    plan_id: str | None
    plan: dict | None
    spec: dict | None
    requirement: str = ""
    summary: str = ""


def normalize_tasks(data) -> tuple[list[dict], str]:
    spec_version = "v1.0"
    if isinstance(data, dict) and "task_list_approved_v1.2" in data:
        payload = data["task_list_approved_v1.2"]
        tasks = payload["tasks"]
        spec_version = payload.get("spec_version", spec_version)
    elif isinstance(data, dict):
        tasks = data.get("tasks", [])
        spec_version = data.get("spec_version", spec_version)
    elif isinstance(data, list):
        tasks = data
    else:
        raise ValueError("输入格式无法识别：需要契约包、{\"tasks\": [...]} 或纯数组")

    normalized, seen = [], set()
    for index, item in enumerate(tasks):
        task_id = str(item.get("task_id") or f"T{index + 1}").strip()
        if task_id in seen:
            raise ValueError(f"任务编号重复：{task_id}")
        seen.add(task_id)
        task = {
            "task_id": task_id,
            "name": str(item.get("name") or "").strip(),
            "deliverable": str(item.get("deliverable") or "").strip(),
            "acceptance_items": list(item.get("acceptance_items") or []),
            "suggested_role": item.get("suggested_role", "ai"),
            "priority": item.get("priority", "medium"),
            "requirement_refs": list(item.get("requirement_refs") or []),
            "design_refs": list(item.get("design_refs") or []),
            "depends_on": [str(ref) for ref in item.get("depends_on") or []],
            "write_paths": list(item.get("write_paths") or []),
            "review_required": bool(item.get("review_required", False)),
        }
        if isinstance(item.get("estimate_days"), (int, float)):
            task["estimate_days"] = float(item["estimate_days"])
        if item.get("kind"):
            task["kind"] = str(item["kind"])
        for field in ("scope_kind", "owned_paths", "allowed_extensions", "max_files",
                      "public_submodules", "test_paths", "feature_id", "historical_retained",
                      "module_id", "package_root", "verification_mode", "language", "shared_layer",
                      "shared_tier", "acceptance_ids", "read_paths"):
            if field in item:
                task[field] = deepcopy(item[field])
        normalized.append(task)
    if not normalized:
        raise ValueError("任务清单为空")
    return normalized, spec_version


class RequirementsUnavailable(RuntimeError):
    """需求模块不可用：HTTP 层转成 503，不静默降级成一句话直拆。"""


def requirements_dir() -> Path:
    configured = os.getenv("REQUIREMENTS_DIR")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "requirements"


def requirement_to_spec(requirement: str, out_dir: Path) -> dict:
    """一句话需求 -> 需求模块离线生成 spec.json。"""
    source = requirements_dir()
    if not (source / "ideaflow" / "specflow.py").exists():
        raise RequirementsUnavailable(f"需求模块不可用：{source}")
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    try:
        from ideaflow.specflow import run as run_specflow
    except ImportError as exc:
        raise RequirementsUnavailable(f"需求模块导入失败：{exc}") from None

    agent = None
    if os.getenv("REQUIREMENTS_LIVE", "").lower() in {"1", "true", "yes"}:
        try:
            from ideaflow.agents import LLMAgent
            agent = LLMAgent()
        except Exception as exc:
            raise RequirementsUnavailable(f"需求模块模型初始化失败：{exc}") from None
    confirm = os.getenv("REQUIREMENTS_CONFIRM_BY", "").strip()
    if not confirm:
        if agent is not None:
            raise RequirementsUnavailable("真实需求规格需要设置 REQUIREMENTS_CONFIRM_BY 为确认人")
        confirm = "离线演示确认人"
    try:
        result = run_specflow(requirement, out_dir=out_dir, agent=agent, discuss=True,
                              confirm=confirm)
        run_dir = Path(result.out_dir)
        spec = json.loads((run_dir / "spec.json").read_text(encoding="utf-8"))
        if spec.get("review") is None:
            audit = json.loads((run_dir / "audit.json").read_text(encoding="utf-8"))
            spec = attach_local_review(spec, audit, run_dir.name)
    except Exception as exc:
        raise RequirementsUnavailable(f"需求模块执行失败：{exc}") from exc
    try:
        validate_spec_review(spec)
    except SpecGateError as exc:
        exc.details = {**exc.details, "run_id": run_dir.name}
        raise
    return spec


def _build_plan(spec: dict, use_llm: bool, provider=None, attempt_log=None) -> dict:
    """生成计划；默认追加测试与评审任务，IDE_FLOW_TEST_TASKS=0 可关闭。"""
    with_tests = os.getenv("IDE_FLOW_TEST_TASKS", "1") != "0"
    if use_llm:
        return plan_from_spec_llm(spec, with_test_tasks=with_tests, provider=provider,
                                  backend="cli" if provider else "api",
                                  attempt_log=attempt_log)
    return plan_from_spec(spec, with_test_tasks=with_tests)


def _validate_import_contract(spec: dict) -> None:
    validate_spec_review(spec)
    stage_context.validate_spec_delivery(spec)
    review = spec.get("review")
    if not isinstance(review, dict):
        raise SpecGateError("SPEC_APPROVAL_REQUIRED", "Missing specification review", status=422)
    audit = review.get("audit")
    if not isinstance(audit, dict) or not isinstance(audit.get("checks"), dict):
        raise SpecGateError("SPEC_AUDIT_MISMATCH", "Missing audit checks", status=422)
    if (review.get("reviewer_role") == "offline"
            or audit["checks"].get("production_eligible") is False):
        raise SpecGateError("SPEC_APPROVAL_REQUIRED", "离线升版草案不能作为已发布规格导入", status=422)
    try:
        testgen.validate_acceptance_categories(spec)
    except testgen.TestgenError as exc:
        raise SpecGateError(exc.reason, exc.detail, status=422) from exc


def validate_imported_spec(data) -> dict:
    """导入预检不改变运行状态，也不触发模型生成。"""
    if isinstance(data, str):
        data = spec_from_markdown(data)
    elif isinstance(data, dict) and 'spec_markdown' in data:
        data = spec_from_markdown(data['spec_markdown'])
    if not isinstance(data, dict) or 'spec_id' not in data or 'modules' not in data:
        raise ValueError('请导入完整的设计规格 JSON 或需求模块导出的 Markdown')
    _validate_import_contract(data)
    return data


def parse_start(data, requirements_output: Path, list_version: str,
                use_llm: bool = False, provider=None, attempt_log=None) -> StartEntry:
    spec = None
    requirement = ""
    summary = ""
    plan = None

    if isinstance(data, str):
        data = spec_from_markdown(data)
    elif isinstance(data, dict) and 'spec_markdown' in data:
        data = spec_from_markdown(data['spec_markdown'])

    if isinstance(data, dict) and ("spec_id" in data or "modules" in data):
        spec = data
        _validate_import_contract(spec)
        try:
            plan = _build_plan(spec, use_llm, provider, attempt_log=attempt_log)
        except ValueError as exc:
            raise ValueError(f"设计规格无法生成计划：{exc}") from None
    elif isinstance(data, dict) and not data.get("tasks"):
        requirement = str(data.get("requirement") or "").strip()
        if requirement:
            spec = requirement_to_spec(requirement, requirements_output)
            stage_context.validate_spec_delivery(spec)
            try:
                plan = _build_plan(spec, use_llm, provider, attempt_log=attempt_log)
            except ValueError as exc:
                raise ValueError(f"需求规格无法生成计划：{exc}") from None
            summary = f"需求模块生成 {spec['spec_id']} v{spec['version']}"

    if plan is not None:
        tasks, _ = normalize_tasks(plan)
        return StartEntry(tasks, f"v{plan['spec_ref']['version']}", list_version,
                          str(plan["plan_id"]), plan, spec, requirement, summary)

    tasks, spec_version = normalize_tasks(data)
    plan_id = None
    if isinstance(data, dict):
        payload = data.get("task_list_approved_v1.2", data)
        list_version = payload.get("list_version", list_version)
        if payload.get("plan_id"):
            plan_id = str(payload["plan_id"])
            if payload.get("tasks"):
                plan = payload
        spec_ref = payload.get("spec_ref")
        if isinstance(spec_ref, dict) and isinstance(spec_ref.get("version"), int):
            spec_version = f"v{spec_ref['version']}"
    return StartEntry(tasks, spec_version, list_version, plan_id, plan, spec)


def reviewed_replacement(current: dict, replacement: dict | None, *, check_continuity: bool = False) -> dict:
    if check_continuity:
        validate_spec_upgrade_continuity(current, replacement)
        return replacement
    if replacement is None:
        raise ValueError("退回规格需要提交已复审通过的下一版规格")
    if (not isinstance(replacement, dict) or replacement.get("spec_id") != current["spec_id"]
            or replacement.get("version") != current["version"] + 1):
        raise ValueError("修订稿必须是同一规格的下一版")
    validate_spec_review(replacement)
    return replacement
