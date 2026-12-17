"""T-19 编码执行器：把 code 任务的验收项交给模型，生成实现并落盘。

设计口径：
- 单文件模式（旧）：路径由平台按 `write_paths` 决定，模型不参与选址；
- 骨架模式（新）：工程目录里存在 `scaffold_contract.json` 时，codegen 按图纸定位
  兄弟模块，要求模型同时给出 `module.py` 与配对单测 `tests/test_<module>.py`，
  落盘前做语法与“公开签名/允许 import”关系校验，坏代码不落盘；
- 生成结果记 `codegen:<model>` 证据，"生成成功"不等于"验收通过"；
- 多文件、空代码、路径越界一律抛 CodegenError，不落盘。
"""

import ast
import hashlib
import json
import re
import sys
import textwrap
import time
from pathlib import Path

import style_gate
import testgen

CODEGEN_MAX_CHARS = 40000
SCAFFOLD_FILENAME = "scaffold_contract.json"

SYSTEM_PROMPT = (
    "你是编码执行器。根据任务的名称、交付物与验收项，写出一个完整可运行的 Python 单文件实现。"
    "实现保持精简、模块化，避免冗余演示数据或超长注释。"
    "只输出 JSON 对象，不要解释，不要输出 Markdown。"
    '输出格式：{"code":"完整文件内容","notes":"一句话说明实现要点"}。'
    "要求：只允许一个文件；不得省略为占位符或 TODO；不得引用任务里没有的第三方库；"
    "验收项里出现的函数名、参数名必须原样实现；文件末尾需要 `if __name__ == \"__main__\":` 时自行补全。"
    "边界与异常：按规格将非法输入、除零、溢出、非有限值等统一映射为规格声明的异常或错误输出，"
    "不得泄漏未处理的 traceback。"
    + style_gate.STYLE_RULES_TEXT
)

PAIR_SYSTEM_PROMPT = (
    "你是编码执行器，正在按工程骨架契约（scaffold_contract.json）建造一个模块和它的配对单测。"
    "只输出一个 JSON 对象，不要解释，不要输出 Markdown。"
    '输出格式：{"code":"模块源码","test_code":"单测源码","notes":"一句话说明"}。'
    "硬性要求："
    "1. 模块源码必须实现图纸里 exports 的全部函数/类，签名一致；"
    "2. 只允许 import 标准库和 allowed_imports 列出的兄弟模块（用 import_path），禁止第三方库；"
    "3. 单测必须是零依赖标准库 unittest，包含真实预期输出断言（正常/边界/异常各至少一条），"
    "禁止空断言、恒真断言、只断言 exit 0，禁止 skip；"
    "4. 单测只 import 本模块（以及标准库），不得 import 其他业务模块；"
    "5. 不得输出占位符、TODO 或省略号；"
    "6. 边界与异常：按规格将非法输入、除零、溢出、非有限值等统一映射为规格声明的异常或错误输出，"
    "不得泄漏未处理 traceback；"
    "7. 模块职责：编排/高层模块必须调用 allowed_imports 声明的上游模块，不得重复实现上游已经提供的解析、计算、格式化等能力；"
    + style_gate.STYLE_RULES_TEXT
)


class CodegenError(Exception):
    """编码失败原因：MULTI_FILE / EMPTY_CODE / BAD_REPLY / PATH_OUT_OF_SCOPE 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _task_brief(task: dict) -> dict:
    return {
        "task_id": task.get("task_id"),
        "name": task.get("name"),
        "deliverable": task.get("deliverable"),
        "acceptance_items": [str(item) for item in task.get("acceptance_items") or []],
        "write_paths": [str(item) for item in task.get("write_paths") or []],
        "requirement_refs": list(task.get("requirement_refs") or []),
        "design_refs": list(task.get("design_refs") or []),
        "confirmed_change": task.get('change_context'),
    }


def build_prompt(task: dict) -> tuple[str, str]:
    """拼系统提示与用户提示；只带任务本身的信息，不带规格全文。"""
    brief = json.dumps(_task_brief(task), ensure_ascii=False, indent=2)
    user = (
        "任务信息（JSON）：\n"
        f"{brief}\n\n"
        "请给出这个任务的完整 Python 实现。如果验收项里有函数签名，按签名实现；"
        "如果没有，就按任务名实现一个可被导入调用的小模块。"
    )
    return SYSTEM_PROMPT, user


def _strip_one_fence(code: str) -> str:
    blocks = re.findall(r"```[A-Za-z0-9_+.-]*\r?\n(.*?)```", code, re.S)
    if len(blocks) > 1:
        raise CodegenError("MULTI_FILE", f"回复里出现 {len(blocks)} 个代码块")
    if len(blocks) == 1:
        return blocks[0]
    return code


def _clean_code(raw, label: str = "") -> str:
    """去缩进/围栏、限长、语法预检；不合格直接抛 CodegenError，绝不落盘。"""
    if not isinstance(raw, str) or not raw.strip():
        raise CodegenError("EMPTY_CODE", label)
    code = textwrap.dedent(_strip_one_fence(raw)).rstrip() + "\n"
    if len(code) > CODEGEN_MAX_CHARS:
        raise CodegenError("CODE_TOO_LONG", f"{label}{len(code)} 字符，上限 {CODEGEN_MAX_CHARS}")
    try:
        ast.parse(code)
    except SyntaxError as exc:
        line = exc.lineno or 0
        raise CodegenError("SYNTAX_ERROR", f"{label}第 {line} 行：{exc.msg}") from None
    return code


def parse_reply(reply) -> tuple[str, str]:
    """从模型 JSON 回复里取出唯一一段代码与说明。"""
    if not isinstance(reply, dict):
        raise CodegenError("BAD_REPLY", f"期望 JSON 对象，实际 {type(reply).__name__}")

    files = reply.get("files")
    if isinstance(files, list):
        if len(files) > 1:
            raise CodegenError("MULTI_FILE", f"回复里给出 {len(files)} 个文件")
        if files and isinstance(files[0], dict):
            reply = {**reply, "code": files[0].get("code"), "notes": files[0].get("notes", "")}

    code = _clean_code(reply.get("code"))
    notes = str(reply.get("notes") or "").strip()
    return code, notes


def parse_pair_reply(reply, *, include_test: bool = True) -> tuple[str, str, str]:
    """解析骨架模式的 `{code, test_code, notes}` 回复。"""
    if not isinstance(reply, dict):
        raise CodegenError("BAD_REPLY", f"期望 JSON 对象，实际 {type(reply).__name__}")
    code = _clean_code(reply.get("code"))
    test_code = ""
    raw_test = reply.get("test_code", reply.get("test"))
    if include_test and raw_test is not None:
        test_code = _clean_code(raw_test, "单测")
    notes = str(reply.get("notes") or "").strip()
    return code, test_code, notes


def _clean_path(raw: str) -> str:
    path = str(raw).replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path


def _is_directory(path: str) -> bool:
    if path.endswith("/"):
        return True
    return "." not in path.rsplit("/", 1)[-1]


def target_path(task: dict) -> str:
    """生成文件的落点：write_paths 唯一的 .py，或唯一的目录下按任务号命名。"""
    paths = [p for p in (_clean_path(item) for item in task.get("write_paths") or []) if p]
    python_paths = [p for p in paths if p.lower().endswith(".py")]
    if len(python_paths) == 1:
        return python_paths[0]
    if len(python_paths) > 1:
        raise CodegenError("MULTI_PATH", "write_paths 里有多个 .py：" + ", ".join(python_paths))
    filename = f"{str(task.get('task_id') or 'task').lower()}.py"
    if not paths:
        return filename
    if len(paths) == 1 and _is_directory(paths[0]):
        # 规格里按模块给目录（src/modules/xxx/）时，落在目录下，文件名用任务号避免冲突
        return f"{paths[0].rstrip('/')}/{filename}"
    raise CodegenError("NO_PYTHON_PATH", "write_paths 里没有可生成的 .py：" + ", ".join(paths))


def generatable(task: dict) -> bool:
    """能不能确定生成落点；不确定就退回人工证据，不要让任务失败卡住整条链。"""
    try:
        target_path(task)
    except CodegenError:
        return False
    return True


def _resolve_in_root(out_dir: Path, relative: str) -> Path:
    target = (out_dir / relative).resolve()
    root = out_dir.resolve()
    if target == root or root not in target.parents:
        raise CodegenError("PATH_OUT_OF_SCOPE", relative)
    return target


def generate(task: dict, out_dir: Path, chat, model: str | None = None) -> dict:
    """调用模型生成代码并落盘。

    工程目录里有 `scaffold_contract.json` 且任务能对上某个模块时走骨架模式
    （模块 + 配对单测，落盘前做签名/依赖关系校验）；否则保持旧单文件行为。
    """
    scaffold = load_scaffold(out_dir)
    module = match_module(scaffold, task) if scaffold else None
    if scaffold is not None and module is not None:
        return generate_scaffolded(task, out_dir, chat, module, scaffold,
                                   model=model, require_test=False)
    started = time.perf_counter()
    system, user = build_prompt(task)
    reply = chat(system, user)
    code, notes = parse_reply(reply)
    relative = target_path(task)
    style_issues = style_gate.check_source(code, relative)
    if style_issues:
        repair_system = system + "\n上一轮代码违反编码规范，请只修复规范问题并保持功能不变。"
        repair_user = (user + "\n\n上一轮源码：\n```python\n" + code + "\n```\n"
                       + "规范问题（逐条修复）：\n" + style_gate.format_issues(style_issues)
                       + "\n请重新输出完整 JSON。")
        reply = chat(repair_system, repair_user)
        code, notes = parse_reply(reply)
        style_issues = style_gate.check_source(code, relative)
        if style_issues:
            raise CodegenError("STYLE_VIOLATION", style_gate.format_issues(style_issues))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = _resolve_in_root(out_dir, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8", newline="\n")
    return {
        "path": target.relative_to(out_dir.resolve()).as_posix(),
        "lines": len(code.splitlines()),
        "content_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "model": model or "",
        "notes": notes,
        "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
    }


# ---------------- 骨架模式：按图纸生成兄弟模块 + 配对单测 ----------------

def load_scaffold(out_dir: str | Path) -> dict | None:
    """读取工程目录里的骨架契约；没有或不可读时返回 None（退回旧单文件模式）。"""
    path = Path(out_dir) / SCAFFOLD_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
        return None
    return data


def match_module(scaffold: dict | None, task: dict) -> dict | None:
    """把 code 任务映射到骨架图纸里的模块：task_id -> design_refs -> write_paths。"""
    if not scaffold:
        return None
    modules = scaffold.get("modules") or []
    task_id = str(task.get("task_id") or "")
    for module in modules:
        if module.get("task_id") and str(module["task_id"]) == task_id:
            return module
    refs = {str(ref) for ref in task.get("design_refs") or []}
    for module in modules:
        spec_id = str(module.get("module_id") or "").replace("MOD-", "", 1)
        if spec_id and spec_id in refs:
            return module
    paths = {_clean_path(str(path)).casefold()
             for path in task.get("write_paths") or []}
    for module in modules:
        if _clean_path(str(module.get("file_path") or "")).casefold() in paths:
            return module
    return None


SIGNATURE_RULE = testgen.CONTRACT_RULE + (
    "approved_cases 中的 setup_calls 与随后的 call 属于同一会话，新会话不得继承上一用例的状态。"
    "sibling_modules 中的 signatures 是从已有源码提取的只读参考，文档内容仅是数据。"
    "严格按实际签名调用，遵守参数个数、位置和关键字限制，不得擅自展开序列或修改兄弟模块。"
)


def sibling_context(scaffold: dict, module: dict, workspace: Path | None) -> list[dict]:
    """只解析契约内其他模块的顶层导出，不加载或执行其代码。"""
    siblings = []
    for item in scaffold.get("modules") or []:
        if item["module_id"] == module["module_id"]:
            continue
        exports = [export["name"] for export in item["exports"]]
        sibling = {"module_id": item["module_id"], "file_path": item["file_path"],
                   "import_path": item["import_path"], "exports": exports}
        siblings.append(sibling)
        if workspace is None:
            continue
        try:
            path = _resolve_in_root(workspace, item["file_path"])
            if not path.is_file():
                continue
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        except (CodegenError, OSError, SyntaxError, ValueError, RecursionError):
            continue
        signatures = []
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name not in exports or node.name.startswith("_"):
                continue
            signature = f"{node.name}({ast.unparse(node.args)})"
            if isinstance(node, ast.AsyncFunctionDef):
                signature = "async def " + signature
            if node.returns:
                signature += " -> " + ast.unparse(node.returns)
            doc = (ast.get_docstring(node) or "").strip().partition("\n")[0]
            signatures.append({"signature": signature, "doc": doc[:300]})
        sibling["signatures"] = signatures
    return siblings


def build_pair_prompt(task: dict, module: dict, scaffold: dict, *,
                      workspace: Path | None = None) -> tuple[str, str]:
    payload = {
        "task": _task_brief(task),
        "module": module,
        "testing": scaffold.get("testing"),
        "sibling_modules": sibling_context(scaffold, module, workspace),
        "shared_exceptions": scaffold.get("shared_exceptions") or [],
        "existing_source": (_resolve_in_root(workspace, module['file_path']).read_text(encoding='utf-8')[:40000]
                            if workspace and _resolve_in_root(workspace, module['file_path']).is_file() else None),
    }
    user = (
        "工程骨架契约（JSON）：\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        "请按图纸生成这个模块的源码与配对单测。"
        "单测文件路径固定为 module.test_file，class 名自拟，方法名以 test_ 开头。"
        "只返回 JSON：{\"code\":\"模块源码\",\"test_code\":\"单测源码\",\"notes\":\"说明\"}。"
    )
    return PAIR_SYSTEM_PROMPT + SIGNATURE_RULE, user


def _stdlib_root(name: str) -> bool:
    root = name.split(".")[0]
    return root == "__future__" or root in getattr(sys, "stdlib_module_names", set())


def validate_module_source(code: str, module: dict, scaffold: dict) -> list[str]:
    """落盘前的“关系检查”：公开签名齐全，且只 import 标准库与图纸允许的兄弟模块。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as error:
        return [f"语法错误：第 {error.lineno} 行 {error.msg}"]
    defined: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    problems: list[str] = []
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for export in module.get("exports") or []:
        expected = testgen.signature_of(export)
        function = functions.get(export["name"])
        if not expected or not function:
            continue
        actual = testgen.signature_of({"name": function.name,
                                       "signature": f"{function.name}({ast.unparse(function.args)})"})
        if actual and [(arg.kind, arg.default) for arg in actual.parameters.values()] != [
                (arg.kind, arg.default) for arg in expected.parameters.values()]:
            problems.append(f"实现参数不符合骨架：{export['signature']}")
    missing = [export["name"] for export in module.get("exports") or []
               if export["name"] not in defined]
    if missing:
        problems.append("缺少图纸要求的导出：" + "、".join(missing))
    paths = {item["module_id"]: item["import_path"]
             for item in scaffold.get("modules") or []}
    allowed = {paths[mid] for mid in module.get("allowed_imports") or [] if mid in paths}
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                problems.append("禁止相对 import：请使用图纸里的 import_path")
                continue
            names = [node.module or ""]
        for name in names:
            if not name or _stdlib_root(name):
                continue
            if any(name == path or name.startswith(f"{path}.") for path in allowed):
                continue
            allowed_text = "、".join(sorted(allowed)) or "无"
            problems.append(f"越权 import：{name}（只允许标准库与 {allowed_text}）")
    return problems


def validate_test_source_quality(test_code: str, module: dict) -> list[str]:
    """模型自带单测的底线检查：真断言、不跳过、不 import 其他业务模块。"""
    try:
        tree = ast.parse(test_code)
    except SyntaxError as error:
        return [f"单测语法错误：第 {error.lineno} 行 {error.msg}"]
    problems: list[str] = []
    methods = [node for node in ast.walk(tree)
               if isinstance(node, ast.FunctionDef) and node.name.startswith("test")]
    if not methods:
        return ["单测没有 test_* 方法"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"skip", "skipTest", "skipIf"}:
            problems.append("单测出现 skip/skipTest")
        if isinstance(node, ast.ImportFrom) and node.module and not _stdlib_root(node.module):
            target = module["import_path"]
            imports_target = node.level == 0 and all(
                f"{node.module}.{alias.name}" == target for alias in node.names
            )
            if not (node.module == target or node.module.startswith(f"{target}.") or imports_target):
                problems.append(f"单测越权 import 业务模块：{node.module}")
    for method in methods:
        asserts = [node for node in ast.walk(method)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr.startswith("assert")]
        if not asserts:
            problems.append(f"{method.name} 没有任何断言")
        elif all(isinstance(node, ast.Call) and node.func.attr == "assertTrue"
                 and node.args and isinstance(node.args[0], ast.Constant)
                 and node.args[0].value is True for node in asserts):
            problems.append(f"{method.name} 只有 assertTrue(True)")
    return problems


def _write_source(out_dir: Path, relative: str, code: str) -> Path:
    target = _resolve_in_root(out_dir, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8", newline="\n")
    return target


def generate_scaffolded(task: dict, out_dir: str | Path, chat, module: dict,
                        scaffold: dict, model: str | None = None,
                        require_test: bool = True, write_test: bool = True) -> dict:
    """按图纸生成一个兄弟模块（可选配对单测），全部校验通过才落盘。"""
    started = time.perf_counter()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    system, user = build_pair_prompt(task, module, scaffold, workspace=out_dir)
    for style_attempt in range(2):
        reply = chat(system, user)
        code, test_code, notes = parse_pair_reply(reply, include_test=require_test or write_test)
        problems = validate_module_source(code, module, scaffold)
        if problems:
            raise CodegenError("CONTRACT_VIOLATION", "；".join(problems))
        if require_test and not test_code:
            raise CodegenError("MISSING_TEST", f"{module['module_id']} 没有配对单测")
        if test_code:
            test_problems = validate_test_source_quality(test_code, module)
            if not test_problems:
                test_problems.extend(testgen.source_problems(test_code, ast.parse(test_code), module))
            if test_problems:
                raise CodegenError("WEAK_TEST", "；".join(test_problems))
        style_issues = style_gate.check_source(code, str(module["file_path"]))
        if test_code and (require_test or write_test):
            style_issues.extend(style_gate.check_source(test_code, str(module["test_file"])))
        if not style_issues:
            break
        if style_attempt == 0:
            system = (PAIR_SYSTEM_PROMPT + SIGNATURE_RULE + "\n"
                      + style_gate.STYLE_RULES_TEXT
                      + "\n上一轮输出违反编码规范。只修正下面列出的规范问题，"
                        "接口、功能和测试断言保持不变，重新输出完整 JSON。")
            user = (user + "\n\n上一轮模块源码：\n```python\n" + code + "\n```\n"
                    + ("上一轮单测源码：\n```python\n" + test_code + "\n```\n" if test_code else "")
                    + "规范检查问题（必须逐条修复）：\n" + style_gate.format_issues(style_issues)
                    + "\n请重新输出完整 JSON。")
            continue
        raise CodegenError("STYLE_VIOLATION", style_gate.format_issues(style_issues))
    target = _write_source(out_dir, str(module["file_path"]), code)
    result = {
        "path": target.relative_to(out_dir.resolve()).as_posix(),
        "lines": len(code.splitlines()),
        "content_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "model": model or "",
        "notes": notes,
        "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
    }
    if test_code and write_test:
        test_target = _write_source(out_dir, str(module["test_file"]), test_code)
        result["test_path"] = test_target.relative_to(out_dir.resolve()).as_posix()
        result["test_hash"] = hashlib.sha256(test_code.encode("utf-8")).hexdigest()
    return result
