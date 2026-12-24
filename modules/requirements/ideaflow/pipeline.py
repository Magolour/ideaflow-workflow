"""阶段编排：想法 → 澄清 → 发散 → 批判 → 回应 → 整合 → 签署 → 收敛 → Proposal。

分工遵循文档第一部分 1.3：阶段路由、轮次循环与终止判断由代码控制，
模型只负责生成阶段内容；任何模型输出都要经过契约校验才能写入黑板。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .agents import (CLI_NON_RETRYABLE_ERRORS, Agent, MockAgent, isolated_context,
                     output_length_observation)
from .blackboard import Blackboard, EventLog, _question_key, now_iso
from .call_ledger import call_log_paths, reconcile_call_ledger
from .contracts import ContractError, has_confirmed_answer, validate_stances, validate_synthesis
from .convergence import (consensus_from, divergence_map, evaluate_termination,
                          integrity_issues, key_opinions, needs_counterexample,
                          option_support)
from .proposal import render_proposal
from .triage import is_blocking, merge_duplicates, triage_questions
from .human_gate import (gate_cover_from_answers, gate_failure_message,
                         prepare_human_gate, apply_gate_answers)
from .gate_ledger import GateLedger
from .question_gate import PUBLIC_GUIDANCE, audit_human_gate, reviewed_question
from .replay import append as append_replay
from .roles import ALL_ROLES, DISCUSSION_ROLES, SYNTHESIZER, role_card, role_doc_versions
from .snapshot import reconcile_discussion_answers
from .storage import replace_with_retry

PUBLIC_QUESTION_FIELDS = ("id", "text", "blocking", "consequence", "options", "resolution")
PUBLIC_DECISION_FIELDS = ("id", "scope", "choice", "reason", "based_on", "decider")


def _public_questions(rows):
    """只暴露产品问题本身，不暴露 review_error/triage/repair 等内部诊断。"""
    return [{key: deepcopy(row.get(key)) for key in PUBLIC_QUESTION_FIELDS if key in row}
            for row in rows]


def _public_decisions(rows):
    """只暴露已形成的决定，不暴露内部字段。"""
    return [{key: deepcopy(row.get(key)) for key in PUBLIC_DECISION_FIELDS if key in row}
            for row in rows]


def _collect_changed_paths(before, after, prefix="") -> list[str]:
    if type(before) is not type(after):
        return [prefix or "root"]
    if isinstance(before, dict):
        changed: list[str] = []
        for key in sorted(set(before) | set(after)):
            child = f"{prefix}.{key}" if prefix else str(key)
            if key not in before or key not in after:
                changed.append(child)
            else:
                changed.extend(_collect_changed_paths(before[key], after[key], child))
        return changed
    if isinstance(before, list):
        changed = []
        for index in range(max(len(before), len(after))):
            child = f"{prefix}[{index}]"
            if index >= len(before) or index >= len(after):
                changed.append(child)
            else:
                changed.extend(_collect_changed_paths(before[index], after[index], child))
        return changed
    return [] if before == after else [prefix or "root"]


@dataclass
class RoleResult:
    """角色调用结果：成功输出或完整结构化错误，不再用 None 混淆两类状态。"""
    raw: dict[str, Any] | None = None
    error: ContractError | None = None

    @property
    def ok(self) -> bool:
        return self.raw is not None and self.error is None


def role_error_detail(error: ContractError | None, *, stage: str,
                      source_version: Any = None) -> dict[str, Any]:
    """提取底层业务校验错误、字段路径、原始输出和解析对象。"""
    if error is None:
        return {"code": "EMPTY_OUTPUT", "message": "模型未返回结果",
                "field_path": "output", "expected": "JSON object",
                "actual_type": "NoneType", "value": None, "stage": stage,
                "source_version": source_version, "raw_output": None,
                "parse_result": None, "underlying_code": "EMPTY_OUTPUT"}
    detail = dict(error.payload())
    cause = getattr(error, "cause", None)
    detail["wrapper_code"] = error.code
    if error.code == "LLM_BAD_OUTPUT" and isinstance(cause, dict) and cause:
        for key in ("code", "message", "field_path", "expected", "actual_type", "value"):
            if cause.get(key) is not None:
                detail[key] = deepcopy(cause[key])
        detail["cause"] = deepcopy(cause)
        detail["underlying_code"] = str(cause.get("code") or "")
    else:
        detail["underlying_code"] = error.code
    if not detail.get("field_path"):
        detail["field_path"] = getattr(error, "path", "") or ""
    detail["stage"] = detail.get("stage") or stage
    if detail.get("source_version") is None:
        detail["source_version"] = source_version
    raw_output = getattr(error, "raw_output", None)
    parse_result = getattr(error, "parse_result", None)
    if raw_output is None and isinstance(error.detail, dict):
        raw_output = error.detail.get("raw_output")
    if parse_result is None and isinstance(error.detail, dict):
        parse_result = error.detail.get("parse_result")
    detail["raw_output"] = deepcopy(raw_output)
    detail["parse_result"] = deepcopy(parse_result)
    detail["truncated"] = bool(
        getattr(error, "truncated", False)
        or (cause.get("truncated") if isinstance(cause, dict) else False))
    nested_errors = (error.detail.get("errors") if isinstance(error.detail, dict) else None)
    if not nested_errors and isinstance(cause, dict):
        nested_errors = cause.get("errors")
    if nested_errors:
        detail["errors"] = deepcopy(nested_errors)
    return detail


def _compact_error_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """错误详情保留路径/期望/消息，不重复携带原文与大对象。"""
    compact = deepcopy(detail)
    for key in ("raw_output", "parse_result", "previous_raw_output",
                "previous_parse_result", "original_draft"):
        compact.pop(key, None)
    value = compact.get("value")
    if value is not None and len(json.dumps(value, ensure_ascii=False, default=str)) > 2000:
        compact["value"] = {"truncated": True, "chars": len(str(value))}
    errors = compact.get("errors")
    if isinstance(errors, list):
        compact["errors"] = [_compact_error_detail(item)
                             if isinstance(item, dict) else item for item in errors]
    return compact


def _field_patch_reference(scope: str, raw_draft: dict[str, Any],
                           detail: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
    """生成字段修复所需的当前值、合法值和可通过校验的补丁示例。"""
    from .baseline import (DELIVERY_ALLOWED_DECISION_FIELDS, DELIVERY_MODE_ALIASES,
                           LAUNCH_MODES, delivery_field_reference)
    current = _get_by_path(raw_draft, scope)
    reference: dict[str, Any] = {"path": scope, "legal_values": {}, "field_guide": {},
                                 "combinations": []}
    if scope.startswith("product.delivery_contract"):
        reference = {"path": scope, **delivery_field_reference()}
    elif scope == "decision_table.pending_facts":
        reference["legal_values"] = {"value": "string or string[]"}
        reference["field_guide"] = {"pending_facts": "待验证事实文本，不能混合对象"}
    elif scope.startswith("decision_table."):
        reference["legal_values"] = {"value": "string"}
    example: Any = None
    if scope.startswith("product.delivery_contract"):
        from .baseline import _mock_delivery_contract
        product = raw_draft.get("product") if isinstance(raw_draft.get("product"), dict) else {}
        contract = product.get("delivery_contract") if isinstance(product.get("delivery_contract"), dict) else None
        if not isinstance(contract, dict):
            contract = _mock_delivery_contract(str(raw_draft.get("idea") or ""), list(raw_draft.get("constraints") or []))
            contract = deepcopy(contract)
            contract.pop("source", None)
            example = {"patch": {"product.delivery_contract": contract}}
        if isinstance(contract, dict):
            candidate = deepcopy(contract)
            app_type = str(candidate.get("app_type") or "").strip().lower()
            if app_type not in {"cli", "web"}:
                app_type = "web" if str(candidate.get("interaction") or "").lower() == "web" else "cli"
                candidate["app_type"] = app_type
            interaction = str(candidate.get("interaction") or "").strip().lower()
            if interaction not in {"cli", "web"}:
                candidate["interaction"] = app_type
            delivery = DELIVERY_MODE_ALIASES.get(str(candidate.get("delivery") or "").strip().lower())
            if not delivery:
                delivery = "single_file" if app_type == "web" else "multi_file"
                candidate["delivery"] = delivery
            launch = str(candidate.get("launch") or "").strip().lower()
            if launch not in LAUNCH_MODES:
                if app_type == "cli":
                    launch = "command"
                elif candidate.get("allows_backend") is True or delivery == "service":
                    launch = "http"
                else:
                    launch = "file"
                candidate["launch"] = launch
            if app_type == "web" and candidate.get("launch") == "command":
                candidate["launch"] = "http" if (candidate.get("allows_backend") is True or delivery == "service") else "file"
            if app_type == "cli":
                candidate["launch"] = "command"
            if not str(candidate.get("entry") or "").strip():
                candidate["entry"] = "index.html" if app_type == "web" else "main.py"
            for bool_key in ("allows_backend", "offline", "allows_network",
                             "allows_external_dependencies"):
                if not isinstance(candidate.get(bool_key), bool):
                    candidate[bool_key] = bool_key == "offline"
            if not isinstance(candidate.get("required_artifacts"), list) or not candidate.get("required_artifacts"):
                candidate["required_artifacts"] = (
                    ["index.html"] if app_type == "web" else ["main.py"])
            existing_decisions = {str(row.get("field")): row for row in candidate.get("decisions") or []
                                  if isinstance(row, dict) and row.get("field")}
            for field_name in DELIVERY_ALLOWED_DECISION_FIELDS:
                if field_name not in existing_decisions:
                    existing_decisions[field_name] = {
                        "field": field_name, "source": "reviewed_default",
                        "reason": f"字段修复示例：{field_name} 采用合法默认值"}
            candidate["decisions"] = [existing_decisions[name]
                                      for name in DELIVERY_ALLOWED_DECISION_FIELDS
                                      if name in existing_decisions]
            candidate.pop("source", None)
            example = {"patch": {"product.delivery_contract": candidate}}
    elif scope == "decision_table.pending_facts":
        example = {"patch": {scope: "待验证事实说明文本"}}
    return current, example, reference


def role_repair_context(context: dict[str, Any], error: ContractError | None, *,
                        stage: str, source_version: Any = None,
                        task_hint: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """正常流程与恢复流程共用：把原输出、字段错误和合法引用放入局部修复请求。"""
    from .baseline import allowed_references
    detail = role_error_detail(error, stage=stage, source_version=source_version)
    repair = deepcopy(context)
    if detail.get("raw_output") is not None:
        repair["previous_raw_output"] = deepcopy(detail["raw_output"])
    if detail.get("parse_result") is not None:
        repair["previous_parse_result"] = deepcopy(detail["parse_result"])
    repair["validation_error"] = _compact_error_detail(detail)
    repair["error_code"] = detail.get("underlying_code") or detail.get("code")
    repair["error_field_path"] = detail.get("field_path")
    repair["expected"] = detail.get("expected")
    repair["source_version"] = source_version if source_version is not None else detail.get("source_version")
    repair["repair_count"] = int(context.get("repair_count") or 0) + 1
    repair["allowed_references"] = allowed_references(repair)
    path = detail.get("field_path") or "结构"
    message = detail.get("message") or ""
    errors = list(detail.get("errors") or [])
    if not errors:
        errors = [{
            "code": detail.get("underlying_code") or detail.get("code"),
            "message": message,
            "field_path": path,
            "expected": detail.get("expected"),
        }]
    repair["validation_errors"] = deepcopy(errors)
    repair["authorized_paths"] = list(dict.fromkeys(
        str(item.get("field_path")) for item in errors if item.get("field_path")))
    error_summary = "；".join(
        f"{item.get('field_path') or path} {item.get('code') or ''} {item.get('message') or ''}".strip()
        for item in errors[:8])
    json_hint = ""
    if str(detail.get("underlying_code") or detail.get("code") or "") in {
            "LLM_BAD_JSON", "LLM_BAD_OUTPUT"} and "JSON" in (message or ""):
        json_hint = ("；上次不是合法 JSON：必须严格转义字符串中的引号和换行，"
                     "只输出完整合法 JSON 对象，必要时缩短表述但保留全部已分配处理项，不要 Markdown 或解释")
    if str(detail.get("underlying_code") or detail.get("code") or "") == "INCOMPLETE_REVISION":
        json_hint += ("；revisions 必须逐项覆盖本次 issue_ids 的全部问题，每个 issue_id 恰好一项，"
                      "不能只返回已完成的一项")
    repair["repair_error"] = (
        (task_hint or "上次输出不合格，正在修复该字段")
        + f"：{detail.get('underlying_code') or detail.get('code')} {message}"
        + f"；fields={', '.join(repair['authorized_paths']) or path}；errs={error_summary}"
        + json_hint
        + "。合法引用与目标目录见 allowed_references；requirement_refs 只能填需求 ID 或 product，"
          "R-01.rules 等字段路径只能放 target_refs。"
          "必须基于 previous_raw_output / previous_parse_result 只修复 validation_errors "
          "列出的全部错误字段及明确关联字段，保持未涉及内容不变，返回完整短 JSON，不要解释；"
          "不得只修第一个错误，不得改写需求或无关字段。"
          + ("只修正错误字段并保留上次已解析的其他修订补丁，不重新生成整组修订，不新增讨论。"
             if stage == "revise_draft" else ""))
    return repair, detail


def _repair_scope_from_error(error_detail: dict[str, Any],
                             previous_raw: Any) -> str | None:
    """字段级修复只允许改动错误字段及明确关联的容器。"""
    if (not isinstance(previous_raw, dict)
            or not isinstance(previous_raw.get("product"), dict)
            or not isinstance(previous_raw.get("requirements"), list)):
        return None
    path = str(error_detail.get("field_path") or "").strip()
    if not path:
        return None
    match = re.match(r"requirements\[(\d+)\]\.decisions(?:$|\[|\.)", path)
    if match:
        return f"requirements[{match.group(1)}].decisions"
    match = re.match(r"requirements\[(\d+)\]\.([A-Za-z_][A-Za-z0-9_]*)", path)
    if match:
        return f"requirements[{match.group(1)}].{match.group(2)}"
    if path.startswith("product.delivery_contract"):
        return "product.delivery_contract"
    target_ref = (previous_raw.get("decision_table")
                  if isinstance(previous_raw.get("decision_table"), dict) else {})
    if path.startswith("decision_table."):
        return path
    match = re.match(r"product\.([A-Za-z_][A-Za-z0-9_]*)", path)
    if match:
        return f"product.{match.group(1)}"
    if path in {"requirements", "product"}:
        return path
    return None


def _path_tokens(path: str) -> list[Any]:
    tokens: list[Any] = []
    for name, index in re.findall(r"([A-Za-z_][A-Za-z0-9_-]*)|\[(\d+)\]", path):
        tokens.append(int(index) if index else name)
    return tokens


def _get_by_path(data: Any, path: str) -> Any:
    current = data
    for token in _path_tokens(path):
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and isinstance(token, int) and 0 <= token < len(current):
            current = current[token]
        else:
            return None
    return current


def _set_by_path(data: Any, path: str, value: Any) -> bool:
    tokens = _path_tokens(path)
    if not tokens:
        return False
    current = data
    for token in tokens[:-1]:
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and isinstance(token, int) and 0 <= token < len(current):
            current = current[token]
        else:
            return False
    last = tokens[-1]
    if isinstance(current, dict) and last in current:
        current[last] = value
        return True
    if isinstance(current, list) and isinstance(last, int) and 0 <= last < len(current):
        current[last] = value
        return True
    return False


def recover_initial_draft_with_contract_patch(baseline: Any, agent: Any, *,
                                              idea: str, constraints: list[str],
                                              say: Callable[[str], None] | None = None,
                                              target: Path | str | None = None) -> Any:
    """恢复 initial_draft_invalid：只补缺失批次或错误字段，不重跑澄清/发散。"""
    from .baseline import normalize_baseline_output, validate_initial_draft
    from .roles import SYNTHESIZER, role_card
    attempts = list((getattr(baseline, "budget", {}) or {}).get("initial_draft_attempts") or [])
    recovery_attempts: list[dict[str, Any]] = []
    say = say or (lambda _message: None)

    def finish(candidate: Any, raw: dict[str, Any], *, recovered_from: str,
               response: Any, raw_text: Any = None, original: Any = None) -> Any:
        recovery_attempts.append({
            "attempt": len(attempts) + len(recovery_attempts) + 1, "status": "valid",
            "recovered_from": recovered_from,
            "raw_text_output": raw_text,
            "parsed_json": deepcopy(raw),
            "patch_output": deepcopy(response),
            "original_raw_output": deepcopy(original if original is not None else raw),
            "normalized_baseline": candidate.to_json(),
        })
        baseline.budget["initial_draft_recovery_attempts"] = recovery_attempts
        return candidate

    def fail(error: ContractError, raw_draft: Any, **extra: Any) -> None:
        detail = role_error_detail(error, stage="baseline", source_version=0)
        row = {
            "attempt": len(attempts) + len(recovery_attempts) + 1,
            "status": "recovery_failed",
            "code": error.code, "message": error.message,
            "field_path": detail.get("field_path"),
            "error_detail": detail,
            "raw_text_output": getattr(error, "raw_output", None),
            "parsed_json": getattr(error, "parse_result", None),
            "original_raw_output": deepcopy(raw_draft),
            "patch_output": getattr(error, "parse_result", None),
            "normalized_baseline": None,
        }
        row.update(extra)
        recovery_attempts.append(row)
        baseline.budget["initial_draft_recovery_attempts"] = recovery_attempts

    def validate_raw(raw: dict[str, Any]) -> Any:
        candidate = normalize_baseline_output(raw, idea=idea, constraints=constraints)
        problems = validate_initial_draft(candidate)
        if problems:
            raise ContractError("INITIAL_DRAFT_INVALID", "；".join(problems), "baseline",
                                expected="complete requirements, references and delivery contract",
                                actual_type=type(raw).__name__, value=raw)
        return candidate

    state = load_initial_batch_state(target)
    if isinstance(state, dict):
        say("恢复需求初稿：复用已完成批次，只补缺失批次和错误字段，不重新发散")
        batches = state.get("batches") or {}
        try:
            for batch in batches.values():
                if batch.get("status") == "done":
                    continue
                bid = str(batch.get("batch_id"))
                ids = list(batch.get("requirement_ids") or [])
                context = deepcopy({
                    "idea": idea, "constraints": list(constraints or []),
                    "draft_task": "requirement_batch", "batch_id": bid,
                    "batch_index": list(batches).index(bid) + 1,
                    "batch_total": len(batches),
                    "batch_requirement_ids": ids,
                    "requirement_index": deepcopy(state.get("requirement_index") or []),
                    "outline": deepcopy(state.get("outline") or {}),
                    "baseline_version": 0, "source_version": 0,
                    "source_binding": {"resumed": True, "source_version": 0},
                })
                context["_retry_owner"] = "pipeline"
                batch["status"] = "active"
                batch["attempts"] = int(batch.get("attempts") or 0) + 1
                batch["started_at"] = now_iso()
                save_initial_batch_state(target, state)
                try:
                    response = agent.respond("baseline", role_card(SYNTHESIZER.id), context)
                except ContractError as error:
                    batch["status"] = "error"
                    batch["error"] = role_error_detail(error, stage="baseline", source_version=0)
                    save_initial_batch_state(target, state)
                    fail(error, state.get("outline") or {}, batch_id=bid)
                    raise
                merge_requirement_batch(state, bid, response)
                batch["finished_at"] = now_iso()
                save_initial_batch_state(target, state)
                say(f"  · 需求批次 {bid} 完成：{len(ids)} 条需求")
            raw_draft = materialize_outline_raw(state)
            expected_ids = [str(row.get("id")) for row in state.get("requirement_index") or []]
            present = [str(row.get("id")) for row in raw_draft.get("requirements") or []]
            missing = [rid for rid in expected_ids if rid not in present]
            if missing:
                raise ContractError("BATCH_INCOMPLETE",
                                    f"仍有未完成需求批次：{'、'.join(missing)}",
                                    "requirements", expected=expected_ids, value=present)
            try:
                candidate = validate_raw(raw_draft)
            except ContractError as error:
                raw_draft = _recover_field_patch(
                    raw_draft, error, agent=agent, idea=idea, constraints=constraints,
                    role_card=role_card, synthesizer=SYNTHESIZER,
                    recovery_attempts=recovery_attempts, attempts=attempts,
                    baseline=baseline, validate_raw=validate_raw)
                return finish(raw_draft[0], raw_draft[1], recovered_from="initial_draft_batches",
                              response=raw_draft[2])
            return finish(candidate, raw_draft, recovered_from="initial_draft_batches",
                          response=None)
        except ContractError as error:
            if not any(row.get("status") == "recovery_failed" for row in recovery_attempts):
                fail(error, state.get("outline") or {})
            raise

    raw_draft = None
    selected_detail: dict[str, Any] = {}
    for attempt in reversed(attempts):
        if not isinstance(attempt, dict):
            continue
        raw = attempt.get("parsed_json")
        if not isinstance(raw, dict):
            raw = attempt.get("raw_output")
        if isinstance(raw, dict) and isinstance(raw.get("requirements"), list):
            raw_draft = deepcopy(raw)
            selected_detail = deepcopy(attempt.get("error_detail") or {})
            selected_detail.setdefault("code", attempt.get("code"))
            selected_detail.setdefault("field_path", attempt.get("field_path"))
            break
    if raw_draft is None:
        raise ContractError("NO_RECOVERABLE_DRAFT", "没有可用于补全的已解析初稿",
                            "initial_draft_attempts")
    say("恢复需求初稿：使用已保存的可解析初稿局部恢复，不重新发散")
    try:
        try:
            candidate = validate_raw(raw_draft)
        except ContractError:
            candidate = None
        if candidate is not None:
            return finish(candidate, raw_draft, recovered_from="initial_draft_attempts",
                          response=None)
        product = raw_draft.get("product") if isinstance(raw_draft.get("product"), dict) else {}
        if product.get("delivery_contract") is None:
            _cur, _example, _reference = _field_patch_reference(
                "product.delivery_contract", raw_draft, {})
            context = deepcopy({
                "idea": idea, "constraints": list(constraints or []),
                "repair_task": "delivery_contract_patch",
                "patch_targets": ["product.delivery_contract"],
                "current_value": _cur,
                "field_reference": _reference,
                "legal_values": _reference.get("allowed_values") or {},
                "field_guide": _reference.get("field_guide") or {},
                "combination_constraints": _reference.get("combinations") or [],
                "patch_example": _example,
                "repair_error": "恢复运行：只补全缺失的 product.delivery_contract，"
                                "返回 {\"patch\":{\"product.delivery_contract\":{...}}}，"
                                "不得返回完整初稿或修改其他字段；按 legal_values/field_guide/"
                                "combination_constraints/patch_example 填全字段。",
            })
            context["_retry_owner"] = "pipeline"
            response = agent.respond("baseline", role_card(SYNTHESIZER.id), context)
            raw_text = getattr(agent, "last_raw_text", None)
            merged, _changed = merge_delivery_contract_patch(raw_draft, response)
            candidate = validate_raw(merged)
            return finish(candidate, merged, recovered_from="initial_draft_attempts",
                          response=response, raw_text=raw_text, original=raw_draft)
        scope = _repair_scope_from_error(selected_detail, raw_draft) or "product.delivery_contract"
        merged, changed, response, candidate = _recover_field_patch(
            raw_draft,
            ContractError(str(selected_detail.get("code") or "INVALID_FIELD"),
                          str(selected_detail.get("message") or "字段需要修复"), "baseline",
                          expected=selected_detail.get("expected"),
                          actual_type=selected_detail.get("actual_type"),
                          value=selected_detail.get("value")),
            agent=agent, idea=idea, constraints=constraints,
            role_card=role_card, synthesizer=SYNTHESIZER,
            recovery_attempts=recovery_attempts, attempts=attempts,
            baseline=baseline, validate_raw=validate_raw,
            scope_override=scope)
        return finish(candidate, merged, recovered_from="initial_draft_attempts",
                      response=response, original=raw_draft)
    except ContractError as error:
        if not any(row.get("status") == "recovery_failed" for row in recovery_attempts):
            fail(error, raw_draft)
        raise


def _recover_field_patch(raw_draft: dict[str, Any], error: ContractError, *,
                         agent: Any, idea: str, constraints: list[str],
                         role_card: Any, synthesizer: Any,
                         recovery_attempts: list[dict[str, Any]],
                         attempts: list[dict[str, Any]], baseline: Any,
                         validate_raw: Any,
                         scope_override: str | None = None) -> Any:
    detail = role_error_detail(error, stage="baseline", source_version=0)
    scope = scope_override or _repair_scope_from_error(detail, raw_draft) or "product"
    if isinstance(scope, str) and scope.startswith("product.delivery_contract"):
        scope = "product.delivery_contract"
    contract = (raw_draft.get("product") or {}).get("delivery_contract") \
        if isinstance(raw_draft.get("product"), dict) else None
    if scope == "product.delivery_contract" and contract is not None:
        repair_task, allow_replace = "contract_update_patch", True
    elif scope == "product.delivery_contract":
        repair_task, allow_replace = "delivery_contract_patch", False
    else:
        repair_task, allow_replace = "field_patch", True
    current_value, patch_example, field_reference = _field_patch_reference(scope, raw_draft, detail)
    context = deepcopy({
        "idea": idea, "constraints": list(constraints or []),
        "repair_task": repair_task,
        "patch_targets": [scope],
        "allow_replace": allow_replace,
        "current_value": current_value,
        "field_reference": field_reference,
        "legal_values": field_reference.get("allowed_values") or field_reference.get("legal_values") or {},
        "field_guide": field_reference.get("field_guide") or {},
        "combination_constraints": field_reference.get("combinations") or [],
        "patch_example": patch_example,
        "validation_error": _compact_error_detail(detail),
        "error_field_path": detail.get("field_path") or scope,
        "expected": detail.get("expected"),
        "repair_error": (
            "恢复运行：只修复指定错误字段，返回 {\"patch\":{\"" + scope
            + "\":<完整新值>}}，不得返回完整初稿或修改其他字段。"
            "只依据 current_value、legal_values、field_guide、combination_constraints 和 patch_example 修复；"
            "禁止猜测非法枚举（如 browser），不得改写用户交付要求。"
            + ("允许替换已有对象。" if allow_replace else "只允许补全缺失字段。")),
        "repair_count": len(recovery_attempts),
    })
    context["_retry_owner"] = "pipeline"
    try:
        response = agent.respond("baseline", role_card(synthesizer.id), context)
    except ContractError as patch_error:
        fail_detail = role_error_detail(patch_error, stage="baseline", source_version=0)
        recovery_attempts.append({
            "attempt": len(attempts) + len(recovery_attempts) + 1,
            "status": "recovery_failed", "code": patch_error.code,
            "message": patch_error.message, "field_path": fail_detail.get("field_path"),
            "error_detail": fail_detail, "original_raw_output": deepcopy(raw_draft),
            "normalized_baseline": None,
        })
        baseline.budget["initial_draft_recovery_attempts"] = recovery_attempts
        raise
    if isinstance(response, dict) and "patch" in response:
        merged, changed = merge_authorized_patch(
            raw_draft, response, allowed_paths=[scope], allow_replace=allow_replace)
    elif repair_task == "delivery_contract_patch":
        merged, changed = merge_delivery_contract_patch(raw_draft, response)
    else:
        # 兼容旧适配器返回的完整候选：只允许授权范围内发生变化。
        merged = deepcopy(response) if isinstance(response, dict) else {}
        changed = _collect_changed_paths(raw_draft, merged)
        outside = [path for path in changed
                   if not (path == scope or path.startswith(scope + ".")
                           or path.startswith(scope + "["))]
        if outside:
            raise ContractError("UNAUTHORIZED_PATCH",
                                "恢复补丁改写了未授权路径：" + "、".join(outside[:4]),
                                outside[0], expected=[scope])
    try:
        candidate = validate_raw(merged)
    except ContractError as error:
        fail_detail = role_error_detail(error, stage="baseline", source_version=0)
        recovery_attempts.append({
            "attempt": len(attempts) + len(recovery_attempts) + 1,
            "status": "recovery_failed", "code": error.code,
            "message": error.message, "field_path": fail_detail.get("field_path"),
            "error_detail": fail_detail, "original_raw_output": deepcopy(raw_draft),
            "patch_output": deepcopy(response), "normalized_baseline": None,
        })
        baseline.budget["initial_draft_recovery_attempts"] = recovery_attempts
        raise
    return merged, changed, response, candidate


def _repair_changed_paths(previous_raw: Any, candidate_raw: Any,
                          error_detail: dict[str, Any], *, idea: str,
                          constraints: list[str]) -> tuple[str | None, list[str]]:
    """只比较两份模型原始 JSON，不把程序规范化产物混入范围判定。"""
    scope = _repair_scope_from_error(error_detail, previous_raw)
    if not scope or not isinstance(candidate_raw, dict):
        return scope, []
    changed = _collect_changed_paths(previous_raw, candidate_raw)
    return scope, changed


AUTHORIZED_DELIVERY_PATCH = ("product.delivery_contract",)


def _set_authorized_leaf(original: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """仅在授权补全路径上新增/补全末级字段；父对象缺失或类型错误要明确报错。"""
    merged = deepcopy(original)
    tokens = path.split(".")
    current: Any = merged
    for index, token in enumerate(tokens[:-1]):
        if not isinstance(current, dict):
            raise ContractError("PATCH_PARENT_INVALID",
                                f"补全路径 {path} 的父对象不是对象", ".".join(tokens[:index]),
                                expected="object", actual_type=type(current).__name__)
        if token not in current:
            raise ContractError("PATCH_PARENT_MISSING",
                                f"补全路径 {path} 的父对象不存在：{'.'.join(tokens[:index + 1])}",
                                ".".join(tokens[:index + 1]), expected="existing object")
        current = current[token]
    if not isinstance(current, dict):
        raise ContractError("PATCH_PARENT_INVALID",
                            f"补全路径 {path} 的父对象不是对象", ".".join(tokens[:-1]),
                            expected="object", actual_type=type(current).__name__)
    leaf = tokens[-1]
    if leaf in current and current[leaf] is not None:
        raise ContractError("PATCH_TARGET_EXISTS",
                            f"字段 {path} 已存在，定向补全只允许新增缺失末级字段",
                            path, expected="missing or null", value=current[leaf])
    current[leaf] = deepcopy(value)
    return merged


def merge_delivery_contract_patch(original: Any, response: Any) -> tuple[dict[str, Any], list[str]]:
    """把字段补全信封合并到原始初稿 JSON 的深拷贝；拒绝任何未授权路径。"""
    if not isinstance(original, dict):
        raise ContractError("INVALID_BASELINE", "原始初稿必须是对象", "baseline")
    if not isinstance(response, dict):
        raise ContractError("INVALID_OUTPUT", "字段补全输出必须是对象", "patch")
    extra_top = sorted(set(response) - {"patch"})
    if extra_top:
        raise ContractError("PATCH_ENVELOPE_INVALID",
                            f"字段补全信封只允许 patch，收到 {extra_top[0]}",
                            extra_top[0], expected=["patch"], value=list(response))
    patch = response.get("patch")
    if not isinstance(patch, dict) or not patch:
        raise ContractError("INVALID_OUTPUT", "字段补全必须提供非空 patch 对象", "patch")
    unauthorized = sorted(set(patch) - set(AUTHORIZED_DELIVERY_PATCH))
    if unauthorized:
        raise ContractError("UNAUTHORIZED_PATCH",
                            f"本次只授权补全 product.delivery_contract，不得包含 {unauthorized[0]}",
                            f"patch.{unauthorized[0]}", expected=list(AUTHORIZED_DELIVERY_PATCH),
                            value=list(patch))
    if "product.delivery_contract" not in patch:
        raise ContractError("MISSING_PATCH_FIELD",
                            "patch 缺少 product.delivery_contract", "patch",
                            expected=list(AUTHORIZED_DELIVERY_PATCH))
    contract = patch["product.delivery_contract"]
    if not isinstance(contract, dict) or not contract:
        raise ContractError("INVALID_FIELD", "product.delivery_contract 补全值必须是对象",
                            "patch.product.delivery_contract", expected="object",
                            actual_type=type(contract).__name__)
    merged = _set_authorized_leaf(original, "product.delivery_contract", contract)
    changed = _collect_changed_paths(original, merged)
    outside = [path for path in changed if path not in AUTHORIZED_DELIVERY_PATCH
               and not any(path.startswith(path_scope + ".") for path_scope in AUTHORIZED_DELIVERY_PATCH)]
    if outside:
        raise ContractError("UNAUTHORIZED_PATCH",
                            "字段补全改写了未授权路径：" + "、".join(outside[:4]),
                            outside[0], expected=list(AUTHORIZED_DELIVERY_PATCH))
    return merged, changed


def merge_authorized_patch(original: Any, response: Any, *,
                           allowed_paths: list[str] | tuple[str, ...],
                           allow_replace: bool = True) -> tuple[dict[str, Any], list[str]]:
    """在副本上应用授权字段补丁；未授权路径或父结构错误直接拒绝。"""
    if not isinstance(original, dict):
        raise ContractError("INVALID_BASELINE", "原始候选必须是对象", "baseline")
    if not isinstance(response, dict):
        raise ContractError("INVALID_OUTPUT", "字段补丁输出必须是对象", "patch")
    extra_top = sorted(set(response) - {"patch"})
    if extra_top:
        raise ContractError("PATCH_ENVELOPE_INVALID",
                            f"字段补丁信封只允许 patch，收到 {extra_top[0]}",
                            extra_top[0], expected=["patch"], value=list(response))
    patch = response.get("patch")
    if not isinstance(patch, dict) or not patch:
        raise ContractError("INVALID_OUTPUT", "字段补丁必须提供非空 patch 对象", "patch")
    allowed = [str(item) for item in allowed_paths if str(item).strip()]
    unauthorized = sorted(set(patch) - set(allowed))
    if unauthorized:
        raise ContractError("UNAUTHORIZED_PATCH",
                            f"本次只授权修改 {'、'.join(allowed)}，不得包含 {unauthorized[0]}",
                            f"patch.{unauthorized[0]}", expected=allowed, value=list(patch))
    merged = deepcopy(original)
    for path, value in patch.items():
        tokens = _path_tokens(path)
        if not tokens:
            raise ContractError("INVALID_FIELD", "补丁路径无效", f"patch.{path}")
        current: Any = merged
        for index, token in enumerate(tokens[:-1]):
            if isinstance(current, dict) and token in current:
                current = current[token]
            elif isinstance(current, list) and isinstance(token, int) and 0 <= token < len(current):
                current = current[token]
            else:
                raise ContractError(
                    "PATCH_PARENT_MISSING",
                    f"补丁路径 {path} 的父结构不存在：{'.'.join(str(x) for x in tokens[:index + 1])}",
                    f"patch.{path}", expected="existing container")
        last = tokens[-1]
        exists = ((isinstance(current, dict) and last in current)
                  or (isinstance(current, list) and isinstance(last, int)
                      and 0 <= last < len(current)))
        if not exists and not allow_replace:
            raise ContractError("PATCH_TARGET_MISSING", f"字段 {path} 不存在，不能新增",
                                f"patch.{path}", expected=list(allowed))
        if not _set_by_path(merged, path, deepcopy(value)):
            raise ContractError("INVALID_FIELD", f"补丁路径 {path} 无法写入", f"patch.{path}")
    changed = _collect_changed_paths(original, merged)
    outside = [path for path in changed
               if not any(path == scope or path.startswith(scope + ".")
                          or path.startswith(scope + "[") for scope in allowed)]
    if outside:
        raise ContractError("UNAUTHORIZED_PATCH",
                            "字段补丁改写了未授权路径：" + "、".join(outside[:4]),
                            outside[0], expected=allowed)
    return merged, changed


BASELINE_BATCH_FILENAME = "initial_draft_batches.json"


def _batch_state_path(target: Path) -> Path:
    return Path(target) / BASELINE_BATCH_FILENAME


def load_initial_batch_state(target: Path | str | None) -> dict[str, Any] | None:
    if target is None:
        return None
    base = Path(target)
    for candidate in (base / BASELINE_BATCH_FILENAME,
                      base.parent / BASELINE_BATCH_FILENAME):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("requirement_index"), list):
                return data
    return None


def save_initial_batch_state(target: Path | str | None,
                             state: dict[str, Any] | None) -> None:
    if target is None or state is None:
        return
    base = Path(target)
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / (BASELINE_BATCH_FILENAME + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    tmp.replace(base / BASELINE_BATCH_FILENAME)


def _outline_index(raw: dict[str, Any]) -> list[dict[str, Any]] | None:
    if not isinstance(raw, dict) or raw.get("requirement_index") is None:
        return None
    from .baseline import normalize_requirement_index
    return normalize_requirement_index(raw.get("requirement_index"))


def plan_requirement_batches(index: list[dict[str, Any]],
                             missing_ids: list[str], *,
                             batch_size: int = 2) -> list[dict[str, Any]]:
    size = max(1, min(int(batch_size or 2), 3))
    batches: list[dict[str, Any]] = []
    for offset in range(0, len(missing_ids), size):
        ids = missing_ids[offset:offset + size]
        batches.append({
            "batch_id": f"B{len(batches) + 1:02d}",
            "requirement_ids": ids,
            "status": "pending",
            "attempts": 0,
            "error": None,
        })
    return batches


def build_batch_skeleton(outline: dict[str, Any]) -> dict[str, Any]:
    skeleton = {key: deepcopy(value) for key, value in outline.items()
                if key not in {"requirement_index", "requirements"}}
    skeleton["product"] = deepcopy(skeleton.get("product") or {})
    if not isinstance(skeleton.get("decision_table"), dict):
        skeleton["decision_table"] = {}
    return skeleton


def materialize_outline_raw(state: dict[str, Any]) -> dict[str, Any]:
    raw = deepcopy(state.get("outline") or {})
    index = state.get("requirement_index") or []
    by_id = state.get("requirements_by_id") or {}
    raw["requirements"] = [deepcopy(by_id[str(row.get("id"))])
                           for row in index if str(row.get("id")) in by_id]
    return raw


def merge_requirement_batch(state: dict[str, Any], batch_id: str,
                            response: Any) -> dict[str, Any]:
    from .baseline import normalize_baseline_batch_output
    batches = state.get("batches") or {}
    batch = batches.get(batch_id)
    if not isinstance(batch, dict):
        raise ContractError("UNKNOWN_BATCH", f"未知批次 {batch_id}", "batch_id")
    context = {"batch_id": batch_id,
               "batch_requirement_ids": list(batch.get("requirement_ids") or [])}
    normalized = normalize_baseline_batch_output(response, context=context)
    by_id = state.setdefault("requirements_by_id", {})
    for row in normalized["requirements"]:
        rid = str(row.get("id"))
        existing = by_id.get(rid)
        if existing is not None and existing != row:
            # 同一批次重放若内容不同，不能悄悄覆盖已完成结果。
            owner = None
            for other in batches.values():
                if other.get("batch_id") != batch_id and other.get("status") == "done" \
                        and rid in (other.get("requirement_ids") or []):
                    owner = other.get("batch_id")
                    break
            if owner or batch.get("status") == "done":
                raise ContractError("BATCH_REPLAY_CONFLICT",
                                    f"需求 {rid} 已完成，重放批次不得改写", f"requirements.{rid}")
        by_id[rid] = deepcopy(row)
    batch["status"] = "done"
    batch["error"] = None
    batch["output"] = deepcopy(normalized["requirements"])
    if batch_id not in (state.get("completed_batch_ids") or []):
        state.setdefault("completed_batch_ids", []).append(batch_id)
    state["updated_at"] = now_iso()
    return normalized


def recover_incomplete_draft_batches(target: str | Path, baseline: Any, board: Any,
                                     agent: Any, *, say: Callable[[str], None] | None = None,
                                     max_attempts: int = 2) -> dict[str, Any]:
    """只重生成含不完整需求的初稿批次；其他批次、用户输入与硬约束保持不变。"""
    from .baseline import (normalize_baseline_batch_output, normalize_requirement,
                           requirement_draft_missing_fields, requirement_is_batch_origin)
    from .storage import now_iso
    say = say or (lambda _message: None)
    state = load_initial_batch_state(target)
    index = (state.get("requirement_index") or []) if isinstance(state, dict) else []
    index_ids = {str(row.get("id")) for row in index}
    incomplete_rows = [row for row in baseline.requirements
                       if requirement_draft_missing_fields(row)]
    batch_candidates = [row for row in incomplete_rows
                        if requirement_is_batch_origin(row, None)]
    if not batch_candidates:
        return {"regenerated_requirement_ids": [], "batches": [], "calls": 0}
    if not isinstance(state, dict):
        raise ContractError("DRAFT_RECOVERY_UNAVAILABLE",
                            "找不到可重生成的初稿批次记录", "initial_draft_batches")
    unknown = [str(row.get("id")) for row in batch_candidates
               if str(row.get("id")) not in index_ids]
    if unknown:
        raise ContractError("DRAFT_RECOVERY_UNAVAILABLE",
                            f"初稿索引中缺少不完整需求：{'、'.join(unknown)}",
                            "initial_draft_batches")
    incomplete = [str(row.get("id")) for row in batch_candidates]
    by_id = state.setdefault("requirements_by_id", {})
    for rid in incomplete:
        by_id.pop(rid, None)
    batches = state.get("batches") or {}
    target_batches = [batch for batch in batches.values()
                      if set(str(item) for item in (batch.get("requirement_ids") or []))
                      & set(incomplete)]
    if not target_batches:
        raise ContractError("DRAFT_RECOVERY_UNAVAILABLE",
                            "没有覆盖不完整需求的初稿批次", "initial_draft_batches")
    target_ids = {str(batch.get("batch_id")) for batch in target_batches}
    state["completed_batch_ids"] = [bid for bid in (state.get("completed_batch_ids") or [])
                                    if str(bid) not in target_ids]
    skeleton = build_batch_skeleton(state.get("outline") or {})
    context_base = {
        "idea": board.idea, "constraints": list(baseline.constraints or []),
        "claims": _claims_view(board),
        "assumptions": [{"text": row.get("text"), "verify_by": row.get("verify_by")}
                        for row in board.assumptions],
        "decisions": _public_decisions(board.decisions),
        "answers": {},
    }
    non_retryable = {
        "CLI_TIMEOUT", "CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_CANCELLED",
        "CLI_CLEANUP_FAILED", "CLI_START_FAILED", "MODEL_AUTH_FAILED", "MODEL_QUOTA",
        "LLM_NOT_CONFIGURED", "LLM_UNAVAILABLE",
    }
    calls = 0
    regenerated: list[str] = []
    done_batches: list[str] = []
    for position, batch in enumerate(target_batches, 1):
        bid = str(batch.get("batch_id"))
        ids = [str(item) for item in (batch.get("requirement_ids") or [])]
        batch["status"] = "pending"
        batch["attempts"] = 0
        batch["error"] = None
        save_initial_batch_state(target, state)
        batch_context = deepcopy(context_base)
        batch_context.update({
            "draft_task": "requirement_batch", "batch_id": bid,
            "batch_index": position, "batch_total": len(target_batches),
            "batch_requirement_ids": ids,
            "requirement_index": deepcopy(index), "outline": deepcopy(skeleton),
            "baseline_version": 0, "source_version": 0,
            "task_id": f"baseline:{bid}", "recovery_reason": "recover_incomplete_initial_draft",
        })
        say(f"  · 重新生成不完整需求批次 {bid}（{'、'.join(ids)}）")
        succeeded = False
        last_error: ContractError | None = None
        for attempt in range(1, max_attempts + 1):
            params = dict(batch_context)
            params["_retry_owner"] = "pipeline"
            calls += 1
            try:
                raw = agent.respond("baseline", SYNTHESIZER, params)
                normalized = normalize_baseline_batch_output(
                    raw, context={"batch_id": bid, "batch_requirement_ids": ids})
                merge_requirement_batch(state, bid, normalized)
                succeeded = True
                break
            except ContractError as error:
                if getattr(error, "raw_output", None) is None:
                    raw_output = getattr(agent, "last_raw_text", None)
                    if isinstance(raw_output, str):
                        error.raw_output = raw_output
                last_error = error
                if (attempt < max_attempts and error.code not in non_retryable
                        and error.code not in CLI_NON_RETRYABLE_ERRORS):
                    batch_context, _detail = role_repair_context(
                        batch_context, error, stage="baseline", source_version=0,
                        task_hint=f"需求批次 {bid} 初稿不完整或格式错误，只重写该批次并补齐所有必需字段")
                    batch_context.update({
                        "draft_task": "requirement_batch", "batch_id": bid,
                        "batch_requirement_ids": ids,
                        "requirement_index": deepcopy(index),
                        "outline": deepcopy(skeleton),
                        "task_id": f"baseline:{bid}",
                        "recovery_reason": "recover_incomplete_initial_draft",
                    })
                    continue
                break
        if not succeeded:
            batch["status"] = "error"
            batch["error"] = {"code": last_error.code if last_error else "DRAFT_RECOVERY_FAILED",
                              "message": last_error.message if last_error else "批次恢复失败"}
            save_initial_batch_state(target, state)
            raise ContractError(
                "DRAFT_RECOVERY_FAILED",
                f"初稿批次 {bid} 重生成失败："
                f"{last_error.message if last_error else '未返回有效结果'}",
                "initial_draft_batches")
        done_batches.append(bid)
        regenerated.extend(ids)
        save_initial_batch_state(target, state)
    positions = {str(row.get("id")): pos for pos, row in enumerate(baseline.requirements)}
    for rid in regenerated:
        row = by_id.get(rid)
        if not isinstance(row, dict):
            raise ContractError("DRAFT_RECOVERY_FAILED",
                                f"重生成后仍缺少需求 {rid}", "initial_draft_batches")
        missing = requirement_draft_missing_fields(row)
        if missing:
            raise ContractError("INCOMPLETE_REQUIREMENT",
                                f"重生成需求 {rid} 仍缺少字段：{'、'.join(missing)}",
                                "initial_draft_batches")
        baseline.requirements[positions[rid]] = normalize_requirement(
            deepcopy(row), req_id=rid, index=positions[rid])
    baseline.version = int(baseline.version or 0) + 1
    baseline.status = "draft"
    baseline.stop_reason = ""
    for issue in baseline.issues:
        rid = str(issue.get("requirement_id") or "")
        if (issue.get("status") == "open" and rid in regenerated
                and issue.get("field") in {"actors", "trigger", "normal_flow",
                                            "exceptions", "acceptance"}):
            issue["status"] = "resolved"
            issue["closed_version"] = baseline.version
            issue["resolution"] = {
                "verified_by": "draft_batch_regeneration",
                "batch_id": ",".join(done_batches),
                "note": "初稿批次已重新生成并通过完整性与类型校验，原结构缺口关闭",
                "at": now_iso(),
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
            }
    return {"regenerated_requirement_ids": regenerated, "batches": done_batches,
            "calls": calls, "new_version": baseline.version}


def resolve_coverage_todos(baseline: Any, *, call_model: Callable[[dict[str, Any]], Any],
                           idea: str = "", constraints: list[str] | None = None,
                           say: Callable[[str], None] | None = None,
                           max_attempts: int = 2,
                           bump_version: bool = False) -> dict[str, Any]:
    """对覆盖待办做定向语义分析：关联已有条目或生成完整需求，不按关键词裁决。"""
    from .baseline import (apply_coverage_todo_decisions, normalize_coverage_todo_output)
    say = say or (lambda _message: None)
    todos = baseline.budget.get("explicit_coverage_todos") or []
    pending = [deepcopy(row) for row in todos
               if isinstance(row, dict) and row.get("status") != "resolved"]
    if not pending:
        return {"resolved_todo_ids": [], "created_requirement_ids": [],
                "updated_requirement_ids": [], "removed_requirement_ids": [],
                "calls": 0, "errors": []}
    if baseline.budget.get("exhausted") or baseline.budget_exceeded():
        return {"resolved_todo_ids": [], "created_requirement_ids": [],
                "updated_requirement_ids": [], "removed_requirement_ids": [],
                "calls": 0, "errors": [{"code": "BUDGET_EXHAUSTED",
                                        "message": "预算已耗尽，覆盖待办保持未完成"}]}
    requirements_view = [
        {key: deepcopy(row.get(key)) for key in (
            "id", "name", "text", "user_goal", "priority", "actors", "preconditions",
            "external_dependencies", "trigger", "normal_flow", "exceptions", "rules",
            "acceptance", "sources")}
        for row in baseline.requirements
    ]
    exact_decisions: list[dict[str, Any]] = []
    exact_resolved: list[str] = []
    applied_exact: dict[str, Any] = {
        "resolved_todo_ids": [], "created_requirement_ids": [],
        "updated_requirement_ids": [], "removed_requirement_ids": [],
        "requirement_changed": False,
    }
    model_pending: list[dict[str, Any]] = []
    for todo in pending:
        if todo.get("requirement_id"):
            model_pending.append(todo)
            continue
        needle = re.sub(r"\s+", "", str(todo.get("text") or ""))
        hits = []
        if needle:
            for row in requirements_view:
                haystack = re.sub(r"\s+", "", json.dumps(row, ensure_ascii=False))
                if needle in haystack and row.get("id"):
                    hits.append(str(row["id"]))
        if hits:
            exact_decisions.append({
                "id": todo.get("id"), "disposition": "linked",
                "requirement_ids": hits,
                "reason": "现有需求条目原样保留了用户完整原话",
            })
            exact_resolved.append(str(todo.get("id")))
        else:
            model_pending.append(todo)
    if exact_decisions:
        applied_exact = apply_coverage_todo_decisions(
            baseline, exact_decisions, bump_version=bump_version)
        if say:
            say(f"  · 覆盖待办已按现有条目原话核对：{len(exact_resolved)} 条")
    if not model_pending:
        return {"resolved_todo_ids": list(dict.fromkeys(
                    [*exact_resolved, *(applied_exact.get("resolved_todo_ids") or [])])),
                "created_requirement_ids": list(applied_exact.get("created_requirement_ids") or []),
                "updated_requirement_ids": list(applied_exact.get("updated_requirement_ids") or []),
                "removed_requirement_ids": list(applied_exact.get("removed_requirement_ids") or []),
                "requirement_changed": bool(applied_exact.get("requirement_changed")),
                "calls": 0, "errors": []}
    pending = model_pending
    todo_view: list[dict[str, Any]] = []
    for todo in pending:
        item = {"id": todo.get("id"), "text": todo.get("text") or "",
                "source": todo.get("source") or "idea"}
        own_id = str(todo.get("requirement_id") or "").strip()
        if own_id:
            item["requirement_id"] = own_id
            item["current_requirement"] = next(
                (row for row in requirements_view if str(row.get("id")) == own_id), None)
        todo_view.append(item)
    base_context = {
        "task_view": "explicit_coverage",
        "idea": idea or baseline.idea,
        "constraints": list(constraints if constraints is not None else (baseline.constraints or [])),
        "baseline_version": baseline.version,
        "baseline_hash": baseline.hash,
        "requirement_ids": [str(row.get("id")) for row in baseline.requirements],
        "requirement_draft": {"product": deepcopy(baseline.product),
                              "requirements": requirements_view},
        "coverage_todos": todo_view,
    }
    non_retryable = {
        "CLI_TIMEOUT", "CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_CANCELLED",
        "CLI_CLEANUP_FAILED", "CLI_START_FAILED", "MODEL_AUTH_FAILED", "MODEL_QUOTA",
        "LLM_NOT_CONFIGURED", "LLM_UNAVAILABLE", "BUDGET_EXHAUSTED",
    }
    calls = 0
    errors: list[dict[str, Any]] = []
    last_raw: Any = None
    for attempt in range(1, max_attempts + 1):
        if baseline.budget.get("exhausted"):
            break
        context = deepcopy(base_context)
        if attempt > 1:
            previous = errors[-1] if errors else {}
            context["repair_error"] = (
                "上次覆盖分析输出未通过校验。逐条覆盖全部待办编号并保持每条恰好一次；"
                "linked 只能引用现有需求编号；new/completed 必须给出完整 requirements 字段，"
                "text 必须原样保留待办中的用户原话。错误："
                + str(previous.get("message") or previous.get("code") or ""))
            context["validation_error"] = deepcopy(previous)
            if last_raw is not None:
                context["previous_raw_output"] = deepcopy(last_raw)
        calls += 1
        try:
            raw = call_model(context)
            last_raw = raw
            normalized = normalize_coverage_todo_output(raw, context=context)
            result = apply_coverage_todo_decisions(
                baseline, normalized["decisions"], bump_version=bump_version)
            result["resolved_todo_ids"] = list(dict.fromkeys(
                [*exact_resolved, *(result.get("resolved_todo_ids") or [])]))
            result["requirement_changed"] = bool(
                result.get("requirement_changed") or applied_exact.get("requirement_changed"))
            result.update(calls=calls, errors=errors)
            baseline.budget["coverage_resolution_calls"] = int(
                baseline.budget.get("coverage_resolution_calls") or 0) + calls
            if say and result.get("resolved_todo_ids"):
                say(f"  · 覆盖待办已定向核对：{len(result['resolved_todo_ids'])} 条"
                    + (f"，新增需求 {'、'.join(result.get('created_requirement_ids') or [])}"
                       if result.get("created_requirement_ids") else ""))
            return result
        except ContractError as error:
            detail = role_error_detail(error, stage="baseline", source_version=baseline.version)
            errors.append({"attempt": attempt, "code": error.code,
                           "message": error.message,
                           "field_path": detail.get("field_path")})
            if error.code in non_retryable or error.code == "REVISION_PROTOCOL_INVALID":
                if error.code not in {"BUDGET_EXHAUSTED"}:
                    baseline.stop_reason = baseline.stop_reason or "provider_error"
                break
    baseline.budget["coverage_resolution_calls"] = int(
        baseline.budget.get("coverage_resolution_calls") or 0) + calls
    baseline.budget["coverage_resolution_errors"] = [
        *(baseline.budget.get("coverage_resolution_errors") or []), *errors][-20:]
    if say and errors:
        say(f"  · 覆盖待办定向分析未完成：{errors[-1].get('code')} {errors[-1].get('message')}")
    return {"resolved_todo_ids": list(dict.fromkeys(exact_resolved)),
            "created_requirement_ids": list(applied_exact.get("created_requirement_ids") or []),
            "updated_requirement_ids": list(applied_exact.get("updated_requirement_ids") or []),
            "removed_requirement_ids": list(applied_exact.get("removed_requirement_ids") or []),
            "requirement_changed": bool(applied_exact.get("requirement_changed")),
            "calls": calls, "errors": errors}


def _path_within_scope(path: str, scope: str) -> bool:
    if not scope:
        return True
    return (path == scope or path.startswith(scope + ".")
            or path.startswith(scope + "[")
            or scope.startswith(path + ".") or scope.startswith(path + "["))


def _unanswered_questions(rows):
    """已回答的问题不再作为“待问”抛给后续角色，答案只通过决定列表传递。"""
    return _public_questions([row for row in rows if not row.get("resolution")])


def _diverge_context(idea, constraints, decisions):
    """发散阶段所有角色共享同一份冻结上下文。"""
    return {**isolated_context(idea, constraints), "decisions": _public_decisions(decisions)}


def _technical_errors(board):
    rows = board.open_questions + board.objections
    return [row for row in rows if row.get("triage") == "technical_error"]


def _technical_error_message(rows: list[dict[str, Any]]) -> str:
    """技术故障对外只给一条信息：这不是用户要回答的业务问题。"""
    ids = "、".join(row["id"] for row in rows[:8])
    more = "…" if len(rows) > 8 else ""
    return (f"内部整理失败（{len(rows)} 项：{ids}{more}）。"
            "这些不是需要你回答的业务问题；点「重试」会复用已完成的讨论继续整理。")



Progress = Callable[[str], None]


@dataclass
class RunResult:
    run_id: str
    out_dir: Path
    board: Blackboard
    events: EventLog
    proposal_path: Path
    report: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return self.report


def slugify(text: str, limit: int = 18) -> str:
    """生成文件名用的短标识，保留中文，去掉路径非法字符。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text, flags=re.UNICODE).strip("-")
    return (cleaned[:limit] or "idea").strip("-")


def _claims_view(board: Blackboard) -> list[dict[str, str]]:
    """给讨论角色看的论点视图：只有编号、角色、文本和依据类型。"""
    return [{"id": row["id"], "role": row["role"], "text": row["text"],
             "evidence": row["evidence"]} for row in board.claims]


def clarify_questions(idea: str, constraints: list[str] | None = None,
                      agent: Agent | None = None) -> list[dict[str, Any]]:
    """只跑需求分析的首轮澄清，供 Web 端在正式生成前收集人工答复。"""
    if not idea.strip():
        raise ContractError("EMPTY_IDEA", "想法不能为空", "idea")
    agent = agent or MockAgent()
    board = Blackboard(idea, constraints)
    raw = agent.respond("clarify", role_card("ba"), isolated_context(idea, board.constraints))
    board.add_role_output(raw, role_id="ba", stage="clarify")
    triage_questions(board)
    events = EventLog()
    prepare_human_gate(board, agent, events)
    audit_human_gate(board, agent, events)
    pending = {item["id"] for item in _pending_items(board, {}, reviewed=True)}
    if not pending and _technical_errors(board):
        raise ContractError("TECHNICAL_ERROR", _technical_error_message(_technical_errors(board)), "discussion")
    return [row for row in board.open_questions if row["id"] in pending]


AnswerGate = Callable[[list[dict[str, Any]]], dict[str, str]]



def _option_rows(values: list[str]) -> list[dict[str, str]]:
    cleaned: list[str] = []
    for value in values:
        text = re.sub(r"^[\s`'\"“”‘’]+|[\s`'\"“”‘’。；;，,？?]+$", "", str(value)).strip()
        if text and text not in cleaned and len(text) <= 80:
            cleaned.append(text)
    if not (2 <= len(cleaned) <= 6):
        return []
    return [{"key": chr(65 + index), "text": text,
             "consequence": "选择后作为人工答复写入决策记录"}
            for index, text in enumerate(cleaned)]


def _strip_inline_question(value: str) -> str:
    """题干内部带问号时，只在问号前确实是题干的情况下取后半句。"""
    parts = re.split(r"[？?]", str(value), maxsplit=1)
    if len(parts) == 2 and re.search(r"谁|什么|哪些|是否|明确|原始描述|目标用户|用户是谁",
                                     parts[0]):
        return parts[1].strip()
    return parts[0].strip()


def _clean_choice_option(text: str) -> str:
    """去掉“目标用户是谁？是……”这类题干前缀，只保留真正可选项。"""
    value = re.sub(r"^[\s`'\"“”‘’]+|[\s`'\"“”‘’。；;，,？?]+$", "", str(text)).strip()
    value = re.sub(
        r"^(?:原始描述|问题|题干)?(?:是否)?(?:明确|说明|指出|要求|希望|主要|一般)?"
        r"(?:的)?(?:目标用户|目标人群|用户|使用者)?"
        r"(?:是|为|包括|主要有|主要是|应为|需要)?",
        "", value,
    ).strip()
    value = re.sub(r"^(?:是|为|包括|主要有|主要是)", "", value).strip()
    if re.fullmatch(r"(?:目标用户|目标人群|用户|使用者)?(?:是谁|是什么|是哪些|是哪种|谁|什么)",
                    value):
        return ""
    return value


def _explicit_options(text: str) -> list[dict[str, str]]:
    """只提取题目里已经写出的候选，不补充任何额外选项。"""
    # A. / B. / C. 或 A、 / B、
    marked = re.findall(
        r"(?:^|[\s，,；;：:])([A-F])[.、:：)]\s*([^A-F\n；;]+?)"
        r"(?=\s*[A-F][.、:：)]|$)", text, flags=re.UNICODE)
    if len(marked) >= 2:
        return _option_rows([value for _, value in marked])

    for pattern in (r"（\d+）", r"\(\d+\)"):
        if len(re.findall(pattern, text)) >= 2:
            return _option_rows([part for part in re.split(pattern, text) if part.strip()])

    numbered = re.findall(
        r"(?:^|[\s，,；;：:])(?:\d+[.)]\s+|\d+、\s*|（\d+）|\(\d+\))\s*([^\n；;]+?)"
        r"(?=\s*(?:\d+[.)]\s+|\d+、\s*|（\d+）|\(\d+\))|$)", text)
    if len(numbered) >= 2:
        return _option_rows(numbered)

    if "请说明" in text:
        return []

    # 冒号后的并列项：单个表达式、多个 token、标准输入管道
    for separator in ("：", ":"):
        if separator in text:
            tail = text.split(separator)[-1].strip()
            tail = re.split(r"[？?]", tail, maxsplit=1)[0].strip().rstrip("。 ")
            if "还是" in tail:
                left, right = tail.split("还是", 1)
                if re.search(r"哪些|是否|必须", left):
                    return []
                if re.search(r"[、，,]\s*是否", right):
                    return []
                values = re.split(r"[、，,]", left)
                values.append(right)
                values = [re.sub(r"^(?:是|会|也要|还要|还是)", "", str(item)).strip()
                          for item in values]
                return _option_rows(values)
            if re.search(r"什么|多少|如何|怎么|为什么|谁|何时|哪里", tail):
                return []
            values = re.split(r"[、，,]", tail)
            return _option_rows(values) if len(values) >= 2 else []
    return []


def _fallback_options(text: str) -> list[dict[str, str]]:
    """信息不足时只留自定义输入，不编造业务答案。"""
    return []


def _clarify_options(text: str) -> list[dict[str, str]]:
    """按题目性质给选项：显式候选照抄，是/否题只给是/否，其余只留自定义。"""
    value = str(text or "").strip()
    if not value:
        return []
    if re.search(r"[，,；;].*(?:主要使用场景|另外|同时还)", value):
        return []
    # 旧版模型会在问题后附加“场景/不回答后果”，这些不是题干。
    value = re.split(r"[；;]\s*(?:场景|不回答后果|不回答|如果)", value)[0]
    value = re.split(r"(?:场景|不回答后果|不回答时|如果不回答)[：:]", value)[0].strip()

    if value.count("；") >= 2 and not re.search(r"[？?]", value):
        return _fallback_options(value)
    explicit = _explicit_options(value)
    if explicit:
        return explicit
    if "请说明" in value:
        return _fallback_options(value)

    # 以“是否”开头的是非题，即使后面还附带追问，也先给是/否。
    if re.match(r"^\s*是否", value):
        return _option_rows(["是", "否"])

    # “A 还是 B” 型二选一
    if "还是" in value:
        left, right = value.split("还是", 1)
        if re.search(r"什么|多少|如何|怎么|谁|何时|哪里", right):
            return _fallback_options(value)
        left = re.sub(r"^.*?[：:]", "", left)
        if re.search(r"哪些|必须", left):
            return _fallback_options(value)
        values = re.split(r"[、]", left)
        values.append(right)
        values = [re.sub(r"[？?]+\s*$", "", str(item)).strip() for item in values]
        values = [re.sub(r"^.{1,24}?(?:应|需要|必须)(?:支持|采用|使用|接受|允许)", "", item) for item in values]
        values = [_strip_inline_question(item) for item in values]
        values = [re.sub(r"^.*?希望", "", item).strip() if "希望" in item else item
                  for item in values]
        values = [re.sub(r"^.*?是否(?:主要)?(?:为|是)?", "", item).strip()
                  for item in values]
        values = [re.sub(r"^(?:是否|要不要|能否|需不需要)?(?:首版)?"
                         r"(?:输入格式|输入形式|格式)?"
                         r"(?:应|需要|必须)?(?:是|为)?"
                         r"(?:支持|采用|使用|接受|要求|允许)?"
                         r"(?:是|会|也要|还要|还是)?", "", str(item)).strip()
                  for item in values]
        values = [re.sub(r"^(?:是|会|也要|还要|还是)", "", item).strip() for item in values]
        values = [_clean_choice_option(item)
                  if re.search(r"[？?]|^(?:原始描述|明确|目标用户是|目标用户是谁)", item)
                  else item
                  for item in values]
        rows = _option_rows([item for item in values if item])
        if rows:
            return rows

    # 具体信息题：即使没有显式候选，也给通用可选方向，保留自定义入口。
    if re.search(r"谁|什么|哪些|如何|怎么|多少|何时|哪里|哪种", value):
        return _fallback_options(value)

    # 单一的是非题只给“是 / 否”
    if re.search(r"是否|要不要|能否|需不需要|有没有|吗[？?]?$", value):
        return _option_rows(["是", "否"])

    return _fallback_options(value)


def _question_requires_answer(text: str) -> bool:
    """题面明确写了“不回答就无法继续”的，才作为阻断项。"""
    return bool(re.search(r"不(?:回答|答复)", str(text or "")))



def _human_objection(row: dict[str, Any]) -> dict[str, Any]:
    """只使用讨论整理后的问题，不按技术关键词改写业务范围。"""
    return {"text": row["text"], "options": row.get("options", []),
            "original": row.get("original", row["text"])}


def _pending_items(board: Blackboard, answers: dict[str, str] | None, *, reviewed=False) -> list[dict[str, Any]]:
    """只公开已验证的人工题，主项和必要子项仍受阻断门约束。"""
    merge_duplicates(board)
    answered = {key for key, value in (answers or {}).items() if str(value or "").strip()}
    blocking: list[dict[str, Any]] = []
    optional: list[dict[str, Any]] = []
    for row in board.open_questions + board.unresolved_blocking():
        if (not row.get("human_ready") or row.get("resolution") or row["id"] in answered
                or row.get("clarification_deferred")
                or row.get("duplicate_of") or row.get("gate_children")
                or row.get("triage") in {"needs_discussion", "contract_repair_failed", "technical_error", "technical_deferred"}):
            continue
        if reviewed and not reviewed_question(row):
            continue
        objection = row["id"].startswith("OBJ-")
        item = {"kind": "objection" if objection else "question",
                "id": row["id"], "text": row["text"], "blocking": is_blocking(row),
                "source": row.get("source", "discussion"),
                "round": int(row.get("round") or board.round),
                "options": list(row["options"]) if row.get("options") is not None else [],
                "if_undecided": "阻断不解除，讨论无法收敛" if is_blocking(row) else "保持待定"}
        item.update({field: row[field] for field in PUBLIC_GUIDANCE if row.get(field)})
        if row.get("repair_fallback"):
            item["repair_fallback"] = True
        if objection:
            item.update(_human_objection(row), severity=row["severity"],
                        consequence=row.get("consequence", ""))
        (blocking if item["blocking"] else optional).append(item)
    return blocking + optional


def save_checkpoint(target: Path, board: Blackboard, events: EventLog, *,
                    idea: str, constraints: list[str], answers: dict[str, str],
                    options: list[dict[str, Any]], max_rounds: int, threshold: float,
                    created_at: str, agent_name: str,
                    warnings: list[dict[str, Any]],
                    resolutions: dict[str, str] | None = None,
                    cache_path: str | Path | None = None) -> Path:
    """最终门前落盘；恢复入口只加载这一份状态，不重跑已完成阶段。"""
    payload = {
        "schema_version": 1,
        "stage": board.stage,
        "idea": idea,
        "constraints": list(constraints),
        "answers": dict(answers),
        "resolutions": dict(resolutions or {}),
        "options": deepcopy(options),
        "max_rounds": max_rounds,
        "threshold": threshold,
        "created_at": created_at,
        "agent_name": agent_name,
        "warnings": deepcopy(warnings),
        "board": board.snapshot(),
        "events": deepcopy(events.events),
        "cache_path": str(cache_path) if cache_path else "",
    }
    path = target / "checkpoint.json"
    tmp = target / "checkpoint.json.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    replace_with_retry(tmp, path)
    return path


def require_resolved_blockers(board: Blackboard) -> None:
    technical = _technical_errors(board)
    if technical:
        raise ContractError("TECHNICAL_ERROR", _technical_error_message(technical),
                            "discussion")
    rows = {row["id"]: row for row in board.open_questions + board.objections}

    def unanswered(identifier: str, visited: frozenset[str] = frozenset()) -> set[str]:
        row = rows.get(identifier)
        if not row or identifier in visited:
            return {identifier}
        path = visited | {identifier}
        if row.get("duplicate_of"):
            return unanswered(row["duplicate_of"], path)
        missing_children = set()
        for child in row.get("gate_children", []):
            missing_children.update(unanswered(child, path))
        if missing_children:
            return missing_children
        return set() if row.get("resolution") and row.get("status") != "open" else {identifier}

    missing = set()
    for row in rows.values():
        if is_blocking(row):
            missing.update(unanswered(row["id"]))
    if missing:
        raise ContractError("UNRESOLVED_BLOCKING",
                            "仍有未解决的阻断：" + "、".join(sorted(missing)), "discussion")


def run(idea: str, *, constraints: list[str] | None = None,
        out_dir: str | Path = "runs", agent: Agent | None = None,
        answers: dict[str, str] | None = None,
        resolutions: dict[str, str] | None = None,
        max_rounds: int = 6, threshold: float = 0.7,
        progress: Progress | None = None,
        on_progress_event: Callable[[dict[str, Any]], None] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
        await_answers: bool = False,
        confirm_inputs: bool = False,
        on_checkpoint: Callable[[str, str], None] | None = None,
        answer_gate: AnswerGate | None = None,
        replay_root: Path | None = None,
        on_run_dir: Callable[[Path], None] | None = None,
        cache_path: str | Path | None = None,
        target_dir: str | Path | None = None,
        gate_ledger_path: str | Path | None = None,
        handoff_to_spec: bool = False,
        discussion_mode: str = "",
        change_request_root: str | Path | None = None) -> RunResult:
    if not idea.strip():
        raise ContractError("EMPTY_IDEA", "想法不能为空", "idea")
    if max_rounds < 1:
        raise ContractError("INVALID_FIELD", "max_rounds 至少为 1", "max_rounds")
    mode_setting = (discussion_mode or os.getenv("IDEAFLOW_DISCUSSION_MODE") or "full").strip().lower()
    if mode_setting not in {"full", "focused"}:
        raise ContractError("INVALID_ENUM", "discussion_mode 只能是 full 或 focused",
                            "discussion_mode")
    focused_mode = mode_setting == "focused"

    def attach_discussion_mode(budget: dict[str, Any]) -> None:
        budget["discussion_mode"] = mode_setting
        if focused_mode:
            budget["skipped_substages"] = ["diverge"]

    agent = agent or MockAgent()
    answers = dict(answers or {})
    say = progress or (lambda message: None)
    def emit_progress(event):
        if wait_if_paused and event["type"] in {"substage_start", "role_start"}:
            wait_if_paused()
        if event["type"] == "substage_end":
            substage = event["substage"]
            completed_substages.add(substage)
            record_discussion(f"{substage}_completed", f"{substage} · 第 {board.round} 轮", substage)
        if on_progress_event:
            on_progress_event(event)
    warnings: list[dict[str, Any]] = []
    cache_file = Path(cache_path) if cache_path else None
    cache: dict[str, Any] = {}
    if cache_file and cache_file.is_file():
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cache = {}
    pending_cache: dict[int, str] = {}
    import threading as _threading
    call_lock = _threading.RLock()
    call_stats: dict[str, Any] = {
        "total_calls": 0, "cache_hits": 0, "calls_by_stage": {},
        "format_repairs": 0, "business_repairs": 0,
    }
    baseline_ref: list[Any] = [None]
    output_observations: list[dict[str, Any]] = []

    def record_output_observation(stage: str, role: Any, context: dict[str, Any],
                                  raw_text: Any, *, response: Any = None,
                                  transport_stdout_chars: int | None = None,
                                  raw_available: bool = True) -> None:
        if not isinstance(raw_text, str) or not raw_text.strip():
            return
        row = output_length_observation(
            stage, role.id, context, raw_text, response=response,
            transport_stdout_chars=transport_stdout_chars)
        row["model_content_source"] = "raw_text" if raw_available else "response_json_fallback"
        if not raw_available:
            row["model_content_chars"] = None
        row.update({
            "task_id": (context.get("batch_id") or context.get("task_id")
                        or context.get("draft_task") or context.get("repair_task") or stage),
            "source_version": context.get("baseline_version") or context.get("source_version"),
            "at": now_iso(),
        })
        with call_lock:
            output_observations.append(row)
        if row.get("overlong"):
            # 完整合法的超长结果仍然接受并保存，只记录原因，不重调、不截断。
            say(f"  · {stage}/{role.id} 完整 JSON {row['output_chars']} 字符，"
                f"超过任务调整上限 {row['adjust_above']}，已保存并记录超长原因")

    def attach_output_observations(budget: dict[str, Any]) -> None:
        with call_lock:
            rows = deepcopy(output_observations)
        if not rows:
            return
        existing = list(budget.get("output_length_observations") or [])
        existing.extend(rows)
        budget["output_length_observations"] = existing
        overlong = list(budget.get("overlong_outputs") or [])
        overlong.extend([row for row in rows if row.get("overlong")])
        if overlong:
            budget["overlong_outputs"] = overlong
        budget["overlong_output_count"] = len(overlong)

    def record_cache_hit() -> None:
        with call_lock:
            call_stats["cache_hits"] = int(call_stats["cache_hits"]) + 1

    def agent_call(stage: str, role: Any, context: dict[str, Any], *,
                   kind: str = "normal") -> dict[str, Any]:
        """所有需求阶段模型调用的唯一出口：由 pipeline 管理重试并计入总预算。"""
        params = dict(context)
        params["_retry_owner"] = "pipeline"
        with call_lock:
            call_stats["total_calls"] = int(call_stats["total_calls"]) + 1
            stages = call_stats["calls_by_stage"]
            stages[stage] = int(stages.get(stage, 0)) + 1
            if kind == "format":
                call_stats["format_repairs"] = int(call_stats["format_repairs"]) + 1
            elif kind in {"business", "verify", "diagnosis", "review_candidate"}:
                call_stats["business_repairs"] = int(call_stats["business_repairs"]) + 1
            if baseline_ref[0] is not None:
                if stage == "revise_draft":
                    baseline_ref[0].budget["revision_calls"] = int(
                        baseline_ref[0].budget.get("revision_calls") or 0) + 1
                sync_call_stats(baseline_ref[0].budget)
        try:
            response = agent.respond(stage, role, params)
        except ContractError as error:
            if error.code == "REVISION_PROTOCOL_INVALID":
                with call_lock:
                    call_stats["total_calls"] = max(0, int(call_stats["total_calls"]) - 1)
                    stages = call_stats["calls_by_stage"]
                    if int(stages.get(stage, 0)) > 0:
                        stages[stage] = int(stages[stage]) - 1
                        if not stages[stage]:
                            stages.pop(stage, None)
                    if kind == "format":
                        call_stats["format_repairs"] = max(
                            0, int(call_stats["format_repairs"]) - 1)
                    elif kind in {"business", "verify", "diagnosis", "review_candidate"}:
                        call_stats["business_repairs"] = max(
                            0, int(call_stats["business_repairs"]) - 1)
                    if baseline_ref[0] is not None:
                        if stage == "revise_draft":
                            baseline_ref[0].budget["revision_calls"] = max(
                                0, int(baseline_ref[0].budget.get("revision_calls") or 0) - 1)
                        sync_call_stats(baseline_ref[0].budget)
            raise
        raw_text = getattr(agent, "last_raw_text", None)
        raw_available = isinstance(raw_text, str) and bool(raw_text.strip())
        if not raw_available:
            # 原始答复不可得时记录回退来源，不冒充模型实际输出长度。
            raw_text = json.dumps(response, ensure_ascii=False)
        record_output_observation(
            stage, role, context, raw_text, response=response,
            transport_stdout_chars=getattr(agent, "last_transport_stdout_chars", None),
            raw_available=raw_available)
        return response

    def sync_call_stats(budget: dict[str, Any]) -> None:
        with call_lock:
            snapshot = {
                "total_calls": int(call_stats["total_calls"]),
                "cache_hits": int(call_stats["cache_hits"]),
                "calls_by_stage": dict(call_stats["calls_by_stage"]),
                "format_repairs": int(call_stats["format_repairs"]),
                "business_repairs": int(call_stats["business_repairs"]),
            }
        budget.update(snapshot)

    def cache_key(stage: str, role_id: str, context: dict[str, Any]) -> str:
        payload = {"stage": stage, "role": role_id, "round": board.round,
                   "context": context}
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def save_cache() -> None:
        if cache_file is None:
            return
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_name(cache_file.name + ".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_with_retry(tmp, cache_file)

    def remember(stage: str, role_id: str, context: dict[str, Any],
                 raw: dict[str, Any] | None) -> None:
        """契约校验通过后才落缓存，失败或半成品输出不参与重放。"""
        if cache_file is None or raw is None:
            return
        cache[cache_key(stage, role_id, context)] = raw
        save_cache()

    def replay(stage: str, role_id: str, context: dict[str, Any]) -> dict[str, Any] | None:
        hit = cache.get(cache_key(stage, role_id, context))
        if hit is not None:
            record_cache_hit()
        return hit

    def error_payload(error: ContractError, *, stage: str,
                      source_version: Any = None) -> dict[str, Any]:
        payload = error.payload()
        nested_errors = (error.detail.get("errors")
                         if isinstance(error.detail, dict) else None) or getattr(error, "errors", None)
        if nested_errors:
            payload["errors"] = deepcopy(nested_errors)
        payload["stage"] = payload.get("stage") or stage
        if payload.get("source_version") is None:
            payload["source_version"] = source_version
        payload["truncated"] = bool(getattr(error, "truncated", False))
        return payload

    def warn(stage: str, role: Any, error: ContractError, *, exhausted: bool = False) -> None:
        entry = error_payload(error, stage=stage)
        warnings.append({"stage": stage, "role": role.id,
                         "code": error.code, "message": error.message,
                         "field_path": entry.get("field_path"),
                         "expected": entry.get("expected"),
                         "actual_type": entry.get("actual_type"),
                         "value": entry.get("value"),
                         "source_version": entry.get("source_version")})
        detail = f"{error.code} {error.message}".strip()
        state = "恢复耗尽，已记录阻塞" if exhausted else "输出无效，已记录诊断"
        say(f"  ! {role.name} 在 {stage} 阶段{state}：{detail}")

    def record_internal_protocol_error(error: ContractError, *, stage: str = "revise_draft",
                                       source_version: Any = None) -> dict[str, Any]:
        version = baseline.version if source_version is None else source_version
        entry = error_payload(error, stage=stage, source_version=version)
        baseline.budget["internal_error"] = {
            "stage": stage,
            "kind": "internal_protocol_error",
            "code": error.code,
            "message": error.message,
            "detail": entry,
            "source_version": version,
            "at": now_iso(),
        }
        baseline.stop_reason = "internal_error"
        return entry

    def _role_claims_count(role_id: str) -> int:
        return sum(1 for row in board.claims if row.get("role") == role_id)

    required_retry_excluded = set(CLI_NON_RETRYABLE_ERRORS)
    missing_required_roles: list[dict[str, Any]] = []
    optional_role_failures: list[dict[str, Any]] = []
    role_failure_history: list[dict[str, Any]] = []

    def record_role_failure(stage: str, role_id: str, error: ContractError,
                            *, optional: bool = False,
                            task_id: str | None = None) -> dict[str, Any]:
        task = task_id or f"{stage}:{role_id}"
        entry = {"task_id": task, "stage": stage, "role": role_id,
                 "code": error.code, "message": error.message, "at": now_iso()}
        role_failure_history.append(deepcopy(entry))
        target = optional_role_failures if optional else missing_required_roles
        target[:] = [row for row in target if row.get("task_id") != task]
        target.append(entry)
        return entry

    def clear_role_failure(stage: str, role_id: str, *, task_id: str | None = None) -> None:
        if task_id:
            missing_required_roles[:] = [
                row for row in missing_required_roles if row.get("task_id") != task_id]
        else:
            missing_required_roles[:] = [
                row for row in missing_required_roles
                if not (row.get("stage") == stage and row.get("role") == role_id)]

    def _retry_role_once(stage: str, role: Any, context: dict[str, Any],
                         error: ContractError) -> tuple[dict[str, Any] | None, ContractError | None]:
        if error.code in required_retry_excluded:
            return None, error
        repair_context, _detail = role_repair_context(
            context, error, stage=stage, source_version=0,
            task_hint=f"上次 {role.name} 输出不合格，只恢复该角色，不重跑其他角色")
        emit_progress({"type": "output_repair", "phase": "discussion",
                       "substage": board.stage, "role": role.id,
                       "action": f"{role.name} 输出无效，仅恢复该角色"})
        try:
            return agent_call(stage, role, repair_context, kind="format"), None
        except ContractError as retry_error:
            return None, retry_error

    def safe_respond(stage: str, role: Any, context: dict[str, Any]) -> dict[str, Any] | None:
        """单个角色失败时先定向恢复该角色，恢复耗尽后记录阻塞而非伪造完成。"""
        emit_progress({
            "type": "role_start",
            "phase": "discussion",
            "substage": board.stage,
            "role": role.id,
            "round": board.round,
        })
        key = cache_key(stage, role.id, context)
        if key in cache:
            raw = cache[key]
            record_cache_hit()
            emit_progress({
                "type": "role_done", "phase": "discussion", "substage": board.stage,
                "role": role.id, "round": board.round,
            })
            return raw
        try:
            raw = agent_call(stage, role, context)
        except ContractError as error:
            raw, retry_error = _retry_role_once(stage, role, context, error)
            if raw is None:
                final_error = retry_error or error
                warn(stage, role, final_error, exhausted=True)
                record_role_failure(stage, role.id, final_error)
                emit_progress({
                    "type": "role_failed",
                    "phase": "discussion",
                    "substage": board.stage,
                    "role": role.id,
                    "round": board.round,
                })
                return None
        if raw is not None:
            pending_cache[id(raw)] = key
            clear_role_failure(stage, role.id)
        emit_progress({
            "type": "role_done",
            "phase": "discussion",
            "substage": board.stage,
            "role": role.id,
            "round": board.round,
        })
        return raw

    def safe_output(stage: str, role: Any, raw: dict[str, Any] | None) -> dict[str, Any] | None:
        """模型输出不合契约时同样按角色隔离，不写入黑板。"""
        if raw is None:
            return None
        try:
            out = board.add_role_output(raw, role_id=role.id, stage=stage)
            key = pending_cache.pop(id(raw), None)
            if key:
                cache[key] = raw
                save_cache()
            clear_role_failure(stage, role.id)
        except ContractError as error:
            pending_cache.pop(id(raw), None)
            warn(stage, role, error)
            emit_progress({
                "type": "role_failed",
                "phase": "discussion",
                "substage": board.stage,
                "role": role.id,
                "round": board.round,
            })
            return None
        emit_progress({
            "type": "role_done",
            "phase": "discussion",
            "substage": board.stage,
            "role": role.id,
            "round": board.round,
            "claims_count": _role_claims_count(role.id),
        })
        return out


    workers = int(os.getenv("IDEAFLOW_ROLE_WORKERS", "3") or "3")

    def respond_all(stage: str, entries: list[tuple[Any, dict[str, Any]]],
                    *, kind: str = "normal") -> list[RoleResult]:
        """同一阶段内互不依赖的角色并发调用；按输入顺序返回成功结果或完整错误。"""
        results: list[RoleResult] = [RoleResult() for _ in entries]
        keys: list[str | None] = [None] * len(entries)
        misses: list[int] = []
        for index, (role, context) in enumerate(entries):
            emit_progress({"type": "role_start", "phase": "discussion",
                           "substage": board.stage, "role": role.id,
                           "round": board.round})
            key = cache_key(stage, role.id, context)
            if key in cache:
                results[index] = RoleResult(raw=cache[key])
                record_cache_hit()
                emit_progress({"type": "role_done", "phase": "discussion",
                               "substage": board.stage, "role": role.id,
                               "round": board.round})
            else:
                keys[index] = key
                misses.append(index)

        def call(index: int) -> RoleResult:
            role, context = entries[index]
            try:
                return RoleResult(raw=agent_call(stage, role, context, kind=kind))
            except ContractError as error:
                if stage in {"diverge"}:
                    raw_retry, retry_error = _retry_role_once(stage, role, context, error)
                    if raw_retry is not None:
                        return RoleResult(raw=raw_retry)
                    return RoleResult(error=retry_error or error)
                return RoleResult(error=error)

        def record_outcome(index, outcome: RoleResult):
            role = entries[index][0]
            results[index] = outcome
            if outcome.error is not None:
                if stage == "diverge":
                    # 可选发散失败只标记建议不可用，不永久阻塞发布门禁；发布审查仍须六角色完整。
                    warn(stage, role, outcome.error, exhausted=True)
                    record_role_failure(stage, role.id, outcome.error, optional=True)
                elif stage not in {"critique", "verify_fix"}:
                    warn(stage, role, outcome.error, exhausted=True)
                    record_role_failure(stage, role.id, outcome.error, task_id=None)
                emit_progress({"type": "role_failed", "phase": "discussion",
                               "substage": board.stage, "role": role.id,
                               "round": board.round})
                return
            if outcome.raw is not None:
                pending_cache[id(outcome.raw)] = keys[index]
            emit_progress({"type": "role_done", "phase": "discussion",
                           "substage": board.stage, "role": role.id,
                           "round": board.round})
            if stage == "review":
                say(f"  · 整合复核：{role.name}已返回")

        if misses:
            if (workers > 1 and len(misses) > 1) or stage == "review":
                with ThreadPoolExecutor(max_workers=max(1, min(workers, len(misses)))) as pool:
                    pending = {pool.submit(call, index): index for index in misses}
                    while pending:
                        done, _ = wait(pending, timeout=15 if stage == "review" else None,
                                       return_when=FIRST_COMPLETED)
                        for future in done:
                            record_outcome(pending.pop(future), future.result())
                        if stage == "review" and pending:
                            names = "、".join(entries[index][0].name for index in sorted(pending.values()))
                            say(f"  · 整合复核：{len(entries) - len(pending)}/{len(entries)} 已返回，待返回 {names}")
            else:
                for index in misses:
                    record_outcome(index, call(index))
        return results
    created_at = now_iso()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if target_dir is not None:
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        run_id = target.name
    else:
        run_id = f"{stamp}-{slugify(idea)}"
        target = Path(out_dir) / run_id
        suffix = 2
        while target.exists():  # 同一秒内多次运行也不覆盖旧结果
            target = Path(out_dir) / f"{run_id}-{suffix}"
            suffix += 1
        run_id = target.name
        target.mkdir(parents=True, exist_ok=False)
    if on_run_dir is not None:
        on_run_dir(target)
    change_root = (Path(change_request_root) if change_request_root is not None else
                   (target.parent.parent if target.parent.name == "discussion" else target))
    if hasattr(agent, "bind_run"):
        agent.bind_run(target)

    board = Blackboard(idea, constraints)
    events = EventLog()
    events.emit("system", "run_created",
                f"实例创建，角色实现 {agent.name}，约束 {len(board.constraints)} 条",
                object_type="run", object_id=run_id, version=board.version)

    replay_target = replay_root or target
    if replay_root is None and not (target / "replay.jsonl").exists():
        append_replay(target, "discussion", "run_created", "收到原始需求",
                      idea=idea, constraints=board.constraints)
    if replay_root is None:
        emit_progress({"type": "replay_available", "run_id": run_id})
    completed_substages: set[str] = set()
    replay_answers: dict[str, dict] = {}

    def record_discussion(action, summary, substage=None, *, pending=None):
        feed = board.discussion_feed(events, completed_substages)
        blocking = sum(is_blocking(row) and not (row.get("resolution") or row.get("duplicate_of")
                                                or row.get("gate_children"))
                       for row in board.open_questions + board.unresolved_blocking())
        discussion = {**feed, "baseline": board.baseline,
                      "stages": [row for row in feed["stages"] if row["done"]]}
        append_replay(replay_target, "discussion", action, summary, discussion=discussion,
                      counts={"claims": len(board.claims), "questions": len(board.open_questions),
                              "blocking": blocking},
                      substage=substage or board.stage, round=board.round,
                      pending_questions=pending or [], answered_questions=list(replay_answers.values()))
        if on_progress_event:
            on_progress_event({"type": "discussion_updated", "discussion": feed})

    ledger_path = Path(gate_ledger_path) if gate_ledger_path else target / "gate_ledger.json"
    gate = GateLedger.load(ledger_path)

    def persist_gate() -> None:
        (target / "blackboard.json").write_text(
            json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
        gate.save()

    def apply_confirmed_discussion_answers() -> dict[str, list[str]]:
        closed = reconcile_discussion_answers(board) if handoff_to_spec else {}
        for item_id in closed:
            gate.mark(item_id, "resolved")
        if closed:
            events.emit("host", "discussion_answers_applied",
                        f"已用人工答复关闭 {len(closed)} 项讨论事项", version=board.version)
        return closed

    def review_human_items(*, final: bool) -> None:
        triage_questions(board, events=events)
        say("开始问题收敛：复用已有答案、合并问题并处理可由讨论解决的条目")
        prepare_human_gate(board, agent, events, persist=persist_gate, final=final,
                           ledger=gate, progress=say)
        apply_gate_answers(board, answers)
        if final:
            apply_confirmed_discussion_answers()
        gate_cover_from_answers(board, gate)
        say("开始人工问题独立复核：检查语义重复、提问必要性和可答性")
        audit_human_gate(board, agent, events, persist=persist_gate, ledger=gate,
                         respond=safe_respond, progress=say,
                         on_validated=lambda context, raw: remember("question_audit", "ba", context, raw))
        triage_questions(board, out_dir=target, events=events)
        gate_cover_from_answers(board, gate)
        persist_gate()
        say("问题收敛与人工问题复核处理结束")
        if gate.failures() or _technical_errors(board):
            say("部分条目还需内部处理，已通过复核的人工问题可以先回答。")

    def ask_human(stage_label: str, *, final: bool, prepared: bool = False) -> None:
        """把待处理的阻断项与待澄清问题交给人工，等答复后再继续。

        回调只负责等人；收到什么由这里落到黑板上：澄清问题进答复表，
        阻断异议按人工裁决关闭。没有开启等待时不打扰调用方。
        """
        if not prepared:
            review_human_items(final=final)
        apply_gate_answers(board, answers)
        if final:
            apply_confirmed_discussion_answers()
        gate_cover_from_answers(board, gate)
        items = _pending_items(board, answers, reviewed=True)
        if not final and (gate.failures() or _technical_errors(board)):
            say("首轮未能审核的条目保留到讨论收尾，再结合讨论结果处理。")
        if await_answers and answer_gate and items:
            blocking = sum(item["blocking"] for item in items)
            say(f"等待人工处理：{stage_label} {len(items)} 项（阻断 {blocking} 项）")
            events.emit("human", "questions_pending",
                        f"等待人工处理 {len(items)} 项（阻断 {blocking} 项）",
                        object_type="run", object_id=run_id, version=board.version)
            record_discussion("questions_pending", f"等待人工答复 {len(items)} 项", pending=items)
            if on_checkpoint:
                on_checkpoint("req_discussion_gate", stage_label)
            received = answer_gate(items) or {}
            by_id = {item["id"]: item for item in items}
            for item_id, value in received.items():
                text = str(value or "").strip()
                item = by_id.get(item_id)
                if not text or item is None or (final and not has_confirmed_answer(text)):
                    continue
                replay_answers[item_id] = {"question_id": item_id, "answer": text,
                                           "text": item["text"], "created_at": now_iso()}
                if item["kind"] == "objection":
                    board.resolve_objection(item_id, text)
                    events.emit("human", "objection_resolved",
                                f"{item_id} 由人工裁决：{text}",
                                object_type="objection", object_id=item_id,
                                version=board.version)
                else:
                    answers[item_id] = text
            apply_gate_answers(board, answers)
            if final:
                apply_confirmed_discussion_answers()
            gate_cover_from_answers(board, gate)
            triage_questions(board, out_dir=target, events=events)
            persist_gate()
            if any(identifier in by_id and str(value or "").strip() for identifier, value in received.items()):
                remaining = [item for item in items if item["id"] not in replay_answers]
                record_discussion("answers_submitted", "人工答复已提交", pending=remaining)
            unanswered = [item["id"] for item in items if item["blocking"]
                          and (not has_confirmed_answer(received.get(item["id"])) if final
                               else not str(received.get(item["id"]) or "").strip())]
            if unanswered:
                raise ContractError("UNRESOLVED_BLOCKING",
                                    "仍需人工裁决：" + "、".join(unanswered), "discussion")
            if received.get("__timeout__") == "1":
                say("可选问题等待超时，继续处理")
            else:
                say("收到人工答复，整理规格输入" if final and handoff_to_spec else "收到人工答复，继续讨论")
    # ---------- 阶段 1：首轮澄清 ----------
    board.stage = "clarify"
    events.stage = "clarify"
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "clarify", "round": 0})
    say("需求澄清：需求分析角色梳理目标、约束与待确认项")
    clarify = safe_respond("clarify", role_card("ba"),
                           isolated_context(idea, board.constraints))
    before = len(board.open_questions)
    blocking = []
    if clarify is not None:
        clarify_output = safe_output("clarify", role_card("ba"), clarify)
        if clarify_output is not None:
            blocking = [row for row in board.open_questions[before:] if row.get("blocking")]
            for row in board.open_questions[before:]:
                answer = (answers or {}).get(row["id"], "").strip()
                if answer:
                    replay_answers[row["id"]] = {"question_id": row["id"], "answer": answer,
                                                  "text": row["text"], "created_at": now_iso()}
                    board.resolve_question(row["id"], answer, owner="human")
                    board.add_decision(scope=f"澄清 {row['id']}", choice=answer,
                                       reason="人工答复", decider="human")
            events.emit("ba", "clarify_questions", f"提出 {len(blocking)} 个阻断问题",
                        object_type="blackboard", object_id=run_id, version=board.version)

    if confirm_inputs and await_answers and answer_gate and any(
            not row.get("resolution") and not row.get("duplicate_of") for row in blocking):
        ask_human("首轮澄清", final=False)

    # 讨论期间不再阻塞等待人工逐题答复：用户已提供的补充优先吸收，其余由统一政策自动决策并记录。
    for row in list(board.open_questions):
        if row.get("resolution") or row.get("duplicate_of"):
            continue
        answer = str((answers or {}).get(row["id"]) or "").strip()
        if answer:
            replay_answers[row["id"]] = {"question_id": row["id"], "answer": answer,
                                          "text": row["text"], "created_at": now_iso()}
            board.resolve_question(row["id"], answer, owner="human")
            board.add_decision(scope=f"澄清 {row['id']}", choice=answer,
                               reason="用户主动补充", decider="human")
        else:
            resolution = "按默认假设继续（讨论内自动决策，不阻塞）"
            board.resolve_question(row["id"], resolution, owner="system:policy")
            board.add_decision(scope=f"澄清 {row['id']}", choice=resolution,
                               reason="缺少用户独有事实时标为假设继续，由需求基线记录并复核",
                               decider="system:policy")
            events.emit("system:policy", "question_resolved",
                        f"{row['id']} 自动按默认假设继续", object_type="question",
                        object_id=row["id"], version=board.version)
    for row in replay_answers.values():
        answer = row["answer"].strip()
        if answer and answer not in board.constraints:
            board.constraints.append(answer)
    board.checkpoint("clarify")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "clarify", "round": 0})

    # ---------- 阶段 2：独立发散（互不可见） ----------
    if focused_mode:
        board.stage = "diverge"
        board.round = 1
        events.stage = "diverge"
        events.round = 1
        say("focused 模式：独立发散未执行（不显示角色已通过），由六角色审查检查当前需求稿")
        events.emit("host", "substage_skipped",
                    "focused 模式：独立发散未执行", object_type="run",
                    object_id=run_id, version=board.version)
        record_discussion("diverge_skipped", "focused 模式跳过独立发散", "diverge")
        emit_progress({"type": "substage_skipped", "phase": "discussion",
                       "substage": "diverge", "round": 1})
    else:
        board.stage = "diverge"
        board.round = 1
        events.stage = "diverge"
        events.round = 1
        emit_progress({"type": "substage_start", "phase": "discussion", "substage": "diverge", "round": 1})
        say("独立发散：6 个角色并行、互不可见")
        diverge_context = _diverge_context(idea, board.constraints, board.decisions)
        diverge_results = respond_all("diverge", [(role, deepcopy(diverge_context))
                                                  for role in DISCUSSION_ROLES])
        for role, result in zip(DISCUSSION_ROLES, diverge_results):
            raw = result.raw
            if raw is None:
                continue
            output = safe_output("diverge", role, raw)
            if output is None:
                continue
            events.emit(role.id, "claims_written",
                        f"{role.name}：{len(output['claim_ids'])} 条主张、"
                        f"{len(output['assumption_ids'])} 条假设",
                        object_type="claim", object_id=",".join(output["claim_ids"]) or "—",
                        version=board.version)
            say(f"  · {role.name}：{len(output['claim_ids'])} 条主张")
        board.checkpoint("diverge")
        emit_progress({"type": "substage_end", "phase": "discussion", "substage": "diverge", "round": 1})

    # ---------- 阶段 3—4：围绕同一份需求稿的审查—修订—复核闭环 ----------
    from .baseline import (Baseline, POLICY_TEXT, REQUIRED_REVIEW_ROLES,
                           REVIEW_PROTOCOL_VERSION, allowed_references,
                           discard_issue_revision_candidates,
                           normalize_baseline_output, normalize_constraint_review_output,
                           normalize_diagnosis_output, normalize_review_output,
                           normalize_revision_output_partial,
                           normalize_verify_output, reusable_issue_revision_candidate,
                           store_issue_revision_candidate)
    from .constraints import shares_topic

    def link_issue_objection(issue: dict[str, Any]) -> str:
        claim = None
        text = f"{issue.get('text', '')} {issue.get('suggestion', '')}"
        for row in board.claims:
            if shares_topic(text, row.get("text", "")) or shares_topic(row.get("text", ""), text):
                claim = row
                break
        if claim is None and board.claims:
            claim = board.claims[0]
        obj_id = f"OBJ-{len(board.objections) + 1:03d}"
        board.objections.append({
            "id": obj_id, "role": issue.get("role", "system"),
            "round": int(issue.get("round") or board.round),
            "target": claim["id"] if claim else "",
            "text": issue.get("text", ""), "consequence": issue.get("consequence", ""),
            "severity": issue.get("severity", "major"), "status": "open",
            "issue_id": issue.get("id"), "requirement_id": issue.get("requirement_id", ""),
            "suggestion": issue.get("suggestion", ""),
            "created_at": issue.get("opened_at") or issue.get("created_at") or now_iso(),
        })
        issue["objection_id"] = obj_id
        return obj_id

    def sync_issue_objection(issue: dict[str, Any]) -> None:
        obj_id = issue.get("objection_id")
        row = next((x for x in board.objections if x.get("id") == obj_id), None)
        if row is None:
            return
        status = issue.get("status")
        if status == "resolved":
            refuted = any(r.get("issue_id") == issue["id"] and r.get("action") == "refute"
                          for r in baseline.revisions)
            outcome = "refute" if refuted else "accept"
            resolution = issue.get("resolution") or {}
            row["status"] = "resolved"
            row["outcome"] = outcome
            row["resolution"] = (f"反驳已复核：{resolution.get('note', '')}" if refuted
                                 else f"修订已复核：{resolution.get('note', '')}")
            revision = next((r for r in baseline.revisions
                             if r.get("id") == issue.get("revision_id")), None)
            row["response"] = {
                "role": issue.get("role"), "position": outcome,
                "argument": (revision or {}).get("reason") or row["resolution"],
                "evidence": "rule",
            }
        elif status == "deferred":
            row["status"] = "resolved"
            row["outcome"] = "deferred"
            row["resolution"] = (issue.get("resolution") or {}).get("detail", "移出本版")
            row["response"] = {"role": issue.get("role"), "position": "conditional",
                               "argument": row["resolution"], "evidence": "rule"}
        elif status == "blocked":
            row["status"] = "open"
            row["resolution"] = (issue.get("resolution") or {}).get("detail", "")

    board.stage = "critique"
    events.stage = "critique"
    board.round = 1
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "baseline", "round": 0})
    say("需求初稿：生成结构化需求稿")
    baseline_context = deepcopy({
        "idea": idea, "constraints": board.constraints,
        "claims": _claims_view(board),
        "assumptions": [{"text": row.get("text"), "verify_by": row.get("verify_by")}
                        for row in board.assumptions],
        "decisions": _public_decisions(board.decisions),
        "answers": {key: row.get("answer") for key, row in replay_answers.items()},
    })
    emit_progress({"type": "role_start", "phase": "discussion", "substage": "critique",
                   "role": SYNTHESIZER.id, "round": 0})
    from .baseline import validate_initial_draft, _normalize_product
    baseline_attempts: list[dict[str, Any]] = []
    baseline = None
    baseline_calls = 0
    draft_error_message = ""
    draft_original: dict[str, Any] | None = None

    def _is_contract_error(error: ContractError) -> bool:
        if error.code in {"MISSING_DELIVERY_CONTRACT", "INVALID_DELIVERY_CONTRACT",
                          "UNREVIEWED_DELIVERY_CONTRACT", "DELIVERY_CONFLICT",
                          "UNSUPPORTED_DELIVERY_TYPE", "MISSING_DELIVERY_FIELD"}:
            return True
        path = str(getattr(error, "path", "") or "")
        return path.startswith("product.delivery_contract") or path.startswith("delivery_contract")

    from .baseline import normalize_requirement_index, requirement_row_complete

    class _BatchBlocked(Exception):
        def __init__(self, error: ContractError, detail: dict[str, Any],
                     raw: Any, state: dict[str, Any], batch_id: str):
            super().__init__(error.message)
            self.error = error
            self.detail = detail
            self.raw = raw
            self.state = state
            self.batch_id = batch_id

    draft_protocol_retries = 0
    draft_batch_calls = 0
    draft_started_at = time.time()
    max_initial_calls = int(os.getenv("IDEAFLOW_DISCUSSION_MAX_CALLS", "120") or 120)
    max_initial_seconds = float(os.getenv("IDEAFLOW_DISCUSSION_MAX_SECONDS", "3600") or 3600)
    non_retryable_cli = set(CLI_NON_RETRYABLE_ERRORS)
    batch_size_default = int(os.getenv("IDEAFLOW_BASELINE_BATCH_SIZE", "2") or 2)

    def _complete_outline_batches(outline: dict[str, Any]) -> dict[str, Any]:
        nonlocal draft_protocol_retries, draft_batch_calls
        index = normalize_requirement_index(outline.get("requirement_index"))
        index_ids = [str(row.get("id")) for row in index]
        skeleton = build_batch_skeleton(outline)
        by_id: dict[str, dict[str, Any]] = {}
        for row in outline.get("requirements") or []:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("id") or "").strip()
            if rid in index_ids and requirement_row_complete(row):
                by_id[rid] = deepcopy(row)
        missing = [rid for rid in index_ids if rid not in by_id]
        state: dict[str, Any] = {
            "schema_version": 1,
            "source_version": 0,
            "outline": skeleton,
            "requirement_index": index,
            "batch_size": max(1, min(batch_size_default, 3)),
            "requirements_by_id": by_id,
            "batches": {},
            "completed_batch_ids": [],
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        loaded = load_initial_batch_state(target)
        if (isinstance(loaded, dict)
                and loaded.get("requirement_index") == index
                and loaded.get("outline") == skeleton):
            prior_by_id = loaded.get("requirements_by_id") or {}
            for rid, row in prior_by_id.items():
                if rid in index_ids and rid not in state["requirements_by_id"]:
                    state["requirements_by_id"][rid] = deepcopy(row)
            for bid, batch in (loaded.get("batches") or {}).items():
                if batch.get("status") == "done":
                    state["batches"][bid] = deepcopy(batch)
                    if bid not in state["completed_batch_ids"]:
                        state["completed_batch_ids"].append(bid)
            missing = [rid for rid in index_ids if rid not in state["requirements_by_id"]]
        planned = plan_requirement_batches(index, missing, batch_size=state["batch_size"])
        existing_plans = list((state.get("batches") or {}).values())
        for batch in planned:
            reused = next((row for row in existing_plans
                           if row.get("requirement_ids") == batch["requirement_ids"]), None)
            if reused is not None:
                state["batches"][reused["batch_id"]] = reused
            else:
                bid = batch["batch_id"]
                while bid in state["batches"]:
                    bid = f"B{int(bid[1:]) + 1:02d}"
                batch["batch_id"] = bid
                state["batches"][bid] = batch
        save_initial_batch_state(target, state)

        def _next_batch_id() -> str:
            numbers = []
            for key in state["batches"]:
                match = re.fullmatch(r"B(\d+)", str(key))
                if match:
                    numbers.append(int(match.group(1)))
            return f"B{(max(numbers) if numbers else 0) + 1:02d}"

        queue = list(state["batches"].values())
        state["batch_total"] = len(queue)
        position = 0
        while position < len(queue):
            batch = queue[position]
            position += 1
            bid = str(batch.get("batch_id"))
            ids = list(batch.get("requirement_ids") or [])
            if batch.get("status") == "done":
                continue
            batch_context = deepcopy(baseline_context)
            batch_context.update({
                "draft_task": "requirement_batch",
                "batch_id": bid,
                "batch_index": position,
                "batch_total": len(queue),
                "batch_requirement_ids": ids,
                "requirement_index": deepcopy(index),
                "outline": deepcopy(skeleton),
                "baseline_version": 0,
                "source_version": 0,
                "task_id": f"baseline:{bid}",
            })
            attempt_no = 0
            while True:
                attempt_no += 1
                if (int(call_stats.get("total_calls") or 0) >= max_initial_calls
                        or time.time() - draft_started_at >= max_initial_seconds):
                    detail = {
                        "code": "BUDGET_EXHAUSTED",
                        "message": "初稿分批预算已耗尽，已保存完成批次和恢复位置",
                        "field_path": "budget", "stage": "baseline", "source_version": 0,
                    }
                    batch["status"] = "blocked"
                    batch["error"] = detail
                    save_initial_batch_state(target, state)
                    raise _BatchBlocked(
                        ContractError("BUDGET_EXHAUSTED", detail["message"], "budget"),
                        detail, None, state, bid)
                batch["status"] = "active"
                batch["attempts"] = int(batch.get("attempts") or 0) + 1
                batch["started_at"] = now_iso()
                batch["error"] = None
                response = None
                save_initial_batch_state(target, state)
                emit_progress({"type": "batch_start", "phase": "discussion",
                               "substage": "baseline", "batch_id": bid,
                               "batch_index": position, "batch_total": len(queue),
                               "batch_requirement_ids": ids, "attempt": attempt_no})
                try:
                    response = agent_call("baseline", SYNTHESIZER, batch_context,
                                          kind="batch")
                    draft_batch_calls += 1
                    merge_requirement_batch(state, bid, response)
                except ContractError as error:
                    detail = role_error_detail(error, stage="baseline", source_version=0)
                    truncated = bool(detail.get("truncated"))
                    retryable = error.code not in non_retryable_cli
                    if truncated and len(ids) > 1:
                        batch["status"] = "split"
                        batch["error"] = deepcopy(detail)
                        batch["split_at"] = now_iso()
                        middle = max(1, len(ids) // 2)
                        pieces = [ids[:middle], ids[middle:]]
                        children = []
                        for piece in pieces:
                            if not piece:
                                continue
                            child_id = _next_batch_id()
                            child = {
                                "batch_id": child_id,
                                "requirement_ids": piece,
                                "status": "pending", "attempts": 0, "error": None,
                                "parent_batch_id": bid,
                            }
                            state["batches"][child_id] = child
                            queue.append(child)
                            children.append(child_id)
                        batch["split_into"] = children
                        state["batch_total"] = len(queue)
                        draft_protocol_retries += 1
                        save_initial_batch_state(target, state)
                        emit_progress({"type": "output_repair", "phase": "discussion",
                                       "substage": "baseline", "batch_id": bid,
                                       "action": f"批次 {bid} 返回被截断，已缩小为 {'、'.join(children)}"})
                        say(f"  · 需求批次 {bid} 返回被截断，未应用；已缩小任务为 "
                            f"{'、'.join(children)} 并保留已完成批次")
                        break
                    if truncated or batch.get("status") == "truncated":
                        detail["truncated"] = True
                        batch["status"] = "truncated"
                        batch["error"] = deepcopy(detail)
                        batch["finished_at"] = now_iso()
                        save_initial_batch_state(target, state)
                        emit_progress({"type": "role_failed", "phase": "discussion",
                                       "substage": "baseline", "role": SYNTHESIZER.id,
                                       "batch_id": bid, "round": 0})
                        raise _BatchBlocked(error, detail, response, state, bid)
                    if truncated and len(ids) <= 1:
                        batch["status"] = "truncated"
                        batch["error"] = deepcopy(detail)
                        batch["finished_at"] = now_iso()
                        save_initial_batch_state(target, state)
                        raise _BatchBlocked(error, detail, response, state, bid)
                    if retryable and attempt_no == 1:
                        batch["status"] = "repairing"
                        batch["error"] = deepcopy(detail)
                        save_initial_batch_state(target, state)
                        emit_progress({"type": "output_repair", "phase": "discussion",
                                       "substage": "baseline", "batch_id": bid,
                                       "action": "需求批次输出不合格，仅修复该批次"})
                        batch_context, detail = role_repair_context(
                            batch_context, error, stage="baseline", source_version=0,
                            task_hint=f"需求批次 {bid} 输出不合格，只修复该批次")
                        batch_context.update({
                            "draft_task": "requirement_batch", "batch_id": bid,
                            "batch_requirement_ids": ids,
                            "requirement_index": deepcopy(index),
                            "outline": deepcopy(skeleton),
                            "batch_index": position, "batch_total": len(queue),
                            "task_id": f"baseline:{bid}",
                        })
                        batch_context["repair_count"] = attempt_no
                        draft_protocol_retries += 1
                        continue
                    batch["status"] = "timeout" if error.code == "CLI_TIMEOUT" else "error"
                    batch["error"] = deepcopy(detail)
                    batch["finished_at"] = now_iso()
                    save_initial_batch_state(target, state)
                    emit_progress({"type": "role_failed", "phase": "discussion",
                                   "substage": "baseline", "role": SYNTHESIZER.id,
                                   "batch_id": bid, "round": 0})
                    raise _BatchBlocked(error, detail, response, state, bid)
                batch["status"] = "done"
                batch["finished_at"] = now_iso()
                batch["error"] = None
                if bid not in state["completed_batch_ids"]:
                    state["completed_batch_ids"].append(bid)
                state["updated_at"] = now_iso()
                save_initial_batch_state(target, state)
                emit_progress({"type": "batch_done", "phase": "discussion",
                               "substage": "baseline", "batch_id": bid,
                               "batch_index": position, "batch_total": len(queue),
                               "requirement_ids": ids})
                say(f"  · 需求初稿批次 {bid} 完成：{len(ids)} 条需求")
                break
        merged_raw = materialize_outline_raw(state)
        expected = [str(row.get("id")) for row in index]
        present = [str(row.get("id")) for row in merged_raw.get("requirements") or []]
        missing_after = [rid for rid in expected if rid not in present]
        if missing_after:
            raise ContractError("BATCH_INCOMPLETE",
                                f"需求初稿批次未覆盖：{'、'.join(missing_after)}",
                                "requirements", expected=expected, value=present)
        save_initial_batch_state(target, state)
        return merged_raw

    for attempt in range(1, 4):
        attempt_context = deepcopy(baseline_context)
        if attempt == 1:
            attempt_context["draft_task"] = "outline"
            attempt_context["task_id"] = "baseline:outline"
            attempt_context["source_version"] = 0
        last_error = baseline_attempts[-1] if baseline_attempts else {}
        patch_mode = (attempt > 1 and last_error.get("mode") == "delivery_patch"
                      and isinstance(draft_original, dict))
        last_mode = str(last_error.get("mode") or "")
        if attempt > 1:
            previous_detail = last_error.get("error_detail")
            if patch_mode:
                attempt_context["repair_task"] = "delivery_contract_patch"
                attempt_context["patch_targets"] = ["product.delivery_contract"]
                _cur, _example, _reference = _field_patch_reference(
                    "product.delivery_contract", draft_original, previous_detail or {})
                attempt_context["current_value"] = _cur
                attempt_context["field_reference"] = _reference
                attempt_context["legal_values"] = _reference.get("allowed_values") or {}
                attempt_context["field_guide"] = _reference.get("field_guide") or {}
                attempt_context["combination_constraints"] = _reference.get("combinations") or []
                attempt_context["patch_example"] = _example
                for _heavy in ("claims", "assumptions", "decisions", "answers",
                               "previous_raw_output", "previous_parse_result",
                               "original_draft", "raw_output"):
                    attempt_context.pop(_heavy, None)
                if last_error.get("patch_output") is not None:
                    attempt_context["previous_patch_output"] = deepcopy(last_error.get("patch_output"))
                if previous_detail:
                    attempt_context["validation_error"] = _compact_error_detail(previous_detail)
                    attempt_context["error_field_path"] = previous_detail.get("field_path")
                    attempt_context["allowed_values"] = previous_detail.get("expected")
                attempt_context["repair_error"] = (
                    "该次只需要定向补全缺失的 product.delivery_contract。"
                    "必须返回 {\"patch\":{\"product.delivery_contract\":{...完整交付契约...}}}，"
                    "不得返回完整初稿，不得修改 requirements、assumptions、decisions、"
                    "decision_table、actions 或任何其他字段。上次错误："
                    + str(last_error.get("message") or ""))
            elif last_mode == "protocol_retry":
                if last_error.get("raw_text_output"):
                    attempt_context["previous_raw_output"] = last_error.get("raw_text_output")
                if previous_detail:
                    attempt_context["validation_error"] = previous_detail
                    attempt_context["error_field_path"] = previous_detail.get("field_path")
                if last_error.get("draft_task"):
                    attempt_context["draft_task"] = last_error.get("draft_task")
                attempt_context["protocol_retry"] = True
                attempt_context["repair_count"] = attempt - 1
                attempt_context["repair_error"] = (
                    "上次输出无法解析为合法 JSON。只重新输出当前任务要求的紧凑合法 JSON，"
                    "不要解释、不要 Markdown 围栏、不要改变任务范围或改写业务内容。"
                    f"解析错误：{last_error.get('message') or ''}")
            elif last_mode in {"repair", "field_patch", "contract_update_patch"}:
                original = draft_original or last_error.get("parsed_json") or last_error.get("raw_output")
                scope = None
                if isinstance(original, dict):
                    scope = _repair_scope_from_error(previous_detail or {}, original)
                if not scope:
                    scope = str(next(iter(last_error.get("patch_targets") or []), "")
                                or last_error.get("field_path") or "product")
                if scope.startswith("requirements[") and not scope.count("."):
                    scope = "requirements"
                product_obj = original.get("product") if isinstance(original, dict) else None
                existing_contract = (isinstance(product_obj, dict)
                                     and product_obj.get("delivery_contract") is not None)
                repair_task = ("contract_update_patch"
                               if scope == "product.delivery_contract" and existing_contract
                               else "field_patch")
                if isinstance(original, dict):
                    _cur, _example, _reference = _field_patch_reference(
                        scope, original, previous_detail or {})
                    attempt_context["current_value"] = _cur
                    attempt_context["field_reference"] = _reference
                    attempt_context["legal_values"] = _reference.get("allowed_values") or {}
                    attempt_context["field_guide"] = _reference.get("field_guide") or {}
                    attempt_context["combination_constraints"] = _reference.get("combinations") or []
                    attempt_context["patch_example"] = _example
                for _heavy in ("claims", "assumptions", "decisions", "answers",
                               "previous_raw_output", "previous_parse_result",
                               "original_draft", "raw_output"):
                    attempt_context.pop(_heavy, None)
                if previous_detail:
                    attempt_context["validation_error"] = _compact_error_detail(previous_detail)
                    attempt_context["error_field_path"] = previous_detail.get("field_path") or scope
                    attempt_context["allowed_values"] = previous_detail.get("expected")
                attempt_context["repair_task"] = repair_task
                attempt_context["patch_targets"] = [scope]
                attempt_context["allow_replace"] = repair_task == "contract_update_patch" or scope != "product.delivery_contract"
                attempt_context["repair_count"] = attempt - 1
                attempt_context["repair_requirements"] = (
                    "只允许修改错误字段及明确关联的容器，其他需求、产品字段和理由不得改写；"
                    "修复后必须重新通过完整校验。")
                attempt_context["repair_error"] = (
                    f"该次输出无效，正在修复字段：{last_error.get('code', '')} "
                    f"{last_error.get('message', '')}；field={last_error.get('field_path', '') or scope}；"
                    f"expected={last_error.get('expected', '')}。"
                    f"只返回 {{\"patch\":{{\"{scope}\": <完整新值>}}}}，"
                    "不得返回完整初稿、不得修改未授权字段，保持其他业务内容不变。"
                    + ("允许替换已有对象。" if attempt_context["allow_replace"] else "只允许补全缺失字段。"))
            else:
                previous_output = last_error.get("raw_output")
                if previous_output is not None:
                    attempt_context["previous_parse_result"] = deepcopy(previous_output)
                    attempt_context["previous_raw_output"] = deepcopy(previous_output)
                if previous_detail:
                    attempt_context["validation_error"] = previous_detail
                    attempt_context["error_field_path"] = previous_detail.get("field_path")
                    attempt_context["allowed_values"] = previous_detail.get("expected")
                    attempt_context["repair_requirements"] = (
                        "只允许修改错误字段及明确关联的容器，其他需求、产品字段和理由不得改写；"
                        "修复后必须重新通过完整校验。")
                if last_error.get("mode") == "regenerate":
                    attempt_context["repair_error"] = (
                        "重新生成完整结构化需求基线，保留业务含义，必须包含至少一条需求、"
                        "合法引用和一致的交付契约；不得返回空 requirements。上次错误："
                        + str(last_error.get("message") or last_error.get("error") or ""))
                    attempt_context["regenerate"] = True
                    attempt_context["draft_task"] = "outline"
                else:
                    attempt_context["repair_error"] = (
                        f"该次输出无效，正在修复字段：上次需求初稿无效（{last_error.get('code', '')}: "
                        f"{last_error.get('message', '')}；field="
                        f"{last_error.get('field_path', '')}；expected="
                        f"{last_error.get('expected', '')}；actual_type="
                        f"{last_error.get('actual_type', '')}）。只修正错误字段及明确关联字段，"
                        "保持其他业务内容不变，不得用空 requirements 兜底。")
                    attempt_context["repair_task"] = "field_patch"
                    attempt_context["patch_targets"] = [last_error.get("field_path") or "requirements"]
                    attempt_context["draft_task"] = "outline"
        raw_baseline: Any = None
        raw_text_output: str | None = None
        made_call = False
        try:
            if attempt == 1:
                raw_baseline = replay("baseline", SYNTHESIZER.id, baseline_context)
            if raw_baseline is None:
                try:
                    raw_baseline = agent_call(
                        "baseline", SYNTHESIZER, attempt_context,
                        kind=("delivery_patch" if patch_mode else
                              "field_repair" if last_mode in {"repair", "field_patch", "contract_update_patch"}
                              else "initial_draft" if attempt == 1 else "format"))
                finally:
                    if hasattr(agent, "last_raw_text"):
                        raw_text_output = getattr(agent, "last_raw_text", None) or None
                made_call = True
                if (isinstance(raw_baseline, dict)
                        and raw_baseline.get("requirement_index") is not None
                        and str(attempt_context.get("repair_task") or "") not in {
                            "delivery_contract_patch", "field_patch", "contract_update_patch"}):
                    raw_baseline = _complete_outline_batches(raw_baseline)
        except _BatchBlocked as blocked:
            if made_call:
                baseline_calls += 1
                made_call = False
            state = blocked.state or {}
            outline_raw = state.get("outline") or {}
            try:
                partial_raw = materialize_outline_raw(state)
            except Exception:
                partial_raw = outline_raw
            baseline_attempts.append({
                "attempt": attempt,
                "status": "timeout" if blocked.error.code == "CLI_TIMEOUT" else "batch_blocked",
                "code": blocked.error.code, "message": blocked.error.message,
                "path": getattr(blocked.error, "path", ""),
                "field_path": blocked.detail.get("field_path"),
                "expected": blocked.detail.get("expected"),
                "actual_type": blocked.detail.get("actual_type"),
                "value": blocked.detail.get("value"),
                "stage": "baseline", "source_version": 0,
                "error_detail": blocked.detail,
                "raw_text_output": raw_text_output,
                "parsed_json": deepcopy(partial_raw),
                "normalized_baseline": None,
                "mode": "batch", "batch_id": blocked.batch_id,
                "raw_output": deepcopy(partial_raw),
                "retry": None if blocked.error.code in non_retryable_cli else {
                    "what": "requirement_batch", "why": blocked.error.message,
                    "batch_id": blocked.batch_id},
            })
            draft_error_message = f"{blocked.error.code}: {blocked.error.message}"
            say(f"  · 需求批次 {blocked.batch_id} 失败，已保存完成批次和恢复位置："
                f"{blocked.error.code} {blocked.error.message}")
            break
        except ContractError as error:
            if made_call:
                baseline_calls += 1
                made_call = False
            detail = error_payload(error, stage="baseline", source_version=0)
            cause = getattr(error, "cause", None)
            parse_result = getattr(error, "parse_result", None)
            raw_text_output = getattr(error, "raw_output", raw_text_output)
            if error.code == "LLM_BAD_OUTPUT" and isinstance(parse_result, dict):
                if isinstance(cause, dict) and cause:
                    detail = dict(cause)
                    detail["stage"] = "baseline"
                    detail["source_version"] = 0
                    if "field_path" not in detail:
                        detail["field_path"] = detail.get("path", "")
                detail["underlying_code"] = error.code
                raw_baseline = parse_result
                if patch_mode:
                    baseline_attempts.append({
                        "attempt": attempt, "status": "patch_rejected",
                        "code": detail.get("code") or error.code,
                        "message": detail.get("message") or error.message,
                        "path": detail.get("field_path") or "",
                        "field_path": detail.get("field_path") or "patch",
                        "expected": detail.get("expected"), "actual_type": detail.get("actual_type"),
                        "value": detail.get("value"), "stage": "baseline", "source_version": 0,
                        "error_detail": detail, "raw_text_output": raw_text_output,
                        "parsed_json": deepcopy(parse_result),
                        "patch_output": deepcopy(parse_result),
                        "merged_json": None,
                        "original_raw_output": deepcopy(draft_original),
                        "normalized_baseline": None, "mode": "delivery_patch",
                        "raw_output": deepcopy(parse_result),
                        "retry": {"what": "delivery_contract_patch", "why": error.message,
                                  "reused": ["original_draft", "delivery_contract_target"]},
                    })
                    draft_error_message = f"{error.code}: {error.message}"
                    continue
                say(f"  · 需求初稿该次输出无效，正在修复字段："
                    f"{detail.get('field_path') or '结构'}（{detail.get('code', '')}）")
            elif error.code in {"LLM_BAD_OUTPUT", "LLM_BAD_JSON"} or patch_mode:
                if patch_mode:
                    mode = "delivery_patch"
                elif last_mode in {"repair", "field_patch", "contract_update_patch"}:
                    mode = "repair"
                else:
                    mode = "protocol_retry"
                protocol_exhausted = (last_mode == "protocol_retry" and not patch_mode)
                say("  · 需求初稿协议重返已耗尽，保存原文与解析错误并停止" if protocol_exhausted
                    else f"  · 需求初稿该次输出无法解析，正在有限协议重返（{error.code}）")
                entry = {
                    "attempt": attempt, "status": "invalid", "code": error.code,
                    "message": error.message, "path": getattr(error, "path", ""),
                    "field_path": detail.get("field_path") or "baseline",
                    "expected": "valid JSON object", "actual_type": "str",
                    "value": detail.get("value"),
                    "stage": "baseline", "source_version": 0,
                    "error_detail": detail,
                    "raw_text_output": raw_text_output,
                    "parsed_json": None, "normalized_baseline": None,
                    "original_raw_output": deepcopy(draft_original),
                    "patch_output": None, "merged_json": None,
                    "mode": mode, "raw_output": None,
                    "draft_task": attempt_context.get("draft_task") or (
                        "outline" if attempt == 1 else ""),
                    "retry": None if protocol_exhausted else {
                        "what": ("delivery_contract_patch" if mode == "delivery_patch"
                                 else "initial_draft_format" if mode == "repair"
                                 else "protocol_retry"),
                        "why": error.message,
                        "reused": ["previous_raw_output", "parse_error"] if mode != "delivery_patch"
                        else ["original_draft", "delivery_contract_target"]},
                }
                if last_error.get("repair_task"):
                    entry["repair_task"] = last_error.get("repair_task")
                    entry["patch_targets"] = last_error.get("patch_targets")
                baseline_attempts.append(entry)
                draft_error_message = f"{error.code}: {error.message}"
                if protocol_exhausted:
                    break
                continue
            else:
                warn("baseline", SYNTHESIZER, error)
                provider_blocked = error.code in non_retryable_cli
                baseline_attempts.append({
                    "attempt": attempt, "status": "timeout" if error.code == "CLI_TIMEOUT" else "call_failed",
                    "code": error.code,
                    "message": error.message, "path": getattr(error, "path", ""),
                    "field_path": detail.get("field_path"),
                    "expected": detail.get("expected"),
                    "actual_type": detail.get("actual_type"),
                    "value": detail.get("value"),
                    "stage": "baseline", "source_version": 0,
                    "error_detail": detail,
                    "raw_text_output": raw_text_output,
                    "parsed_json": None, "normalized_baseline": None,
                    "mode": "timeout" if error.code == "CLI_TIMEOUT" else "regenerate",
                    "raw_output": getattr(error, "raw_output", None),
                    "retry": None if provider_blocked else {
                        "what": "initial_draft", "why": error.message,
                        "reused": ["idea", "constraints", "claims", "answers"]},
                })
                draft_error_message = f"{error.code}: {error.message}"
                if provider_blocked:
                    say(f"  · {error.code} 属于不可原样重试的调用故障，已保存恢复位置并停止本次初稿请求")
                    break
                continue
        if made_call:
            baseline_calls += 1
        if raw_baseline is None:
            baseline_attempts.append({
                "attempt": attempt, "status": "empty", "code": "EMPTY_OUTPUT",
                "message": "模型未返回需求初稿", "path": "baseline",
                "mode": "delivery_patch" if patch_mode else "regenerate",
                "raw_output": None, "raw_text_output": raw_text_output,
                "parsed_json": None, "normalized_baseline": None,
                "original_raw_output": deepcopy(draft_original),
            })
            draft_error_message = "模型未返回需求初稿"
            continue
        # 分离模型原始 JSON 与程序规范化产物；补全任务只比较原始 JSON 与合并后的原始 JSON。
        patch_envelope = None
        merged_json = None
        if patch_mode:
            patch_envelope = deepcopy(raw_baseline)
            try:
                merged, changed_paths = merge_delivery_contract_patch(draft_original, patch_envelope)
            except ContractError as error:
                detail = error_payload(error, stage="baseline", source_version=0)
                detail.update({
                    "raw_output": deepcopy(patch_envelope),
                    "parse_result": deepcopy(patch_envelope),
                    "underlying_code": error.code,
                })
                say(f"  · 交付契约补全被拒绝：{error.code} {error.message}")
                baseline_attempts.append({
                    "attempt": attempt, "status": "patch_rejected",
                    "code": error.code, "message": error.message,
                    "path": getattr(error, "path", ""),
                    "field_path": detail.get("field_path") or getattr(error, "path", "") or "patch",
                    "expected": detail.get("expected"),
                    "actual_type": detail.get("actual_type"), "value": detail.get("value"),
                    "stage": "baseline", "source_version": 0,
                    "error_detail": detail, "raw_text_output": raw_text_output,
                    "parsed_json": deepcopy(patch_envelope),
                    "patch_output": deepcopy(patch_envelope), "merged_json": None,
                    "original_raw_output": deepcopy(draft_original),
                    "normalized_baseline": None, "mode": "delivery_patch",
                    "raw_output": deepcopy(patch_envelope),
                    "retry": {"what": "delivery_contract_patch", "why": error.message,
                              "reused": ["original_draft", "delivery_contract_target"]},
                })
                draft_error_message = f"{error.code}: {error.message}"
                continue
            raw_baseline = merged
            merged_json = deepcopy(merged)
        else:
            repair_task = str(attempt_context.get("repair_task") or "")
            patch_task = repair_task in {"field_patch", "contract_update_patch"}
            if patch_task and isinstance(raw_baseline, dict) and "patch" in raw_baseline:
                patch_envelope = deepcopy(raw_baseline)
                allowed = [str(item) for item in (attempt_context.get("patch_targets") or [])]
                base_draft = draft_original if isinstance(draft_original, dict) else (
                    last_error.get("parsed_json") or last_error.get("raw_output") or {})
                try:
                    merged, changed_paths = merge_authorized_patch(
                        base_draft, patch_envelope, allowed_paths=allowed,
                        allow_replace=bool(attempt_context.get("allow_replace", True)))
                except ContractError as error:
                    detail = error_payload(error, stage="baseline", source_version=0)
                    detail.update({
                        "raw_output": deepcopy(patch_envelope),
                        "parse_result": deepcopy(patch_envelope),
                        "underlying_code": error.code,
                    })
                    say(f"  · 字段补丁被拒绝：{error.code} {error.message}")
                    baseline_attempts.append({
                        "attempt": attempt, "status": "patch_rejected",
                        "code": error.code, "message": error.message,
                        "path": getattr(error, "path", ""),
                        "field_path": detail.get("field_path") or getattr(error, "path", "") or "patch",
                        "expected": detail.get("expected"),
                        "actual_type": detail.get("actual_type"), "value": detail.get("value"),
                        "stage": "baseline", "source_version": 0,
                        "error_detail": detail, "raw_text_output": raw_text_output,
                        "parsed_json": deepcopy(patch_envelope),
                        "patch_output": deepcopy(patch_envelope), "merged_json": None,
                        "original_raw_output": deepcopy(base_draft),
                        "normalized_baseline": None, "mode": "repair",
                        "repair_task": repair_task, "patch_targets": allowed,
                        "raw_output": deepcopy(patch_envelope),
                        "retry": {"what": "initial_draft_format", "why": error.message,
                                  "reused": ["original_draft", "patch_targets"]},
                    })
                    draft_error_message = f"{error.code}: {error.message}"
                    continue
                raw_baseline = merged
                merged_json = deepcopy(merged)
                draft_original = deepcopy(base_draft)
            else:
                if isinstance(raw_baseline, dict):
                    draft_original = deepcopy(raw_baseline)
            # 字段修复只允许改动原错误字段；只比较模型原始 JSON，不混入规范化元数据。
            if (attempt > 1 and last_error.get("mode") == "repair"
                    and isinstance(raw_baseline, dict)
                    and isinstance(last_error.get("raw_output"), dict)):
                scope, changed = _repair_changed_paths(
                    last_error.get("raw_output"), raw_baseline,
                    last_error.get("error_detail") or {}, idea=idea,
                    constraints=list(board.constraints))
                if scope:
                    outside = [path for path in changed if not _path_within_scope(path, scope)]
                    if outside:
                        scope_detail = {
                            "code": "REPAIR_SCOPE_VIOLATION",
                            "message": "字段修复改写了错误字段之外的无关内容："
                                       + "、".join(outside[:4]),
                            "field_path": outside[0],
                            "expected": f"仅允许修改 {scope} 及明确关联字段",
                            "actual_type": type(raw_baseline).__name__,
                            "value": raw_baseline,
                            "stage": "baseline", "source_version": 0,
                            "repair_scope": scope, "changed_paths": changed,
                        }
                        say(f"  · 该次输出无效，正在修复字段：只允许修改 {scope}，"
                            f"检测到无关改写 {outside[0]}")
                        baseline_attempts.append({
                            "attempt": attempt, "status": "scope_rejected",
                            "code": "REPAIR_SCOPE_VIOLATION",
                            "message": scope_detail["message"],
                            "path": outside[0],
                            "field_path": outside[0],
                            "expected": scope_detail["expected"],
                            "actual_type": scope_detail["actual_type"],
                            "value": scope_detail["value"],
                            "stage": "baseline", "source_version": 0,
                            "error_detail": scope_detail,
                            "raw_text_output": raw_text_output,
                            "parsed_json": deepcopy(raw_baseline),
                            "normalized_baseline": None,
                            "mode": "regenerate",
                            "raw_output": deepcopy(raw_baseline),
                            "retry": {"what": "initial_draft_regenerate",
                                      "why": scope_detail["message"],
                                      "reused": ["idea", "constraints", "claims", "answers"]},
                        })
                        draft_error_message = f"REPAIR_SCOPE_VIOLATION: {scope_detail['message']}"
                        continue
        try:
            candidate = normalize_baseline_output(
                raw_baseline, idea=idea, constraints=board.constraints)
            problems = validate_initial_draft(candidate)
            if problems:
                raise ContractError("INITIAL_DRAFT_INVALID", "；".join(problems), "baseline",
                                    expected="complete requirements, references and delivery contract",
                                    actual_type=type(raw_baseline).__name__, value=raw_baseline)
        except ContractError as error:
            detail = error_payload(error, stage="baseline", source_version=0)
            raw_snapshot = deepcopy(raw_baseline)
            detail.update({
                "raw_output": deepcopy(patch_envelope if patch_envelope is not None else raw_snapshot),
                "parse_result": deepcopy(patch_envelope if patch_envelope is not None else raw_snapshot),
                "underlying_code": error.code,
            })
            product_obj = (raw_baseline.get("product")
                           if isinstance(raw_baseline, dict) else None)
            missing_contract = (
                error.code == "MISSING_DELIVERY_CONTRACT"
                and (not isinstance(product_obj, dict)
                     or product_obj.get("delivery_contract") is None))
            patch_eligible = (
                isinstance(raw_baseline, dict)
                and "product" in raw_baseline
                and isinstance(raw_baseline.get("requirements"), list))
            if ((missing_contract or (patch_mode and _is_contract_error(error)))
                    and patch_eligible):
                mode = "delivery_patch"
            else:
                mode = "repair" if error.code in {
                    "INVALID_FIELD", "INVALID_ENUM", "INVALID_BASELINE",
                    "MISSING_FIELD", "MISSING_DELIVERY_CONTRACT", "MISSING_DELIVERY_FIELD",
                    "DELIVERY_CONFLICT", "INVALID_DELIVERY_CONTRACT",
                    "UNREVIEWED_DELIVERY_CONTRACT", "INVALID_OUTPUT",
                    "INITIAL_DRAFT_INVALID"} else "regenerate"
                if attempt == 3 and last_error.get("mode") == "repair":
                    mode = "regenerate"
            error_scope = (_repair_scope_from_error(detail, raw_baseline)
                           or detail.get("field_path") or "requirements")
            contract_obj = product_obj.get("delivery_contract") if isinstance(product_obj, dict) else None
            if mode == "delivery_patch":
                error_repair_task = "delivery_contract_patch"
            elif error_scope == "product.delivery_contract" and contract_obj is not None:
                error_repair_task = "contract_update_patch"
            else:
                error_repair_task = "field_patch"
            if mode == "delivery_patch":
                say(f"  · 需求初稿缺少交付契约，正在定向补全字段："
                    f"{detail.get('field_path') or 'product.delivery_contract'}")
            elif mode == "regenerate":
                say(f"  · 需求初稿该次输出无效且局部恢复失败，正在有限重新生成："
                    f"{detail.get('field_path') or '结构'}（{error.code}）")
            else:
                say(f"  · 需求初稿该次输出无效，正在修复字段："
                    f"{detail.get('field_path') or '结构'}（{error.code}）")
            entry = {
                "attempt": attempt, "status": "invalid", "code": error.code,
                "message": error.message, "path": getattr(error, "path", ""),
                "field_path": detail.get("field_path"),
                "expected": detail.get("expected"),
                "actual_type": detail.get("actual_type"),
                "value": detail.get("value"),
                "stage": "baseline", "source_version": 0,
                "error_detail": detail,
                "raw_text_output": raw_text_output,
                "parsed_json": deepcopy(raw_snapshot),
                "normalized_baseline": None,
                "mode": mode,
                "repair_task": error_repair_task,
                "patch_targets": [error_scope],
                "raw_output": deepcopy(raw_snapshot),
                "retry": {"what": ("delivery_contract_patch" if mode == "delivery_patch"
                                   else "initial_draft_format" if mode == "repair" else "initial_draft"),
                          "why": error.message,
                          "reused": (["original_draft", "delivery_contract_target"]
                                     if mode == "delivery_patch"
                                     else ["idea", "constraints", "claims", "answers"])},
            }
            if patch_mode:
                entry.update({
                    "patch_output": deepcopy(patch_envelope),
                    "merged_json": deepcopy(merged_json),
                    "original_raw_output": deepcopy(draft_original),
                })
            elif mode == "delivery_patch" and isinstance(raw_baseline, dict):
                entry["original_raw_output"] = deepcopy(raw_baseline)
            baseline_attempts.append(entry)
            draft_error_message = f"{error.code}: {error.message}"
            continue
        baseline = candidate
        attach_discussion_mode(baseline.budget)
        baseline.budget["missing_required_roles"] = deepcopy(missing_required_roles)
        if optional_role_failures:
            baseline.budget["optional_role_failures"] = deepcopy(optional_role_failures)
        if role_failure_history:
            baseline.budget["role_failure_history"] = deepcopy(role_failure_history)
        attach_output_observations(baseline.budget)
        baseline.budget["protocol_retries"] = int(baseline.budget.get("protocol_retries") or 0) + draft_protocol_retries
        baseline.budget["batch_calls"] = int(baseline.budget.get("batch_calls") or 0) + draft_batch_calls
        baseline.budget["field_repairs"] = int(baseline.budget.get("field_repairs") or 0) + sum(
            1 for row in baseline_attempts
            if row.get("repair_task") in {"field_patch", "contract_update_patch"})
        baseline_attempts.append({
            "attempt": attempt, "status": "valid",
            "repaired_from_previous": attempt > 1,
            "raw_text_output": raw_text_output,
            "parsed_json": deepcopy(raw_baseline),
            "normalized_baseline": candidate.to_json(),
            "patch_output": deepcopy(patch_envelope) if patch_envelope is not None else None,
            "original_raw_output": deepcopy(draft_original) if (patch_mode or patch_envelope is not None) else None,
        })
        remember("baseline", SYNTHESIZER.id, baseline_context, raw_baseline)
        break
    (target / "initial_draft_attempts.json").write_text(
        json.dumps({"attempts": baseline_attempts}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")
    initial_draft_invalid = baseline is None
    if baseline is None:
        baseline = Baseline(
            idea=idea.strip(), constraints=list(board.constraints),
            product=_normalize_product({}, idea), requirements=[])
        baseline.status = "stopped"
        baseline.budget["failure_reason"] = "initial_draft_invalid"
        baseline.budget["initial_draft_attempts"] = baseline_attempts
        attach_discussion_mode(baseline.budget)
        baseline.budget["missing_required_roles"] = deepcopy(missing_required_roles)
        if optional_role_failures:
            baseline.budget["optional_role_failures"] = deepcopy(optional_role_failures)
        if role_failure_history:
            baseline.budget["role_failure_history"] = deepcopy(role_failure_history)
        attach_output_observations(baseline.budget)
        baseline.budget["protocol_retries"] = int(baseline.budget.get("protocol_retries") or 0) + draft_protocol_retries
        baseline.budget["batch_calls"] = int(baseline.budget.get("batch_calls") or 0) + draft_batch_calls
        baseline.budget["field_repairs"] = int(baseline.budget.get("field_repairs") or 0) + sum(
            1 for row in baseline_attempts
            if row.get("repair_task") in {"field_patch", "contract_update_patch"})
    emit_progress({"type": "role_done", "phase": "discussion", "substage": "critique",
                   "role": SYNTHESIZER.id, "round": 0})
    for row in board.assumptions:
        text = row.get("text")
        if text and not any(a.get("text") == text for a in baseline.assumptions):
            baseline.assumptions.append({
                "id": f"ASM-{len(baseline.assumptions) + 1:03d}", "text": text,
                "verify_by": row.get("verify_by", ""), "status": "unverified",
                "source": "discussion",
            })
    for qid, row in replay_answers.items():
        answer = str(row.get("answer") or "").strip()
        if answer and not any(d.get("choice") == answer and "补充" in d.get("reason", "")
                              for d in baseline.decisions):
            baseline.add_decision(scope=f"用户补充 {qid}", choice=answer,
                                  reason="用户主动补充的约束，在轮次边界更新当前需求稿",
                                  policy="hard_constraint")
    for objection_id, decision_text in (resolutions or {}).items():
        baseline.add_decision(scope=f"用户裁决 {objection_id}",
                              choice=str(decision_text), reason="用户主动补充的裁决",
                              policy="hard_constraint",
                              issue_id=objection_id if objection_id.startswith("ISS-") else "")
    baseline.role_docs = role_doc_versions(list(REQUIRED_REVIEW_ROLES) + ["synthesizer"])
    # 显式配置的总周期上限；不再用 max(5, max_rounds+3) 或按版本数隐式抬高轮数。
    baseline.budget["configured_max_rounds"] = int(max_rounds)
    baseline.budget["limit"] = max(1, int(os.getenv("IDEAFLOW_DISCUSSION_MAX_CYCLES", "6") or 6))
    baseline.budget["round_limit_source"] = (
        "ENV IDEAFLOW_DISCUSSION_MAX_CYCLES" if os.getenv("IDEAFLOW_DISCUSSION_MAX_CYCLES")
        else "default 6")
    baseline.budget.setdefault("review_rounds", 0)
    baseline.budget.setdefault("revision_calls", 0)
    baseline.budget.setdefault("verification_calls", 0)
    baseline.budget.setdefault("total_calls", 0)
    baseline.budget["draft_attempts"] = baseline_calls
    baseline.budget["max_seconds"] = float(
        baseline.budget.get("max_seconds") or
        os.getenv("IDEAFLOW_DISCUSSION_MAX_SECONDS", "3600") or 3600)
    baseline.budget["max_total_calls"] = int(
        baseline.budget.get("max_total_calls") or
        os.getenv("IDEAFLOW_DISCUSSION_MAX_CALLS", "120") or 120)
    baseline.begin_attempt(now=time.time(), reason="start")
    baseline_ref[0] = baseline
    sync_call_stats(baseline.budget)
    if not initial_draft_invalid and (baseline.budget.get("explicit_coverage_todos") or []):
        resolve_coverage_todos(
            baseline, idea=idea, constraints=board.constraints, say=say,
            call_model=lambda context: agent_call(
                "coverage", SYNTHESIZER, context, kind="coverage"))
        sync_call_stats(baseline.budget)

    def bump_calls(count: int = 1) -> None:
        sync_call_stats(baseline.budget)

    def budget_out() -> bool:
        if baseline.budget.get("exhausted"):
            return True
        if baseline.budget_exceeded():
            baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
            return True
        return False

    board.baseline = baseline.to_json()

    def checkpoint_baseline() -> None:
        sync_call_stats(baseline.budget)
        baseline.budget["persisted_active_seconds"] = round(
            baseline.budget_active_seconds(), 3)
        board.baseline = baseline.to_json()
        save_checkpoint(target, board, events, idea=idea, constraints=board.constraints,
                        answers=answers, options=board.options, max_rounds=max_rounds,
                        threshold=threshold, created_at=created_at, agent_name=agent.name,
                        warnings=warnings, resolutions=resolutions, cache_path=cache_file)

    def apply_pending_change_requests(round_no: int) -> list[dict[str, Any]]:
        from .change_requests import (process_pending_change_requests,
                                      sync_human_inputs)
        if not (change_root / "change_requests.json").is_file():
            return []
        if baseline.budget.get("exhausted"):
            return []
        rows = process_pending_change_requests(
            change_root, baseline, round_no=round_no, events=events, say=say,
            call_model=lambda context, kind, stage="revise_draft", role=None: agent_call(
                stage, role or SYNTHESIZER, context, kind=kind),
            remember=lambda context, raw, stage="revise_draft", role=None: remember(
                stage, getattr(role or SYNTHESIZER, "id", SYNTHESIZER.id), context, raw))
        sync_human_inputs(change_root, baseline)
        board.baseline = baseline.to_json()
        checkpoint_baseline()
        for row in rows:
            record_discussion(
                "change_request_candidate_applied",
                f"人工输入 {row.get('id')} 的候选补丁已应用为基线 v"
                f"{row.get('candidate_applied_version') or baseline.version}，待独立复核")
        if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
            action = ("human_input_blocked" if baseline.stop_reason == "human_input_blocked"
                      else "human_input_waiting")
            record_discussion(action, "人工输入待确认/补充或处理受阻，停止自动推进与发布")
        return rows

    checkpoint_baseline()
    apply_pending_change_requests(0)
    events.emit("synthesizer", "baseline_drafted",
                f"需求基线 v{baseline.version}：{len(baseline.requirements)} 条需求",
                object_type="baseline", object_id=baseline.baseline_id, version=board.version)
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "baseline", "round": 0})

    view = _claims_view(board)
    max_cycles = 0 if initial_draft_invalid else int(baseline.budget["limit"])
    cycle = 0
    review_mode = "full"
    applied: dict[str, Any] = {"applied": [], "rejected": [], "pending": []}

    def link_new_issues(rows: list[dict[str, Any]]) -> None:
        for issue_row in rows:
            link_issue_objection(issue_row)

    def review_candidates(cycle_no: int) -> None:
        baseline.sync_constraint_candidates()
        baseline.sync_behavior_candidates()
        targeted_roles = [role_card("ba"), role_card("tech")]
        for attempt in range(2):
            pending = (baseline.pending_constraint_candidates()
                       + baseline.pending_behavior_candidates())
            if not pending:
                break
            entries = []
            for role_obj in targeted_roles:
                payload = {
                    "idea": idea, "constraints": baseline.constraints,
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                    "review_task": "constraint_candidates",
                    "round": cycle_no,
                    "constraint_candidates": [{
                        "id": row.get("id"), "kind": row.get("kind", "constraint"),
                        "constraint": row.get("constraint"),
                        "target_ref": row.get("target_ref"),
                        "candidate_text": row.get("candidate_text"),
                        "left_ref": row.get("left_ref"),
                        "left_text": row.get("left_text"),
                        "right_ref": row.get("right_ref"),
                        "right_text": row.get("right_text"),
                        "question": row.get("question", ""),
                        "evidence": row.get("evidence"),
                        "assessment": row.get("assessment"),
                        "suggested_target": row.get("suggested_target"),
                        "previous_reviews": row.get("reviews") or [],
                    } for row in pending],
                }
                if attempt == 1:
                    payload["repair_error"] = (
                        "上一轮复核仍无法确定或缺少有效结论；请逐条给出更具体的原文证据并补齐字段，"
                        "仍不能确定时约束候选写 uncertain、行为候选写 insufficient。")
                entries.append((role_obj, payload))
            candidate_results = respond_all("critique", entries,
                                            kind="review_candidate" if attempt == 0 else "format")
            bump_calls(1)
            baseline.budget["constraint_review_calls"] = int(
                baseline.budget.get("constraint_review_calls") or 0) + len(entries)
            for role_obj, payload, outcome in zip(targeted_roles, [item[1] for item in entries],
                                                   candidate_results):
                raw = outcome.raw
                if raw is None:
                    continue
                try:
                    normalized_checks = normalize_constraint_review_output(
                        raw, role_id=role_obj.id, context=payload)["checks"]
                except ContractError as error:
                    warn("critique", role_obj, error)
                    continue
                baseline.apply_constraint_reviews(role_obj.id, normalized_checks)
            for issue in baseline.issues:
                if issue.get("candidate_id") and issue.get("status") == "open":
                    link_issue_objection(issue)
            baseline.sync_constraint_candidates()
            baseline.sync_behavior_candidates()
            if not (baseline.pending_constraint_candidates()
                    + baseline.pending_behavior_candidates()):
                break
            if budget_out():
                break

    def run_diagnosis(cycle_no: int) -> bool:
        targets = [row for row in baseline.issues
                   if row.get("status") == "open"
                   and int(row.get("fix_attempts") or 0) >= 2
                   and not row.get("diagnosis")]
        for issue in targets:
            role_id = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
            role_obj = role_card(role_id)
            focus_draft = baseline.task_view_draft(
                focus_requirement_ids=baseline.focused_requirement_ids([issue]))
            context = deepcopy({
                "idea": idea, "constraints": baseline.constraints,
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
                "review_task": "root_cause_diagnosis",
                "round": cycle_no,
                "issue": baseline.task_view_issue(issue, include_closure=True),
                "issue_ids": [issue["id"]],
                "diagnosis_issues": [baseline.task_view_issue(issue, include_closure=True)],
                "requirement_draft": focus_draft,
                "failure_history": list(issue.get("failed_fixes") or [])[-4:],
                "existing_issues": [baseline.task_view_issue(row)
                                    for row in baseline.issues
                                    if row.get("status") in {"open", "pending_verification"}],
                "target_audit": {
                    "issue_id": issue.get("id"),
                    "target_path": baseline.issue_target_path(issue),
                    "target_value": baseline.issue_target_value(issue),
                    "target_refs": list(issue.get("target_refs") or []),
                    "failed_changed_fields": [
                        list(row.get("changed_fields") or [])
                        for row in (issue.get("failed_fixes") or [])[-4:]],
                    "allowed_patch_targets": allowed_references(
                        {**focus_draft, "requirement_draft": focus_draft}).get("target_refs") or [],
                    "patch_permissions": {
                        "allowed_containers": [
                            "requirement_changes", "product_changes", "decision_updates",
                            "assumption_updates", "decision_table", "acceptance_changes",
                            "acceptance_mapping"],
                        "source_entities": ["decisions", "assumptions", "decision_table",
                                            "requirements", "product"],
                    },
                },
            })
            raw = None
            last_error = ""
            normalized = None
            for attempt in range(2):
                attempt_context = deepcopy(context)
                if attempt:
                    attempt_context["repair_error"] = f"上次根因诊断输出不合格：{last_error}"
                try:
                    raw = agent_call("critique", role_obj, attempt_context,
                                     kind="diagnosis" if attempt == 0 else "format")
                    normalized = normalize_diagnosis_output(
                        raw, role_id=role_obj.id, context=attempt_context)
                    break
                except ContractError as error:
                    last_error = error.message
                    warn("critique", role_obj, error)
                    normalized = None
            if normalized is None:
                baseline.budget["internal_error"] = {
                    "stage": "root_cause_diagnosis", "issue_id": issue["id"],
                    "message": last_error or "诊断未返回有效结果",
                }
                baseline.stop_reason = "internal_error"
                return True
            baseline.record_diagnosis(issue["id"], normalized, role_id=role_obj.id)
            if baseline.stop_reason in {"internal_error", "external_blocked",
                                        "verification_failed"}:
                return True
        return False

    def review_current(cycle_no: int, *, full: bool = False) -> None:
        board.stage = "critique"
        events.stage = "critique"
        board.round = cycle_no
        emit_progress({"type": "substage_start", "phase": "discussion",
                       "substage": "critique", "round": cycle_no})
        scheduled_roles = baseline.scheduled_review_roles(full=full)
        scheduled_ids = set(scheduled_roles)
        say(f"第 {cycle_no} 轮审查当前需求稿 v{baseline.version}：确定性检查 + "
            f"{'全角色' if full or scheduled_ids == set(REQUIRED_REVIEW_ROLES) else '受影响角色'}审查")
        link_new_issues(baseline.ensure_structural_issues(round_no=cycle_no, role_id="system"))
        review_candidates(cycle_no)
        missing_roles = [role for role in DISCUSSION_ROLES
                         if role.id in scheduled_ids
                         and role.id in baseline.missing_review_roles()
                         and not baseline.review_task_exhausted(role.id)]
        deferred_roles = baseline.pending_review_roles()
        baseline.budget.setdefault("review_schedule_log", []).append({
            "cycle": cycle_no, "version": baseline.version, "hash": baseline.hash,
            "full": bool(full), "requested_mode": "full" if full else "scoped",
            "scope_roles": list(scheduled_roles),
            "missing_roles": [role.id for role in missing_roles],
            "deferred_roles": deferred_roles,
            "at": now_iso(),
        })
        if len(baseline.budget["review_schedule_log"]) > 100:
            del baseline.budget["review_schedule_log"][:-100]
        if not missing_roles:
            board.baseline = baseline.to_json()
            checkpoint_baseline()
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "critique", "round": cycle_no})
            return
        say("  · 当前版本缺失审查：" + "、".join(role.name for role in missing_roles))
        review_phase = ("final_review" if int(baseline.budget.get("review_rounds") or 0) > 0
                        else "first_review")
        review_context = deepcopy({
            "idea": idea, "constraints": baseline.constraints,
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
            "review_protocol_version": REVIEW_PROTOCOL_VERSION,
            "review_task_ids": {role.id: baseline.review_task_key(role.id)
                                for role in missing_roles},
            "review_phase": review_phase,
            "task_view": "review",
            "requirement_draft": baseline.task_view_draft(),
            "requirement_ids": [row["id"] for row in baseline.requirements],
            "existing_issues": [
                {"id": row["id"], "requirement_id": row["requirement_id"],
                 "field": row.get("field"), "text": row.get("text"),
                 "counterexample": row.get("counterexample", ""),
                 "status": row.get("status")}
                for row in baseline.issues
                if row.get("status") in {"open", "pending_verification"}
            ],
            "revision_impact_summary": [
                {key: row.get(key) for key in
                 ("id", "issue_id", "requirement_id", "action", "changed_fields", "reason")}
                for row in baseline.revisions[-20:]
            ] if review_phase == "final_review" else [],
            "claims": view,
        })
        review_context["allowed_references"] = allowed_references(review_context)
        planned_review_calls = len(missing_roles)
        cached_review_calls = sum(
            1 for role in missing_roles
            if cache_key("critique", role.id, review_context) in cache)
        repair_review_calls = 0
        results = respond_all("critique", [(role, deepcopy(review_context))
                                           for role in missing_roles])

        def record_review_failure(role: Any, code: str, message: str) -> None:
            baseline.fail_review_task(role.id, code=code, message=message)
            board.baseline = baseline.to_json()
            checkpoint_baseline()

        for index, role in enumerate(missing_roles):
            baseline.note_review_task_attempt(role.id)
            outcome = results[index]
            raw = outcome.raw
            error = outcome.error
            if error is not None or raw is None:
                if error is not None and error.code in non_retryable_cli:
                    warn("critique", role, error, exhausted=True)
                    record_role_failure("critique", role.id, error,
                                        task_id=baseline.review_task_key(role.id))
                    record_review_failure(role, error.code, error.message)
                    if error.code == "CLI_TIMEOUT":
                        continue
                    baseline.stop_reason = baseline.stop_reason or "external_blocked"
                    break
                initial_failure = error or ContractError("NO_REVIEW_OUTPUT", "审查未返回有效结果")
                if error is not None:
                    warn("critique", role, error)
                record_role_failure("critique", role.id, initial_failure,
                                    task_id=baseline.review_task_key(role.id))
                # 某个角色失败时只修复该角色一次，不重新发动全角色审查。
                repair_context, detail = role_repair_context(
                    review_context, error, stage="critique", source_version=baseline.version,
                    task_hint=f"上次 {role.name} 审查输出无效，只修复该角色")
                say(f"  · {role.name} 上次输出无效，按原输出和字段错误局部修复")
                repair_review_calls += 1
                try:
                    raw = agent_call("critique", role, repair_context, kind="format")
                    if raw is not None:
                        remember("critique", role.id, review_context, raw)
                except ContractError as retry_error:
                    warn("critique", role, retry_error, exhausted=True)
                    record_role_failure("critique", role.id, retry_error,
                                        task_id=baseline.review_task_key(role.id))
                    record_review_failure(role, retry_error.code, retry_error.message)
                    if retry_error.code in non_retryable_cli and retry_error.code != "CLI_TIMEOUT":
                        baseline.stop_reason = baseline.stop_reason or "external_blocked"
                        break
                    continue
                if raw is None:
                    failure = ContractError("NO_REVIEW_OUTPUT", "审查修复未返回有效结果")
                    record_role_failure("critique", role.id, failure,
                                        task_id=baseline.review_task_key(role.id))
                    record_review_failure(role, "NO_REVIEW_OUTPUT", "审查修复未返回有效结果")
                    continue
            try:
                normalized_review = normalize_review_output(
                    raw, role_id=role.id, context=review_context)
            except ContractError as error:
                if getattr(error, "raw_output", None) is None:
                    error.raw_output = raw
                warn("critique", role, error)
                try:
                    repair_context, detail = role_repair_context(
                        review_context, error, stage="critique",
                        source_version=baseline.version,
                        task_hint=f"上次 {role.name} 审查输出不合格，只修复该角色")
                    repair_review_calls += 1
                    retry_raw = agent_call("critique", role, repair_context, kind="format")
                    if retry_raw is None:
                        failure = ContractError("NO_REVIEW_OUTPUT", "审查修复未返回有效结果")
                        record_role_failure("critique", role.id, failure,
                                            task_id=baseline.review_task_key(role.id))
                        record_review_failure(role, "NO_REVIEW_OUTPUT", "审查修复未返回有效结果")
                        continue
                    normalized_review = normalize_review_output(
                        retry_raw, role_id=role.id, context=review_context)
                    remember("critique", role.id, review_context, retry_raw)
                except ContractError as retry_error:
                    warn("critique", role, retry_error, exhausted=True)
                    record_role_failure("critique", role.id, retry_error,
                                        task_id=baseline.review_task_key(role.id))
                    record_review_failure(role, retry_error.code, retry_error.message)
                    if retry_error.code in non_retryable_cli and retry_error.code != "CLI_TIMEOUT":
                        baseline.stop_reason = baseline.stop_reason or "external_blocked"
                        break
                    continue
            else:
                remember("critique", role.id, review_context, raw)
            link_new_issues(baseline.add_reviews(role.id, normalized_review["issues"],
                                                 round_no=cycle_no))
            clear_role_failure("critique", role.id)
            board.baseline = baseline.to_json()
            checkpoint_baseline()
        bump_calls(1)
        baseline.record_call_metric(
            "review", planned=planned_review_calls,
            actual=max(0, planned_review_calls - cached_review_calls) + repair_review_calls,
            context="pipeline", version=baseline.version, hash=baseline.hash,
            full=bool(full), roles=[role.id for role in missing_roles],
            cache_hits=cached_review_calls, repair_calls=repair_review_calls,
            deferred_roles=deferred_roles)
        baseline.budget["review_rounds"] = int(baseline.budget.get("review_rounds") or 0) + 1
        board.baseline = baseline.to_json()
        checkpoint_baseline()
        emit_progress({"type": "substage_end", "phase": "discussion",
                       "substage": "critique", "round": cycle_no})

    verification_protocol_blocked = False

    def verify_pending_issues(cycle_no: int) -> bool:
        nonlocal verification_protocol_blocked
        pending_issues = [row for row in baseline.issues
                          if row.get("status") == "pending_verification"]
        if not pending_issues:
            return False
        grouped_verify: dict[str, list[dict[str, Any]]] = {}
        for issue in pending_issues:
            verifier_id = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
            grouped_verify.setdefault(verifier_id, []).append(issue)
        entries = []
        entry_meta = []
        for verifier_id, issue_rows in grouped_verify.items():
            for batch_index in range(0, len(issue_rows), 4):
                chunk = issue_rows[batch_index:batch_index + 4]
                verify_context = deepcopy(baseline.task_view_verification(chunk, idea=idea))
                verify_context["allowed_references"] = allowed_references(verify_context)
                entries.append((role_card(verifier_id), verify_context))
                entry_meta.append((verifier_id, chunk))
        if entries:
            say(f"  · 复核：{len(pending_issues)} 项按角色合并为 {len(entries)} 批并发复核")
        planned_verify_calls = len(entries)
        cached_verify_calls = sum(
            1 for verifier, verify_context in entries
            if cache_key("verify_fix", verifier.id, verify_context) in cache)
        verify_repair_calls = 0
        verify_results = respond_all("verify_fix", entries, kind="verify")
        bump_calls(1)
        baseline.budget["verification_calls"] = int(
            baseline.budget.get("verification_calls") or 0) + len(entries)
        for (verifier, verify_context), (verifier_id, chunk), outcome in zip(
                entries, entry_meta, verify_results):
            current_raw = outcome.raw
            current_error = outcome.error
            checks = None
            last_detail: dict[str, Any] = {}
            for attempt in range(2):
                if current_error is None and current_raw is not None:
                    try:
                        checks = normalize_verify_output(
                            current_raw, role_id=verifier.id,
                            context=verify_context)["checks"]
                        break
                    except ContractError as error:
                        if getattr(error, "raw_output", None) is None:
                            error.raw_output = current_raw
                        current_error = error
                        warn("verify_fix", verifier, error)
                if (attempt == 0 and current_error is not None
                        and current_error.code not in non_retryable_cli):
                    repair_context, detail = role_repair_context(
                        verify_context, current_error, stage="verify_fix",
                        source_version=baseline.version,
                        task_hint=f"上次 {verifier.name} 复核输出不合格，只修复该复核任务")
                    say(f"  · 复核：{verifier.name} 输出无效，按原输出和字段错误局部修复")
                    verify_repair_calls += 1
                    try:
                        current_raw = agent_call("verify_fix", verifier, repair_context,
                                                 kind="format")
                        current_error = None
                        baseline.budget["verification_retries"] = int(
                            baseline.budget.get("verification_retries") or 0) + 1
                        bump_calls(1)
                    except ContractError as error:
                        current_raw = None
                        current_error = error
                        warn("verify_fix", verifier, error)
                        bump_calls(1)
                else:
                    last_detail = role_error_detail(
                        current_error, stage="verify_fix",
                        source_version=baseline.version)
            if checks is None:
                detail = last_detail or role_error_detail(
                    current_error, stage="verify_fix", source_version=baseline.version)
                baseline.budget.setdefault("output_protocol_blocks", []).append({
                    "stage": "verify_fix", "role": verifier.id,
                    "issue_ids": [row["id"] for row in chunk],
                    "error": deepcopy(detail),
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                    "at": now_iso(),
                })
                baseline.budget["output_blocked"] = True
                blocked_code = str((current_error.code if current_error else "")
                                   or "OUTPUT_BLOCKED")
                baseline.stop_reason = (
                    "provider_error" if blocked_code in non_retryable_cli
                    else "verification_output_blocked")
                verification_protocol_blocked = baseline.stop_reason != "provider_error"
                say(f"  · 复核输出仍不合格，保留 pending_verification 不推进业务修订："
                    f"{detail.get('message') or detail.get('code')}")
                continue
            remember("verify_fix", verifier.id, verify_context, current_raw)
            baseline.apply_verifications(checks, role_id=verifier.id)
            say(f"  · 复核：{verifier.name} 批次 {len(chunk)} 项完成")
        for issue in baseline.issues:
            sync_issue_objection(issue)
        if not verification_protocol_blocked and baseline.stop_reason == "verification_output_blocked":
            baseline.stop_reason = ""
            baseline.budget["output_blocked"] = False
        if planned_verify_calls or verify_repair_calls:
            baseline.record_call_metric(
                "verification", planned=planned_verify_calls,
                actual=max(0, planned_verify_calls - cached_verify_calls) + verify_repair_calls,
                context="pipeline", version=baseline.version, hash=baseline.hash,
                cache_hits=cached_verify_calls, repair_calls=verify_repair_calls)
        from .change_requests import sync_human_inputs
        if (change_root / "change_requests.json").is_file():
            sync_human_inputs(change_root, baseline)
        board.baseline = baseline.to_json()
        checkpoint_baseline()
        return verification_protocol_blocked

    repair_steps = 0
    max_repairs = max(2, max_cycles * 2)
    for cycle in range(1, max_cycles + 1):
        if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
            break
        if budget_out():
            break
        drained = baseline.drain_issue_backlog(limit=2)
        if drained:
            link_new_issues(drained)
            say(f"从候选队列分批转入 {len(drained)} 项问题")
        if review_mode:
            review_current(cycle, full=(review_mode == "full"))
            for _ in range(3):
                if not apply_pending_change_requests(cycle):
                    break
                review_current(cycle, full=False)
            if (review_mode == "scoped" and not baseline.open_issues()
                    and baseline.missing_review_roles()):
                # 局部审查未发现新缺陷，当前版本已进入定稿；同一轮补齐其余角色审查。
                review_current(cycle, full=True)
            review_mode = ""
        else:
            board.stage = "respond"
            events.stage = "respond"
            board.round = cycle
            say(f"第 {cycle} 轮针对未解决或失败复核的问题做局部修复，不重复六角色发散")
            review_candidates(cycle)
            _pending_rows = apply_pending_change_requests(cycle)
            if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                break
            if _pending_rows:
                review_mode = "scoped"
                continue
        if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
            break

        if (not verification_protocol_blocked
                and baseline.stop_reason not in {"verification_output_blocked", "provider_error"}
                and any(row.get("status") == "pending_verification" for row in baseline.issues)):
            if verify_pending_issues(cycle):
                emit_progress({"type": "substage_end", "phase": "discussion",
                               "substage": "respond", "round": cycle})
                break
        gate_now = baseline.evaluate_gate()
        if gate_now["passed"]:
            break
        gate_classes = set((gate_now.get("failure_classes") or {}).values())
        open_issues = baseline.open_issues()
        if not open_issues:
            action = baseline.next_discussion_action(
                cycle=cycle, max_cycles=max_cycles, repair_steps=repair_steps,
                max_repairs=max_repairs, gate=gate_now)
            if action == "gate_repair":
                added = baseline.ensure_structural_issues(round_no=cycle, role_id="system")
                link_new_issues(added)
                added = added + baseline.ensure_gate_repair_issues(gate_now, round_no=cycle)
                link_new_issues(added)
                open_issues = baseline.open_issues()
                if not open_issues:
                    baseline.budget["internal_error"] = {
                        "stage": "gate", "reason": "门禁失败但没有可修复字段问题"}
                    baseline.stop_reason = baseline.stop_reason or "internal_error"
                    break
            elif action == "candidate_review":
                if cycle < max_cycles:
                    review_mode = ""
                    continue
                baseline.budget["limit_reached"] = True
                baseline.stop_reason = baseline.stop_reason or "round_limit"
                break
            elif action == "stop_candidate":
                baseline.budget["candidate_uncertain"] = [
                    c.get("id") for c in baseline.constraint_review_candidates
                    if c.get("status") in {"open", "uncertain"}]
                baseline.stop_reason = baseline.stop_reason or "verification_failed"
                break
            elif action == "review":
                review_mode = "full"
                continue
            elif action in {"stop_budget", "stop_round", "stop_internal",
                            "stop_external", "stop_verification"}:
                if action == "stop_budget":
                    baseline.budget["exhausted"] = True
                    baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
                elif action == "stop_verification":
                    baseline.stop_reason = baseline.stop_reason or "protocol_recovery_failed"
                elif action == "stop_round":
                    baseline.budget["limit_reached"] = True
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                elif action == "stop_internal":
                    baseline.budget["internal_error"] = {
                        "stage": "gate", "checks": [
                            row for row in gate_now.get("failures") or []
                            if row.get("class") == "internal_error"]}
                    baseline.stop_reason = baseline.stop_reason or "internal_error"
                else:
                    baseline.stop_reason = baseline.stop_reason or "external_blocked"
                break
            elif not open_issues:
                review_mode = "full"
                continue
        if gate_now.get("stop") and all(row.get("status") == "blocked"
                                        for row in baseline.issues
                                        if row.get("status") in {"open", "pending_verification", "blocked"}):
            break
        if budget_out():
            break
        repair_steps += 1

        board.stage = "respond"
        events.stage = "respond"
        emit_progress({"type": "substage_start", "phase": "discussion",
                       "substage": "respond", "round": cycle})
        say(f"第 {cycle} 轮协调者自动裁决并修订 {len(open_issues)} 项问题")
        before_progress = baseline.progress_signature()
        baseline.ensure_issue_targets()
        baseline.sync_issue_groups(open_issues)
        active_group_ids = {str(row.get("id")) for row in open_issues}
        active_groups = [g for g in baseline.issue_groups
                         if set(str(i) for i in (g.get("issue_ids") or [])) & active_group_ids
                         and g.get("status") != "resolved"]
        covered_ids = {str(i) for g in active_groups for i in (g.get("issue_ids") or [])}
        full_draft = baseline.task_view_draft()
        focus_req_ids = baseline.focused_requirement_ids(open_issues, active_groups)
        agent_draft = baseline.task_view_draft(focus_requirement_ids=focus_req_ids)
        agent_open = [{
            **baseline.task_view_issue(row, include_closure=False),
        } for row in baseline.issues
            if row.get("status") in {"open", "pending_verification"}]
        issue_targets: dict[str, dict[str, Any]] = {}
        for issue_row in open_issues:
            target_path = baseline.issue_target_path(issue_row)
            issue_targets[str(issue_row.get("id"))] = {
                "target_path": target_path,
                "target_value": baseline.issue_target_value(issue_row),
                "counterexample": issue_row.get("counterexample", ""),
                "fix_attempts": int(issue_row.get("fix_attempts") or 0),
                "must_preserve": baseline.revision_must_preserve(issue_row),
            }
        for agent_row in agent_open:
            extra = issue_targets.get(str(agent_row.get("id")))
            if extra:
                agent_row.update(extra)
        # 同一根因组只给协调者一个代表问题，由一次统一修订覆盖全部报告。
        representative_rows: list[dict[str, Any]] = []
        by_id = {str(row.get("id")): row for row in agent_open}
        for group in active_groups:
            members = [str(i) for i in (group.get("issue_ids") or [])
                       if str(i) in active_group_ids and str(i) in by_id]
            if not members:
                continue
            primary = members[0]
            group["primary_issue_id"] = primary
            row = deepcopy(by_id[primary])
            row.update({
                "group_id": group.get("id"),
                "group_issue_ids": [str(i) for i in (group.get("issue_ids") or [])],
                "group_root_rule": group.get("root_rule", ""),
            })
            representative_rows.append(row)
        for row in agent_open:
            if str(row.get("id")) not in covered_ids:
                representative_rows.append(row)
        agent_open = representative_rows
        compact_groups = [{
            "id": group.get("id"),
            "issue_ids": list(group.get("issue_ids") or []),
            "primary_issue_id": group.get("primary_issue_id"),
            "root_rule": group.get("root_rule", ""),
            "roles": list(group.get("roles") or []),
            "counterexamples": list(group.get("counterexamples") or []),
            "reports": [
                {key: deepcopy(item.get(key)) for key in
                 ("id", "role", "requirement_id", "field", "text", "counterexample")
                 if key in item}
                for item in (group.get("reports") or []) if isinstance(item, dict)
            ],
        } for group in active_groups]
        preloaded: dict[str, dict[str, Any]] = {}
        requested_open: list[dict[str, Any]] = []
        for row in agent_open:
            issue_obj = next((item for item in baseline.issues
                              if str(item.get("id") or "") == str(row.get("id") or "")), None)
            reused = reusable_issue_revision_candidate(baseline, issue_obj) if issue_obj else None
            if reused is not None:
                preloaded[str(row.get("id"))] = reused
            else:
                requested_open.append(row)
        context_issues = requested_open if requested_open else agent_open
        coord_context = deepcopy({
            "task_view": "revision_group", "coordinator_protocol": True,
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
            "requirement_draft": agent_draft,
            "_full_requirement_draft": full_draft,
            "issues": context_issues,
            "acceptance_catalog": baseline.acceptance_catalog(context_issues),
            "issue_groups": compact_groups,
            "issue_targets": issue_targets,
            "constraints": baseline.constraints,
            "policy": POLICY_TEXT,
            "round": cycle,
            "requirement_ids": [row["id"] for row in baseline.requirements],
            "issue_ids": [str(row["id"]) for row in context_issues],
        })
        coord_context["allowed_references"] = allowed_references(
            {**coord_context, "requirement_draft": full_draft})
        emit_progress({"type": "role_start", "phase": "discussion", "substage": "respond",
                       "role": SYNTHESIZER.id, "round": cycle})
        revision_by_issue: dict[str, dict[str, Any]] = {
            str(row.get("issue_id")): row for row in preloaded.values()
            if row.get("issue_id")
        }
        revisions: list[dict[str, Any]] = []
        revision_format_ok = bool(preloaded) and not requested_open
        revision_error = ""
        revision_error_detail: dict[str, Any] = {}
        raw_revision = None
        revision_actual_calls = 0
        revision_retry_calls = 0
        if requested_open:
            pending_rows = list(requested_open)
            current_context = deepcopy(coord_context)
            for attempt in range(2):
                attempt_context = deepcopy(current_context)
                if attempt:
                    if raw_revision is not None:
                        attempt_context["previous_raw_output"] = raw_revision
                    if revision_error_detail:
                        attempt_context["validation_error"] = revision_error_detail
                    accepted = sorted(revision_by_issue)
                    attempt_context["accepted_issue_ids"] = accepted
                    attempt_context["repair_error"] = (
                        "上一次只完成/通过了部分问题：" + ("、".join(accepted) or "无")
                        + "。已保留这些合法候选，不得重复提交；本次只补缺失或格式错误的问题："
                        + "、".join(str(row.get("id")) for row in pending_rows)
                        + "。只修正被拒绝字段或补齐缺失 issue_id，不重新生成已完成项。")
                try:
                    if attempt == 0:
                        raw_revision = replay("revise_draft", SYNTHESIZER.id, attempt_context)
                        if raw_revision is not None:
                            baseline.budget["local_recovery_calls"] = int(
                                baseline.budget.get("local_recovery_calls") or 0) + 1
                        if raw_revision is None:
                            revision_actual_calls += 1
                            raw_revision = agent_call("revise_draft", SYNTHESIZER,
                                                      attempt_context, kind="business")
                    else:
                        revision_actual_calls += 1
                        raw_revision = agent_call(
                            "revise_draft", SYNTHESIZER, attempt_context,
                            kind="format" if revision_error_detail else "business")
                except ContractError as error:
                    revision_error = error.message
                    revision_error_detail = error_payload(
                        error, stage="revise_draft", source_version=baseline.version)
                    warn("revise_draft", SYNTHESIZER, error)
                    raw_revision = None
                    if error.code == "REVISION_PROTOCOL_INVALID":
                        record_internal_protocol_error(
                            error, stage="revise_draft", source_version=baseline.version)
                        break
                    if error.code in non_retryable_cli:
                        baseline.stop_reason = baseline.stop_reason or "provider_error"
                        break
                    if attempt == 1:
                        break
                    continue
                if raw_revision is None:
                    revision_error = revision_error or "未返回结果"
                    continue
                partial = normalize_revision_output_partial(
                    raw_revision, context=attempt_context)
                for revision in partial["revisions"]:
                    rid = str(revision.get("issue_id") or "")
                    if not rid or rid in revision_by_issue:
                        continue
                    revision_by_issue[rid] = revision
                    issue_obj = next((item for item in baseline.issues
                                      if str(item.get("id") or "") == rid), None)
                    if issue_obj is not None:
                        store_issue_revision_candidate(baseline, issue_obj, revision)
                if partial["row_errors"]:
                    revision_error = "；".join(
                        f"{item.get('issue_id') or '?'} {item.get('code')}: {item.get('message')}"
                        for item in partial["row_errors"][:3])
                    revision_error_detail = {"errors": deepcopy(partial["row_errors"]),
                                             "field_path": partial["row_errors"][0].get("field_path")}
                    warn("revise_draft", SYNTHESIZER, ContractError(
                        str(partial["row_errors"][0].get("code") or "INVALID_FIELD"),
                        str(partial["row_errors"][0].get("message") or "部分修订格式不合格")))
                else:
                    revision_error = ""
                    revision_error_detail = {}
                missing_ids = [str(row.get("id")) for row in agent_open
                               if str(row.get("id")) not in revision_by_issue]
                if not missing_ids:
                    remember("revise_draft", SYNTHESIZER.id, attempt_context, raw_revision)
                    break
                if partial["revisions"]:
                    # 合法候选按问题落盘，恢复时可在来源版本与字段仍适用时复用。
                    checkpoint_baseline()
                pending_rows = [row for row in agent_open
                                if str(row.get("id")) in missing_ids]
                next_context = deepcopy(coord_context)
                next_context["issues"] = pending_rows
                next_context["issue_ids"] = missing_ids
                next_context["issue_targets"] = {
                    key: value for key, value in (coord_context.get("issue_targets") or {}).items()
                    if key in missing_ids}
                next_context["acceptance_catalog"] = baseline.acceptance_catalog(pending_rows)
                next_context["allowed_references"] = allowed_references(
                    {**next_context, "requirement_draft": full_draft})
                current_context = next_context
            revisions = [revision_by_issue[str(row.get("id"))]
                         for row in agent_open
                         if str(row.get("id")) in revision_by_issue]
            revision_format_ok = bool(revisions)
        emit_progress({"type": "role_done", "phase": "discussion", "substage": "respond",
                       "role": SYNTHESIZER.id, "round": cycle})
        if not revision_format_ok:
            # 格式失败只做局部重试；仍失败时保留原版本并停止，不重新发动一轮全角色审查。
            say("协调者修订输出仍不合格，保留当前基线版本并停止推进")
            if baseline.stop_reason != "internal_error":
                baseline.budget["format_failure"] = revision_error_detail or {
                    "message": revision_error}
            board.baseline = baseline.to_json()
            checkpoint_baseline()
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "respond", "round": cycle})
            baseline.budget["stalled"] = True
            baseline.stop_reason = baseline.stop_reason or "patch_rejected"
            break
        version_before_cycle = baseline.version
        applied = baseline.apply_revisions(revisions, round_no=cycle)
        discard_issue_revision_candidates(
            baseline, [str(row.get("issue_id")) for row in revisions if row.get("issue_id")])
        if applied["rejected"]:
            baseline.budget.setdefault("revision_rejections", []).append({
                "round": cycle, "attempt": 1, "rejected": deepcopy(applied["rejected"]),
            })
            baseline.budget.setdefault("retry_log", []).append({
                "what": "patch", "why": [row.get("reason") for row in applied["rejected"]],
                "reused": ["review_results", "baseline_requirements",
                           "unrejected_decisions"],
            })
        # applied=0 且存在 rejected 时，把具体拒绝原因交回协调者做有限局部重试；
        # 不重新发散、不重复六角色审查，也不因单个枚举/字段错误结束整轮。
        for local_attempt in range(2, 4):
            if applied["applied"] or not applied["rejected"] or budget_out():
                break
            feedback = [{
                "issue_id": row.get("issue_id"), "code": row.get("code"),
                "field": row.get("field"), "path": row.get("path"),
                "reason": row.get("reason"), "allowed": row.get("allowed"),
                "baseline_version": row.get("baseline_version"),
                "current_version": baseline.version,
                **({"diff": row["diff"]} if row.get("code") == "ACCEPTANCE_COVERAGE_LOST" and row.get("diff") else {}),
            } for row in applied["rejected"]]
            rejected_ids = {str(row.get("issue_id") or "") for row in applied["rejected"]}
            retry_issues = [row for row in agent_open
                            if str(row.get("id") or "") in rejected_ids] or agent_open
            retry_context = deepcopy(coord_context)
            retry_context["issues"] = deepcopy(retry_issues)
            retry_context["issue_ids"] = [str(row.get("id") or "") for row in retry_issues]
            retry_context["issue_targets"] = {
                key: value for key, value in (coord_context.get("issue_targets") or {}).items()
                if key in set(retry_context["issue_ids"])}
            retry_context["acceptance_catalog"] = baseline.acceptance_catalog(retry_issues)
            retry_context["allowed_references"] = allowed_references(
                {**retry_context, "requirement_draft": full_draft})
            retry_context["rejection_feedback"] = feedback
            retry_context["repair_error"] = (
                "上次修订被业务校验拒绝（仍未应用）："
                + "；".join(f"{item['issue_id']} {item['reason']}" for item in feedback[:4])
                + "。请只修正被拒绝项的字段、动作或取值，保持其他有效内容；"
                  "如验收异议与现有验收和引用修订不符，可提交 refute 供独立复核；无需改写已覆盖的条目。"
                  "不得改写硬约束、删除原有验收，也不要改动未涉及的需求。")
            emit_progress({"type": "role_start", "phase": "discussion", "substage": "respond",
                           "role": SYNTHESIZER.id, "round": cycle})
            raw_retry = None
            reject_format = ""
            revision_retry_calls += 1
            try:
                raw_retry = agent_call("revise_draft", SYNTHESIZER, retry_context,
                                       kind="business")
            except ContractError as error:
                reject_format = error.message
                warn("revise_draft", SYNTHESIZER, error)
                if error.code == "REVISION_PROTOCOL_INVALID":
                    record_internal_protocol_error(
                        error, stage="revise_draft", source_version=baseline.version)
                    break
            baseline.budget["local_recovery_calls"] = int(
                baseline.budget.get("local_recovery_calls") or 0) + 1
            if raw_retry is None:
                break
            try:
                retry_partial = normalize_revision_output_partial(
                    raw_retry, context=retry_context)
                retry_revisions = retry_partial["revisions"]
                if not retry_partial["missing_issue_ids"] and not retry_partial["row_errors"]:
                    remember("revise_draft", SYNTHESIZER.id, retry_context, raw_retry)
                if not retry_revisions:
                    reject_format = "；".join(
                        f"{item.get('issue_id') or '?'} {item.get('code')}: {item.get('message')}"
                        for item in retry_partial["row_errors"][:3]) or "未返回可用的修订"
                    warn("revise_draft", SYNTHESIZER, ContractError(
                        "INVALID_REVISION", reject_format, "revisions"))
                    break
            except ContractError as error:
                reject_format = error.message
                warn("revise_draft", SYNTHESIZER, error)
                break
            applied = baseline.apply_revisions(retry_revisions, round_no=cycle)
            baseline.budget.setdefault("revision_rejections", []).append({
                "round": cycle, "attempt": local_attempt,
                "applied": list(applied["applied"]),
                "rejected": deepcopy(applied["rejected"]),
                "reason": reject_format,
            })
            baseline.budget.setdefault("retry_log", []).append({
                "what": "patch", "why": [row.get("reason") for row in feedback],
                "reused": ["review_results", "baseline_requirements",
                           "unrejected_decisions"],
                "attempt": local_attempt,
            })
        if requested_open or revision_retry_calls:
            baseline.record_call_metric(
                "revision", planned=1, actual=revision_actual_calls,
                context="pipeline", version=baseline.version, hash=baseline.hash,
                issues=[str(row.get("id")) for row in agent_open],
                retry_calls=revision_retry_calls)
        if revision_retry_calls:
            baseline.record_call_metric(
                "protocol_repair", planned=0, actual=revision_retry_calls,
                context="pipeline", version=baseline.version, hash=baseline.hash)
        if baseline.stop_reason == "internal_error":
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "respond", "round": cycle})
            break
        for issue in baseline.issues:
            sync_issue_objection(issue)
        board.baseline = baseline.to_json()
        checkpoint_baseline()

        # 修订必须由提出者或独立审查者复核；按复核角色分组批量调用，同一批读取同一不可变版本。
        if verify_pending_issues(cycle):
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "respond", "round": cycle})
            break

        changed_after_revision = bool(apply_pending_change_requests(cycle))
        if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
            board.baseline = baseline.to_json()
            checkpoint_baseline()
            break
        after_progress = baseline.progress_signature()
        effective_progress = after_progress != before_progress
        baseline.budget.setdefault("progress_log", []).append({
            "round": cycle,
            "version_before": version_before_cycle,
            "version_after": baseline.version,
            "effective": effective_progress,
            "issues_resolved": sum(1 for row in baseline.issues
                                   if row.get("status") == "resolved"),
            "candidates_concluded": sum(1 for row in baseline.constraint_review_candidates
                                        if row.get("status") in {
                                            "consistent", "compatible", "conflict", "resolved"}),
        })
        baseline.budget["effective_progress"] = effective_progress
        if run_diagnosis(cycle):
            board.baseline = baseline.to_json()
            checkpoint_baseline()
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "respond", "round": cycle})
            break
        board.baseline = baseline.to_json()
        events.emit("host", "baseline_revision_round",
                    f"第 {cycle} 轮：接受并修订 {len(applied['applied'])} 项，"
                    f"拒绝 {len(applied['rejected'])} 项",
                    object_type="baseline", object_id=baseline.baseline_id,
                    version=board.version)
        emit_progress({"type": "substage_end", "phase": "discussion",
                       "substage": "respond", "round": cycle})
        gate_after = baseline.evaluate_gate()
        if gate_after["passed"] and not changed_after_revision:
            break
        if baseline.version != version_before_cycle or changed_after_revision:
            # 中间局部修订按影响范围审查相关角色；仍有未闭合问题时先做局部修复。
            review_mode = "" if baseline.open_issues() else "scoped"
        elif baseline.open_issues():
            review_mode = ""
        else:
            review_mode = "full"
        needs_full_review = not baseline.open_issues()
        if baseline.version == version_before_cycle:
            if (needs_full_review and not baseline.stop_reason
                    and set(gate_after['failure_classes'].values()) == {'review_pending'}
                    and baseline.missing_review_roles()):
                continue
            baseline.budget["stalled"] = True
            if not baseline.stop_reason:
                baseline.stop_reason = ("patch_rejected" if applied.get("rejected")
                                        else "no_progress")
            break
        if after_progress == before_progress and any(
                row.get("diagnosis") for row in baseline.issues if row.get("status") == "open"):
            baseline.budget["stalled"] = True
            if not baseline.stop_reason:
                baseline.stop_reason = "no_progress"
            break
        if cycle >= max_cycles:
            baseline.budget["limit_reached"] = True
            break

    # 末轮合法修订产生的新版本仍需完成当前版本审查；与恢复入口共用同一调度判断。
    if not baseline.stop_reason and not initial_draft_invalid and not budget_out():
        final_cycle = max_cycles
        for _ in range(3):
            changed_final = bool(apply_pending_change_requests(final_cycle))
            if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                break
            gate_now = baseline.evaluate_gate()
            if gate_now["passed"] and not changed_final:
                break
            action = baseline.next_discussion_action(
                cycle=final_cycle, max_cycles=max_cycles,
                repair_steps=repair_steps, max_repairs=max_repairs, gate=gate_now)
            if action == "review":
                if not any(role.id in baseline.missing_review_roles()
                           and not baseline.review_task_exhausted(role.id)
                           for role in DISCUSSION_ROLES):
                    break
                review_current(final_cycle, full=True)
                gate_now = baseline.evaluate_gate()
                if gate_now["passed"]:
                    break
                if baseline.open_issues():
                    baseline.budget["limit_reached"] = True
                    baseline.budget["pending_review_defects"] = [
                        row.get("id") for row in baseline.open_issues()]
                    baseline.stop_reason = baseline.stop_reason or "review_defects_pending"
                    break
                if baseline.missing_review_roles():
                    baseline.stop_reason = baseline.stop_reason or "protocol_recovery_failed"
                break
            if action == "stop_round":
                baseline.budget["limit_reached"] = True
                if baseline.open_issues():
                    baseline.budget["pending_review_defects"] = [
                        row.get("id") for row in baseline.open_issues()]
                    baseline.stop_reason = baseline.stop_reason or "review_defects_pending"
                else:
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                break
            if action == "stop_budget":
                baseline.budget["exhausted"] = True
                baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
                break
            if action == "stop_verification":
                baseline.stop_reason = baseline.stop_reason or "protocol_recovery_failed"
                break
            break

    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "gate", "round": cycle})
    say("门禁检查：核对唯一范围、可判定验收、问题闭合与版本绑定")
    if baseline.stop_reason not in {"human_input_blocked", "awaiting_human_input"}:
        for _ in range(3):
            changed_before_gate = bool(apply_pending_change_requests(cycle))
            if baseline.stop_reason in {"human_input_blocked", "awaiting_human_input"}:
                break
            if changed_before_gate:
                review_current(cycle, full=True)
            if (not verification_protocol_blocked
                    and baseline.stop_reason not in {"verification_output_blocked", "provider_error"}
                    and any(row.get("status") == "pending_verification" for row in baseline.issues)):
                if verify_pending_issues(cycle):
                    baseline.stop_reason = baseline.stop_reason or "verification_output_blocked"
                    break
            if not changed_before_gate:
                break
    if initial_draft_invalid:
        warning_codes = {str(row.get("code") or "") for row in warnings}
        provider_codes = (set(non_retryable_cli) | {
            "CLI_BAD_OUTPUT", "CLI_TURN_FAILED", "CLI_EXIT_FAILED",
            "MODEL_AUTH_FAILED", "MODEL_QUOTA", "PROVIDER_UNAVAILABLE"})
        budget_blocked = any(
            str(row.get("code") or "") == "BUDGET_EXHAUSTED"
            or "预算已耗尽" in str(row.get("message") or "")
            for row in baseline_attempts)
        baseline.stop_reason = (
            "budget_exhausted" if budget_blocked
            else "provider_error" if warning_codes & provider_codes
            else "initial_draft_invalid")
        gate_result = {
            "passed": False, "stop": True,
            "reasons": [f"initial_draft_invalid: {draft_error_message or '需求初稿无效'}"],
            "checks": baseline.evaluate_gate().get("checks", []),
        }
    else:
        attach_discussion_mode(baseline.budget)
        baseline.budget["missing_required_roles"] = deepcopy(missing_required_roles)
        if optional_role_failures:
            baseline.budget["optional_role_failures"] = deepcopy(optional_role_failures)
        if role_failure_history:
            baseline.budget["role_failure_history"] = deepcopy(role_failure_history)
        gate_result = baseline.evaluate_gate()
        if not gate_result["passed"] and not baseline.stop_reason:
            classes = set((gate_result.get("failure_classes") or {}).values())
            if "human_input_blocked" in classes:
                baseline.stop_reason = "human_input_blocked"
            elif "internal_error" in classes:
                baseline.stop_reason = "internal_error"
            elif "budget_exhausted" in classes:
                baseline.budget["exhausted"] = True
                baseline.stop_reason = "budget_exhausted"
            elif "external_blocked" in classes:
                baseline.stop_reason = "external_blocked"
            if missing_required_roles:
                if any(row.get("code") in non_retryable_cli and row.get("code") != "CLI_TIMEOUT"
                       for row in missing_required_roles):
                    baseline.stop_reason = "external_blocked"
                else:
                    baseline.stop_reason = "missing_required_role"
            elif "candidate_pending" in classes or "repair_required" in classes:
                baseline.stop_reason = "verification_failed"
            elif "review_pending" in classes:
                baseline.stop_reason = "protocol_recovery_failed"
            else:
                baseline.stop_reason = "no_progress"
    from .change_requests import change_queue_lock, _sync_human_inputs_locked
    published = False
    with change_queue_lock(change_root):
        _sync_human_inputs_locked(change_root, baseline, save=True)
        if not initial_draft_invalid:
            gate_result = baseline.evaluate_gate()
            if not gate_result["passed"] and not baseline.stop_reason:
                classes = set((gate_result.get("failure_classes") or {}).values())
                if "human_input_blocked" in classes:
                    baseline.stop_reason = "human_input_blocked"
                elif "budget_exhausted" in classes:
                    baseline.budget["exhausted"] = True
                    baseline.stop_reason = "budget_exhausted"
                elif "external_blocked" in classes:
                    baseline.stop_reason = "external_blocked"
                elif "internal_error" in classes:
                    baseline.stop_reason = "internal_error"
        if gate_result["passed"] and not baseline.stop_reason:
            baseline.publish(by="agent_consensus")
            baseline.gate = baseline.evaluate_gate()
            published = True
    if published:
        board.baseline = baseline.to_json()
        events.emit("host", "baseline_published",
                    f"需求基线 {baseline.baseline_id} v{baseline.version} 通过质量门禁并自动发布",
                    object_type="baseline", object_id=baseline.baseline_id, version=board.version)
        say(f"需求基线发布：{baseline.baseline_id} v{baseline.version}")
    else:
        baseline.status = ("awaiting_human"
                           if baseline.stop_reason == "awaiting_human_input" else "stopped")
        if not baseline.stop_reason:
            warning_codes = {str(row.get("code") or "") for row in warnings}
            if warning_codes & {"CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_TIMEOUT",
                                "CLI_BAD_OUTPUT", "CLI_TURN_FAILED", "MODEL_AUTH_FAILED",
                                "MODEL_QUOTA", "PROVIDER_UNAVAILABLE"}:
                baseline.stop_reason = "provider_error"
            elif warning_codes & {"CLI_START_FAILED"}:
                baseline.stop_reason = "environment_blocked"
            elif baseline.budget.get("exhausted"):
                baseline.stop_reason = "budget_exhausted"
            elif any(row.get("last_verification") and row.get("status") == "open"
                     for row in baseline.issues):
                baseline.stop_reason = "verification_failed"
            elif gate_result.get("stop"):
                baseline.stop_reason = "verification_failed"
            else:
                baseline.stop_reason = "no_progress"
        baseline.gate = gate_result
        board.baseline = baseline.to_json()
        events.emit("host", "requirement_gate_stopped",
                    "需求基线停止：" + "；".join(gate_result["reasons"][:3]),
                    object_type="baseline", object_id=baseline.baseline_id, version=board.version)
        say("需求基线未通过门禁，已保存并停止：" + "；".join(gate_result["reasons"][:2]))
    sync_call_stats(baseline.budget)
    reconcile_call_ledger(call_log_paths(target), baseline.budget,
                          index_path=target / "calls_index.json")
    baseline.budget["persisted_active_seconds"] = round(
        baseline.budget_active_seconds(), 3)
    board.baseline = baseline.to_json()
    baseline_json = json.dumps(baseline.to_json(), ensure_ascii=False, indent=2)
    (target / "baseline.json").write_text(baseline_json, encoding="utf-8")
    (target / f"baseline.v{baseline.version}.json").write_text(baseline_json, encoding="utf-8")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "gate", "round": cycle})
    if baseline.status == "published":
        record_discussion("baseline_published",
                          f"需求基线 {baseline.baseline_id} v{baseline.version} 通过门禁并自动发布")
        _ = apply_confirmed_discussion_answers()
    elif baseline.stop_reason == "awaiting_human_input":
        record_discussion("change_preview_waiting",
                          "修改预览已生成，请确认、补充或撤回。")
    else:
        record_discussion("requirement_gate_stopped",
                          "需求基线停止：" + "；".join(gate_result.get("reasons", [])[:3]))

    if baseline.status == "published":
        # 基线发布后范围已冻结：不再生成新的候选方案、立场签署或伪共识取舍。
        board.stage = "proposal"
        events.stage = "proposal"
        board.narrative = {
            "background": f"用户提出「{idea[:60]}」。需求基线 {baseline.baseline_id} "
                          f"v{baseline.version} 已通过质量门禁并自动发布，后续以基线为唯一事实来源。",
            "users": "、".join(baseline.product.get("target_users") or []) or "见需求基线",
            "value": "本版范围已冻结；基线发布后不再生成候选方案或重新开启产品取舍。",
            "tech": "技术约束、外部依赖与验收边界以需求基线及后续规格为准。",
            "ops": "", "metrics": "；".join(
                f"{row['id']} {row.get('name', '')}" for row in baseline.requirements[:5]),
        }
        board.options = []
        board.stances = {}
        board.work_packages = []
        board.not_adopted = []
        board.non_goals = [
            {"item": row.get("item", ""), "reason": row.get("reason", "")}
            for row in (baseline.product.get("non_goals") or []) if row.get("item")
        ]
        board.set_pseudo_check({
            "triggered": False, "raised": [],
            "note": "需求基线发布后不再进行新一轮立场签署或伪共识复核",
        })
        say("需求基线已冻结：跳过旧的候选方案生成与六角色签署")

    # ---------- 收敛与 Proposal ----------
    if baseline.status != "published":
        board.narrative = board.narrative or {
            "background": f"用户提出「{idea[:40]}」。需求基线未通过质量门禁，未进入下一阶段。",
            "users": "见未发布的需求基线草稿",
            "value": "", "tech": "", "ops": "", "metrics": "",
        }
        board.options = board.options or []
        board.work_packages = board.work_packages or []
    board.divergence = divergence_map(board)
    published = baseline.status == "published"
    reason_text = ("需求基线通过发布门禁，自动发布" if published
                   else "；".join(gate_result.get("reasons", [])[:3]) or "需求基线未通过门禁")
    board.set_consensus("consensus" if published else "no_consensus", reason_text)
    try:
        support_value = max((row["ratio"] for row in option_support(board)), default=0.0)
    except Exception:
        support_value = 0.0
    board.set_termination({
        "reason": ("initial_draft_invalid" if initial_draft_invalid
                   else "consensus" if published else "gate_stopped"),
        "label": reason_text,
        "support": support_value,
        "round": cycle,
        "blocking": len(baseline.open_issues()),
        "baseline": gate_result,
    })
    board.stage = "proposal"
    events.emit("host", "consensus_decided",
                f"共识状态：{board.consensus_state()}（{reason_text}）",
                object_type="run", object_id=run_id, version=board.version)
    record_discussion("discussion_completed", "需求基线与讨论已归档")
    save_checkpoint(target, board, events, idea=idea, constraints=board.constraints,
                    answers=answers, options=board.options, max_rounds=max_rounds,
                    threshold=threshold, created_at=created_at, agent_name=agent.name,
                    warnings=warnings, resolutions=resolutions, cache_path=cache_file)

    proposal = render_proposal(board, run_id=run_id, created_at=created_at,
                               agent_name=agent.name)
    proposal_path = target / "proposal.md"
    proposal_path.write_text(proposal, encoding="utf-8")
    (target / "blackboard.json").write_text(
        json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
    (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")

    opinions = key_opinions(board)
    opinion_counts = dict(Counter(row["status"] for row in opinions))
    report = {
        "run_id": run_id,
        "out_dir": str(target),
        "proposal": str(proposal_path),
        "counts": {
            "claims": len(board.claims),
            "assumptions": len(board.assumptions),
            "objections": len(board.objections),
            "blocking": len(board.unresolved_blocking()),
            "options": len(board.options),
            "open_questions": len([row for row in board.open_questions
                                   if not row.get("resolution")]),
            "rounds": cycle,
        },
        "termination": {"reason": board.termination["reason"],
                        "label": board.termination["label"],
                        "support": support_value},
        "support": option_support(board),
        "consensus": board.snapshot()["consensus"],
        "opinions": opinion_counts,
        "warnings": warnings,
        "direct_spec_handoff": False,
        "status": baseline.status,
        "stop_reason": baseline.stop_reason,
        "failure_reason": ("initial_draft_invalid" if initial_draft_invalid else ""),
        "awaiting_human_input": baseline.stop_reason == "awaiting_human_input",
        "waiting_type": ("change_preview" if baseline.stop_reason == "awaiting_human_input" else ""),
        "waiting_message": ("修改预览已生成，请确认、补充或撤回。"
                            if baseline.stop_reason == "awaiting_human_input" else ""),
        "gate": gate_result,
        "baseline": baseline.to_json(),
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": idea, "constraints": board.constraints,
                    "created_at": created_at, "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if on_checkpoint and not handoff_to_spec:
        if gate_result["passed"]:
            on_checkpoint("req_discussion_done", "讨论完成")
        elif confirm_inputs and await_answers and answer_gate:
            on_checkpoint("req_discussion_gate", "需求发布门禁未通过")
    return RunResult(run_id=run_id, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)
