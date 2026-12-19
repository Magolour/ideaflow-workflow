"""成员 3 · 两级定向返修：单模块返修（阶段 2）与集成级返修（阶段 3）。

边界与铁律：
- 返修只改业务源码（`module.file_path`）或装配入口（`assembly.entry_file`），
  **绝不改测试断言、跳过测试或改测试配置**（`allow_test_mutation_in_heal=false`）；
- 每轮返修前后都对 `tests/` 取哈希基线，发现被改动立即失败，不放水凑绿；
- 若确实认为图纸不合理，模型可返回 `{"proposal": {"reason": ...}}` 提议骨架修订，
  由调用方走 `scaffold_contract.revise_scaffold` 把 `revision` 加 1 留痕，而不是删断言。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

from codegen import (SIGNATURE_RULE, CodegenError, parse_reply, sibling_context,
                     validate_module_source)
from scaffold_contract import revise_scaffold
import stage_context
import style_gate

SYSTEM_PROMPT = (
    "你是定向返修执行器，只修当前这一个文件，不重构整个工程。"
    "这是纯文本 JSON 生成任务：禁止调用任何工具、禁止读写文件、禁止执行命令，"
    "不要输出 <tool_calls>、代码围栏或解释。"
    "只输出 JSON 对象。"
    '正常返修输出 {"code":"修复后的完整文件","notes":"一句话说明根因"}；'
    '若你判断是工程骨架契约（测试要求/接口签名/import 关系）本身不合理，'
    '输出 {"proposal":{"reason":"为什么必须改契约","changes":"建议怎么改"}}，不要改代码。'
    "硬性要求："
    "1. 测试文件是冻结基线，禁止修改、删除、跳过或弱化任何断言；"
    "2. 不得为了让测试变绿而改测试导入或测试配置；"
    "3. 只允许 import 标准库与图纸 allowed_imports 里的兄弟模块；"
    "4. 必须保留图纸 exports 里的全部公开函数/类及签名；"
    "5. 输出完整文件，不得用省略号或 TODO 占位；"
    "6. 边界与异常：按规格将非法输入、除零、溢出、非有限值等统一映射为规格声明的异常或错误输出，"
    "不得泄漏未处理 traceback；"
    "7. 模块职责：编排/高层模块必须调用 allowed_imports 声明的上游模块，不得重复实现上游已经提供的解析、计算、格式化等能力；"
    + style_gate.STYLE_RULES_TEXT
)


class RepairError(Exception):
    """返修失败原因：TEST_MUTATION / BAD_TARGET / NO_PROGRESS 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot_tests(workspace: str | Path, scaffold: dict) -> dict[str, str]:
    """冻结测试基线：记录 tests/ 下全部文件的哈希。"""
    root = Path(workspace)
    test_dir = root / str(scaffold["testing"]["test_dir"])
    snapshot: dict[str, str] = {}
    if not test_dir.is_dir():
        return snapshot
    for path in sorted(test_dir.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            snapshot[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return snapshot


def verify_tests_unchanged(workspace: str | Path, scaffold: dict,
                           baseline: dict[str, str]) -> list[str]:
    """对比返修前后的测试基线；返回被改动的文件（空清单代表没放水）。"""
    current = snapshot_tests(workspace, scaffold)
    changed = sorted(
        path for path in set(baseline) | set(current)
        if baseline.get(path) != current.get(path)
    )
    return changed


def parse_failure(text: str) -> dict:
    """把 unittest / acceptance_report 的报错文本抽成结构化失败信息。"""
    content = str(text or "")
    failing = []
    for match in re.finditer(r"^(?:FAIL|ERROR):\s+(\S+)\s*(?:\(([^)]*)\))?", content, re.M):
        item = {"test": match.group(1), "ref": (match.group(2) or "").strip()}
        if item not in failing:
            failing.append(item)
    errors = []
    for match in re.finditer(r"^([A-Za-z_][\w.]*(?:Error|Exception)):\s*(.*)$", content, re.M):
        item = {"type": match.group(1), "message": match.group(2).strip()}
        if item not in errors:
            errors.append(item)
    locations = [{"file": file, "line": int(line)}
                 for file, line in re.findall(r'File "([^"]+)", line (\d+)', content)]
    summary = ""
    for line in reversed(content.splitlines()):
        if re.match(r"^(?:FAILED|OK)\b", line.strip()):
            summary = line.strip()
            break
    return {
        "failing_tests": failing[:10],
        "errors": errors[:10],
        "locations": locations[-5:],
        "summary": summary,
        "excerpt": content[-4000:],
    }


def _failure_brief(failure: dict | str) -> str:
    if isinstance(failure, str):
        return failure[-4000:]
    return json.dumps(failure, ensure_ascii=False, indent=2)


def build_module_repair_prompt(module: dict, scaffold: dict, current_code: str,
                               test_code: str, failure: dict | str, *,
                               round_no: int = 1, workspace: Path | None = None,
                               spec: dict | None = None,
                               profile: dict | None = None,
                               context: dict | None = None) -> tuple[str, str]:
    """单模块定向返修提示：只带本模块契约、当前源码、冻结单测与报错。"""
    context = context or stage_context.build_task_context(
        spec, {"task_id": module.get("task_id"), "write_paths": [module.get("file_path")],
               "requirement_refs": module.get("requirement_ids") or []},
        module, scaffold, profile=profile, workspace=workspace)
    payload = {
        "round": round_no,
        "module": {
            "module_id": module["module_id"],
            "file_path": module["file_path"],
            "import_path": module["import_path"],
            "exports": module["exports"],
            "allowed_imports": module["allowed_imports"],
            "responsibility": module["responsibility"],
        },
        "sibling_modules": sibling_context(scaffold, module, workspace),
        "testing": scaffold.get("testing"),
    }
    for key in ("requirements", "design_decisions", "acceptance", "delivery_contract",
                "app_type", "web_contract", "constraints", "non_goals", "not_adopted",
                "architecture"):
        if context.get(key) not in (None, [], {}, ""):
            payload[key] = context[key]
    user = (
        "返修契约（JSON）：\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        "当前模块源码：\n```python\n"
        f"{current_code}\n```\n\n"
        "冻结的单测（只读，禁止修改）：\n```python\n"
        f"{test_code}\n```\n\n"
        "失败信息：\n"
        f"{_failure_brief(failure)}\n\n"
        "请修复模块源码，使冻结需求、验收与单测通过，不得改变冻结测试或验收预期；只返回 JSON。"
    )
    return SYSTEM_PROMPT + SIGNATURE_RULE, user


def build_integration_repair_prompt(scaffold: dict, entry_source: str,
                                    module_sources: dict[str, str],
                                    failure: dict | str, *, round_no: int = 1,
                                    preferred_target: str | None = None,
                                    spec: dict | None = None,
                                    profile: dict | None = None) -> tuple[str, str]:
    """集成级定向返修提示：可修入口装配或某个兄弟模块，但不许碰测试。"""
    payload = {
        "round": round_no,
        "entry_file": scaffold["assembly"]["entry_file"],
        "must_import_modules": scaffold["assembly"]["must_import_modules"],
        "preferred_target": preferred_target or "",
        "modules": [
            {"module_id": item["module_id"], "file_path": item["file_path"],
             "import_path": item["import_path"],
             "exports": item.get("exports") or [],
             "responsibility": item.get("responsibility") or "",
             "depends_on": item.get("depends_on") or item.get("allowed_imports") or [],
             "allowed_imports": item["allowed_imports"]}
            for item in scaffold.get("modules") or []
        ],
        "targets": {
            "entry": scaffold["assembly"]["entry_file"],
            **{item["module_id"]: item["file_path"] for item in scaffold.get("modules") or []},
        },
    }
    if spec:
        payload["requirements"] = stage_context.resolve_requirements(spec)[0]
        payload["acceptance"] = [row for row in spec.get("acceptance") or []
                                 if isinstance(row, dict)]
        payload["design_decisions"] = [row for row in spec.get("decisions") or []
                                       if isinstance(row, dict)]
        payload["delivery_contract"] = stage_context.delivery_contract(spec, profile)
        payload["app_type"] = spec.get("app_type") or payload["delivery_contract"]["app_type"]
        payload["constraints"] = list(spec.get("constraints") or [])
        payload["non_goals"] = list(spec.get("non_goals") or [])
        payload["not_adopted"] = list(spec.get("not_adopted") or [])
        payload["architecture"] = str(spec.get("architecture") or "")
    modules_text = "\n\n".join(
        f"### {relative}\n```python\n{source}\n```"
        for relative, source in module_sources.items()
    )
    target_rule = (
        f"本轮由失败报告定位到目标 {preferred_target}，target 必须原样返回 {preferred_target}，"
        "不得改修其他文件。"
        if preferred_target else
        "请只修一个目标（入口或某个模块），target 必须来自 targets 白名单；"
        "确需修复多个相互关联文件时可返回 files 数组，所有目标都会先校验再原子写入。"
    )
    user = (
        "集成装配契约（JSON）：\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        "当前入口源码：\n```python\n"
        f"{entry_source}\n```\n\n"
        "当前兄弟模块源码：\n"
        f"{modules_text}\n\n"
        "失败信息：\n"
        f"{_failure_brief(failure)}\n\n"
        f"{target_rule}"
        '输出 JSON：{"target":"entry 或 MOD-xxx","code":"完整文件","notes":"根因"}，'
        '或 {"files":[{"target":"entry 或 MOD-xxx","code":"完整文件"}],"notes":"根因"}。'
        "禁止修改 tests/ 下的任何文件。"
    )
    return SYSTEM_PROMPT, user


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def purge_bytecode(workspace: str | Path) -> int:
    """清掉 __pycache__，避免同秒同字节大小的改写被 Python 旧 pyc 掩盖。"""
    removed = 0
    for path in Path(workspace).rglob("__pycache__"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return removed


def _parse_repair_reply(reply) -> tuple[str, str, str, dict | None]:
    """返回 (target, code, notes, proposal)；proposal 非空表示提议改图纸。"""
    if not isinstance(reply, dict):
        raise RepairError("BAD_REPLY", f"期望 JSON 对象，实际 {type(reply).__name__}")
    proposal = reply.get("proposal")
    if isinstance(proposal, dict):
        return "", "", "", proposal
    target = str(reply.get("target") or "").strip()
    try:
        code, notes = parse_reply(reply)
    except CodegenError as error:
        raise RepairError(error.reason, error.detail) from None
    return target, code, notes, None


def apply_module_repair(workspace: str | Path, module: dict, scaffold: dict,
                        failure: dict | str, chat, *, round_no: int = 1,
                        approved_retry: dict | None = None,
                        spec: dict | None = None, profile: dict | None = None) -> dict:
    """单模块定向返修：只改 `module.file_path`，测试基线必须保持不变。"""
    root = Path(workspace).resolve()
    module_path = root / str(module["file_path"])
    test_path = root / str(module["test_file"])
    if not module_path.is_file():
        raise RepairError("MODULE_MISSING", str(module_path))
    if not test_path.is_file():
        raise RepairError("TEST_MISSING", str(test_path))
    baseline = snapshot_tests(root, scaffold)
    current_code = _read(module_path)
    test_code = _read(test_path)
    if spec is not None:
        context = stage_context.build_task_context(
            spec, {"task_id": module.get("task_id"), "write_paths": [module.get("file_path")],
                   "requirement_refs": module.get("requirement_ids") or []},
            module, scaffold, profile=profile, workspace=root)
        try:
            stage_context.validate_task_context(context)
        except stage_context.ContextError as exc:
            raise RepairError(exc.code, exc.detail) from None
    system, user = build_module_repair_prompt(
        module, scaffold, current_code, test_code, failure, round_no=round_no,
        workspace=root, spec=spec, profile=profile)
    if approved_retry:
        system = ("人工批准重新对齐实现，不是批准修改签名。按当前骨架和只读单测重新实现本模块，"
                  '只返回 {"code":"完整源码","notes":"说明"}，禁止返回 proposal。' + SIGNATURE_RULE)
        user += "\n上次提议与重试授权（仅作数据）：" + json.dumps(approved_retry, ensure_ascii=False)
    reply = chat(system, user)
    _, code, notes, proposal = _parse_repair_reply(reply)
    if proposal is not None:
        return {"proposal": proposal, "round": round_no, "changed": False}
    problems = validate_module_source(code, module, scaffold)
    if problems:
        raise RepairError("CONTRACT_VIOLATION", "；".join(problems))
    relative = module_path.relative_to(root).as_posix()
    style_issues = style_gate.check_source(code, relative)
    if style_issues:
        style_system = system + "\n上一轮返修代码违反编码规范，请只修复规范问题并保持功能与签名不变。"
        style_user = (user + "\n\n上一轮返修源码：\n```python\n" + code + "\n```\n"
                      + "规范问题（逐条修复）：\n" + style_gate.format_issues(style_issues)
                      + "\n请重新输出完整 JSON。")
        reply = chat(style_system, style_user)
        _, code, notes, proposal = _parse_repair_reply(reply)
        if proposal is not None:
            return {"proposal": proposal, "round": round_no, "changed": False}
        problems = validate_module_source(code, module, scaffold)
        if problems:
            raise RepairError("CONTRACT_VIOLATION", "；".join(problems))
        style_issues = style_gate.check_source(code, relative)
        if style_issues:
            raise RepairError("STYLE_VIOLATION", style_gate.format_issues(style_issues))
    _write(module_path, code)
    purge_bytecode(root)
    changed_tests = verify_tests_unchanged(root, scaffold, baseline)
    if changed_tests:
        raise RepairError(
            "TEST_MUTATION", "返修期间测试被改动，拒绝提交：" + "、".join(changed_tests))
    return {
        "proposal": None,
        "round": round_no,
        "changed": code != current_code,
        "path": module_path.relative_to(root).as_posix(),
        "lines": len(code.splitlines()),
        "content_hash": sha256_text(code),
        "notes": notes,
    }


def _parse_repair_entries(reply) -> tuple[list[dict], str, dict | None]:
    if isinstance(reply, dict) and isinstance(reply.get("files"), list):
        entries = []
        for item in reply["files"]:
            if not isinstance(item, dict):
                raise RepairError("BAD_REPLY", "files 数组每项必须是对象")
            target, code, notes, proposal = _parse_repair_reply(item)
            if proposal is not None:
                return [], "", proposal
            entries.append({"target": target, "code": code, "notes": notes})
        if not entries:
            raise RepairError("BAD_REPLY", "files 数组不能为空")
        return entries, str(reply.get("notes") or "").strip(), None
    target, code, notes, proposal = _parse_repair_reply(reply)
    if proposal is not None:
        return [], "", proposal
    return [{"target": target, "code": code, "notes": notes}], notes, None


def apply_integration_repair(workspace: str | Path, scaffold: dict, failure: dict | str,
                             chat, *, round_no: int = 1,
                             preferred_target: str | None = None,
                             spec: dict | None = None,
                             profile: dict | None = None) -> dict:
    """集成级定向返修：只允许改入口或业务模块，测试基线不变；多文件先全量校验再原子落盘。"""
    root = Path(workspace).resolve()
    baseline = snapshot_tests(root, scaffold)
    entry_file = str(scaffold["assembly"]["entry_file"])
    entry_path = root / entry_file
    if not entry_path.is_file():
        raise RepairError("ENTRY_MISSING", str(entry_path))
    targets: dict[str, str] = {"entry": entry_file}
    module_by_id: dict[str, dict] = {}
    module_sources: dict[str, str] = {}
    for module in scaffold.get("modules") or []:
        targets[module["module_id"]] = module["file_path"]
        module_by_id[module["module_id"]] = module
        module_sources[module["file_path"]] = _read(root / str(module["file_path"]))
    if preferred_target is not None and preferred_target not in targets:
        raise RepairError("BAD_TARGET", f"指定返修目标不在白名单内：{preferred_target!r}")
    if spec is not None:
        for module in scaffold.get("modules") or []:
            context = stage_context.build_task_context(
                spec, {"task_id": module.get("task_id"),
                       "write_paths": [module.get("file_path")],
                       "requirement_refs": module.get("requirement_ids") or []},
                module, scaffold, profile=profile, workspace=root)
            try:
                stage_context.validate_task_context(context)
            except stage_context.ContextError as exc:
                raise RepairError(exc.code, exc.detail) from None
    system, user = build_integration_repair_prompt(
        scaffold, _read(entry_path), module_sources, failure, round_no=round_no,
        preferred_target=preferred_target, spec=spec, profile=profile)

    def validate_entries(entries: list[dict]) -> tuple[list[dict], list]:
        resolved = []
        style_issues = []
        for entry in entries:
            target = str(entry.get("target") or "")
            code = str(entry.get("code") or "")
            if target not in targets:
                raise RepairError("BAD_TARGET", f"返修目标不在允许清单内：{target!r}")
            if preferred_target is not None and target != preferred_target:
                raise RepairError(
                    "BAD_TARGET", f"本轮定位到 {preferred_target}，模型却改了 {target}")
            relative = targets[target]
            if relative not in {entry_file, *[item["file_path"] for item in module_by_id.values()]}:
                raise RepairError("BAD_TARGET", f"返修目标越界：{relative}")
            if target == "entry":
                from assembly import check_entry_calls

                problems = check_entry_calls(code, scaffold)
                if problems:
                    raise RepairError("SHELL_ENTRY", "；".join(problems))
            else:
                problems = validate_module_source(code, module_by_id[target], scaffold)
                if problems:
                    raise RepairError("CONTRACT_VIOLATION", "；".join(problems))
            issues = style_gate.check_source(code, relative)
            if issues:
                style_issues.extend({**row, "file": relative} for row in issues)
            resolved.append({"target": target, "path": relative, "code": code,
                             "notes": entry.get("notes") or ""})
        return resolved, style_issues

    reply = chat(system, user)
    entries, notes, proposal = _parse_repair_entries(reply)
    if proposal is not None:
        return {"proposal": proposal, "round": round_no, "changed": False}
    resolved, style_issues = validate_entries(entries)
    if style_issues:
        style_system = system + "\n上一轮返修代码违反编码规范，请只修复规范问题并保持功能与签名不变。"
        style_user = (user + "\n\n上一轮返修源码：\n```python\n"
                      + resolved[0]["code"] + "\n```\n"
                      + "规范问题（逐条修复）：\n" + style_gate.format_issues(style_issues)
                      + "\n请重新输出完整 JSON。")
        reply = chat(style_system, style_user)
        entries, notes, proposal = _parse_repair_entries(reply)
        if proposal is not None:
            return {"proposal": proposal, "round": round_no, "changed": False}
        resolved, style_issues = validate_entries(entries)
        if style_issues:
            raise RepairError("STYLE_VIOLATION", style_gate.format_issues(style_issues))

    originals = {item["path"]: _read(root / item["path"]) for item in resolved}
    try:
        for item in resolved:
            _write(root / item["path"], item["code"])
        purge_bytecode(root)
        changed_tests = verify_tests_unchanged(root, scaffold, baseline)
        if changed_tests:
            raise RepairError(
                "TEST_MUTATION", "返修期间测试被改动，拒绝提交：" + "、".join(changed_tests))
    except Exception:
        for relative, text in originals.items():
            _write(root / relative, text)
        purge_bytecode(root)
        raise
    first = resolved[0]
    result = {
        "proposal": None,
        "round": round_no,
        "changed": True,
        "target": first["target"],
        "path": first["path"],
        "lines": len(first["code"].splitlines()),
        "content_hash": sha256_text(first["code"]),
        "notes": notes,
    }
    if len(resolved) > 1:
        result["files"] = [
            {"target": item["target"], "path": item["path"],
             "lines": len(item["code"].splitlines()),
             "content_hash": sha256_text(item["code"])}
            for item in resolved
        ]
    return result


def propose_revision(scaffold: dict, proposal: dict) -> dict:
    """把模型提议的骨架修订落成 revision + 1 的新契约（不改测试）。"""
    reason = str((proposal or {}).get("reason") or "").strip()
    if not reason:
        raise RepairError("BAD_PROPOSAL", "骨架修订提议缺少 reason")
    detail = str((proposal or {}).get("changes") or "").strip()
    if detail:
        reason = f"{reason}（建议：{detail}）"
    return revise_scaffold(scaffold, reason)


def write_scaffold(workspace: str | Path, scaffold: dict) -> Path:
    """把修订后的骨架写回工程目录。"""
    from scaffold_contract import require_valid, write_json

    require_valid(scaffold, "scaffold-contract.schema.json", "骨架契约")
    return write_json(Path(workspace) / "scaffold_contract.json", scaffold)
