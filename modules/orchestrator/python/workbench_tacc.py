"""Connect approved workbench runs to the project builder and immutable gate attempts."""
import ast
import json
from pathlib import Path
import re
import shlex
import shutil
import tempfile

import assembly
import codegen
import project_adapters
import repair as module_repair
import scaffold_contract
import stage_context
import tacc_repair
import testgen
import web_project
from model_failure import permanent as provider_permanent
from build_project import ROOT, POLICY_PATH
from t_acc_pipeline import control_root


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


_CLI_PROFILE_RULES = testgen.CONTRACT_RULE + (
    '有状态用例可提供 setup_calls（本模块导出调用的字符串数组，按顺序执行且必须成功），'
    '例如先用 setup_calls=["<导出函数>(<前置输入>)"] 建立状态，再断言后续调用结果；新会话不写前置。'
    'cli.steps、cli.render 与 cli.exceptions 合计须直接调用全部模块的每个导出。'
    'cli.exceptions 数组项用 {exception,module,function} 调用错误处理导出，传入异常对象，'
    '返回 (stderr,退出码) 或字符串（exit_code 默认 1）；静态映射用 {exception,stderr,exit_code}。'
    'health_check.expected_stdout_contains 必须为字符串（string），不能是数组，'
    'health_check.expected_exit_codes 必须为整数数组。'
    'execution.command 每项必须是字符串；验收显式要求空字符串参数时用 "" 保留空语义，'
    '纯空白输入用 "   "，无参数时省略该参数，不得把空字符串改写成空白或省略。'
    'oracle_ref 必须是引用对应 ACC-xx 的非空字符串，如 spec.json#ACC-01。'
    '每个 (export, category) 至少一条独立 unit_test，模块内 name 唯一，'
    '不得跨类别复用名称或用同一测试覆盖同一 ACC 的多个场景；'
    'acceptance_contract 明确标记不适用的类别按依据豁免，不得编造行为。'
)
# Backwards-compatible name used by existing CLI wiring/tests.
_PROFILE_RULES = _CLI_PROFILE_RULES

_COMMON_PROFILE_PROTOCOL = (
    "只输出单个合法 JSON 对象，不要 Markdown 或解释。"
    "项目入口、启动方式、允许依赖与交付约束来自输入中的 delivery_contract/scaffold_modules，"
    "不得自行改写或引入未允许的依赖。"
    "验收单一真相源：只能使用输入中的 acceptance_contract；任何用例/检查的输入与预期"
    "必须映射对应 ACC 的 input/expected/preconditions/errors/state_changes，"
    "不得静默改写输入形式、输出值、错误语义或状态变化，也不能只看编号相同就替换业务断言。"
    "normal/boundary/error 按验收性质适用：默认三类都需覆盖；若 acceptance_contract 的"
    "required_categories/category_applicability/waived_categories/category_reasons 标明某类不适用，"
    "则只覆盖适用类别，且不得用重复用例或编造需求未规定的产品行为来凑覆盖。"
    "用例必须绑定可追溯的 oracle_ref 与 source_ref；不要复用同一测试/断言冒充多个类别。"
    "同一模块的 unit_tests 中，相同的 setup_calls + call 只能对应唯一的 expect/raises 预期；"
    "不得对同一调用写出不同预期；不同验收若指向同一调用，必须使用不同入参或 setup_calls 区分状态，"
    "或只保留一个用例；expect 必须写导出函数 output_contract 的完整返回结构，不得只写字段子集。"
)

_CLI_PROFILE_SYSTEM_PROMPT = (
    "为已确认规格生成纯标准库 Python CLI 产品画像。"
    "顶层含 app_name,app_type:cli,summary,health_check(mode:cli_smoke,command 数组"
    "必须严格以 [\"python\", <delivery_contract.entry>] 开头且不加 -B 等解释器选项,"
    "expected_exit_codes,expected_stdout_contains,timeout_seconds),"
    "usage_examples:[{argv,stdout,exit_code}],user_journeys:[{journey_id:UJ-01,title,steps,"
    "expected_outcome}],dependencies。"
    "cli.arguments 为 [{name,count:1}]，missing_args 含 stderr/exit_code，"
    "cli.steps 为 [{module:模块ID,function,args:[参数名],var:结果变量名}]，"
    "cli.render 含 module,function,arg,to:stdout。"
    "modules 按规格模块ID索引，每项含 unit_tests 数组，字段 category,name,export,"
    "call(Python 调用表达式),expect 或 raises,acc(验收ID数组)。"
    "external_cases 数组含 acc(单个ID),category,test_ref(cli:唯一名),"
    "execution.command(必须严格以 [\"python\", <delivery_contract.entry>] 开头，"
    "不得加 -B 且不得调用 eval/ 等外部脚本),expected(stdout 或 stderr 含换行、exit_code),"
    "oracle_ref。"
    + _COMMON_PROFILE_PROTOCOL
    + _CLI_PROFILE_RULES
)

_WEB_PROFILE_RULES = testgen.CONTRACT_RULE + (
    'Web HTTP 检查使用 method/path/json 与 expect_status/expect_json_contains/'
    'expect_list_contains；page 检查使用 path 与 must_contain/must_not_contain；'
    'browser 检查使用 path、fill/click、expect_text/expect_selector，'
    'fill/click/wait_for/expect_selector 的 selector 必须是 HTML 中可实现的 CSS 选择器'
    '（如 #id、.class、button[type=submit]），禁止直接写按钮或字段的中文文案；'
    '预期值必须来自冻结验收的 input/expected。'
    '每个 check 必须声明 id、type（http/page/browser）、acceptance_ids 与 category；'
    '每条 ACC 的适用类别（默认 normal/boundary/error）至少一条 check，'
    '至少一条 browser 检查。'
    'Python 模块的 unit_tests 覆盖每个导出的适用类别，字段 category,name,export,call,'
    'expect 或 raises,acc；有状态用例可用 setup_calls。'
    '每个模块的每个导出都必须覆盖该模块适用的全部类别（normal/boundary/error）；'
    'error 用例必须按规格接口 errors 构造非法输入并断言 raises 或错误返回；'
    '若某导出某类别确无验收依据，必须在模块项写 waivers:[{export,category,reason}]，'
    '不得省略或只写备注，否则视为覆盖缺口。'
)

_WEB_PROFILE_SYSTEM_PROMPT = (
    "为已确认的服务型 Web 规格生成纯标准库 Python HTTP 后端 + HTML/CSS/JS 前端的画像。"
    "顶层 app_type 必须为 \"web\"，含 app_name、summary、dependencies、user_journeys、"
    "health_check（mode:http_get，url 为 http://127.0.0.1/health，expected_exit_codes:[0]）。"
    "web 对象必须包含：start_command（使用冻结交付契约声明的入口，若 entry 为 HTTP(S) 地址，"
    "则使用输入中 entry_file 指定的 Python 脚本，访问地址不得作为脚本路径）、"
    "host、port、url（如 http://127.0.0.1:{port}）、ready_pattern（如 READY (?P<url>http://\\\\S+)）、"
    "ready_timeout、health_path（如 /health）、health_expect（{\"status\":200,\"json\":{\"ok\":true}}）、"
    "max_log_lines、backend（{\"module\":规格模块ID, \"function\":\"handle_request\"}，"
    "对应 Python 模块导出必须实现 handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]），"
    "以及 checks 数组；页面控件、路由与响应布局由已审查需求和设计决定，"
    "不得预设表单/列表等业务形态。"
    "modules 按规格模块ID索引，Python 模块每项含 unit_tests 数组。"
    + _COMMON_PROFILE_PROTOCOL
    + _WEB_PROFILE_RULES
)

_STATIC_WEB_PROFILE_RULES = (
    '静态 Web 只使用 page 与 browser 检查，必须声明 id、acceptance_ids、category；'
    '每条 ACC 的适用类别（默认 normal/boundary/error）至少一条检查，至少一条 browser 检查，'
    '以 file:// 验证离线交互；page 使用 path 与 must_contain/must_not_contain；'
    'browser 使用 path、fill/click、expect_text/expect_selector；'
    'fill/click/wait_for/expect_selector 的 selector 必须是 HTML 中可实现的 CSS 选择器'
    '（如 #inc、#count、button#reset），禁止直接写“点击加一”“清零”这类中文按钮文案；'
    'page/browser 的 must_contain、expect_text、fill.value 只能逐字使用该 ACC 验收原文里出现的业务值或短语，'
    '禁止自造界面元素名称、占位文案或验收没有的文本；'
    '不得要求 backend、handle_request、start_command、http 检查或健康检查服务；'
    'modules 可留空对象（静态页面没有 Python 导出单测）；'
    '禁止网络请求与外部资源依赖，预期值必须来自冻结验收。'
)

_STATIC_WEB_PROFILE_SYSTEM_PROMPT = (
    "为已确认的静态 Web 规格生成产品画像。"
    "顶层 app_type 必须为 \"web\"，含 app_name、summary、dependencies、user_journeys。"
    "web 对象必须包含冻结契约声明的 delivery/entry 与 checks 数组；"
    "静态 Web 无必需后端，不得要求 backend、handle_request、start_command 或健康检查服务。"
    + _COMMON_PROFILE_PROTOCOL
    + _STATIC_WEB_PROFILE_RULES
)


def _acceptance_contract(spec):
    rows = []
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict):
            continue
        item = {key: row.get(key) for key in (
            "id", "requirement_id", "criterion", "input", "expected", "source_acceptance_id",
            "preconditions", "errors", "state_changes", "origin",
            "required_categories", "categories", "category_applicability",
            "category_reasons", "waived_categories", "not_applicable_categories",
            "category_waivers") if row.get(key) not in (None, "")}
        rows.append(item)
    return rows


def _paired_profile(spec):
    # Only reuse a paired profile for an exact spec match (IDs alone are not unique).
    for path in (ROOT / "cases/specs").glob("*.spec.json"):
        paired = path.with_name(path.name.removesuffix(".spec.json") + ".app.json")
        if paired.is_file() and read(path) == spec:
            return read(paired)
    return None


def _normalize_entry_command(command, entry_file):
    """把常见解释器等价写法（python -B / python3 / py -3 / ./main.py）规范成 [python, entry_file, ...]。"""
    if not isinstance(command, list) or len(command) < 2:
        return command
    head = str(command[0]).strip().lower()
    if head not in {"python", "python3", "py"}:
        return command
    idx = 1
    while idx < len(command) and str(command[idx]).strip() in {"-B", "-u", "-3"}:
        idx += 1
    if idx >= len(command):
        return command
    script = str(command[idx]).replace("\\", "/").strip()
    while script.startswith("./"):
        script = script[2:]
    if script != entry_file:
        return command
    return ["python", entry_file, *command[idx + 1:]]


# 执行侧能力开关：stdin_session 已由 tacc/runner.py 实现；若被移除，必须在调用画像模型前阻断。
STDIN_SESSION_SUPPORTED = True
STDIN_STEP_ASSERTIONS = {
    "stdout_contains", "stderr_contains", "stdout_equals", "stderr_equals",
    "stdout_nonempty", "stderr_nonempty",
}
STDIN_STEP_KEYS = {"input", "timeout_seconds", *STDIN_STEP_ASSERTIONS}
_CLI_STDIN_SESSION_RULES = (
    '若规格声明了 stdin_session（交互式连续会话），外部用例 execution 必须使用 '
    'mode:"stdin_session"、command 以 ["python", <entry>] 开头的启动 argv、'
    'stdin_steps:[{input,stdout_contains/stderr_contains,...}]、state_scope:"process"、eof:true；'
    '不得把连续会话拆成多条独立 argv 命令。'
)


def _stdin_session_block(spec):
    block = spec.get("stdin_session")
    if isinstance(block, dict):
        return block
    contract = spec.get("delivery_contract")
    if isinstance(contract, dict) and str(contract.get("interaction") or "").strip().lower() in {
            "stdin_session", "interactive", "repl"}:
        return {}
    return None


def requires_stdin_session(spec) -> bool:
    if _stdin_session_block(spec) is not None:
        return True
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict):
            continue
        execution = row.get("execution")
        if isinstance(execution, dict) and str(execution.get("mode") or "") == "stdin_session":
            return True
        if isinstance(row.get("stdin_session"), dict):
            return True
    return False


def _stdin_steps_problem(steps) -> str:
    if not isinstance(steps, list) or not steps:
        return "stdin_session 缺少非空 stdin_steps"
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            return f"stdin_steps[{index}] 必须是对象"
        unknown = sorted(set(step) - STDIN_STEP_KEYS)
        if unknown:
            return f"stdin_steps[{index}] 含不支持的字段：{', '.join(unknown)}"
        raw_input = step.get("input")
        if isinstance(raw_input, list):
            if not raw_input or not all(isinstance(item, str) for item in raw_input):
                return f"stdin_steps[{index}].input 必须是非空字符串或字符串数组"
        elif not isinstance(raw_input, str):
            return f"stdin_steps[{index}].input 必须是字符串或字符串数组"
        if not (set(step) & STDIN_STEP_ASSERTIONS):
            return f"stdin_steps[{index}] 缺少逐步输出断言"
    return ""


def _session_case(item: dict, default_start, default_eof, default_scope,
                  entry_file: str) -> dict:
    acc = str(item.get("acc") or item.get("acceptance_id") or item.get("id") or "")
    if not acc:
        raise ValueError("stdin_session 用例缺少 acc")
    start = item.get("start_argv") or item.get("command") or default_start or ["python", entry_file]
    if not isinstance(start, list) or not start or not all(isinstance(part, str) for part in start):
        raise ValueError(f"stdin_session 用例 {acc} 的启动 argv 必须是非空字符串数组")
    start = _normalize_entry_command(list(start), entry_file)
    steps = item.get("steps") or item.get("stdin_steps")
    problem = _stdin_steps_problem(steps)
    if problem:
        raise ValueError(f"stdin_session 用例 {acc} 不合法：{problem}")
    category = str(item.get("category") or "normal")
    if category not in {"normal", "boundary", "error"}:
        raise ValueError(f"stdin_session 用例 {acc} 的 category 非法：{category!r}")
    return {
        "acc": acc,
        "category": category,
        "test_ref": str(item.get("test_ref") or f"cli-session:{acc}"),
        "oracle_ref": str(item.get("oracle_ref") or f"spec.json#{acc}"),
        "source_ref": str(item.get("source_ref") or f"spec.json#{acc}"),
        "execution": {
            "mode": "stdin_session",
            "command": start,
            "stdin_steps": steps,
            "eof": bool(item.get("eof", default_eof)),
            "state_scope": str(item.get("state_scope") or default_scope or "process"),
        },
        "expected": dict(item.get("expected") or {"exit_code": 0}),
    }


def stdin_session_cases(spec: dict, entry_file: str) -> list[dict]:
    """把规格声明的 stdin_session（启动 argv、stdin 步骤、状态作用域、EOF/退出）转成外部用例。"""
    block = spec.get("stdin_session") if isinstance(spec.get("stdin_session"), dict) else {}
    default_start = block.get("start_argv") or block.get("command")
    default_eof = bool(block.get("eof", True))
    default_scope = str(block.get("state_scope") or "process")
    rows: list[dict] = []
    covered: set[str] = set()
    for item in block.get("cases") or []:
        if not isinstance(item, dict):
            raise ValueError("stdin_session.cases 每项必须是对象")
        row = _session_case(item, default_start, default_eof, default_scope, entry_file)
        rows.append(row)
        covered.add(row["acc"])
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict):
            continue
        session = row.get("stdin_session")
        if not isinstance(session, dict):
            continue
        acc = str(row.get("id") or "")
        if acc in covered:
            continue
        merged = {**session, "acc": acc,
                  "category": session.get("category") or row.get("category") or "normal"}
        rows.append(_session_case(merged, default_start, default_eof, default_scope, entry_file))
        covered.add(acc)
    return rows


def require_execution_capability(spec: dict) -> None:
    """在调用画像模型前检查执行能力与规格字段；缺失立即阻断，避免空耗模型调用。"""
    if not requires_stdin_session(spec):
        return
    if not STDIN_SESSION_SUPPORTED:
        raise ValueError("执行器缺少 stdin_session 能力，已在调用画像模型前阻断")
    block = spec.get("stdin_session")
    row_sessions = [row for row in spec.get("acceptance") or []
                    if isinstance(row, dict) and isinstance(row.get("stdin_session"), dict)]
    if not isinstance(block, dict) and not row_sessions:
        raise ValueError(
            "规格声明了 stdin_session，但缺少结构化 stdin_session 字段"
            "（start_argv / steps / cases / eof / state_scope），已在调用画像模型前阻断")
    block = block if isinstance(block, dict) else {}
    if not block.get("cases") and not row_sessions:
        raise ValueError("stdin_session 规格缺少 cases（stdin 步骤与断言），已在调用画像模型前阻断")
    items = list(block.get("cases") or []) + [row["stdin_session"] for row in row_sessions]
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("stdin_session.cases 每项必须是对象，已在调用画像模型前阻断")
        problem = _stdin_steps_problem(item.get("steps") or item.get("stdin_steps"))
        if problem:
            raise ValueError(f"stdin_session 规格不合法：{problem}，已在调用画像模型前阻断")


def _execution_mode(case: dict) -> str:
    execution = case.get("execution") if isinstance(case, dict) else None
    if not isinstance(execution, dict):
        return "argv"
    mode = str(execution.get("mode") or "").strip()
    if mode:
        return mode
    return "stdin_session" if execution.get("stdin_steps") else "argv"


def _normalize_profile_commands(profile, entry_file):
    if not isinstance(profile, dict):
        return profile
    hc = profile.get("health_check")
    if isinstance(hc, dict):
        if isinstance(hc.get("command"), list):
            hc["command"] = _normalize_entry_command(hc["command"], entry_file)
        contains = hc.get("expected_stdout_contains")
        if isinstance(contains, list) and len(contains) == 1 and isinstance(contains[0], str):
            hc["expected_stdout_contains"] = contains[0]
    for case in profile.get("external_cases") or []:
        execution = case.get("execution") if isinstance(case, dict) else None
        if isinstance(execution, dict) and isinstance(execution.get("command"), list):
            execution["command"] = _normalize_entry_command(execution["command"], entry_file)
    return profile


def _acceptance_expected_checks(expected: str) -> dict:
    text = str(expected or "")
    checks = {}
    if re.search(r"(?:^|[，,；;。\s])(?:stdout|标准输出)\s*为空|无\s*stdout", text, re.I):
        checks["stdout_absent"] = True
    quoted = re.search(
        r"(?:stdout|标准输出|输出)\s*(?:为|打印|含|包含|[:：])?\s*[`'\"「『“]([^`'\"」』”]+)[`'\"」』”]",
        text, re.I)
    match = re.search(r"(?:stdout|标准输出)\s*(输出|打印|为|含|包含)?\s*[:：]?\s*[`'\"]?"
                      r"([^\s，。；;`'\"（）()]+)", text, re.I)
    if not match:
        match = re.search(r"(?<![a-z])输出\s*[:：]?\s*[`'\"]?([^\s，。；;`'\"（）()]+)", text, re.I)
    if quoted:
        prefix_text = text[max(0, quoted.start() - 14):quoted.start()].lower()
        if "stderr" in prefix_text or "标准错误" in prefix_text:
            quoted = None
    if quoted:
        full = quoted.group(1).strip()
        before = text[quoted.start():quoted.end()]
        checks["stdout"] = {"token": full, "contains": bool(re.search(r"含|包含", before))}
    elif match:
        token = match.group(2).strip() if match.lastindex and match.lastindex >= 2 else match.group(1).strip()
        mode = match.group(1) if match.lastindex and match.lastindex >= 2 else ""
        if match.re is not None and re.match(r"^[+-]?\d|[`'\"]|^[A-Za-z]", token):
            checks["stdout"] = {"token": token, "contains": mode in {"含", "包含"}}
    if "stdout" not in checks:
        leading = re.match(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:$|[，,；;。])", text)
        if leading:
            checks["stdout"] = {"token": leading.group(1), "contains": False}
    stderr_token = re.search(
        r"(?:stderr|标准错误)\s*(?:输出|打印)?\s*含\s*[『「“\"']([^』」”\"']+)[』」”\"']",
        text, re.I)
    if re.search(r"stderr|标准错误", text, re.I):
        if re.search(r"stderr\s*为空|标准错误\s*为空|无\s*stderr", text, re.I):
            checks["stderr_absent"] = True
        elif stderr_token:
            checks["stderr"] = {"token": stderr_token.group(1).strip()}
        elif re.search(r"错误|报错|提示|文案|异常", text):
            checks["stderr_present"] = True
    elif ("stderr_absent" not in checks and "stderr" not in checks
          and not checks.get("stderr_present")
          and re.search(r"错误|报错|异常|失败|非法|拒绝", text, re.I)):
        checks["stderr_present"] = True
    exit_code = re.search(r"退出码\s*[:：]?\s*(\d+)", text)
    if exit_code:
        checks["exit_code"] = int(exit_code.group(1))
    elif re.search(r"退出码\s*非零|非零退出码|退出码\s*非\s*0", text):
        checks["exit_code_nonzero"] = True
    return checks


def _acceptance_input_argv(text: str) -> list[str] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    candidates = re.findall(r"`([^`]+)`", raw) or [raw]
    for candidate in candidates:
        prefix = re.match(r"^(?:终端执行|命令行执行|执行|输入|运行|调用)\s*[:：]?\s*", candidate)
        had_action = bool(prefix)
        cleaned = (candidate[prefix.end():] if prefix else candidate).strip()
        # 只剥离全角括号或紧跟中文说明的半角括号，保留表达式里的函数调用括号。
        cleaned = re.split(r"（|\(\s*(?=[\u4e00-\u9fff])", cleaned)[0].strip()
        if not cleaned:
            continue
        try:
            tokens = shlex.split(cleaned, posix=False)
        except ValueError:
            tokens = cleaned.split()
        tokens = [token[1:-1] if len(token) >= 2 and token[0] == token[-1]
                  and token[0] in {"'", '"'} else token for token in tokens]
        if not tokens:
            continue
        head = tokens[0].lower()
        if head in {"python", "python3", "py", "python.exe"} and len(tokens) >= 2:
            index = 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            if index < len(tokens):
                return tokens[index + 1:]
            return []
        if had_action:
            return tokens[1:] if len(tokens) > 1 else []
        if re.search(r"[\u4e00-\u9fff]", cleaned):
            continue
        if len(tokens) == 1:
            return [tokens[0]]
        first = tokens[0]
        if first.lower().endswith((".py", ".exe")) or "/" in first or "\\" in first or "." in first:
            return tokens[1:]
        return [cleaned]
    return None


def _command_arguments(command: list[str], entry_file: str) -> list[str] | None:
    if not isinstance(command, list):
        return None
    parts = [str(item) for item in (command or [])]
    if not parts:
        return None
    if Path(parts[0]).name.lower() in {"python", "python3", "python.exe", "py"}:
        index = 1
        while index < len(parts) and parts[index].startswith("-"):
            index += 1
        if index >= len(parts):
            return None
        return parts[index + 1:]
    target = str(entry_file).replace("\\", "/").lstrip("./")
    if parts[0].replace("\\", "/").lstrip("./") == target:
        return parts[1:]
    return parts[1:]


def _acc_ids(value) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return []


def validate_acceptance_execution_mapping(spec: dict, profile: dict, entry_file: str) -> None:
    """验收契约只能被执行映射，不能被产品画像改写输入或预期。"""
    acceptance = [row for row in (spec.get("acceptance") or []) if isinstance(row, dict)]
    if not acceptance:
        return
    external = [row for row in (profile.get("external_cases") or []) if isinstance(row, dict)]
    session_accs: set[str] = set()
    for case in external:
        if _execution_mode(case) != "stdin_session":
            continue
        session_accs.update(_acc_ids(case.get("acc")))
        execution = case.get("execution") or {}
        if not isinstance(execution, dict) or not isinstance(execution.get("command"), list) \
                or not execution["command"]:
            raise ValueError(f"stdin_session 用例缺少启动 argv：{case.get('acc')}")
        problem = _stdin_steps_problem(execution.get("stdin_steps"))
        if problem:
            raise ValueError(f"stdin_session 用例 {case.get('acc')} 不合法：{problem}")
        if _command_arguments(execution["command"], entry_file) is None:
            raise ValueError(
                f"stdin_session 用例 {case.get('acc')} 的启动 argv 无法解析：{execution['command']}")
    covered: set[str] = set()
    for row in external:
        covered.update(_acc_ids(row.get("acc")))
    for module in (profile.get("modules") or {}).values() if isinstance(profile.get("modules"), dict) else []:
        for unit in module.get("unit_tests") or []:
            if isinstance(unit, dict):
                covered.update(_acc_ids(unit.get("acc")))
    for row in acceptance:
        acc_id = str(row.get("id") or "")
        if acc_id and acc_id not in covered:
            raise ValueError(f"验收 {acc_id} 缺少执行映射（external_cases/unit_tests 均未覆盖）")
        if acc_id in session_accs:
            # stdin_session 的输入是会话步骤而非单条 argv，不走 argv 等价校验
            continue
        input_text = str(row.get("input") or "").strip()
        expected_text = str(row.get("expected") or "").strip()
        if not input_text and not expected_text:
            continue  # 旧版规格没有结构化输入/预期，保留既有外部用例
        required_argv = _acceptance_input_argv(input_text) if input_text else None
        if input_text and required_argv is None:
            raise ValueError(f"验收 {acc_id} 的输入无法转换为结构化执行映射：{input_text[:80]}")
        checks = _acceptance_expected_checks(expected_text) if expected_text else {}
        if expected_text and not checks:
            raise ValueError(f"验收 {acc_id} 的预期无法转换为结构化断言：{expected_text[:80]}")
        matched = [case for case in external if acc_id in _acc_ids(case.get("acc"))]
        if input_text and not matched:
            raise ValueError(f"验收 {acc_id} 有输入契约但没有外部执行用例映射")
        for case in matched:
            command = ((case.get("execution") or {}).get("command") or [])
            argv = _command_arguments(command, entry_file)
            if required_argv is not None and argv is None:
                raise ValueError(f"验收 {acc_id} 的执行命令无法解析为参数数组：{command}")
            if required_argv is not None and argv != required_argv:
                raise ValueError(
                    f"验收 {acc_id} 的执行映射改变了输入：契约要求 {required_argv}，"
                    f"画像给出 {argv}（命令 {command}）")
            expected = case.get("expected") or {}
            if "stdout" in checks:
                token = checks["stdout"]["token"]
                actual = str(expected.get("stdout") or "")
                contains_value = str(expected.get("stdout_contains") or "")
                if checks["stdout"]["contains"]:
                    ok = token in actual or token in contains_value
                else:
                    ok = (actual.strip() == token or contains_value == token)
                if not ok:
                    raise ValueError(
                        f"验收 {acc_id} 的执行预期与冻结契约不一致：契约要求 stdout {token!r}，"
                        f"画像给出 stdout={actual!r} / stdout_contains={contains_value!r}")
            if checks.get("stdout_absent") and str(expected.get("stdout") or "").strip():
                raise ValueError(f"验收 {acc_id} 要求 stdout 为空，但执行映射给出了 stdout 断言")
            if checks.get("stderr"):
                token = checks["stderr"]["token"]
                actual_err = str(expected.get("stderr") or "")
                contains_err = str(expected.get("stderr_contains") or "")
                if token not in actual_err and token not in contains_err:
                    raise ValueError(
                        f"验收 {acc_id} 的执行预期与冻结契约不一致：契约要求 stderr 含 "
                        f"{token!r}，画像给出 stderr={actual_err!r} / stderr_contains={contains_err!r}")
            if checks.get("stderr_present") and not (
                    str(expected.get("stderr") or "").strip()
                    or str(expected.get("stderr_contains") or "").strip()
                    or expected.get("stderr_nonempty") is True):
                raise ValueError(f"验收 {acc_id} 要求 stderr 错误输出，但执行映射未断言 stderr")
            if checks.get("stderr_absent") and (
                    str(expected.get("stderr") or "").strip()
                    or str(expected.get("stderr_contains") or "").strip()
                    or expected.get("stderr_nonempty") is True):
                raise ValueError(f"验收 {acc_id} 要求 stderr 为空，但执行映射给出了 stderr 断言")
            if "exit_code" in checks and expected.get("exit_code") != checks["exit_code"]:
                raise ValueError(
                    f"验收 {acc_id} 退出码与冻结契约不一致：契约要求 {checks['exit_code']}，"
                    f"画像给出 {expected.get('exit_code')!r}")
            if checks.get("exit_code_nonzero") and not (
                    expected.get("exit_code_nonzero") is True
                    or (isinstance(expected.get("exit_code"), int)
                        and expected["exit_code"] != 0)):
                raise ValueError(f"验收 {acc_id} 要求非零退出码，但执行映射给出 0")
    _validate_profile_unit_tests(acceptance, profile)


def _literal_tokens(node) -> list[str]:
    tokens: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant):
            value = child.value
            if isinstance(value, str):
                tokens.append(value.strip())
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                tokens.append(str(value))
    return tokens


_WEB_ACTION_INPUT_RE = re.compile(
    r"(?:\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/|/api/|页面|首页|浏览器|点击|切换)",
    re.IGNORECASE,
)


def _is_web_profile(profile: dict, capability: str = "") -> bool:
    if capability in {"web_service", "static_web"}:
        return True
    if not isinstance(profile, dict):
        return False
    return str(profile.get("app_type") or "").strip().lower() in {"web", "web_service", "static_web"} or isinstance(
        profile.get("web"), dict
    )


def _validate_profile_unit_tests(
    acceptance: list[dict], profile: dict, *, capability: str = ""
) -> None:
    """画像模块单测保留 ACC 编号时，输入与预期也必须来自同一冻结验收。"""
    by_id = {str(row.get("id")): row for row in acceptance if row.get("id")}
    modules = profile.get("modules") if isinstance(profile.get("modules"), dict) else {}
    is_web = _is_web_profile(profile, capability)
    for module in modules.values():
        if not isinstance(module, dict):
            continue
        for case in module.get("unit_tests") or []:
            if not isinstance(case, dict):
                continue
            acc_ids = _acc_ids(case.get("acc"))
            if not acc_ids:
                continue
            row = by_id.get(acc_ids[0])
            if not row:
                continue
            category = str(case.get("category") or "")
            if category and category not in testgen.acceptance_categories(row):
                raise ValueError(
                    f"验收 {acc_ids[0]} 的 {category} 类别不适用或缺少依据，"
                    "不能强行编造该类别行为")
            input_text = str(row.get("input") or "").strip()
            expected_text = str(row.get("expected") or "").strip()
            call = str(case.get("call") or "").strip()
            # Web 项目的冻结验收输入/预期描述的是 HTTP/浏览器端到端操作（由 web.checks 强校验），
            # 底层 Python 模块单测处于函数抽象层，不强行用 HTTP/页面自然语言 token 匹配函数入参或返回值。
            skip_cross_layer_input = is_web or bool(_WEB_ACTION_INPUT_RE.search(input_text))
            if input_text and call and not skip_cross_layer_input:
                try:
                    tokens = [tok for tok in _literal_tokens(ast.parse(call, mode="eval").body) if tok]
                except SyntaxError:
                    tokens = []
                haystack = f"{input_text} {expected_text}"
                def token_present(token: str) -> bool:
                    if re.fullmatch(r"[A-Za-z0-9_.+-]+", token):
                        return bool(re.search(
                            rf"(?<![A-Za-z0-9_.+-]){re.escape(token)}(?![A-Za-z0-9_.+-])",
                            haystack))
                    return token in haystack
                if tokens and not any(token_present(tok) for tok in tokens):
                    raise ValueError(
                        f"验收 {acc_ids[0]} 的单测输入与冻结契约不一致：契约输入 {input_text[:80]!r}，"
                        f"画像调用 {call[:80]!r}")
            if expected_text and "expect" in case and not is_web:
                rendered = str(case.get("expect")).strip()

                def value_present(text: str) -> bool:
                    if not text:
                        return False
                    if re.fullmatch(r"[A-Za-z0-9_.+-]+", text):
                        return bool(re.search(
                            rf"(?<![A-Za-z0-9_.+-]){re.escape(text)}(?![A-Za-z0-9_.+-])",
                            expected_text))
                    prefix = r"(?<![A-Za-z0-9_.+-])" if re.match(r"[A-Za-z0-9_.+-]", text[0]) else ""
                    suffix = r"(?![A-Za-z0-9_.+-])" if re.match(r"[A-Za-z0-9_.+-]", text[-1]) else ""
                    return bool(re.search(prefix + re.escape(text) + suffix, expected_text))

                def structured_leaves(value) -> list[str]:
                    leaves: list[str] = []
                    if isinstance(value, dict):
                        for item in value.values():
                            if isinstance(item, dict):
                                leaves.extend(structured_leaves(item))
                            elif isinstance(item, list):
                                leaves.extend(structured_leaves(item))
                            elif isinstance(item, str) and item.strip():
                                leaves.append(item.strip())
                    elif isinstance(value, list):
                        for item in value:
                            if isinstance(item, dict):
                                leaves.extend(structured_leaves(item))
                            elif isinstance(item, list):
                                leaves.extend(structured_leaves(item))
                            elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
                                text = str(item).strip()
                                if text:
                                    leaves.append(text)
                    return leaves

                if isinstance(case.get("expect"), (list, dict)):
                    leaves = structured_leaves(case.get("expect"))
                    literal_ok = bool(leaves) and all(
                        value_present(item) for item in leaves if item)
                else:
                    literal_ok = bool(rendered) and value_present(rendered)
                if rendered and not literal_ok:
                    raise ValueError(
                        f"验收 {acc_ids[0]} 的单测预期与冻结契约不一致：契约预期 {expected_text[:80]!r}，"
                        f"画像给出 {rendered!r}")


def _capability(spec, profile=None):
    return project_adapters.resolve_capability(spec, profile, require_explicit=True)


def _app_type(spec, profile=None):
    return project_adapters.resolve_project_type(spec, profile, require_explicit=True)


def app_type_of(spec, profile=None):
    return _app_type(spec, profile)


def _compact_profile_spec(spec):
    """Keep only fields needed to derive the product profile and test plan."""
    keep = ("spec_id", "version", "architecture", "modules", "acceptance",
            "app_type", "delivery_contract", "acceptance_contract", "product", "requirements",
            "decisions", "non_goals", "open_items", "constraints", "stdin_session")
    compact = {key: spec[key] for key in keep if key in spec}
    contract = spec.get("delivery_contract") or {}
    if isinstance(contract, dict) and scaffold_contract.web_entry_url(contract):
        compact["entry_file"] = scaffold_contract.delivery_entry_file(contract)
    return compact or dict(spec)


def product_profile(spec, provider, *, use_paired=True):
    require_execution_capability(spec)
    app_type = _app_type(spec)
    capability = _capability(spec)
    project_adapters.adapter_for(spec, None, require_explicit=True)
    if use_paired:
        paired = _paired_profile(spec)
        if paired is not None:
            return paired
    if stage_context.has_declared_delivery(spec):
        requirements, missing = stage_context.resolve_requirements(spec)
        if missing or not requirements:
            raise ValueError(
                "缺少冻结需求正文，拒绝生成产品画像："
                + ("、".join(missing) if missing else "没有任何需求条目"))
        if not [row for row in spec.get("acceptance") or [] if isinstance(row, dict)]:
            raise ValueError("缺少冻结验收条目，拒绝生成产品画像")
    prompt = (_STATIC_WEB_PROFILE_SYSTEM_PROMPT if capability == "static_web"
              else _WEB_PROFILE_SYSTEM_PROMPT if app_type == "web"
              else _CLI_PROFILE_SYSTEM_PROMPT)
    if requires_stdin_session(spec):
        prompt += _CLI_STDIN_SESSION_RULES
    return provider(
        prompt,
        json.dumps({**_compact_profile_spec(spec),
                    "acceptance_contract": _acceptance_contract(spec),
                    "scaffold_modules": scaffold_contract.build_scaffold_contract(spec)["modules"]},
                   ensure_ascii=False), request_id="profile")


def _validate_profile_and_plan(spec, profile, policy):
    app_type = _app_type(spec, profile)
    capability = _capability(spec, profile)
    adapter = project_adapters.adapter_for(spec, profile, require_explicit=True)
    contract = stage_context.delivery_contract(spec, profile)
    if contract.get("supported") is False:
        raise ValueError(f"不支持的项目类型 {contract.get('app_type')}")
    if isinstance(profile, dict) and contract.get("source") != "legacy_standard":
        profile["delivery_contract"] = stage_context.delivery_contract(spec, profile)
    deps = profile.get("dependencies") if isinstance(profile.get("dependencies"), dict) else {}
    if deps.get("packages") and not contract.get("allows_external_dependencies"):
        raise ValueError("冻结交付契约不允许外部依赖，但产品画像声明了 dependencies.packages")
    scaffold = scaffold_contract.build_scaffold_contract(spec, package=profile.get("package"))
    adapter.validate_profile(profile, spec, scaffold)
    if capability in {"web_service", "static_web"}:
        _validate_profile_unit_tests(
            [row for row in spec.get("acceptance") or [] if isinstance(row, dict)],
            profile, capability=capability)
        scaffold_contract.build_manifest_draft(
            spec, scaffold, profile=profile, created_at=scaffold["created_at"])
        plan, cases = web_project.build_case_mapping(spec, scaffold, profile, policy)
        return scaffold, plan, cases
    entry_file = scaffold["assembly"]["entry_file"]
    _normalize_profile_commands(profile, entry_file)
    validate_acceptance_execution_mapping(spec, profile, entry_file)
    # Run the same manifest validation as write_stage1 before leaving the retry boundary.
    scaffold_contract.build_manifest_draft(spec, scaffold, profile=profile, created_at=scaffold["created_at"])
    entry = ["python", entry_file]
    checks = [profile.get("health_check", {})] + [
        case.get("execution", {}) for case in profile.get("external_cases", [])
        if _execution_mode(case) != "stdin_session"]
    if any(check.get("command", [])[:2] != entry for check in checks):
        raise ValueError("CLI 探活和外部测试必须直接运行工程入口")
    for case in profile.get("external_cases", []):
        if _execution_mode(case) != "stdin_session":
            continue
        command = (case.get("execution") or {}).get("command") or []
        if not command or str(command[0]).lower() not in {"python", "python3", "py"}:
            raise ValueError("stdin_session 启动 argv 必须使用 python 解释器")
    entry_source = assembly.generate_entry_source(scaffold, profile)
    problems = assembly.check_entry_calls(entry_source, scaffold)
    if problems:
        raise assembly.AssemblyError("SHELL_ENTRY", "；".join(problems))
    plan = testgen.plan_unit_tests(spec, scaffold, profile, policy=policy)
    for module in scaffold["modules"]:
        module_plan = plan[module["module_id"]]
        source = testgen.build_unit_test_source(module, module_plan)
        testgen.require_unit_test_quality(source, module, module_plan)
    cases = testgen.build_case_mapping_document(testgen.case_mapping_entries(
        spec, scaffold, plan, external_cases=profile.get("external_cases"), policy=policy))
    scaffold_contract.require_valid(cases, "test-case.schema.json", "验收用例")
    return scaffold, plan, cases


def canonical_cli_external_cases(spec: dict, entry_file: str) -> list[dict]:
    """Derive CLI execution mappings directly from frozen acceptance contracts.

    The mapping keeps each acceptance_id and its original input/expected meaning;
    it only translates them into argv and observable assertions so model output
    cannot silently rewrite inputs or expectations.
    """
    rows: list[dict] = []
    session_rows = stdin_session_cases(spec, entry_file) if requires_stdin_session(spec) else []
    session_accs = {row["acc"] for row in session_rows}
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict):
            continue
        acc_id = str(row.get("id") or "")
        if not acc_id or acc_id in session_accs:
            continue
        input_text = str(row.get("input") or "").strip()
        expected_text = str(row.get("expected") or "").strip()
        if not input_text and not expected_text:
            continue
        argv = _acceptance_input_argv(input_text) if input_text else None
        if input_text and argv is None:
            raise ValueError(f"验收 {acc_id} 的输入无法转换为结构化执行映射：{input_text[:80]}")
        checks = _acceptance_expected_checks(expected_text) if expected_text else {}
        if expected_text and not checks:
            raise ValueError(f"验收 {acc_id} 的预期无法转换为结构化断言：{expected_text[:80]}")
        expected: dict = {}
        if "stdout" in checks:
            token = checks["stdout"]["token"]
            if checks["stdout"]["contains"]:
                expected["stdout_contains"] = token
            else:
                expected["stdout"] = token
        if checks.get("stdout_absent"):
            expected["stdout"] = ""
        if checks.get("stderr"):
            expected["stderr_contains"] = checks["stderr"]["token"]
        elif checks.get("stderr_present"):
            expected["stderr_nonempty"] = True
        if checks.get("stderr_absent"):
            expected["stderr"] = ""
        if "exit_code" in checks:
            expected["exit_code"] = checks["exit_code"]
        elif checks.get("exit_code_nonzero"):
            expected["exit_code_nonzero"] = True
        category = "normal"
        try:
            categories = testgen.acceptance_categories(row)
        except Exception:
            categories = ()
        if categories:
            category = categories[0]
        rows.append({
            "acc": acc_id,
            "category": category,
            "test_ref": f"cli:{acc_id}",
            "oracle_ref": f"spec.json#{acc_id}",
            "source_ref": f"spec.json#{acc_id}",
            "execution": {"command": ["python", entry_file, *(argv or [])]},
            "expected": expected or {"exit_code": 0},
        })
    rows.extend(session_rows)
    return rows


_PROFILE_RETRY_PATCH_HINT = (
    "【增量补丁模式】严禁重写未报错的模块与字段。"
    "只需输出包含待修正字段的局部 JSON 对象（或 {\"patch\": {...}}），"
    "例如仅输出 {\"modules\": {\"M-02\": {...}}}（模块键名请与 previous_excerpt.modules 保持一致）"
    "或 {\"web\": {\"checks\": [...]}}；"
    "宿主会自动把补丁合并回原画像，未提及的模块与字段保持不变。"
)


def _resolve_module_patch_key(modules: dict, mod_id: str) -> str:
    """对齐 M-xx 与 MOD-M-xx 键名，避免补丁写入新键导致旧模块配置未被覆盖。"""
    if mod_id in modules:
        return mod_id
    if isinstance(mod_id, str):
        if mod_id.startswith("MOD-") and mod_id[4:] in modules:
            return mod_id[4:]
        prefixed = f"MOD-{mod_id}"
        if prefixed in modules:
            return prefixed
    return mod_id


def _merge_profile_patch(previous: dict, reply) -> dict:
    """把模型返回的局部画像补丁（或完整画像）合并回 previous_profile，保留未出错区段。"""
    if not isinstance(reply, dict):
        return reply
    patch = reply.get("patch") if isinstance(reply.get("patch"), dict) else reply
    if not isinstance(previous, dict):
        return dict(patch)
    merged = dict(previous)
    for key, value in patch.items():
        if key == "modules" and isinstance(value, dict) and isinstance(previous.get("modules"), dict):
            modules = dict(previous["modules"])
            for mod_id, mod_val in value.items():
                target_key = _resolve_module_patch_key(modules, mod_id)
                if isinstance(mod_val, dict) and isinstance(modules.get(target_key), dict):
                    modules[target_key] = {**modules[target_key], **mod_val}
                else:
                    modules[target_key] = mod_val
            merged["modules"] = modules
        elif key == "web" and isinstance(value, dict) and isinstance(previous.get("web"), dict):
            merged["web"] = {**previous["web"], **value}
        else:
            merged[key] = value
    return merged


def _extract_retry_scope(error_text: str, profile: dict, scaffold_modules: list[dict]) -> tuple[str, dict, list[dict]]:
    """按 validation_error 提取最小出错片段与对应骨架模块，避免 44KB 整份重写超时。"""
    text = str(error_text or "")
    lower = text.lower()
    prev = profile if isinstance(profile, dict) else {}
    prev_modules = prev.get("modules") if isinstance(prev.get("modules"), dict) else {}

    matched_accs = set(re.findall(r"\bACC-[A-Za-z0-9_-]+", text))
    matched_mods: list[str] = []
    for mod in scaffold_modules:
        mid = str(mod.get("module_id") or "")
        short_id = mid[4:] if mid.startswith("MOD-") else mid
        fpath = str(mod.get("file_path") or "")
        mod_accs = {str(a) for a in mod.get("acceptance_ids") or []}
        if ((mid and mid in text)
                or (short_id and re.search(rf"\b{re.escape(short_id)}\b", text))
                or (fpath and fpath in text)
                or (matched_accs and (matched_accs & mod_accs))):
            if mid and mid not in matched_mods:
                matched_mods.append(mid)

    sections: list[str] = []
    if any(tok in lower for tok in ("web", "browser", "route", "asset", "page", "handle_request", "backend", "api", "check")):
        sections.append("web")
    if any(tok in lower for tok in ("health_check", "health", "探活")):
        sections.append("health_check")
    if any(tok in lower for tok in ("external", "cli", "usage_examples", "stdin", "command", "entrypoint")):
        for key in ("cli", "external_cases", "usage_examples", "entrypoint"):
            if key in prev and key not in sections:
                sections.append(key)
    if any(tok in lower for tok in ("coverage", "覆盖", "scenario", "场景", "test_ref")):
        if "web" in prev and "web" not in sections:
            sections.append("web")
        if "external_cases" in prev and "external_cases" not in sections:
            sections.append("external_cases")

    excerpt: dict = {}
    if matched_mods:
        excerpt["modules"] = {}
        for mid in matched_mods:
            short = mid[4:] if mid.startswith("MOD-") else mid
            if mid in prev_modules:
                excerpt["modules"][mid] = prev_modules[mid]
            elif short in prev_modules:
                excerpt["modules"][short] = prev_modules[short]
    for sec in sections:
        if sec in prev:
            excerpt[sec] = prev[sec]

    if matched_mods and not sections:
        target_scaffold = [m for m in scaffold_modules if str(m.get("module_id") or "") in matched_mods]
        scope_label = "modules:" + ",".join(matched_mods)
    elif excerpt:
        target_scaffold = ([m for m in scaffold_modules if str(m.get("module_id") or "") in matched_mods]
                           if matched_mods else scaffold_modules)
        parts = ([f"modules:{','.join(matched_mods)}"] if matched_mods else []) + sections
        scope_label = "+".join(parts)
    else:
        excerpt = prev
        target_scaffold = scaffold_modules
        scope_label = "full_profile"

    return scope_label, excerpt, target_scaffold


def permanent(exc):
    if isinstance(exc, testgen.TestgenError):
        return exc.reason in {'CATEGORY_REASON_MISSING', 'BAD_CATEGORY_APPLICABILITY'}
    return provider_permanent(exc)


def _profile_retry_limit(spec: dict, scaffold_modules: list[dict]) -> int:
    """按规格规模自适应 profile:retry 上限：小型规格 2 次，大型规格（>=6 模块或 >=8 验收）放宽至 4 次。"""
    acc_count = len([row for row in (spec.get("acceptance") or []) if isinstance(row, dict)])
    if len(scaffold_modules) >= 6 or acc_count >= 8:
        return 4
    return 2


def prepare(root, spec, provider, *, use_paired=True, on_retry=None):
    require_execution_capability(spec)
    testgen.validate_acceptance_categories(spec)
    app_type = _app_type(spec)
    capability = _capability(spec)
    project_adapters.adapter_for(spec, None, require_explicit=True)
    paired = _paired_profile(spec) if use_paired else None
    profile = paired if paired is not None else product_profile(spec, provider, use_paired=False)
    policy = read(POLICY_PATH)
    profile_prompt = (_STATIC_WEB_PROFILE_SYSTEM_PROMPT if capability == "static_web"
                      else _WEB_PROFILE_SYSTEM_PROMPT if app_type == "web"
                      else _CLI_PROFILE_SYSTEM_PROMPT)

    def canonicalize(candidate):
        if (paired is None and app_type == "cli" and isinstance(candidate, dict)
                and (stage_context.has_declared_delivery(spec)
                     or requires_stdin_session(spec))):
            if stage_context.has_declared_delivery(spec):
                try:
                    contract = stage_context.delivery_contract(spec, candidate)
                except ValueError:
                    contract = {}
            else:
                contract = {}
            if contract.get("source") != "legacy_standard":
                entry = str(contract.get("entry") or "main.py")
                try:
                    canonical = canonical_cli_external_cases(spec, entry)
                except ValueError as exc:
                    raise ValueError(f"CLI 验收执行映射缺口：{exc}") from None
                if canonical:
                    return {**candidate, "external_cases": canonical}
        return candidate

    profile = canonicalize(profile)
    requirement = (
        "修正静态 Web 画像使其通过全部校验：app_type=web，交付契约与入口符合冻结规格，"
        "checks 只使用 page/browser、逐条按 acceptance_contract 的 acceptance_ids 与适用类别覆盖，"
        "每条 ACC 至少一条检查且至少一条 browser 检查，预期值必须来自该 ACC 的 input/expected；"
        + _COMMON_PROFILE_PROTOCOL + _STATIC_WEB_PROFILE_RULES
        if capability == "static_web" else
        "修正服务型 Web 画像使其通过全部校验：app_type=web，web 契约完整，"
        "checks 逐条按 acceptance_contract 的 acceptance_ids 与适用类别覆盖且至少一条 browser 检查，"
        "backend 指向已导出 handle_request 的 Python 模块；"
        + _COMMON_PROFILE_PROTOCOL + _WEB_PROFILE_RULES
        if app_type == "web" else
        "修正 CLI 产品画像使其通过全部校验：health_check.command 必须以 [\"python\", <entry>] 开头"
        "（不调用外部脚本）；模块 unit_tests 覆盖每个导出的适用类别且 test_ref 唯一。"
        + _COMMON_PROFILE_PROTOCOL + _CLI_PROFILE_RULES
    )
    last_error: Exception | None = None
    prev_error_text: str | None = None
    scaffold_modules = scaffold_contract.build_scaffold_contract(spec)["modules"]
    max_retries = _profile_retry_limit(spec, scaffold_modules)
    for attempt in range(max_retries + 1):
        try:
            scaffold, plan, cases = _validate_profile_and_plan(spec, profile, policy)
            last_error = None
            break
        except Exception as exc:
            last_error = exc
            error_text = f"{type(exc).__name__}: {exc}"
            if (permanent(exc) or paired is not None or attempt >= max_retries
                    or (attempt >= 2 and error_text == prev_error_text)):
                raise
            prev_error_text = error_text
            scope_label, previous_excerpt, target_scaffold = _extract_retry_scope(
                error_text, profile, scaffold_modules)
            if callable(on_retry):
                try:
                    on_retry(attempt + 1, error_text, scope_label)
                except Exception:
                    pass
            repair_payload = {
                "validation_error": error_text,
                "patch_scope": scope_label,
                "existing_top_keys": sorted(profile.keys()) if isinstance(profile, dict) else [],
                "existing_module_ids": (sorted(profile["modules"].keys())
                                        if isinstance(profile, dict) and isinstance(profile.get("modules"), dict)
                                        else []),
                "previous_excerpt": previous_excerpt,
                "scaffold_modules": target_scaffold,
                "acceptance_contract": _acceptance_contract(spec),
                "requirement": _PROFILE_RETRY_PATCH_HINT + "\n" + requirement,
            }
            if scope_label == "full_profile":
                repair_payload["spec"] = _compact_profile_spec(spec)
            if app_type == "web":
                import web_project as _web_project
                repair_payload["acceptance_text"] = _web_project._acceptance_text_by_id(spec)
            repair_user = json.dumps(repair_payload, ensure_ascii=False)
            request_id = "profile:retry" if attempt == 0 else f"profile:retry:{attempt + 1}"
            reply = provider(profile_prompt, repair_user, request_id=request_id)
            profile = canonicalize(_merge_profile_patch(profile, reply))
    if last_error is not None:
        raise last_error
    scaffold_contract.write_stage1(root, spec, profile=profile, package=profile.get("package"),
                                   created_at=scaffold["created_at"])
    return {"profile": profile, "plan": plan, "cases": cases, "scaffold": scaffold, "done": []}


def assemble_project(root, spec, scaffold, profile, *, case_mapping=None):
    adapter = project_adapters.adapter_for(spec, profile, require_explicit=True)
    assembled = adapter.assemble(root, spec, scaffold, profile, case_mapping=case_mapping)
    scaffold_contract.require_valid(assembled["manifest"], "app-manifest.schema.json",
                                     "成品清单")
    return assembled


def generate_packages(root, spec, build, tasks, provider, max_parallel, check_inputs):
    """Generate independent packages concurrently, serialize test publication and assembly."""
    import occ_concurrency
    import execution_loop
    from symbol_resolver import resolve_export

    scaffold = build["scaffold"]
    modules = {m["module_id"]: m for m in scaffold["modules"]}
    staged = dict(build, done=list(build["done"]))
    selected = {t["task_id"]: codegen.match_module(scaffold, t) for t in tasks}
    for task in tasks:
        module = selected[task["task_id"]]
        if not module or set(module["owned_paths"]) != set(task["owned_paths"]):
            raise ValueError("OCC_SCOPE_MISMATCH")

    def worker(task, view):
        module = selected[task["task_id"]]
        pending = list(module["allowed_imports"])
        seen, sources = set(), {}
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            dependency = modules[key]
            pending.extend(dependency["allowed_imports"])
            for path in dependency.get("owned_paths") or [dependency["file_path"]]:
                data = view.read(path)
                if data is None:
                    raise ValueError("MISSING_DEPENDENCY: " + path)
                sources[path] = data.decode("utf-8")
        with tempfile.TemporaryDirectory() as folder:
            result = codegen.generate_bundle(dict(task, dependency_sources=sources), Path(folder),
                lambda system, user: provider(system, user, request_id="codegen:" + module["module_id"]),
                module, scaffold)
            return {p: (Path(folder) / p).read_bytes() for p in module["owned_paths"]}, result

    def verify(stage):
        check_inputs()
        for task in tasks:
            module = selected[task["task_id"]]
            _publish_module(stage, spec, staged, module)
        for key in staged["done"]:
            module = modules[key]
            for path in module.get("owned_paths") or [module["file_path"]]:
                data = (stage / path).read_bytes()
                if path.endswith(".py"):
                    compile(data, path, "exec")
            if module.get("scope_kind") == "package":
                for export in module["exports"]:
                    resolve_export(stage, module, export["name"])
        if any(modules[k].get("test_file") for k in staged["done"]):
            before = occ_concurrency._snapshot(stage)
            pattern = Path(scaffold["testing"]["test_dir"]) / "test*.py"
            code, output = execution_loop.run_unit_test(stage, pattern, timeout=60)
            if not execution_loop.unittest_passed(code, output):
                raise ValueError("OCC_MERGED_TESTS_FAILED: " + output[-2000:])
            if occ_concurrency._snapshot(stage) != before:
                raise ValueError("OCC_TEST_MUTATION")
        return True

    results = occ_concurrency.run_batch(root, tasks, worker, verify, max_parallel=max_parallel)
    build["done"][:] = staged["done"]
    return results


def generate(root, spec, build, task, provider):
    scaffold = build["scaffold"]
    if task.get("feature_id") and len(task.get("design_refs", [])) > 1:
        results = []
        for ref in task["design_refs"]:
            part = dict(task, design_refs=[ref])
            results.append(generate(root, spec, build, part, provider))
        return dict(results[0], generated_files=[r["path"] for r in results])
    module = codegen.match_module(scaffold, task)
    if not module:
        raise ValueError("编码任务与骨架模块不匹配")
    key = module["module_id"]
    language = str(module.get("language") or "python")
    bundle = module.get("scope_kind") in {"package", "asset_bundle"}
    if bundle:
        result = codegen.generate_bundle(task, root, lambda system, user:
            provider(system, user, request_id=f"codegen:{key}"), module, scaffold)
    if language != "python":
        if not bundle:
            result = codegen.generate_asset(
            task, root, lambda system, user: provider(system, user, request_id=f"codegen:{key}"),
            module, scaffold, web_contract=(build.get("profile") or {}).get("web"),
            spec=spec, profile=build.get("profile"))
        _publish_module(root, spec, build, module)
        return result
    codegen_module = {**module, "approved_cases": build["plan"][key]["cases"]}
    if app_type_of(spec, build.get("profile")) == "web":
        codegen_module["web_contract"] = (build.get("profile") or {}).get("web")
    if not bundle:
        result = codegen.generate_scaffolded(
            task, root, lambda system, user: provider(system, user, request_id=f"codegen:{key}"),
        module=codegen_module,
        scaffold=scaffold, require_test=False, write_test=False,
        spec=spec, profile=build.get("profile"))
    _publish_module(root, spec, build, module)
    return result


def _publish_module(root, spec, build, module):
    scaffold = build["scaffold"]
    key = module["module_id"]
    if module.get("language", "python") != "python":
        if key not in build["done"]:
            build["done"].append(key)
            if len(build["done"]) == len(scaffold["modules"]):
                assembled = assemble_project(root, spec, scaffold, build["profile"],
                                             case_mapping=build["cases"])
                scaffold_contract.require_valid(assembled["manifest"], "app-manifest.schema.json",
                                                 "成品清单")
        return
    # Publish only tests whose imports are available. Tests can precede later code in the DAG.
    if key not in build["done"]:
        plan = build["plan"][key]
        source = testgen.build_unit_test_source(module, plan)
        testgen.require_unit_test_quality(source, module, plan)
        path = root / module["test_file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
        if len(build["done"]) + 1 == len(scaffold["modules"]):
            assembled = assemble_project(root, spec, scaffold, build["profile"],
                                         case_mapping=build["cases"])
            scaffold_contract.require_valid(assembled["manifest"], "app-manifest.schema.json",
                                             "成品清单")
        build["done"].append(key)


def refresh_delivery_manifest(root):
    """Bind the final source bytes after module repairs and before snapshotting."""
    from delivery_files import prepare_verification_transition

    assembly.write_g1_manifest(root, read(root / "app_manifest.json"))
    return prepare_verification_transition(root, control_root(root) / "inventory",
                                           verified_at=assembly._now())


_DOC_FILES = {"README.md", "app_manifest.json", "manifest.json", "requirements.txt", "requirements.lock"}
_PACKAGING_FILES = {"project_files.json"}


def classify_deterministic_review_finding(finding: dict, scaffold: dict, *,
                                          root: Path | None = None) -> str | None:
    """识别最终评审中应走确定性分支（禁止交模型随意删改）的文档/产物归属/打包缺陷。"""
    if not isinstance(finding, dict):
        return None
    raw_file = str(finding.get("file") or "").replace("\\", "/").lstrip("./")
    rule = str(finding.get("rule") or "").upper()
    text = " ".join(str(finding.get(k) or "") for k in ("rule", "evidence", "suggestion")).lower()
    if raw_file in _DOC_FILES or any(tok in rule for tok in ("README", "MANIFEST", "DOC_CONTRACT")):
        return "deterministic:docs"
    if raw_file in _PACKAGING_FILES or any(
        tok in rule for tok in ("ARTIFACT_OWNERSHIP", "UNEXPECTED_FILE", "PACKAGING", "PACKAGE", "G1_MANIFEST")
    ) or any(tok in text for tok in ("未登记文件", "残留文件", "产物归属", "打包清单")):
        return "deterministic:artifacts"
    if root is not None and raw_file and not raw_file.startswith("tests/"):
        try:
            from delivery_files import unexpected_product_files
            if raw_file in set(unexpected_product_files(root, scaffold)):
                return "deterministic:artifacts"
        except Exception:
            pass
    return None


def apply_deterministic_review_repair(root: Path, scaffold: dict, profile: dict, kind: str, *,
                                      round_no: int = 1) -> dict:
    """确定性修复产物归属、打包清单与 README/manifest 缺陷（不调用模型，不改 tests/，不随意删文件）。"""
    from delivery_files import canonical_product_files, unexpected_product_files

    root = Path(root).resolve()
    baseline = module_repair.snapshot_tests(root, scaffold)
    changed: list[str] = []
    quarantined: list[str] = []

    if kind == "deterministic:artifacts":
        extras = [p for p in unexpected_product_files(root, scaffold) if not p.startswith("tests/")]
        q_root = control_root(root) / "quarantine" / f"FR-R{round_no}"
        for rel in extras:
            src = (root / rel).resolve()
            if root not in src.parents or not src.is_file():
                continue
            dst = q_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            quarantined.append(rel)
            changed.append(rel)

    manifest_path = root / str((scaffold.get("assembly") or {}).get("manifest_path") or "app_manifest.json")
    manifest = read(manifest_path) if manifest_path.is_file() else {}
    if manifest:
        entry = manifest.get("entrypoint") if isinstance(manifest.get("entrypoint"), dict) else {}
        entry_path = str(entry.get("path") or "").strip()
        if assembly._delivery_kind(manifest, scaffold) == "static_web" and entry_path:
            cmd = entry.get("start_command")
            if (isinstance(cmd, list) and len(cmd) >= 2
                    and Path(str(cmd[0])).stem.lower() in {"python", "python3", "py"}
                    and str(cmd[1]).replace("\\", "/").lstrip("./") == entry_path.replace("\\", "/").lstrip("./")):
                entry["start_command"] = [
                    "python", "-c", f"import webbrowser; webbrowser.open('{entry_path}')"]
            if not str(entry.get("url") or "").lower().startswith("file://") and (root / entry_path).is_file():
                entry["url"] = (root / entry_path).resolve().as_uri()
            manifest["entrypoint"] = entry
        files = canonical_product_files(root, scaffold)
        if "README.md" not in files:
            files.append("README.md")
        readme_text = assembly.generate_readme(manifest, scaffold, sorted(set(files)), profile)
        doc_problems = assembly.validate_readme_and_manifest(manifest, readme_text, scaffold=scaffold)
        if doc_problems:
            raise ValueError("确定性文档修复校验失败：" + "；".join(doc_problems))
        readme_path = root / "README.md"
        old_readme = readme_path.read_text(encoding="utf-8") if readme_path.is_file() else None
        if old_readme != readme_text:
            assembly._write_text(readme_path, readme_text)
            changed.append("README.md")
        old_manifest = manifest_path.read_text(encoding="utf-8") if manifest_path.is_file() else None
        scaffold_contract.write_json(manifest_path, manifest)
        if manifest_path.read_text(encoding="utf-8") != old_manifest:
            changed.append(manifest_path.relative_to(root).as_posix())
        pf_path = root / "project_files.json"
        old_pf = pf_path.read_text(encoding="utf-8") if pf_path.is_file() else None
        assembly.write_json(pf_path, {"files": sorted(set(files))})
        if pf_path.read_text(encoding="utf-8") != old_pf:
            changed.append("project_files.json")
        g1_path = root / "manifest.json"
        old_g1 = g1_path.read_text(encoding="utf-8") if g1_path.is_file() else None
        assembly.write_g1_manifest(root, manifest)
        if g1_path.read_text(encoding="utf-8") != old_g1:
            changed.append("manifest.json")

    mutated = module_repair.verify_tests_unchanged(root, scaffold, baseline)
    if mutated:
        raise ValueError(f"TEST_MUTATION: 确定性返修期间测试文件发生变动：{', '.join(mutated)}")

    return {
        "changed": bool(changed),
        "kind": kind,
        "quarantined": quarantined,
        "files": [{"path": p} for p in sorted(set(changed))],
    }


def mark_manifest_verified(root, transition_pin, result):
    from delivery_files import recover_verification_transition

    # A returned summary can advance the manifest, but only a real report can pin delivery.
    if result.get("status") != "passed" or result.get("exit_code") != 0:
        raise ValueError("T_ACC_NOT_PASSED")
    if result.get("report_path"):
        report = read(Path(result["report_path"]))
        if report.get("status") != "passed" or report.get("exit_code") != 0:
            raise ValueError("T_ACC_REPORT_NOT_PASSED")
    return recover_verification_transition(root, transition_pin)


def repair_module(root, build, task, provider, evidence, *, failure=None):
    result = repair_candidate(root, build, task, provider, evidence, failure=failure)
    if result.get("proposal") is not None:
        task["_repair_proposal"] = {"proposal": result["proposal"], "failure": evidence.get("stdout_tail", "")}
        raise ValueError(f"需人工批准重新对齐骨架契约：{result['proposal'].get('reason', '')}")
    return result


def repair_candidate(root, build, task, provider, evidence, *, failure=None):
    scaffold = build["scaffold"]
    module = codegen.match_module(scaffold, task)
    if not module:
        raise ValueError("失败测试未绑定骨架模块")
    round_no = task["repair_round"]
    approval = task.pop("_approved_retry", None)
    plan = build["plan"][module["module_id"]]
    path = root / module["test_file"]
    source = path.read_text(encoding="utf-8")
    problems = testgen.validate_unit_test_source(source, module, plan)
    if problems:
        restored = testgen.build_unit_test_source(module, plan)
        testgen.require_unit_test_quality(restored, module, plan)
        path.write_text(restored, encoding="utf-8", newline="\n")
        module_repair.purge_bytecode(root)
        return {"changed": False, "test_restored": True, "round": round_no}
    rid = (f"repair:{module['module_id']}:approved-{approval['decision_id']}" if approval
           else f"repair:{module['module_id']}:{round_no}")
    failure_data = (failure if failure is not None
                    else module_repair.parse_failure(str((evidence or {}).get("stdout_tail") or "")))
    spec_path = root / "spec.json"
    spec = read(spec_path) if spec_path.is_file() else None
    result = module_repair.apply_module_repair(
        root, module, scaffold, failure_data,
        lambda system, user: provider(system, user, request_id=rid), round_no=round_no,
        approved_retry=approval, spec=spec, profile=build.get("profile"))
    if result.get("proposal") is not None and approval:
        raise ValueError("重新对齐失败：未返回实现，请人工核对规格与骨架差异")
    return result


def attempt_dir(root, meta):
    name = Path(meta.get("attempt_dir") or "").name
    if not re.fullmatch(r"attempt-\d+(?:-\d+)?", name):
        return None
    folder = control_root(root) / "attempts" / name
    if folder.resolve() != folder or not folder.is_dir():
        return None
    return folder


def latest(root, meta):
    empty = {"report": None, "pipeline": None}
    folder = attempt_dir(root, meta)
    if not folder:
        return empty
    try:
        pipeline = folder / "pipeline.json"
        report = folder / "acceptance_report.json"
        if pipeline.resolve() != pipeline or report.resolve() != report:
            return empty
        info = read(pipeline)
        return {"pipeline": info, "report": read(report) if report.is_file() else None}
    except (OSError, ValueError):
        return empty


def repair(root, meta, profile, provider, *, candidate=None):
    folder = attempt_dir(root, meta)
    if not folder:
        return {"status": "blocked", "detail": "缺少验收 attempt"}
    original = folder / "app"
    scaffold = read(original / "scaffold_contract.json")
    paths = [scaffold["assembly"]["entry_file"]] + [
        p for m in scaffold["modules"] for p in m.get("owned_paths") or [m["file_path"]]]
    # The report binds the exact sandbox digest, excluding orchestrator logs.
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp) / "app"
        shutil.copytree(original, work)
        outcome = tacc_repair.repair_from_report(
            workspace=work, spec_path=root / "spec.json", report_path=folder / "acceptance_report.json",
            scaffold=scaffold, profile=profile, provider=provider, max_rounds=1,
            evidence_dir=folder.parent.parent / "repairs" / folder.name, rerun_tacc_gate=False)
        if outcome["status"] == "repaired":
            for rel in paths:
                if (not (original / rel).resolve().is_relative_to(original.resolve())
                        or not (root / rel).resolve().is_relative_to(root.resolve())
                        or not (work / rel).resolve().is_relative_to(work.resolve())
                        or (root / rel).read_bytes() != (original / rel).read_bytes()):
                    return {"status": "blocked", "detail": "返修目标越界或工程已变化"}
            for rel in paths:
                if (work / rel).read_bytes() != (original / rel).read_bytes():
                    shutil.copyfile(work / rel, (candidate or root) / rel)
            if candidate is None:
                refresh_delivery_manifest(root)
        return outcome
