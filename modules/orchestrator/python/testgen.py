"""成员 3 · 阶段 2：按测试考纲 v1 生成模块配对单测与 ACC -> 用例映射。

职责边界：
- 本模块只负责“造测试”，不负责判定成品是否通过（判定归成员 6 的 `run_t_acc.py`）；
- 断言预期必须来自规格 ACC / 已批准样例（产品画像里的 `unit_tests`），
  缺用例时按考纲报“验收定义缺口”，不自己编一个预期结果；
- 纯 Python 工程默认生成零依赖标准库 `unittest`，禁止退化成 `py_compile`；
- 生成后做静态质量检查：空断言、恒真断言、只断言退出码、零用例都直接失败。
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import inspect
import json
import re
import symtable
import textwrap
from pathlib import Path

import style_gate

CONTRACT_RULE = (
    "会话或有状态模块的每个单测必须自包含，使用契约允许的完整输入或 setup_calls 建立前置状态，"
    "不得依赖测试顺序；相同前置（含无前置）和相同入参禁止断言不同返回值或同时要求返回与抛异常。"
    "严格按 exports.signature 的参数个数、名称、类型及返回类型生成实现与测试。"
    "payload 是单个参数；表达式文本直接传 str，不得自行构造 AST 或拆成多个参数。"
    "按 description 和验收约定断言，不添加额外空白；raises 只填已导出异常或内置异常名。"
)
REQUIRED_CATEGORIES = ("normal", "boundary", "error")


def acceptance_categories(row: dict | None) -> tuple[str, ...]:
    """Applicable categories for one frozen acceptance row.

    Defaults to all three categories.  A narrowed set must carry an explicit
    reason for every excluded category so coverage cannot demand behavior the
    requirements never specified.
    """
    row = row if isinstance(row, dict) else {}
    acc_id = str(row.get("id") or "?")
    reasons = row.get("category_reasons")
    reasons = reasons if isinstance(reasons, dict) else {}

    def reason_for(category: str) -> str:
        for key in (category, f"{category}:reason"):
            value = str(reasons.get(key) or "").strip()
            if value:
                return value
        applicability = row.get("category_applicability")
        if isinstance(applicability, dict):
            nested = applicability.get("reasons")
            if isinstance(nested, dict):
                value = str(nested.get(category) or "").strip()
                if value:
                    return value
        return ""

    explicit: list[str] | None = None
    raw_list = row.get("required_categories")
    if raw_list is None:
        raw_list = row.get("categories")
    if raw_list is not None:
        if not isinstance(raw_list, list) or not raw_list:
            raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                               f"验收 {acc_id} 的 required_categories 必须是非空数组")
        explicit = []
        for item in raw_list:
            category = str(item or "").strip()
            if category not in REQUIRED_CATEGORIES:
                raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                                   f"验收 {acc_id} 包含不支持的类别 {category!r}")
            if category not in explicit:
                explicit.append(category)

    applicability = row.get("category_applicability")
    if applicability is not None:
        if not isinstance(applicability, dict):
            raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                               f"验收 {acc_id} 的 category_applicability 必须是对象")
        nested_categories = None
        if isinstance(applicability.get("categories"), list):
            nested_categories = applicability.get("categories")
            if not nested_categories or any(
                    str(item) not in REQUIRED_CATEGORIES for item in nested_categories):
                raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                                   f"验收 {acc_id} 的适用类别非法")
        if nested_categories is not None:
            explicit = list(dict.fromkeys(str(item) for item in nested_categories))
        for category, value in applicability.items():
            if category in {"categories", "reasons", "note", "basis"}:
                continue
            if category not in REQUIRED_CATEGORIES:
                continue
            if value is False or (isinstance(value, str) and value.strip().lower() in {
                    "not_applicable", "not-applicable", "not applicable", "na", "n/a",
                    "不适用", "无", "none"}):
                if not reason_for(category):
                    raise TestgenError(
                        "CATEGORY_REASON_MISSING",
                        f"验收 {acc_id} 将 {category} 标为不适用但缺少明确依据")
                if explicit is None:
                    explicit = [item for item in REQUIRED_CATEGORIES if item != category]
                elif category in explicit:
                    explicit = [item for item in explicit if item != category]
            elif isinstance(value, str) and value.strip().lower() in {
                    "required", "applicable", "必须", "适用"}:
                if explicit is None:
                    explicit = list(REQUIRED_CATEGORIES)
                if category not in explicit:
                    explicit.append(category)

    waived: dict[str, str] = {}
    for key in ("waived_categories", "not_applicable_categories", "category_waivers"):
        rows = row.get(key)
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                               f"验收 {acc_id} 的 {key} 必须是数组")
        for item in rows:
            if isinstance(item, str):
                category, reason = item.strip(), ""
            elif isinstance(item, dict):
                category = str(item.get("category") or "").strip()
                reason = str(item.get("reason") or "").strip()
            else:
                continue
            if category not in REQUIRED_CATEGORIES:
                raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                                   f"验收 {acc_id} 的豁免类别非法：{category!r}")
            if not reason:
                reason = reason_for(category)
            if not reason:
                raise TestgenError("CATEGORY_REASON_MISSING",
                                   f"验收 {acc_id} 的 {category} 豁免缺少明确依据")
            waived[category] = reason

    if not waived and not explicit and not isinstance(applicability, dict):
        return REQUIRED_CATEGORIES
    categories = explicit if explicit is not None else list(REQUIRED_CATEGORIES)
    for category in REQUIRED_CATEGORIES:
        if category not in categories and not (reason_for(category) or waived.get(category)):
            raise TestgenError(
                "CATEGORY_REASON_MISSING",
                f"验收 {acc_id} 排除了 {category} 类别但缺少明确依据；"
                "请提供 category_reasons/waived_categories 或补齐该场景")
    if not categories:
        raise TestgenError("BAD_CATEGORY_APPLICABILITY",
                           f"验收 {acc_id} 没有任何适用类别")
    return tuple(category for category in REQUIRED_CATEGORIES if category in categories)


def validate_acceptance_categories(spec: dict) -> None:
    for row in spec.get('acceptance') or []:
        if isinstance(row, dict):
            acceptance_categories(row)


def acceptance_categories_map(spec: dict, acceptance_ids: list[str] | None = None
                              ) -> dict[str, tuple[str, ...]]:
    rows = [row for row in spec.get("acceptance") or [] if isinstance(row, dict)]
    result: dict[str, tuple[str, ...]] = {}
    for row in rows:
        identifier = str(row.get("id") or "")
        if not identifier:
            continue
        if acceptance_ids is not None and identifier not in acceptance_ids:
            continue
        result[identifier] = acceptance_categories(row)
    return result
_ACCEPTANCE_ID = re.compile(r"^ACC-[A-Za-z0-9_-]+$")
_IDENTIFIER = re.compile(r"^[A-Za-z_]\w*$")
_LITERAL_TRUE = {True, 1, "1", "true", "True"}


class TestgenError(Exception):
    """测试生成失败原因：COVERAGE_GAP / BAD_CASE / WEAK_TEST 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _camel(text: str, fallback: str = "Module") -> str:
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", str(text)) if part]
    if not parts:
        return fallback
    name = "".join(part[:1].upper() + part[1:] for part in parts)
    if name[0].isdigit():
        name = f"M{name}"
    return name


def _slug(text: str, fallback: str = "case") -> str:
    value = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    if not value:
        value = fallback
    if value[0].isdigit():
        value = f"c_{value}"
    return value


def test_class_name(module: dict) -> str:
    return f"{_camel(Path(module['file_path']).stem, 'Module')}Test"


def test_method_name(case: dict) -> str:
    raw = case.get("name") or "_".join(
        [str(case.get("category") or "case"), str(case.get("export") or "export")])
    return f"test_{_slug(raw)}"


def spec_module_id(module_id: str) -> str:
    return module_id[4:] if module_id.startswith("MOD-") else module_id


def _call_names(call: str, module_id: str, index: int) -> set[str]:
    try:
        tree = ast.parse(call, mode="eval")
        scopes = [symtable.symtable(call, "<unit_test>", "eval")]
    except SyntaxError:
        raise TestgenError(
            "BAD_CASE", f"{module_id} unit_tests[{index}] 的 call 不是合法表达式：{call!r}"
        ) from None
    loads = {node.id for node in ast.walk(tree)
             if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    # Python 的符号表区分推导式、lambda 的局部绑定与外层求值的迭代源、默认参数。
    names = set()
    while scopes:
        scope = scopes.pop()
        scopes.extend(scope.get_children())
        names.update(symbol.get_name() for symbol in scope.get_symbols()
                     if symbol.is_global() and symbol.is_referenced() and not symbol.is_assigned())
    return names & loads


def _check_call(call: str, module_id: str, index: int, exports: set[str]) -> None:
    unknown = _call_names(call, module_id, index).difference(exports, vars(builtins))
    if unknown:
        raise TestgenError(
            "UNDEFINED_SYMBOL", f"{module_id} unit_tests[{index}] 的 call 引用了未定义符号 "
            f"{', '.join(sorted(unknown))}，只能使用本模块导出或 Python 内置名称")


def signature_of(export):
    text = export.get("signature", "").removeprefix("def ").replace("{payload}", "payload")
    if export.get("kind", "function") != "function" or not text.startswith(export["name"] + "("):
        return None
    try:
        function = ast.parse(f"def {text}: pass").body[0]
    except SyntaxError:
        return None
    args = function.args
    parameter = inspect.Parameter
    params = []
    positional = args.posonlyargs + args.args
    for index, arg in enumerate(positional):
        kind = parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else parameter.POSITIONAL_OR_KEYWORD
        default = None if index >= len(positional) - len(args.defaults) else parameter.empty
        params.append(parameter(arg.arg, kind, default=default, annotation=arg.annotation))
    if args.vararg:
        params.append(parameter(args.vararg.arg, parameter.VAR_POSITIONAL))
    for arg, value in zip(args.kwonlyargs, args.kw_defaults):
        params.append(parameter(arg.arg, parameter.KEYWORD_ONLY, annotation=arg.annotation,
                                default=None if value else parameter.empty))
    if args.kwarg:
        params.append(parameter(args.kwarg.arg, parameter.VAR_KEYWORD))
    return inspect.Signature(params, return_annotation=function.returns)


def _literal_problem(node, annotation):
    if not isinstance(annotation, ast.Name) or annotation.id not in {"str", "int", "float", "bool", "list", "dict"}:
        return False
    try:
        value = ast.literal_eval(node)
    except (ValueError, TypeError):
        return False
    return type(value).__name__ != annotation.id and not (annotation.id == "float" and type(value) is int)


def _call_problems(tree, module):
    exports = {row["name"]: row for row in module.get("exports", [])}
    signatures = {name: signature_of(row) for name, row in exports.items()}
    exception_calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                context = item.context_expr
                if isinstance(context, ast.Call) and ast.unparse(context.func) in (
                        "self.assertRaises", "self.assertRaisesRegex", "pytest.raises"):
                    exception_calls.update(child for stmt in node.body for child in ast.walk(stmt)
                                           if isinstance(child, ast.Call))
                    break
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("assertEqual", "assertAlmostEqual"):
            if len(node.args) >= 2:
                actual, expected = node.args[:2]
                if isinstance(actual, ast.Call) and isinstance(actual.func, ast.Name):
                    name = actual.func.id
                    signature = signatures.get(name)
                    if signature and _literal_problem(expected, signature.return_annotation):
                        yield f"{name} 断言返回类型不符合骨架"
                    if ("不额外添加首尾空白" in exports.get(name, {}).get("description", "")
                            and isinstance(expected, ast.Constant) and isinstance(expected.value, str)
                            and expected.value.strip() != expected.value):
                        yield f"{name} 断言包含额外首尾空白"
        name = node.func.id if isinstance(node.func, ast.Name) else None
        signature = signatures.get(name)
        if not signature:
            continue
        if any(isinstance(arg, ast.Starred) for arg in node.args) or any(not kw.arg for kw in node.keywords):
            yield f"{name} 不允许无法静态核对的参数展开"
            continue
        try:
            bound = signature.bind(*node.args, **{kw.arg: kw.value for kw in node.keywords})
        except TypeError as error:
            yield f"{exports[name]['signature']} 调用参数不符：{error}"
            continue
        if node in exception_calls:
            continue
        for key, value in bound.arguments.items():
            if _literal_problem(value, signature.parameters[key].annotation):
                yield f"{name} 参数 {key} 类型不符合骨架"


def _call_key(node, signatures):
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id not in signatures:
        return None
    if any(keyword.arg is None for keyword in node.keywords):
        return None
    try:
        args = [ast.literal_eval(arg) for arg in node.args]
        kwargs = {keyword.arg: ast.literal_eval(keyword.value) for keyword in node.keywords}
        signature = signatures[node.func.id]
        inputs = signature.bind(*args, **kwargs).arguments if signature else [args, kwargs]
        return node.func.id, json.dumps(inputs, sort_keys=True, ensure_ascii=False)
    except (ValueError, TypeError):
        return None


def _conflicts(module, assertions):
    signatures = {row['name']: signature_of(row) for row in module['exports']}
    seen = {}
    for name, setup, call, kind, value in assertions:
        sequence = tuple(_call_key(step, signatures) for step in [*setup, call])
        if None in sequence:
            continue
        previous = seen.setdefault(sequence, (name, kind, value))
        old_name, old_kind, old_value = previous
        if kind != old_kind or (kind == 'expect' and value != old_value):
            yield (f"{module['module_id']} 用例 {old_name} 与 {name} 冲突：相同前置下重复入参 "
                   f"{ast.unparse(call)}，却要求 {old_kind}={old_value!r} 和 {kind}={value!r}；"
                   "请按规格修正预期或用 setup_calls 建立不同会话状态")


def _source_assertions(tree):
    for method in ast.walk(tree):
        if not isinstance(method, ast.FunctionDef) or not method.name.startswith('test'):
            continue
        setup = []
        for statement in method.body:
            if isinstance(statement, (ast.ImportFrom, ast.Import)):
                continue
            if isinstance(statement, ast.With):
                context = statement.items[0].context_expr
                if (isinstance(context, ast.Call) and isinstance(context.func, ast.Attribute)
                        and context.func.attr in ('assertRaises', 'assertRaisesRegex') and context.args
                        and isinstance(statement.body[0], ast.Expr)):
                    yield method.name, setup, statement.body[0].value, 'raises', ast.unparse(context.args[0])
                break
            if not isinstance(statement, ast.Expr):
                break
            node = statement.value
            if isinstance(node, ast.Constant):
                continue
            if not isinstance(node, ast.Call):
                break
            if isinstance(node.func, ast.Attribute) and node.func.attr == 'assertEqual' and len(node.args) >= 2:
                actual, expected = node.args[:2]
                if all(isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name)
                       and arg.func.id == '_norm' and len(arg.args) == 1 for arg in (actual, expected)):
                    actual, expected = actual.args[0], expected.args[0]
                try:
                    value = ast.literal_eval(expected)
                except (ValueError, TypeError):
                    break
                yield method.name, setup, actual, 'expect', value
                break
            setup.append(node)


def source_problems(source, tree, module):
    table = symtable.symtable(source, "<unit_test>", "exec")
    known = set(vars(builtins)) | {"__file__", "__name__"}
    known.update(symbol.get_name() for symbol in table.get_symbols()
                 if symbol.is_assigned() or symbol.is_imported())
    scopes = [table]
    missing = set()
    while scopes:
        scope = scopes.pop()
        scopes.extend(scope.get_children())
        missing.update(symbol.get_name() for symbol in scope.get_symbols()
                       if symbol.is_global() and symbol.is_referenced() and symbol.get_name() not in known)
    problems = ["单测未定义名称：" + ", ".join(sorted(missing))] if missing else []
    return problems + list(_call_problems(tree, module)) + list(_conflicts(module, _source_assertions(tree)))


def _normalize_single_expr(raw_value, *, allow_dict_call: bool = False) -> str:
    """将单条合法 Python 表达式（含折行写法或 {"call": ...}）归一化为单行；多语句或非法返回空。"""
    if allow_dict_call and isinstance(raw_value, dict):
        raw_value = raw_value.get("call")
    if not isinstance(raw_value, str):
        return ""
    text = raw_value.strip()
    if not text:
        return ""
    if "\n" not in text:
        return text
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError:
        return ""
    normalized = ast.unparse(node).strip()
    return "" if "\n" in normalized else normalized


def _module_plan(spec_module_id: str, scaffold_module: dict, profile: dict | None,
                 acceptance_ids: list[str], *, revision: int = 1,
                 required_categories: tuple[str, ...] = REQUIRED_CATEGORIES) -> dict:
    profile_modules = (profile or {}).get("modules") or {}
    entry = profile_modules.get(spec_module_id)
    if not isinstance(entry, dict):
        entry = profile_modules.get(scaffold_module["module_id"])
    if not isinstance(entry, dict):
        raise TestgenError(
            "MISSING_TEST_INPUT",
            f"产品画像缺少模块 {spec_module_id} 的 unit_tests：没有预期输出就无法生成合格单测",
        )
    exports = {export["name"]: export for export in scaffold_module["exports"]}
    raw_cases = entry.get("unit_tests")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise TestgenError("ZERO_CASES", f"模块 {spec_module_id} 没有任何单测用例")
    waivers = []
    for index, waiver in enumerate(entry.get("waivers") or []):
        if not isinstance(waiver, dict):
            raise TestgenError("BAD_WAIVER", f"{spec_module_id} waivers[{index}] 必须是对象")
        export = str(waiver.get("export") or "")
        category = str(waiver.get("category") or "")
        reason = str(waiver.get("reason") or "").strip()
        if export not in exports:
            raise TestgenError("BAD_WAIVER", f"{spec_module_id} 豁免了不存在的导出 {export!r}")
        if category not in REQUIRED_CATEGORIES:
            raise TestgenError("BAD_WAIVER", f"{spec_module_id} 豁免类别非法：{category!r}")
        if not reason:
            raise TestgenError("BAD_WAIVER", f"{spec_module_id} 的 {export}/{category} 豁免缺少理由")
        waivers.append({"export": export, "category": category, "reason": reason})

    cases: list[dict] = []
    seen_names: set[str] = set()
    for index, raw in enumerate(raw_cases):
        if not isinstance(raw, dict):
            raise TestgenError("BAD_CASE", f"{spec_module_id} unit_tests[{index}] 必须是对象")
        export_name = str(raw.get("export") or "")
        if not export_name and len(exports) == 1:
            export_name = next(iter(exports))
        if export_name not in exports:
            raise TestgenError(
                "BAD_CASE",
                f"{spec_module_id} unit_tests[{index}] 的 export 非法：{export_name!r}",
            )
        category = str(raw.get("category") or "")
        if category not in REQUIRED_CATEGORIES:
            raise TestgenError(
                "BAD_CASE", f"{spec_module_id} unit_tests[{index}] 的 category 非法：{category!r}")
        call = _normalize_single_expr(raw.get("call"))
        if not call:
            raise TestgenError("BAD_CASE", f"{spec_module_id} unit_tests[{index}] 缺少单行 call")
        _check_call(call, scaffold_module["module_id"], index, set(exports))
        setup = raw.get('setup_calls', [])
        if not isinstance(setup, list):
            raise TestgenError('BAD_CASE', f'{spec_module_id} unit_tests[{index}] setup_calls 必须是数组')
        normalized_setup: list[str] = []
        for step in setup:
            label = f'{spec_module_id} unit_tests[{index}] setup_calls'
            if isinstance(step, str) and not step.strip():
                continue
            step_expr = _normalize_single_expr(step, allow_dict_call=True)
            if not step_expr:
                raise TestgenError('BAD_CASE', f'{label} 必须是单行调用')
            _check_call(step_expr, spec_module_id, index, set(exports))
            node = ast.parse(step_expr, mode='eval').body
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id not in exports:
                raise TestgenError('BAD_CASE', f'{label} 必须调用本模块导出')
            problems = list(_call_problems(node, scaffold_module))
            if problems:
                raise TestgenError('BAD_CASE', f'{label}：{problems[0]}')
            normalized_setup.append(ast.unparse(node))
        kinds = [key for key in ("expect", "expect_almost", "raises") if key in raw]
        if len(kinds) != 1:
            raise TestgenError(
                "BAD_CASE",
                f"{spec_module_id} unit_tests[{index}] 必须且只能给出 expect/expect_almost/raises 之一",
            )
        raw_acc = raw.get("acc")
        if raw_acc is None or raw_acc == [] or raw_acc == "":
            raw_acc = raw.get("acceptance_ids")
        if isinstance(raw_acc, str):
            acc = [raw_acc.strip()] if raw_acc.strip() else []
        elif isinstance(raw_acc, list):
            acc = [str(item).strip() for item in raw_acc if str(item).strip()]
        else:
            acc = []
        if not acc:
            raise TestgenError(
                "BAD_CASE", f"{spec_module_id} unit_tests[{index}] 缺少 acc，无法做 ACC 覆盖映射")
        unknown = [item for item in acc if item not in acceptance_ids]
        if unknown:
            raise TestgenError(
                "BAD_CASE",
                f"{spec_module_id} unit_tests[{index}] 引用了规格外的 ACC：{'、'.join(unknown)}",
            )
        case = {
            "export": export_name,
            "category": category,
            "call": call,
            "acc": acc,
            "name": str(raw.get("name") or f"{category}_{export_name}_{index + 1}"),
            "timeout_seconds": raw.get("timeout_seconds", 30),
        }
        if normalized_setup:
            case['setup_calls'] = normalized_setup
        if "expect" in raw:
            case["expect"] = raw["expect"]
        elif "expect_almost" in raw:
            case["expect_almost"] = raw["expect_almost"]
            case["places"] = int(raw.get("places", 6))
        else:
            case["raises"] = str(raw.get("raises") or "").strip()
            if not case["raises"]:
                raise TestgenError("BAD_CASE", f"{spec_module_id} unit_tests[{index}] 的 raises 为空")
            if "message" in raw:
                case["message"] = str(raw["message"])
        method = test_method_name(case)
        if method in seen_names:
            suffix = 2
            while f"{method}_{suffix}" in seen_names:
                suffix += 1
            # Suffix the slug itself: appending "_2" to any all-Chinese name
            # before slugging would turn every such collision into test_c_2.
            case["name"] = f"{method.removeprefix('test_')}_{suffix}"
            method = test_method_name(case)
        seen_names.add(method)
        case["method"] = method
        expected = repr(case.get("expect", case.get("expect_almost")))
        check = call if "raises" in case else f"self.assertEqual({call}, {expected})"
        problems = list(_call_problems(ast.parse(check, mode="eval"), scaffold_module))
        if problems:
            raise TestgenError("BAD_CASE", f"{spec_module_id} unit_tests[{index}]：{problems[0]}")
        cases.append(case)

    assertions = ((case['name'], [ast.parse(step, mode='eval').body for step in case.get('setup_calls', [])],
                   ast.parse(case['call'], mode='eval').body, kind, case[kind])
                  for case in cases for kind in ('expect', 'raises') if kind in case)
    conflict = next(_conflicts(scaffold_module, assertions), None)
    if conflict:
        raise TestgenError('BAD_CASE', conflict)
    coverage = {name: {category: 0 for category in REQUIRED_CATEGORIES} for name in exports}
    for case in cases:
        coverage[case["export"]][case["category"]] += 1
    waived = {(item["export"], item["category"]) for item in waivers}
    gaps = []
    for export_name in exports:
        for category in required_categories:
            if coverage[export_name][category] == 0 and (export_name, category) not in waived:
                gaps.append(f"{export_name}/{category}")
    if gaps:
        raise TestgenError(
            "COVERAGE_GAP",
            f"模块 {spec_module_id} 缺少 {'、'.join(gaps)} 用例；"
            "请补验收样例，或在产品画像里写明豁免理由（验收定义缺口，不能自己编预期）",
        )
    return {
        "spec_module_id": spec_module_id,
        "module_id": scaffold_module["module_id"],
        "revision": revision,
        "exports": list(exports),
        "cases": cases,
        "waivers": waivers,
        "coverage": coverage,
    }


def plan_unit_tests(spec: dict, scaffold: dict, profile: dict | None, *,
                    policy: dict | None = None) -> dict:
    """按模块规划单测用例；缺 ACC 用例或无理由豁免一律报错。"""
    acceptance_ids = [str(row.get("id")) for row in spec.get("acceptance") or []
                      if isinstance(row, dict)]
    for identifier in acceptance_ids:
        if not _ACCEPTANCE_ID.match(identifier):
            raise TestgenError("BAD_ACCEPTANCE", f"规格 ACC 编号非法：{identifier!r}")
    required = list((policy or {}).get("required_categories") or REQUIRED_CATEGORIES)
    if tuple(required) != REQUIRED_CATEGORIES:
        raise TestgenError(
            "POLICY_MISMATCH",
            f"考纲要求的类别 {required} 与生成器支持的 {list(REQUIRED_CATEGORIES)} 不一致，需先审批考纲",
        )
    spec_modules = {str(module.get("id")): module for module in spec.get("modules") or []}
    plan: dict[str, dict] = {}
    module_errors: list[TestgenError] = []
    for module in scaffold.get("modules") or []:
        if str(module.get("language") or "python") != "python":
            continue
        source_id = spec_module_id(module["module_id"])
        if source_id not in spec_modules:
            raise TestgenError(
                "MODULE_MISMATCH", f"骨架模块 {module['module_id']} 找不到对应规格模块 {source_id}")
        module_row = next((row for row in spec.get("modules") or []
                           if str(row.get("id")) == source_id), {})
        module_req_ids = {str(item) for item in module_row.get("requirement_ids") or []}
        applicable: set[str] = set()
        for row in spec.get("acceptance") or []:
            if not isinstance(row, dict):
                continue
            mapped = {str(item) for item in row.get("module_ids") or []}
            linked = source_id in mapped or str(row.get("requirement_id") or "") in module_req_ids
            if linked:
                applicable.update(acceptance_categories(row))
        if not applicable:
            applicable.update(REQUIRED_CATEGORIES)
        module_categories = tuple(cat for cat in REQUIRED_CATEGORIES if cat in applicable)
        try:
            plan[module["module_id"]] = _module_plan(
                source_id, module, profile, acceptance_ids,
                revision=int(scaffold.get("revision") or 1),
                required_categories=module_categories)
        except TestgenError as error:
            module_errors.append(error)
    if module_errors:
        if len(module_errors) == 1:
            raise module_errors[0]
        raise TestgenError(
            module_errors[0].reason,
            f"共 {len(module_errors)} 个模块单测有误（请一次性全部修正）："
            + "；".join(err.detail for err in module_errors[:20]),
        )
    return plan


def sys_path_roots(modules: list[dict]) -> list[str]:
    """由 file_path 与 import_path 反推测试需要加进 sys.path 的目录。

    例：`src/app/service.py` + `app.service` -> `src`；
        `entry.py` + `entry` -> `.`（工程根已在 sys.path）。
    """
    roots: list[str] = []
    for module in modules:
        file_parts = Path(str(module["file_path"]).replace("\\", "/")).parts
        import_parts = str(module["import_path"]).split(".")
        if file_parts[-1:] == ("__init__.py",) and import_parts[-1] != "__init__":
            file_parts = file_parts[:-1]
        prefix_len = max(0, len(file_parts) - len(import_parts))
        prefix = "/".join(file_parts[:prefix_len]) or "."
        if prefix not in roots:
            roots.append(prefix)
    return roots


def _repr(value) -> str:
    return repr(value)


def _contains_array(value) -> bool:
    return isinstance(value, list) or (
        isinstance(value, dict) and any(_contains_array(v) for v in value.values()))


def _wrap_string_constant(value: str, indent: str, max_len: int) -> list[str]:
    """把超长字符串折成 Python 隐式拼接的多行括号表达式，AST 与单行完全等价。"""
    inner_indent = indent + "    "
    budget = max(16, max_len - len(inner_indent) - 4)
    chunks: list[str] = []
    cur = ""
    for ch in value:
        cand = cur + ch
        if cur and len(repr(cand)) > budget:
            chunks.append(repr(cur))
            cur = ch
        else:
            cur = cand
    if cur or not chunks:
        chunks.append(repr(cur))
    if len(chunks) == 1:
        return [f"{indent}{chunks[0]}"]
    return [f"{indent}(", *(f"{inner_indent}{chunk}" for chunk in chunks), f"{indent})"]


def _format_ast_node(node: ast.AST, indent: str, max_len: int) -> list[str]:
    """递归格式化超长 AST 表达式，保证每行不超过 max_len 且 AST 语义完全等价。"""
    single = ast.unparse(node)
    if len(indent) + len(single) <= max_len:
        return [f"{indent}{single}"]

    child_indent = indent + "    "

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _wrap_string_constant(node.value, indent, max_len)

    if isinstance(node, ast.Call):
        func_src = ast.unparse(node.func)
        items: list[tuple[str, ast.AST]] = [("", arg) for arg in node.args]
        for kw in node.keywords:
            prefix = f"{kw.arg}=" if kw.arg is not None else "**"
            items.append((prefix, kw.value))
        if not items:
            return [f"{indent}{single}"]
        out = [f"{indent}{func_src}("]
        for prefix, val in items:
            if prefix:
                val_single = ast.unparse(val)
                if len(child_indent) + len(prefix) + len(val_single) + 1 <= max_len:
                    out.append(f"{child_indent}{prefix}{val_single},")
                else:
                    sub = _format_ast_node(val, child_indent, max_len - 1)
                    sub[0] = f"{child_indent}{prefix}{sub[0].lstrip()}"
                    sub[-1] += ","
                    out.extend(sub)
            else:
                sub = _format_ast_node(val, child_indent, max_len - 1)
                sub[-1] += ","
                out.extend(sub)
        out.append(f"{indent})")
        return out

    if isinstance(node, ast.Dict):
        if not node.keys:
            return [f"{indent}{{}}"]
        out = [f"{indent}{{"]
        for k, v in zip(node.keys, node.values):
            if k is None:
                sub = _format_ast_node(v, child_indent, max_len - 3)
                sub[0] = f"{child_indent}**{sub[0].lstrip()}"
                sub[-1] += ","
                out.extend(sub)
                continue
            k_src = ast.unparse(k)
            v_single = ast.unparse(v)
            if len(child_indent) + len(k_src) + 2 + len(v_single) + 1 <= max_len:
                out.append(f"{child_indent}{k_src}: {v_single},")
            else:
                sub = _format_ast_node(v, child_indent, max_len - 1)
                first_line = f"{child_indent}{k_src}: {sub[0].lstrip()}"
                if len(first_line) <= max_len:
                    sub[0] = first_line
                    sub[-1] += ","
                    out.extend(sub)
                else:
                    val_lines = _format_ast_node(v, child_indent + "    ", max_len)
                    out.append(f"{child_indent}{k_src}: (")
                    out.extend(val_lines)
                    out.append(f"{child_indent}),")
        out.append(f"{indent}}}")
        return out

    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if not node.elts:
            return [f"{indent}{single}"]
        opener, closer = ("[", "]") if isinstance(node, ast.List) else (
            ("(", ")") if isinstance(node, ast.Tuple) else ("{", "}"))
        out = [f"{indent}{opener}"]
        for elt in node.elts:
            sub = _format_ast_node(elt, child_indent, max_len - 1)
            sub[-1] += ","
            out.extend(sub)
        out.append(f"{indent}{closer}")
        return out

    return [f"{indent}{single}"]


def _format_expr(expr_str: str, indent: str, *, suffix: str = "") -> list[str]:
    """把单行表达式按 style_gate.MAX_LINE_LENGTH 自动安全折行。"""
    max_len = style_gate.MAX_LINE_LENGTH
    if len(indent) + len(expr_str) + len(suffix) <= max_len:
        return [f"{indent}{expr_str}{suffix}"]
    try:
        node = ast.parse(expr_str, mode="eval").body
    except SyntaxError:
        return [f"{indent}{expr_str}{suffix}"]
    lines = _format_ast_node(node, indent, max_len - len(suffix))
    lines[-1] += suffix
    return lines


def _format_import_lines(import_path: str, used: list[str], indent: str = "") -> list[str]:
    single = f"{indent}from {import_path} import {', '.join(used)}  # noqa: E402"
    if len(single) <= style_gate.MAX_LINE_LENGTH:
        return [single]
    child_indent = indent + "    "
    return [
        f"{indent}from {import_path} import (  # noqa: E402",
        *(f"{child_indent}{name}," for name in used),
        f"{indent})",
    ]


def _wrapped_call(indent: str, prefix: str, args: list[str]) -> list[str]:
    single = f"{indent}{prefix}({', '.join(args)})"
    if len(single) <= style_gate.MAX_LINE_LENGTH:
        return [single]
    lines = [f"{indent}{prefix}("]
    for arg in args:
        lines.extend(_format_expr(arg, indent + "    ", suffix=","))
    lines.append(f"{indent})")
    return lines


def build_unit_test_source(module: dict, plan: dict) -> str:
    """把一个模块的用例渲染成 `tests/test_<module>.py` 源码。"""
    exports = {export["name"]: export for export in module["exports"]}
    referenced = {case["export"] for case in plan["cases"]}
    isolated = any(case.get('setup_calls') for case in plan['cases'])
    for index, case in enumerate(plan["cases"]):
        for step in case.get('setup_calls', []):
            referenced.update(_call_names(step, module['module_id'], index))
        referenced.update(_call_names(case["call"], module["module_id"], index))
        if "raises" in case:
            name = case["raises"]
            if exports.get(name, {}).get("kind") == "exception":
                referenced.add(name)
            else:
                exception = vars(builtins).get(name)
                if not isinstance(exception, type) or not issubclass(exception, BaseException):
                    raise TestgenError("UNDEFINED_SYMBOL", f"{module['module_id']} 未声明异常 {name}")
    used = [name for name in exports if name in referenced]
    class_name = test_class_name(module)
    lines = [
        '"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。',
        "",
        f"模块：{module['module_id']}（{module['file_path']}）",
        f"骨架版本：revision {plan.get('revision', 1)}；用例来源：规格 ACC / 已批准样例。",
        '"""',
        "from __future__ import annotations",
        "",
        "import sys",
        "import unittest",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
    ]
    for root in sys_path_roots([module]):
        target = "PROJECT_ROOT" if root == "." else f'PROJECT_ROOT / "{root}"'
        lines.append(f"sys.path.insert(0, str({target}))")
    import_lines = _format_import_lines(module["import_path"], used)
    if isolated:
        lines.extend(['', 'import importlib.util', 'from unittest.mock import patch', '', ''])
    else:
        lines.extend(['', *import_lines, '', ''])
    if any(_contains_array(case.get("expect")) for case in plan["cases"]):
        lines.extend([
            "def _norm(v):",
            "    if isinstance(v, (tuple, list)):",
            "        return [_norm(item) for item in v]",
            "    if type(v) is dict:",
            "        return {key: _norm(item) for key, item in v.items()}",
            "    # 保留标量类型，避免 True、1 和 1.0 被判为相等。",
            "    return type(v), v",
            "", "",
        ])
    lines.append(f"class {class_name}(unittest.TestCase):")
    doc = f'{module["module_id"]}：{module["responsibility"]}'
    doc_lines = textwrap.wrap(doc, width=84) or [""]
    lines.append('    """')
    lines.extend(f"    {row}" for row in doc_lines)
    lines.append('    """')
    lines.append("")
    if isolated:
        lines.extend([
            '    def setUp(self):',
            f"        spec = importlib.util.find_spec({module['import_path']!r})",
            '        session = importlib.util.module_from_spec(spec)',
            '        modules = patch.dict(sys.modules, {spec.name: session})',
            '        modules.start()',
            '        self.addCleanup(modules.stop)',
            '        spec.loader.exec_module(session)',
            '',
        ])
    for case in plan["cases"]:
        lines.append(f"    def {case['method']}(self):")
        if isolated:
            lines.extend(_format_import_lines(module["import_path"], used, indent="        "))
            for step in case.get('setup_calls', []):
                lines.extend(_format_expr(step, "        "))
        if "expect" in case:
            actual, expected = case["call"], _repr(case["expect"])
            if _contains_array(case["expect"]):
                actual, expected = f"_norm({actual})", f"_norm({expected})"
            lines.extend(_wrapped_call("        ", "self.assertEqual", [actual, expected]))
        elif "expect_almost" in case:
            lines.extend(_wrapped_call(
                "        ", "self.assertAlmostEqual",
                [case["call"], _repr(case["expect_almost"]), f"places={case['places']}"]))
        else:
            if case.get("message"):
                lines.append(f"        with self.assertRaises({case['raises']}) as ctx:")
                lines.extend(_format_expr(case['call'], "            "))
                lines.extend(_wrapped_call(
                    "        ", "self.assertIn", [_repr(case["message"]), "str(ctx.exception)"]))
            else:
                lines.append(f"        with self.assertRaises({case['raises']}):")
                lines.extend(_format_expr(case['call'], "            "))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _constant_true(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value in _LITERAL_TRUE


def _only_exit_code(assert_call: ast.Call) -> bool:
    """断言是否只是围绕 exit_code（考纲禁止“只断言退出码”充数）。"""
    for node in ast.walk(assert_call):
        if isinstance(node, ast.Attribute) and node.attr == "exit_code":
            return True
        if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                and node.slice.value == "exit_code"):
            return True
    return False


def validate_unit_test_source(source: str, module: dict, plan: dict) -> list[str]:
    """静态质量检查：空断言、恒真断言、跳过测试、用例数不足都算不合格。"""
    exports = {export["name"] for export in module["exports"]}
    for index, case in enumerate(plan["cases"]):
        _check_call(case["call"], module["module_id"], index, exports)
    problems: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"单测语法错误：第 {error.lineno} 行 {error.msg}"]
    problems.extend(source_problems(source, tree, module))
    methods: list[ast.FunctionDef] = []
    skipped = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
            methods.append(node)
        if isinstance(node, ast.Attribute) and node.attr in {"skip", "skipTest", "skipIf"}:
            skipped += 1
    if not methods:
        problems.append("没有可收集的 test_* 方法")
    if skipped:
        problems.append("出现 skip/skipTest：必需测试不允许跳过")
    for method in methods:
        asserts = [node for node in ast.walk(method)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr.startswith("assert")]
        if not asserts:
            problems.append(f"{method.name} 没有任何断言")
            continue
        meaningful = 0
        for call in asserts:
            if call.func.attr in {"assertTrue", "assertFalse", "assertIsNotNone"} and call.args:
                if _constant_true(call.args[0]) or isinstance(call.args[0], ast.Constant):
                    continue
            if call.func.attr == "assertEqual" and len(call.args) == 2:
                if isinstance(call.args[0], ast.Constant) and isinstance(call.args[1], ast.Constant):
                    if call.args[0].value == call.args[1].value and call.args[0].value in _LITERAL_TRUE:
                        continue
            if _only_exit_code(call):
                continue
            meaningful += 1
        if not meaningful:
            problems.append(f"{method.name} 只有恒真断言或只断言退出码")
    expected = len(plan["cases"])
    if len(methods) < expected:
        problems.append(f"用例数不足：期望至少 {expected} 个 test_* 方法，实际 {len(methods)}")
    return problems


def require_unit_test_quality(source: str, module: dict, plan: dict) -> None:
    problems = validate_unit_test_source(source, module, plan)
    if problems:
        raise TestgenError("WEAK_TEST", f"{module['module_id']} 单测不合格：" + "；".join(problems))
    style_issues = style_gate.check_source(source, str(module.get("test_file") or "tests/test_generated.py"))
    if style_issues:
        raise TestgenError("STYLE_VIOLATION",
                           f"{module['module_id']} 单测不符合编码规范：" + style_gate.format_issues(style_issues))


def _required_categories(policy: dict | None) -> tuple[str, ...]:
    if policy:
        categories = tuple(policy.get("required_categories") or REQUIRED_CATEGORIES)
        if categories != REQUIRED_CATEGORIES:
            raise TestgenError(
                "POLICY_MISMATCH",
                f"考纲要求的类别 {list(categories)} 与生成器支持的 {list(REQUIRED_CATEGORIES)} 不一致",
            )
    return REQUIRED_CATEGORIES


def _core_acceptance_ids(spec: dict, policy: dict | None) -> list[str]:
    ids = [str(row.get("id")) for row in spec.get("acceptance") or [] if isinstance(row, dict)]
    if not policy or (policy.get("core_selection") or "all") == "all":
        return ids
    core = [str(item) for item in policy.get("core_acceptance_ids") or []]
    unknown = [item for item in core if item not in ids]
    if unknown:
        raise TestgenError("BAD_ACCEPTANCE", "核心 ACC 不在规格里：" + "、".join(unknown))
    return core


HTTP_ASSERTION_KEYS = {
    "expect_status": "status", "expect_json_contains": "json_contains",
    "expect_json_equals": "json_equals", "expect_list_contains": "list_contains",
    "expect_header": "header_contains", "expect_body_contains": "body_contains",
}
ALLOWED_EXPECTED = {
    "cli": {"stdout", "stderr", "stdout_contains", "stderr_contains",
            "stderr_nonempty", "exit_code", "exit_code_nonzero"},
    "http": {"status", "json_contains", "json_equals", "list_contains",
             "header_contains", "body_contains"},
    "page": {"status", "contains", "not_contains"},
    "browser": {"status"},
}


def web_check_external_cases(spec: dict, profile: dict) -> list[dict]:
    """把 Web 产品画像的 checks 映射为统一 external 执行用例（不改写验收含义）。"""
    valid_ids = {str(row.get("id")) for row in spec.get("acceptance") or []
                 if isinstance(row, dict) and row.get("id")}
    acceptance_hash = hashlib.sha256(json.dumps(
        spec.get("acceptance") or [], ensure_ascii=False, sort_keys=True
    ).encode("utf-8")).hexdigest()
    rows: list[dict] = []
    for check in (profile.get("web") or {}).get("checks") or []:
        if not isinstance(check, dict):
            continue
        check_id = str(check.get("id") or "")
        acc_ids = check.get("acceptance_ids") or ([check["acc"]] if check.get("acc") else [])
        if not isinstance(acc_ids, list) or not acc_ids:
            raise TestgenError("BAD_CASE", f"Web 检查 {check_id} 缺少 acceptance_ids")
        for acc in acc_ids:
            if str(acc) not in valid_ids:
                raise TestgenError("BAD_ACCEPTANCE", f"Web 检查 {check_id} 引用了规格外 ACC：{acc}")
        category = str(check.get("category") or "normal")
        if category not in REQUIRED_CATEGORIES:
            raise TestgenError("BAD_CASE", f"Web 检查 {check_id} 的 category 非法：{category}")
        kind = str(check.get("type") or "")
        if kind == "http":
            expected = {}
            for source_key, target_key in HTTP_ASSERTION_KEYS.items():
                if source_key in check:
                    expected[target_key] = check[source_key]
            if not expected:
                raise TestgenError("BAD_CASE", f"Web HTTP 检查 {check_id} 缺少可观察断言")
            execution = {"method": str(check.get("method") or "GET").upper(),
                         "path": str(check.get("path") or "/")}
            for key in ("json", "headers", "timeout"):
                if key in check:
                    execution[key] = check[key]
            row = {"executor": "http", "execution": execution, "expected": expected}
        elif kind == "page":
            expected = {"status": int(check.get("expect_status") or 200)}
            if check.get("must_contain"):
                expected["contains"] = list(check["must_contain"])
            if check.get("must_not_contain"):
                expected["not_contains"] = list(check["must_not_contain"])
            if "contains" not in expected and "not_contains" not in expected:
                raise TestgenError("BAD_CASE", f"Web 页面检查 {check_id} 缺少可观察断言")
            contract = spec.get("delivery_contract") if isinstance(
                spec.get("delivery_contract"), dict) else {}
            static_web = (str(contract.get("capability") or "") == "static_web"
                          or (contract.get("app_type") == "web"
                              and contract.get("allows_backend") is False))
            page_path = str(check.get("path") or "/")
            if static_web:
                if page_path in {"", "."}:
                    page_path = "/"
                elif not page_path.startswith("/") and not page_path.startswith(("file:", "http")):
                    page_path = "/" + page_path.lstrip("./")
            row = {"executor": "page", "execution": {"path": page_path},
                   "expected": expected}
        elif kind == "browser":
            from project_adapters import _browser_steps_problem, normalize_browser_steps
            steps = normalize_browser_steps(check)
            problem = _browser_steps_problem(steps)
            if problem:
                raise TestgenError("BAD_CASE", f"Web 浏览器检查 {check_id} 不合法：{problem}")
            execution = {"steps": steps, "timeout_ms": int(check.get("timeout_ms") or 15000)}
            from web_quality_probes import network_options
            execution.update(network_options(check))
            if "fail_on_console_error" in check:
                execution["fail_on_console_error"] = bool(check["fail_on_console_error"])
            row = {"executor": "browser", "execution": execution,
                   "expected": {"status": "passed"}}
        else:
            raise TestgenError("BAD_CASE", f"不支持的 Web 检查类型：{kind}")
        rows.append({
            "check_id": check_id, "acceptance_ids": [str(acc) for acc in acc_ids],
            "category": category, "test_ref": f"web:{check_id}",
            "oracle_ref": f"profile.web.checks.{check_id}",
            "timeout_seconds": float(check.get("timeout_seconds") or 60),
            "source_ref": f"profile.web.checks.{check_id}",
            "source_hash": acceptance_hash,
            **row,
        })
    return rows


def case_mapping_entries(spec: dict, scaffold: dict, plan: dict, *,
                         external_cases: list[dict] | None = None,
                         policy: dict | None = None) -> list[dict]:
    """把单测与外部 CLI 用例映射成 `tests/t_acc_cases.json` 的 cases。

    对齐成员 6 冻结的执行契约（`scripts/tacc/runner.py`）：
    - unit/integration 用例由 unittest 探针真实执行，`expected` 只允许 `exit_code`；
    - external 用例必须给出 `execution.command`，`expected` 只允许 stdout/stderr/exit_code；
    - 生成后做“计划覆盖”自检：每条核心 ACC 的 normal/boundary/error 都必须有
      独立的 test_ref，避免同一测试换个 category 冒充三个场景。
    """
    spec_ids = {str(row.get("id")) for row in spec.get("acceptance") or []
                if isinstance(row, dict)}
    categories = _required_categories(policy)
    categories_by_acc = acceptance_categories_map(spec, list(spec_ids))
    core = _core_acceptance_ids(spec, policy)
    counters: dict[tuple[str, str], int] = {}
    test_owners: dict[tuple[str, str], str] = {}
    entries: list[dict] = []
    acceptance_hash = hashlib.sha256(json.dumps(
        spec.get("acceptance") or [], ensure_ascii=False, sort_keys=True
    ).encode("utf-8")).hexdigest()
    for module in scaffold.get("modules") or []:
        module_plan = plan.get(module["module_id"])
        if not module_plan:
            continue
        test_module = Path(module["test_file"]).with_suffix("").as_posix().replace("/", ".")
        for case in module_plan["cases"]:
            category = case["category"]
            test_ref = f"{test_module}.{test_class_name(module)}.{case['method']}"
            for acc in case["acc"]:
                if acc not in spec_ids:
                    raise TestgenError("BAD_ACCEPTANCE", f"用例引用了规格外 ACC：{acc}")
                previous = test_owners.get((acc, test_ref))
                if previous is not None and previous != category:
                    raise TestgenError(
                        "SCENARIO_REUSED",
                        f"{test_ref} 同时冒充 {acc} 的 {previous}/{category} 场景；"
                        "同一测试不能复用来凑场景覆盖",
                    )
                test_owners[(acc, test_ref)] = category
                key = (acc, category)
                counters[key] = counters.get(key, 0) + 1
                entries.append({
                    "case_id": f"CASE-{acc}-{category.upper()}-{counters[key]:02d}",
                    "acceptance_ids": [acc],
                    "category": category,
                    "level": "unit",
                    "framework": "unittest",
                    "test_ref": test_ref,
                    "expected": {"exit_code": 0},
                    "oracle_ref": f"spec.json#{acc}",
                    "timeout_seconds": float(case.get("timeout_seconds") or 30),
                    "module_ids": [module["module_id"]],
                    "export_refs": [case["export"]],
                    "source_ref": f"spec.json#{acc}",
                    "source_hash": acceptance_hash,
                })
    for raw in external_cases or []:
        if raw.get("executor"):
            accs = raw.get("acceptance_ids") or ([raw.get("acc")] if raw.get("acc") else [])
        else:
            accs = [raw.get("acc")] if raw.get("acc") else []
        accs = [str(acc or "") for acc in accs]
        if not accs or any(acc not in spec_ids for acc in accs):
            raise TestgenError("BAD_ACCEPTANCE", f"外部用例引用了规格外 ACC：{accs!r}")
        acc = accs[0]
        category = str(raw.get("category") or "normal")
        if category not in categories:
            raise TestgenError("BAD_CASE", f"外部用例 category 非法：{category!r}")
        applicable_union: set[str] = set()
        for item in accs:
            applicable_union.update(categories_by_acc.get(item, categories))
        if category not in applicable_union:
            raise TestgenError(
                "CATEGORY_NOT_APPLICABLE",
                f"外部用例 {acc} 使用了验收已明确排除的类别 {category}")
        executor = str(raw.get("executor") or "cli").lower()
        if executor not in ALLOWED_EXPECTED:
            raise TestgenError("BAD_CASE", f"外部用例 executor 非法：{executor!r}")
        expected = raw.get("expected") or {}
        if not isinstance(expected, dict) or not expected:
            raise TestgenError("BAD_CASE", f"外部用例 {acc} 缺少结构化 expected")
        unsupported = sorted(set(expected) - ALLOWED_EXPECTED[executor])
        if unsupported:
            raise TestgenError(
                "BAD_CASE",
                f"外部用例 {acc} 含执行器不支持的断言字段：{', '.join(unsupported)}",
            )
        execution = raw.get("execution")
        if not isinstance(execution, dict):
            raise TestgenError("BAD_CASE", f"外部用例 {acc} 缺少 execution.command 描述")
        if executor == "cli":
            if not isinstance(execution.get("command"), list) or not execution["command"]:
                raise TestgenError(
                    "BAD_CASE",
                    f"外部用例 {acc} 缺少 execution.command；成员 6 的 T-ACC 必须能独立执行该命令",
                )
            normalized_execution = {
                "command": list(execution["command"]),
                **({"stdin": str(execution["stdin"])} if "stdin" in execution else {}),
            }
            # stdin_session：保留单进程连续输入与逐步断言字段
            for key in ("mode", "stdin_steps", "eof", "state_scope"):
                if key in execution:
                    normalized_execution[key] = execution[key]
        elif executor == "http":
            if str(execution.get("method") or "") not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                raise TestgenError("BAD_CASE", f"HTTP 用例 {acc} 的 method 非法")
            if not str(execution.get("path") or "").startswith("/"):
                raise TestgenError("BAD_CASE", f"HTTP 用例 {acc} 的 path 必须以 / 开头")
            if not {"json_contains", "json_equals", "list_contains",
                    "body_contains", "header_contains"} & set(expected) and "status" not in expected:
                raise TestgenError("BAD_CASE", f"HTTP 用例 {acc} 缺少可观察断言")
            normalized_execution = dict(execution)
        elif executor == "page":
            if not str(execution.get("path") or "/").startswith("/"):
                raise TestgenError("BAD_CASE", f"页面用例 {acc} 的 path 必须以 / 开头")
            if not {"contains", "not_contains"} & set(expected):
                raise TestgenError("BAD_CASE", f"页面用例 {acc} 缺少可观察断言")
            normalized_execution = {"path": str(execution.get("path") or "/")}
        else:
            steps = execution.get("steps")
            if not isinstance(steps, list) or not steps:
                raise TestgenError("BAD_CASE", f"浏览器用例 {acc} 缺少 steps")
            from project_adapters import _browser_steps_problem
            problem = _browser_steps_problem(steps)
            if problem:
                raise TestgenError("BAD_CASE", f"浏览器用例 {acc} 不合法：{problem}")
            from web_quality_probes import network_options
            try:
                network_options(execution)
            except ValueError as exc:
                raise TestgenError("BAD_CASE", str(exc)) from exc
            normalized_execution = dict(execution)
        test_ref = str(raw.get("test_ref") or "")
        if len(test_ref) < 3:
            raise TestgenError("BAD_CASE", f"外部用例 {acc} 缺少可追溯的 test_ref")
        for item in accs:
            previous = test_owners.get((item, test_ref))
            if previous is not None and previous != category:
                raise TestgenError(
                    "SCENARIO_REUSED",
                    f"外部用例 {test_ref} 同时冒充 {item} 的 {previous}/{category} 场景",
                )
            test_owners[(item, test_ref)] = category
        key = (acc, category)
        counters[key] = counters.get(key, 0) + 1
        entry = {
            "case_id": f"CASE-{acc}-{category.upper()}-{counters[key]:02d}",
            "acceptance_ids": list(dict.fromkeys(accs)),
            "category": category,
            "level": "external",
            "framework": "unittest",
            "test_ref": test_ref,
            "expected": expected,
            "oracle_ref": raw.get("oracle_ref", f"spec.json#{acc}"),
            "timeout_seconds": float(raw.get("timeout_seconds") or 120),
            "execution": normalized_execution,
        }
        if executor != "cli":
            entry["executor"] = executor
        entry.setdefault("source_ref", f"spec.json#{acc}")
        entry.setdefault("source_hash", acceptance_hash)
        for optional in ("source_ref", "source_hash"):
            if raw.get(optional):
                entry[optional] = str(raw[optional])
        entries.append(entry)

    missing_acc = [acc for acc in core
                   if not any(acc in entry["acceptance_ids"] for entry in entries)]
    if missing_acc:
        raise TestgenError("ACC_GAP", "以下核心 ACC 没有任何可执行用例：" + "、".join(missing_acc))
    planned = {(acc, entry["category"]) for entry in entries
               for acc in entry["acceptance_ids"] if acc in core}
    missing_scenarios = [
        f"{acc}:{category}"
        for acc in core
        for category in categories_by_acc.get(acc, categories)
        if (acc, category) not in planned
    ]
    if missing_scenarios:
        raise TestgenError(
            "COVERAGE_GAP",
            "以下核心 ACC 场景没有独立用例（成员 6 的覆盖检查会直接判失败）："
            + "、".join(missing_scenarios),
        )
    return entries


def build_case_mapping_document(entries: list[dict]) -> dict:
    return {"schema_version": "1.0", "cases": entries}


def validate_case_mapping(document: dict) -> list[str]:
    from scaffold_contract import validate_contract

    return validate_contract(document, "test-case.schema.json")


def write_case_mapping(path: str | Path, document: dict) -> Path:
    problems = validate_case_mapping(document)
    if problems:
        raise TestgenError("BAD_MAPPING", f"用例映射不符合 Schema：{problems[0]}")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return target
