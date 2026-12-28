"""成员 3 · 阶段 1：把已确认的设计规格编译成工程骨架契约与成品清单草稿。

输入：
- `spec.json`：需求模块产出的设计规格（`contracts/v2/spec.schema.json`）；
- 可选「产品画像」：从规格验收标准中抽取的机器可读装配输入（产品类型、启动绑定、
  使用示例、用户剧本）。真实模型路径也可以由装配 Agent 直接读规格生成。

输出：
- `scaffold_contract.json`：目录树、兄弟模块公开签名与允许 import 关系、单测/集成测试
  布局、公共异常退出码、入口与 AST 防套壳必查清单（`contracts/v2/scaffold-contract.schema.json`）；
- `app_manifest.json`：`stage=draft` 的成品使用说明书（`contracts/v2/app-manifest.schema.json`），
  阶段 3 装配并通过验收后由 assembly 填实为 `verified`。

设计口径：
- 只依赖规格数据，不写死任何产品名、文件名或业务关键词；
- 所有路径都相对工程根目录，拒绝绝对路径、盘符与 `..`；
- 契约写盘前必须通过对应 JSON Schema 自检，不合格直接失败，不静默放过。
"""

from __future__ import annotations

import ast
import builtins
import copy
import hashlib
import keyword
import json
import posixpath
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "v2"
DEFAULT_TEST_DIR = "tests"
DEFAULT_ENTRY_FILE = "main.py"
DEFAULT_MANIFEST_PATH = "app_manifest.json"
DEFAULT_PACKAGE_ROOT = "src"
DEFAULT_FRAMEWORK = "unittest"
SCHEMA_DIR = Path(__file__).resolve().parents[3] / "contracts" / "v2"

_SAFE_RELATIVE = re.compile(r"^(?!/|[A-Za-z]:)(?!.*\.\.)[^\x00]+$")
_MODULE_ID = re.compile(r"^MOD-[A-Za-z0-9_-]+$")
_ACCEPTANCE_ID = re.compile(r"^ACC-[A-Za-z0-9_-]+$")


class ScaffoldError(Exception):
    """骨架生成失败原因：MISSING_INTERFACES / MULTI_PYTHON_PATH / SCHEMA_INVALID 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_json(path: str | Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ScaffoldError("BAD_JSON", f"期望 JSON 对象：{path}")
    return data


def _clean_relative(raw: str, label: str = "路径") -> str:
    """统一成 posix 相对路径，并拒绝越界写法。"""
    value = str(raw).replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    if not value or not _SAFE_RELATIVE.match(value):
        raise ScaffoldError("UNSAFE_PATH", f"{label}必须是相对工程根目录的路径：{raw!r}")
    from file_scope import normalize
    try:
        return normalize(value)
    except ValueError as exc:
        raise ScaffoldError('UNSAFE_PATH', f'{label}包含非法路径：{raw!r}') from exc


def _slug(text: str, fallback: str = "module") -> str:
    value = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    if not value:
        value = fallback
    if value[0].isdigit():
        value = f"m_{value}"
    return value


def _schema_document(name: str, _cache: dict | None = None) -> dict:
    cache = _cache if _cache is not None else {}
    if name in cache:
        return cache[name]
    path = SCHEMA_DIR / name
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ScaffoldError("SCHEMA_UNREADABLE", f"{name}: {error}") from None
    cache[name] = schema
    return schema


def _inline_refs(node, cache: dict):
    """把跨文件 `$ref` 展开成本地节点，避免校验依赖网络或解析器版本。"""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and not ref.startswith("#"):
            file_name, _, fragment = ref.partition("#")
            target = copy.deepcopy(_schema_document(file_name, cache))
            for part in [item for item in fragment.split("/") if item]:
                target = target[part]
            return _inline_refs(target, cache)
        return {key: _inline_refs(value, cache) for key, value in node.items()}
    if isinstance(node, list):
        return [_inline_refs(item, cache) for item in node]
    return node


def preflight_check_validator():
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise ScaffoldError("SCHEMA_VALIDATOR_MISSING", "jsonschema") from exc
    return Draft202012Validator


def validate_contract(payload: dict, schema_name: str, *, strict_validator=True) -> list[str]:
    try:
        Draft202012Validator = preflight_check_validator()
    except ScaffoldError:
        if strict_validator:
            raise
        return []
    schema = _inline_refs(_schema_document(schema_name), {})
    errors = sorted(Draft202012Validator(schema).iter_errors(payload), key=str)
    return [f"{error.json_path}: {error.message}" if error.path else error.message for error in errors]


def require_valid(payload: dict, schema_name: str, label: str, *, strict_validator=True) -> None:
    errors = validate_contract(payload, schema_name, strict_validator=strict_validator)
    if errors:
        raise ScaffoldError("SCHEMA_INVALID", f"{label}不符合 {schema_name}：{errors[0]}")


def _spec_modules(spec: dict) -> list[dict]:
    modules = spec.get("modules")
    if not isinstance(modules, list) or not modules:
        raise ScaffoldError("MISSING_MODULES", "规格没有 modules，无法生成骨架契约")
    result = []
    seen: set[str] = set()
    for index, module in enumerate(modules):
        if not isinstance(module, dict):
            raise ScaffoldError("BAD_MODULE", f"modules[{index}] 必须是对象")
        module_id = str(module.get("id") or "").strip()
        if not module_id:
            raise ScaffoldError("BAD_MODULE", f"modules[{index}] 缺少 id")
        if module_id in seen:
            raise ScaffoldError("DUPLICATE_MODULE", f"模块 id 重复：{module_id}")
        seen.add(module_id)
        result.append(module)
    return result


def _spec_acceptance_ids(spec: dict) -> list[str]:
    rows = spec.get("acceptance") or []
    if not isinstance(rows, list) or not rows:
        raise ScaffoldError("MISSING_ACCEPTANCE", "规格缺少 acceptance 验收项")
    ids: list[str] = []
    for index, row in enumerate(rows):
        identifier = row.get("id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or not _ACCEPTANCE_ID.match(identifier):
            raise ScaffoldError("BAD_ACCEPTANCE", f"acceptance[{index}].id 非法：{identifier!r}")
        if identifier not in ids:
            ids.append(identifier)
    return ids


def _module_id(spec_module_id: str) -> str:
    value = f"MOD-{spec_module_id}"
    if not _MODULE_ID.match(value):
        raise ScaffoldError("BAD_MODULE_ID", f"无法映射成 MOD-* 编号：{spec_module_id!r}")
    return value


ASSET_SUFFIXES = {".html": "html", ".css": "css", ".js": "javascript"}


def _module_language(file_path: str) -> str:
    suffix = Path(str(file_path)).suffix.lower()
    if suffix == ".py":
        return "python"
    return ASSET_SUFFIXES.get(suffix, "python")


def _module_write_paths(module: dict, app_type: str) -> list[str]:
    paths = []
    for raw in module.get("write_paths") or []:
        path = _clean_relative(raw, "write_paths")
        suffix = Path(path).suffix.lower()
        if suffix == ".py" or (app_type == "web" and suffix in ASSET_SUFFIXES):
            if path not in paths:
                paths.append(path)
    return paths


def _web_asset_dir_files(module: dict) -> list[str]:
    """当 Web 前端模块只声明了目录路径（如 web/）且无 Python 接口时，展开为标准静态资源文件。"""
    if module.get("interfaces"):
        return []
    dirs: list[str] = []
    for raw in module.get("write_paths") or []:
        text = str(raw or "").strip()
        if not text:
            continue
        cleaned = _clean_relative(text, "write_paths")
        if text.endswith(("/", "\\")) or not Path(cleaned).suffix:
            if cleaned not in dirs:
                dirs.append(cleaned)
    if not dirs:
        return []
    root = dirs[0].rstrip("/")
    return [f"{root}/index.html", f"{root}/app.css", f"{root}/app.js"]


def _module_files(module: dict, package: str, app_type: str = "cli") -> list[str]:
    """模块绑定的文件清单：首个为主文件，其余为 Web 资源附加文件。

    一个模块只能有一个 Python 源文件；Web 场景允许同一模块声明多个页面或
    静态资源（例如多页面 HTML），由主文件与 additional_files 一并交付。
    """
    paths = _module_write_paths(module, app_type)
    python_paths = [p for p in paths if p.lower().endswith(".py")]
    if len(python_paths) > 1:
        raise ScaffoldError(
            "MULTI_PYTHON_PATH",
            f"模块 {module.get('id')} 绑定了多个 Python 文件（{'、'.join(python_paths)}）；"
            "一个模块只能有一个 Python 源码文件，请先在规格里拆开",
        )
    if len(paths) > 1 and not (app_type == "web" and len(python_paths) <= 1):
        raise ScaffoldError(
            "MULTI_PATH",
            f"模块 {module.get('id')} 绑定了多个文件（{'、'.join(paths)}）；"
            "一个模块对应一个源码文件，请先在规格里拆开",
        )
    if paths:
        if python_paths:
            primary = python_paths[0]
            return [primary, *[p for p in paths if p != primary]]
        if app_type != "web" and not paths[0].lower().endswith(".py"):
            raise ScaffoldError(
                "UNSUPPORTED_FILE", f"模块 {module.get('id')} 只能绑定 .py 文件：{paths[0]}")
        return paths
    if app_type == "web":
        asset_files = _web_asset_dir_files(module)
        if asset_files:
            return asset_files
    return [f"{DEFAULT_PACKAGE_ROOT}/{package}/{_slug(module.get('id') or module.get('name'))}.py"]


def _parse_interface(interface, module_label: str, module: dict | None = None,
                     *, strict: bool = False) -> dict:
    """把规格里的接口描述（字符串或对象）归一成带参数/返回/错误契约的 exports 条目。"""
    module = module or {}
    description = ""
    raw_input = ""
    input_contract = ""
    output_contract = ""
    errors: list[str] = []
    caller = "应用层"
    if isinstance(interface, dict):
        name = str(interface.get("name") or "").strip()
        signature = str(interface.get("signature") or "").strip()
        description = str(interface.get("description") or interface.get("output") or "").strip()
        raw_input = str(interface.get("input") or "").strip()
        input_contract = str(interface.get("input_contract") or "").strip()
        output_contract = str(interface.get("output_contract") or interface.get("output") or "").strip()
        caller = str(interface.get("caller") or caller)
        if isinstance(interface.get("errors"), list):
            errors = [str(item) for item in interface["errors"] if str(item).strip()]
        if not signature:
            params = raw_input
            signature = f"{name}({params})" if params else f"{name}()"
    else:
        text = str(interface).strip()
        head = re.sub(r"^(?:async\s+def|def|class)\s+", "", text).strip()
        match = re.match(r"^([A-Za-z_]\w*)\s*(\(.*\))?", head)
        if not text or not match:
            raise ScaffoldError("BAD_INTERFACE", f"模块 {module_label} 的接口无法解析：{text!r}")
        name = match.group(1)
        signature = text
    if not name:
        raise ScaffoldError("BAD_INTERFACE", f"模块 {module_label} 的接口缺少名称")
    if (keyword.iskeyword(name) or name in vars(builtins)
            or name.startswith("__") or name.endswith("__")):
        if strict:
            raise ScaffoldError(
                "BAD_INTERFACE",
                f"模块 {module_label} 的严格契约接口名非法（不能使用关键字或内置名）：{name!r}")
        suffix = re.search(r"\d+$", module_label)
        name = "handle" + (suffix.group().zfill(2) if suffix else _slug(module_label))
        signature = f"{name}(payload)"
        description = "单个业务输入，返回模块职责规定的结果"
    if re.search(r"Error$|Exception$", name):
        kind = "exception"
    elif name[0].isupper():
        kind = "class"
    else:
        kind = "function"
    export = {"name": name, "kind": kind, "signature": signature}
    if description:
        export["description"] = description
    if kind == "function":
        if strict:
            _require_strict_contract(export, interface, module, name=name,
                                     raw_input=raw_input, input_contract=input_contract,
                                     output_contract=output_contract, description=description)
            export["contract_source"] = "strict_spec"
        else:
            signature = _normalize_contract_signature(export, module, raw_input=raw_input,
                                                      description=description, caller=caller)
            export["signature"] = signature
            export["contract_source"] = "legacy_compat_pending"
        signature = export["signature"]
        params, returns = _signature_contract(signature, name, raw_input=raw_input,
                                              input_contract=input_contract,
                                              output_contract=output_contract,
                                              description=description)
        if strict and (returns.get("type") == "pending"
                       or any(p.get("type") == "pending" for p in params)):
            raise ScaffoldError(
                "AMBIGUOUS_INTERFACE",
                f"模块 {module_label} 严格契约导出 {name} 存在未声明类型（pending）")
        export["params"] = params
        export["returns"] = returns
        export["errors"] = errors if strict or errors else _inferred_errors(description, output_contract)
        export["caller"] = caller
        export["input_contract"] = input_contract or raw_input or "由 params 描述"
        export["output_contract"] = output_contract or description or "由 returns 描述"
    return export


def _require_strict_contract(export: dict, interface, module: dict, *, name: str,
                             raw_input: str, input_contract: str, output_contract: str,
                             description: str) -> None:
    signature = str(export.get("signature") or "").strip()
    if not signature or "->" not in signature or "(" not in signature:
        raise ScaffoldError(
            "AMBIGUOUS_INTERFACE",
            f"模块 {module.get('id')} 导出 {name} 必须声明完整参数类型和返回类型签名")
    try:
        func = ast.parse(f"def {signature}:\n    pass\n").body[0]
    except SyntaxError:
        raise ScaffoldError("BAD_SIGNATURE", f"{name} 的签名非法：{signature!r}") from None
    args = func.args.posonlyargs + func.args.args + func.args.kwonlyargs
    missing_types = [arg.arg for arg in args if arg.annotation is None]
    if func.args.vararg is not None and func.args.vararg.annotation is None:
        missing_types.append(func.args.vararg.arg)
    if func.args.kwarg is not None and func.args.kwarg.annotation is None:
        missing_types.append(func.args.kwarg.arg)
    if missing_types:
        raise ScaffoldError(
            "AMBIGUOUS_INTERFACE",
            f"模块 {module.get('id')} 导出 {name} 的参数缺少类型：{'、'.join(missing_types)}")
    if func.returns is None:
        raise ScaffoldError("AMBIGUOUS_INTERFACE",
                            f"模块 {module.get('id')} 导出 {name} 缺少返回类型")
    if not input_contract.strip() or not output_contract.strip():
        raise ScaffoldError("AMBIGUOUS_INTERFACE",
                            f"模块 {module.get('id')} 导出 {name} 缺少输入/输出契约说明")
    if not isinstance(interface, dict) or "errors" not in interface or not isinstance(interface["errors"], list):
        raise ScaffoldError("AMBIGUOUS_INTERFACE",
                            f"模块 {module.get('id')} 导出 {name} 必须声明 errors 数组")


def _normalize_contract_signature(export: dict, module: dict, *, raw_input: str = "",
                                  description: str = "", caller: str = "") -> str:
    name = export["name"]
    signature = export["signature"]
    context = " ".join([
        str(module.get("responsibility") or ""), str(module.get("name") or ""),
        " ".join(str(x) for x in (module.get("acceptance_items") or [])),
        raw_input, description,
    ])
    if signature in (f"{name}({{payload}})", f"{name}(payload)", f"{name}(payload: str)"):
        text_context = any(token in context for token in (
            "终端", "命令行", "CLI", "文本", "表达式", "字符串", "stdout", "stderr", "输入"))
        if not text_context:
            raise ScaffoldError(
                "AMBIGUOUS_INTERFACE",
                f"模块 {module.get('id')} 导出 {name}(payload) 未定义 payload 结构与返回语义")
        if "表达式" in context:
            signature = f"{name}(payload: str) -> str"
            if not export.get("description") or export["description"].startswith("单个业务输入"):
                export["description"] = "输入表达式原文，返回显示文本，不额外添加首尾空白"
        else:
            signature = f"{name}(payload: str)"
    elif signature == f"{name}(无参数)":
        signature = f"{name}()"
    return signature


def _inferred_errors(description: str, output_contract: str = "") -> list[str]:
    text = f"{description} {output_contract}"
    if re.search(r"失败|错误|异常|报错|无效|非法", text or ""):
        return ["ValueError"]
    return []


def _signature_contract(signature: str, name: str, *, raw_input: str,
                        input_contract: str, output_contract: str,
                        description: str) -> tuple[list[dict], dict]:
    text = signature.removeprefix("def ").strip()
    try:
        tree = ast.parse(f"def {text}:\n    pass\n")
        func = tree.body[0]
    except SyntaxError:
        raise ScaffoldError("BAD_SIGNATURE", f"{name} 的签名不是合法 Python 签名：{signature!r}") from None
    params: list[dict] = []
    posonly = func.args.posonlyargs
    positional = posonly + func.args.args
    defaults: list[Any] = [None] * (len(positional) - len(func.args.defaults)) + list(func.args.defaults)
    for index, (arg, default) in enumerate(zip(positional, defaults)):
        annotation = ast.unparse(arg.annotation) if arg.annotation else ""
        kind = "positional_only" if index < len(posonly) else "positional_or_keyword"
        entry = {
            "name": arg.arg,
            "type": annotation or "pending",
            "required": default is None,
            "kind": kind,
            "description": input_contract or raw_input or "业务输入参数",
        }
        if default is not None:
            entry["default"] = ast.unparse(default)
        params.append(entry)
    if func.args.vararg is not None:
        arg = func.args.vararg
        params.append({
            "name": arg.arg,
            "type": ast.unparse(arg.annotation) if arg.annotation else "pending",
            "required": False,
            "kind": "var_positional",
            "description": input_contract or "可变位置参数",
        })
    for arg, default in zip(func.args.kwonlyargs, func.args.kw_defaults):
        entry = {
            "name": arg.arg,
            "type": ast.unparse(arg.annotation) if arg.annotation else "pending",
            "required": default is None,
            "kind": "keyword_only",
            "description": input_contract or "仅关键字参数",
        }
        if default is not None:
            entry["default"] = ast.unparse(default)
        params.append(entry)
    if func.args.kwarg is not None:
        arg = func.args.kwarg
        params.append({
            "name": arg.arg,
            "type": ast.unparse(arg.annotation) if arg.annotation else "pending",
            "required": False,
            "kind": "var_keyword",
            "description": input_contract or "可变关键字参数",
        })
    return_type = ast.unparse(func.returns) if func.returns else "pending"
    returns = {
        "type": return_type,
        "description": output_contract or description or "函数处理结果",
    }
    return params, returns


def _module_exports(module: dict, *, strict: bool = False) -> list[dict]:
    interfaces = module.get("interfaces") or []
    if not isinstance(interfaces, list) or not interfaces:
        raise ScaffoldError(
            "MISSING_INTERFACES",
            f"模块 {module.get('id')} 没有 interfaces：无法确定公开签名，也无法为单测提供断言来源（验收定义缺口）",
        )
    exports: list[dict] = []
    seen: set[str] = set()
    for interface in interfaces:
        export = _parse_interface(interface, str(module.get("id") or ""), module=module,
                                  strict=strict)
        if export["name"] in seen:
            continue
        seen.add(export["name"])
        exports.append(export)
    return exports


def _import_path(file_path: str) -> str:
    parts = list(Path(file_path).with_suffix("").parts)
    if parts and parts[0] == DEFAULT_PACKAGE_ROOT:
        parts = parts[1:]
    return ".".join(parts)


def _test_file_path(test_dir: str, file_path: str, used: set[str]) -> str:
    stem = Path(file_path).stem
    candidate = f"{test_dir}/test_{stem}.py"
    if candidate in used:
        parent = Path(file_path).parent.name
        candidate = f"{test_dir}/test_{_slug(parent)}_{stem}.py"
    used.add(candidate)
    return candidate


_DB_SPEC_HINTS = (
    "sqlite", "sqlite3", "sql", "database", "数据库", "建表", "表结构", "schema", "ddl", "持久化",
)
_DATA_LAYER_HINTS = (
    "sqlite", "sql", "db", "database", "schema", "storage", "store", "repo",
    "repository", "model", "models", "init_db", "get_conn", "connect",
    "数据层", "数据库", "存储", "建表", "表结构", "持久化", "数据访问", "初始化",
)


def identify_shared_schema_owner(spec: dict | None, scaffold: dict | None) -> dict | None:
    """识别多模块共享数据库/SQLite 时的唯一 Schema 负责模块（如数据层 M-01）。"""
    modules = [m for m in ((scaffold or {}).get("modules") or [])
               if isinstance(m, dict) and m.get("language", "python") == "python"]
    if len(modules) < 2:
        return None
    spec_text_parts = [str((spec or {}).get("architecture") or "")]
    for dec in (spec or {}).get("decisions") or []:
        if isinstance(dec, dict):
            spec_text_parts.extend(str(dec.get(k) or "") for k in ("scope", "choice", "reason"))
    for mod in (spec or {}).get("modules") or []:
        if isinstance(mod, dict):
            spec_text_parts.extend(str(mod.get(k) or "") for k in ("name", "responsibility"))
    for mod in modules:
        spec_text_parts.append(str(mod.get("responsibility") or ""))
        spec_text_parts.append(str(mod.get("file_path") or ""))
    joined = " ".join(spec_text_parts).lower()
    if not any(hint in joined for hint in _DB_SPEC_HINTS):
        return None
    storage = "sqlite" if "sqlite" in joined else "database"
    in_degree: dict[str, int] = {str(m.get("module_id") or ""): 0 for m in modules}
    for mod in modules:
        for dep in mod.get("allowed_imports") or []:
            if dep in in_degree:
                in_degree[dep] += 1
    best_mod = None
    best_score = -1
    for idx, mod in enumerate(modules):
        mid = str(mod.get("module_id") or "")
        exports = [str(e.get("name") or "") for e in (mod.get("exports") or []) if isinstance(e, dict)]
        blob = " ".join([
            mid, str(mod.get("file_path") or ""), str(mod.get("import_path") or ""),
            str(mod.get("responsibility") or ""), " ".join(exports),
        ]).lower()
        score = 0
        if not (mod.get("allowed_imports") or []):
            score += 10
        if any(hint in blob for hint in _DATA_LAYER_HINTS):
            score += 8
        score += 2 * in_degree.get(mid, 0)
        if idx == 0 or mid.endswith("M-01"):
            score += 1
        if score > best_score:
            best_score = score
            best_mod = mod
    if best_mod is None or best_score < 11:
        return None
    return {
        "module_id": str(best_mod["module_id"]),
        "file_path": str(best_mod["file_path"]),
        "import_path": str(best_mod["import_path"]),
        "exports": [str(e.get("name") or "") for e in (best_mod.get("exports") or []) if isinstance(e, dict)],
        "storage": storage,
    }


def shared_schema_prompt_rule(spec: dict | None, scaffold: dict | None, module: dict | None) -> str:
    """生成防多模块 SQLite/数据库表结构漂移的统一 Schema 约束提示。"""
    if not isinstance(module, dict) or module.get("language", "python") != "python":
        return ""
    owner = identify_shared_schema_owner(spec, scaffold)
    if not owner:
        return ""
    if str(module.get("module_id") or "") == owner["module_id"]:
        return (
            f"【共享 Schema 唯一来源】本模块（{owner['module_id']} / {owner['file_path']}）是全工程 "
            f"{owner['storage']} 表结构的唯一权威定义层：请集中定义并导出统一的建表 DDL（CREATE TABLE IF NOT EXISTS ...）、"
            "完整列类型与约束（NOT NULL/UNIQUE/CHECK/FOREIGN KEY）以及数据库连接/初始化接口，供其他业务模块直接复用。"
        )
    exports_hint = f"（可用导出：{', '.join(owner['exports'][:10])}）" if owner["exports"] else ""
    return (
        f"【禁止重复建表】全工程 {owner['storage']} 表结构唯一来源为 {owner['module_id']}"
        f"（{owner['file_path']}，导入路径 {owner['import_path']}）{exports_hint}。"
        f"严禁在本模块独立编写 CREATE TABLE / DDL 建表语句或另起一套列约束定义；"
        f"必须直接 import 并复用 {owner['import_path']} 提供的统一 Schema、表初始化与数据库连接接口，避免多模块表结构漂移。"
    )


def _bind_shared_schema_imports(spec: dict, modules: list[dict]) -> None:
    """当工程存在无上游依赖的共享数据层（如 M-01）时，授权其余业务 Python 模块导入该数据层。"""
    owner = identify_shared_schema_owner(spec, {"modules": modules})
    if not owner:
        return
    owner_mod = next((m for m in modules if m.get("module_id") == owner["module_id"]), None)
    if not owner_mod or owner_mod.get("allowed_imports"):
        return
    for mod in modules:
        if mod.get("language", "python") != "python":
            continue
        if mod["module_id"] == owner["module_id"]:
            continue
        if owner["module_id"] not in mod["allowed_imports"]:
            mod["allowed_imports"].append(owner["module_id"])


def _check_import_graph(modules: list[dict]) -> None:
    known = {module["module_id"] for module in modules}
    for module in modules:
        for ref in module["allowed_imports"]:
            if ref not in known:
                raise ScaffoldError(
                    "UNKNOWN_IMPORT",
                    f"{module['module_id']} 允许 import 了不存在的模块 {ref}",
                )
        if module["module_id"] in module["allowed_imports"]:
            raise ScaffoldError("SELF_IMPORT", f"{module['module_id']} 不能 import 自己")
    graph = {module["module_id"]: list(module["allowed_imports"]) for module in modules}
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        if any(visit(dep) for dep in graph.get(node, [])):
            return True
        state[node] = 2
        return False

    if any(visit(node) for node in graph):
        raise ScaffoldError("IMPORT_CYCLE", "模块依赖存在环，无法生成骨架契约")


def _directories(paths: list[str], test_dir: str) -> list[str]:
    found: set[str] = {test_dir}
    for path in paths:
        parent = posixpath.dirname(path)
        while parent and parent not in found:
            found.add(parent)
            parent = posixpath.dirname(parent)
    return sorted(item for item in found if item and item != ".")


def _root_package(file_paths: list[str]) -> str:
    parents = [posixpath.dirname(path) for path in file_paths]
    parents = [parent for parent in parents if parent]
    if not parents:
        return "."
    try:
        common = posixpath.commonpath(parents)
    except ValueError:  # pragma: no cover - posixpath 在 Windows 上仍按 / 处理
        return "."
    return common or "."


def _package_name(spec: dict, package: str | None) -> str:
    if package:
        return _slug(package, "app")
    spec_id = str(spec.get("spec_id") or "app")
    value = re.sub(r"^SPEC[-_]?", "", spec_id, flags=re.I)
    return _slug(value, "app")


def web_entry_url(contract: dict) -> str:
    entry = str(contract.get("entry") or "").strip()
    if (contract.get("app_type") == "web" and contract.get("allows_backend") is True
            and entry.startswith(("http://", "https://"))):
        return entry
    return ""


def python_entry_script(command) -> str:
    # POSIX 转义会吞掉 Windows 路径中的反斜杠，掩盖越界路径。
    if isinstance(command, str):
        try:
            argv = [arg[1:-1] if arg.startswith(('"', "'")) else arg
                    for arg in shlex.split(command, posix=False)]
        except ValueError:
            return ""
    elif isinstance(command, list):
        argv = list(map(str, command))
    else:
        return ""
    if not argv or argv[0].lower() not in {"python", "python3", "py", "{python}"}:
        return ""
    for arg in argv[1:]:
        if arg in {"-m", "-c"}:
            return ""
        if arg.startswith("-"):
            continue
        return _clean_relative(arg, "入口文件") if arg.lower().endswith(".py") else ""
    return ""


def _concrete_entry_path(raw: object, suffix: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    if (text.startswith(("http://", "https://")) or text.startswith("/")
            or re.match(r"^[A-Za-z]:", text)):
        return text
    if any(ch.isspace() for ch in text) or text.endswith("/"):
        return ""
    cleaned = _clean_relative(text, "入口文件")
    if not cleaned.lower().endswith(suffix):
        return ""
    return cleaned if "/" in cleaned or "." in cleaned.rsplit("/", 1)[-1] else ""


def delivery_entry_file(contract: dict) -> str:
    app_type = str(contract.get("app_type") or "")
    static_web = app_type == "web" and not contract.get("allows_backend", False)
    fallback = "index.html" if static_web else DEFAULT_ENTRY_FILE
    if not web_entry_url(contract):
        candidate = _concrete_entry_path(contract.get("entry"), ".html" if static_web else ".py")
        return candidate or fallback
    script = python_entry_script(contract.get("start"))
    if script:
        return script
    for artifact in contract.get("required_artifacts") or []:
        if isinstance(artifact, str) and artifact.lower().endswith(".py"):
            try:
                return _clean_relative(artifact, "入口文件")
            except ScaffoldError:
                continue
    return fallback


def _static_file_owners(modules):
    """Keep one physical scaffold row per entry, retaining the individual task scopes."""
    owners = {}
    for row in modules:
        path = row["file_path"]
        owner = owners.setdefault(path, row)
        if owner is row:
            continue
        if row["language"] == "python" or owner["language"] != row["language"]:
            raise ScaffoldError("PATH_CONFLICT", path)
        if "shared_tasks" not in owner:
            owner["shared_tasks"] = [copy.deepcopy(owner)]
        owner["shared_tasks"].append(row)
        for key in ("acceptance_ids", "requirement_ids"):
            owner[key] = list(dict.fromkeys(owner[key] + row[key]))
        paths = list(dict.fromkeys(
            p for task in owner["shared_tasks"]
            for p in task.get("owned_paths") or [path, *task.get("additional_files", [])]))
        if len(paths) > 1:
            owner["additional_files"] = [p for p in paths if p != path]
    return list(owners.values())


def build_scaffold_contract(
    spec: dict,
    *,
    package: str | None = None,
    revision: int = 1,
    revision_reason: str | None = None,
    created_at: str | None = None,
    test_dir: str = DEFAULT_TEST_DIR,
    entry_file: str = DEFAULT_ENTRY_FILE,
    manifest_path: str = DEFAULT_MANIFEST_PATH,
    framework: str = DEFAULT_FRAMEWORK,
    physical_assets: bool = False,
) -> dict:
    """规格 -> 骨架契约（`scaffold_contract.json` 的内存结构）。"""
    spec_id = str(spec.get("spec_id") or "")
    if not spec_id or not re.match(r"^SPEC-[A-Za-z0-9_-]+$", spec_id):
        raise ScaffoldError("BAD_SPEC_ID", f"规格 spec_id 非法：{spec_id!r}")
    if type(revision) is not int or revision < 1:
        raise ScaffoldError("BAD_REVISION", f"revision 必须是从 1 开始的整数：{revision!r}")
    if framework not in ("unittest", "pytest"):
        raise ScaffoldError("BAD_FRAMEWORK", f"不支持的测试框架：{framework!r}")

    spec_modules = _spec_modules(spec)
    _spec_acceptance_ids(spec)
    v2 = bool(spec.get("parent_snapshot_ref") or "layout_mode" in spec or "data_layer" in spec
              or any(m.get("scope_kind", "file") != "file" or m.get("shared_upgrade_module")
                     or "shared_layer" in m or "shared_tier" in m for m in spec_modules))
    if v2:
        spec_modules = sorted(spec_modules, key=lambda m: _module_id(m["id"]))
    delivery_contract = spec.get("delivery_contract") if isinstance(
        spec.get("delivery_contract"), dict) else {}
    raw_app_type = str(spec.get("app_type") or "").strip().lower()
    if delivery_contract:
        import stage_context
        try:
            contract = stage_context.delivery_contract(spec)
        except ValueError as error:
            raise ScaffoldError("INVALID_DELIVERY_CONTRACT", str(error)) from None
        if contract.get("supported") is False:
            raise ScaffoldError(
                "UNSUPPORTED_PROJECT_TYPE",
                f"不支持的项目类型 {contract.get('app_type')}：{contract.get('unsupported_reason', '')}")
        app_type = str(contract.get("app_type") or "")
        static_web = app_type == "web" and not contract.get("allows_backend", False)
        if entry_file == DEFAULT_ENTRY_FILE:
            entry_file = delivery_entry_file(contract)
    else:
        new_spec = bool(spec.get("app_type") or spec.get("requirements") or any(
            isinstance(row, dict) and (row.get("input") or row.get("expected") or row.get("origin"))
            for row in spec.get("acceptance") or []))
        if new_spec:
            raise ScaffoldError(
                "MISSING_DELIVERY_CONTRACT",
                "规格缺少冻结交付契约；请返回需求协调者定向补全并完成审查")
        static_alias = raw_app_type in {"static_web", "static"}
        app_type = "web" if static_alias else (raw_app_type or "cli")
        if app_type not in ("cli", "web"):
            raise ScaffoldError("UNSUPPORTED_PROJECT_TYPE", f"暂不支持项目类型 {raw_app_type}")
        if static_alias:
            static_web = True
            if entry_file == DEFAULT_ENTRY_FILE:
                entry_file = "index.html"
        else:
            static_web = False
        delivery_contract = {"app_type": app_type, "delivery": "multi_file",
                             "entry": entry_file, "offline": app_type == "cli",
                             "allows_backend": app_type == "web",
                             "allows_network": app_type == "web",
                             "source": "legacy_standard"} if static_alias or raw_app_type == "cli" else {}
    package_name = _package_name(spec, package)
    used_tests: set[str] = set()

    acceptance_rows = [row for row in (spec.get("acceptance") or []) if isinstance(row, dict)]
    try:
        import project_adapters
        import spec_gate
        trusted_legacy = project_adapters.is_trusted_legacy_standard(spec)
        structured_contract = any(
            row.get("input") or row.get("expected") or row.get("origin")
            for row in acceptance_rows)
        if (not trusted_legacy and not structured_contract
                and not spec.get("requirements") and not spec.get("delivery_contract")):
            # 历史标准副本只允许旧式无结构验收；任何结构化验收、需求正文或交付契约
            # 都视为新规格并执行严格接口校验。
            stored = str(spec.get("hash") or "").strip()
            spec_id = str(spec.get("spec_id") or "")
            if stored and spec_id:
                for path in (SCHEMA_DIR.parents[1] / "cases" / "specs").glob("*.spec.json"):
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if (str(data.get("spec_id") or "") == spec_id
                            and stored == str(data.get("hash") or "")
                            and data.get("hash") == spec_gate.spec_body_hash(data)):
                        trusted_legacy = True
                        break
    except Exception:  # pragma: no cover - 独立导入时按新规格严格校验
        trusted_legacy = False
    strict_interfaces = not trusted_legacy
    modules: list[dict] = []
    for index, module in enumerate(spec_modules):
        kind = module.get("scope_kind", "file")
        if static_web and kind == "file" and not module.get("write_paths"):
            module = dict(module, write_paths=[entry_file])
        module_files = []
        if kind == "file":
            module_files = _module_files(module, package_name, app_type)
            file_path = module_files[0]
        elif kind in {"package", "asset_bundle"}:
            import file_scope
            try:
                owned = sorted(file_scope.normalize(p) for p in
                               (module.get("owned_paths") or module.get("write_paths") or []))
                if not owned or len(owned) > module.get("max_files", len(owned)):
                    raise ValueError("invalid file count")
                default_root = Path(owned[0]).parent.as_posix()
                if static_web and kind == "asset_bundle":
                    default_root = posixpath.commonpath([posixpath.dirname(p) for p in owned]) or "."
                raw_root = module.get("package_root") or default_root
                package_root = ("" if kind == "asset_bundle" and static_web and raw_root == "."
                                else file_scope.normalize(raw_root))
                extensions = {".py"} if kind == "package" else set(ASSET_SUFFIXES)
                if kind == "asset_bundle" and app_type != "web":
                    raise ValueError("assets require web")
                if module.get("allowed_extensions"):
                    extensions &= set(module["allowed_extensions"])
                if any((package_root and not p.startswith(package_root + "/")) or Path(p).suffix not in extensions
                       or p.startswith("tests/") for p in owned):
                    raise ValueError("scope escape or extension")
                file_path = package_root + "/__init__.py" if kind == "package" else owned[0]
                if static_web and entry_file in owned:
                    file_path = entry_file
                if file_path not in owned:
                    raise ValueError("missing package facade")
                module = dict(module, owned_paths=owned)
                if package_root:
                    module["package_root"] = package_root
                else:
                    module.pop("package_root", None)
            except ValueError as exc:
                raise ScaffoldError("INVALID_SCOPE", str(exc)) from exc
        else:
            raise ScaffoldError("INVALID_SCOPE", str(kind))
        language = _module_language(file_path)
        if static_web and (language == "python" or any(
                p.casefold().startswith("tests/") for p in (module_files if kind == "file" else owned))):
            raise ScaffoldError("INVALID_SCOPE", file_path)
        if app_type == "web" and not file_path.lower().endswith((".py", ".html", ".css", ".js")):
            raise ScaffoldError(
                "UNSUPPORTED_FILE", f"Web 模块 {module.get('id')} 不支持的文件类型：{file_path}")
        spec_id_value = str(module.get("id"))
        depends_on = [str(item) for item in module.get("depends_on") or []]
        known = {str(item.get("id")) for item in spec_modules}
        unknown = [item for item in depends_on if item not in known]
        if unknown:
            raise ScaffoldError(
                "UNKNOWN_DEPENDENCY",
                f"模块 {spec_id_value} 依赖了不存在的模块：{'、'.join(unknown)}",
            )
        requirement_ids = [str(item) for item in (module.get("requirement_ids") or [])]
        acceptance_ids = [
            str(row.get("id")) for row in acceptance_rows
            if row.get("id") and (
                spec_id_value in (row.get("module_ids") or [])
                or (not row.get("module_ids") and row.get("requirement_id") in requirement_ids))
        ]
        acceptance_ids = list(dict.fromkeys(acceptance_ids))
        enriched = dict(module)
        enriched["acceptance_items"] = list(module.get("acceptance_items") or [])
        if language == "python":
            test_file = _test_file_path(test_dir, file_path, used_tests)
            exports = _module_exports(enriched, strict=strict_interfaces)
            import_path = _import_path(file_path)
            if kind == "package":
                import_path = import_path.removesuffix(".__init__")
                test_file = (module.get("test_paths") or [_test_file_path(
                    test_dir, package_root + ".py", used_tests)])[0]
        else:
            test_file = ""
            exports = []
            import_path = file_path
        module_row = {
            "module_id": _module_id(spec_id_value),
            "task_id": f"T{index + 1}",
            "file_path": file_path,
            "language": language,
            "import_path": import_path,
            "test_file": test_file,
            "responsibility": str(
                module.get("responsibility") or module.get("name") or f"模块 {spec_id_value}"
            ).strip(),
            "requirement_ids": requirement_ids,
            "acceptance_ids": acceptance_ids,
            "contract_version": revision,
            "exports": exports,
            "allowed_imports": [_module_id(item) for item in depends_on],
        }
        for field in ("scope_kind", "owned_paths", "allowed_extensions", "max_files",
                      "public_submodules", "test_paths", "package_root", "shared_layer"):
            if field in module:
                module_row[field] = copy.deepcopy(module[field])
        if len(module_files) > 1:
            module_row["additional_files"] = list(module_files[1:])
            if static_web and v2:
                module_row["owned_paths"] = list(module_files)
        if isinstance(module.get("logical_units"), list):
            module_row["logical_units"] = copy.deepcopy(module["logical_units"])
        if isinstance(module.get("state_changes"), list):
            module_row["state_changes"] = list(module["state_changes"])
        modules.append(module_row)

    if v2:
        data = spec.get("data_layer") or {}
        owner = data.get("module_id") if isinstance(data, dict) else data
        python = {m["module_id"] for m in modules if m["language"] == "python"}
        if isinstance(data, dict) and owner and _module_id(owner) not in python:
            raise ScaffoldError("INVALID_DATA_OWNER", owner)
        shared = {}
        claimed = {}
        for raw, row in zip(spec_modules, modules):
            paths = row.get("owned_paths") or [row["file_path"], *row.get("additional_files", [])]
            for name in paths:
                previous = claimed.setdefault(name.casefold(), (name, row))
                if previous[1] is not row and not (
                        static_web and previous[0] == name and row["language"] != "python"
                        and previous[1]["language"] != "python"):
                    raise ScaffoldError("PATH_CONFLICT", name)
            if len(set(paths)) != len(paths):
                raise ScaffoldError("PATH_CONFLICT", row["file_path"])
            if row["language"] != "python":
                row["allowed_imports"] = []
                continue
            base = raw["id"] == owner or raw.get("shared_upgrade_module")
            tier = raw.get("shared_tier", 0 if base else 1 if raw.get("shared_layer") else 2)
            if str(tier) not in {"0", "1", "2"}:
                raise ScaffoldError("INVALID_SHARED_TIER", str(tier))
            row["shared_tier"] = int(tier)
            if base or raw.get("shared_layer"):
                shared[row["module_id"]] = int(tier)
        for row in modules:
            if row["language"] == "python":
                row["allowed_imports"] = sorted((set(row["allowed_imports"]) & python) |
                    {mid for mid, tier in shared.items() if tier < row["shared_tier"]})
    else:
        # A3 规格升版新增的独立公共模块（无外部依赖，保证不形成环），自动放行给其他 Python 业务模块使用
        shared_spec_ids = {
            _module_id(str(raw.get("id") or ""))
            for raw in (spec.get("modules") or [])
            if isinstance(raw, dict) and raw.get("shared_upgrade_module")
        }
        shared_ids = [
            m["module_id"] for m in modules
            if m["module_id"] in shared_spec_ids and m.get("language") == "python" and not m.get("allowed_imports")
        ]
        if shared_ids:
            for m in modules:
                if m.get("language") == "python" and m["module_id"] not in shared_ids:
                    for sid in shared_ids:
                        if sid not in m["allowed_imports"]:
                            m["allowed_imports"].append(sid)

    _bind_shared_schema_imports(spec, modules)
    _check_import_graph(modules)
    # Planning needs every logical ID. The delivery inventory checks physical files once.
    if static_web and physical_assets:
        modules = _static_file_owners(modules)

    file_paths = [path for module in modules
                  for path in module.get("owned_paths") or [module["file_path"], *(module.get("additional_files") or [])]]
    scaffold = {
        "schema_version": SCHEMA_VERSION,
        "scaffold_id": f"SCF-{spec_id[len('SPEC-'):]}",
        "spec_id": spec_id,
        "app_type": app_type,
        "revision": revision,
        "root_package": _root_package(file_paths),
        "directories": _directories(file_paths + [entry_file], test_dir),
        "testing": {
            "test_dir": test_dir,
            "framework": framework,
            "unit_command": [
                "python", "-m", "unittest", "discover",
                "-s", test_dir, "-p", "test_*.py", "-v",
            ],
            "integration_command": [
                "python", "-m", "unittest", "discover",
                "-s", test_dir, "-p", "test_integration.py", "-v",
            ],
            "allow_test_mutation_in_heal": False,
        },
        "modules": modules,
        "shared_exceptions": _shared_exceptions(spec, modules),
        "assembly": {
            "entry_file": _clean_relative(entry_file, "入口文件"),
            "integration_test_file": f"{test_dir}/test_integration.py",
            "must_import_modules": [
                module["module_id"] for module in modules
                if module.get("language", "python") == "python"
            ] or [modules[0]["module_id"]],
            "manifest_path": _clean_relative(manifest_path, "成品清单路径"),
        },
        "created_at": created_at or _now(),
    }
    for field in ("layout_mode", "data_layer"):
        if field in spec:
            scaffold[field] = copy.deepcopy(spec[field])
    if v2:
        scaffold["contract_hash_version"] = 2
    if revision_reason:
        scaffold["revision_reason"] = revision_reason
    scaffold["contract_hash"] = _scaffold_contract_hash(scaffold)
    require_valid(scaffold, "scaffold-contract.schema.json", "骨架契约")
    return scaffold


def _scaffold_contract_hash(scaffold: dict) -> str:
    if scaffold.get("contract_hash_version") == 2:
        from execution_contract import digest
        return digest({k: v for k, v in scaffold.items() if k not in {"created_at", "contract_hash"}})
    payload = {
        "schema_version": scaffold.get("schema_version"),
        "spec_id": scaffold.get("spec_id"),
        "app_type": scaffold.get("app_type"),
        "revision": scaffold.get("revision"),
        "testing": scaffold.get("testing"),
        "modules": scaffold.get("modules"),
        "shared_exceptions": scaffold.get("shared_exceptions"),
        "assembly": scaffold.get("assembly"),
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _shared_exceptions(spec: dict, modules: list[dict]) -> list[dict]:
    """从模块导出里收集异常类，按退出码约定落成共享异常（无异常时返回空数组）。"""
    exit_codes = {"invalid": 1, "input": 2, "not found": 3}
    result: list[dict] = []
    for module in modules:
        for export in module["exports"]:
            if export["kind"] != "exception":
                continue
            text = f"{export['name']} {export.get('description', '')}".lower()
            code = 1
            for hint, value in exit_codes.items():
                if hint in text:
                    code = value
                    break
            result.append({
                "name": export["name"],
                "defined_in": module["module_id"],
                "exit_code": code,
                "description": export.get("description") or f"{export['name']} 的统一退出码",
            })
    return result


def _manifest_suffix(spec_id: str) -> str:
    value = re.sub(r"^SPEC[-_]?", "", spec_id, flags=re.I)
    value = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-")
    return value or "APP"


def _profile_section(profile: dict | None, key: str, default):
    if isinstance(profile, dict) and key in profile:
        return profile[key]
    return default


def _start_command(entry_file: str) -> list[str]:
    return ["python", entry_file]


def _usage_lines(profile: dict | None, entry_file: str) -> list[str]:
    examples = _profile_section(profile, "usage_examples", [])
    lines: list[str] = []
    for example in examples:
        if isinstance(example, dict) and isinstance(example.get("argv"), list):
            rendered = " ".join(str(item) for item in example["argv"])
            lines.append(f"python {entry_file} {rendered}".rstrip())
        elif isinstance(example, str) and example.strip():
            lines.append(example.strip())
    return lines or [f"python {entry_file}"]


def _journeys(profile: dict | None) -> list[dict]:
    raw = _profile_section(profile, "user_journeys", [])
    journeys: list[dict] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        journey_id = str(item.get("journey_id") or item.get("id") or f"UJ-{index + 1:02d}")
        if not re.fullmatch(r"UJ-[A-Za-z0-9_-]+", journey_id):
            journey_id = f"UJ-{index + 1:02d}"
        raw_steps = item.get("steps")
        if isinstance(raw_steps, str):
            raw_steps = [raw_steps]
        steps = [str(step).strip() for step in raw_steps or [] if str(step).strip()]
        journeys.append({
            "journey_id": journey_id,
            "title": str(item.get("title") or item.get("name") or f"用户剧本 {index + 1}").strip()
            or f"用户剧本 {index + 1}",
            "steps": steps or ["按 README 启动成品"],
            "expected_outcome": str(item.get("expected_outcome") or item.get("outcome")
                                    or "成品按预期完成主流程").strip()
            or "成品按预期完成主流程",
        })
    if journeys:
        return journeys
    return [{
        "journey_id": "UJ-01",
        "title": "按 README 启动并验证主流程",
        "steps": [f"执行 python {DEFAULT_ENTRY_FILE}", "按使用示例输入参数"],
        "expected_outcome": "成品正常启动，主流程输出与规格验收一致",
    }]


def build_manifest_draft(
    spec: dict,
    scaffold: dict,
    *,
    profile: dict | None = None,
    created_at: str | None = None,
) -> dict:
    """规格 + 骨架 -> 成品清单草稿（stage=draft）。"""
    spec_id = str(spec.get("spec_id") or scaffold.get("spec_id"))
    acceptance_ids = _spec_acceptance_ids(spec)
    assembly = scaffold.get("assembly") or {}
    entry_file = str(assembly.get("entry_file") or DEFAULT_ENTRY_FILE)
    testing = scaffold.get("testing") or {}
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "manifest_id": f"MAN-{_manifest_suffix(spec_id)}",
        "spec_id": spec_id,
        "stage": "draft",
        "app_name": str(_profile_section(profile, "app_name", spec_id)),
        "app_type": ("web" if str(_profile_section(
            profile, "app_type", spec.get("app_type") or "cli")).lower() in
            {"web", "static_web", "static"} else str(_profile_section(
                profile, "app_type", spec.get("app_type") or "cli")).lower()),
        "summary": str(_profile_section(
            profile, "summary",
            spec.get("architecture") or "由 IdeaFlow 自动装配的独立工程",
        )),
        "workdir": ".",
        "entrypoint": {
            "path": entry_file,
            "start_command": _start_command(entry_file),
            "readme_path": "README.md",
            "usage_examples": _usage_lines(profile, entry_file),
        },
        "functional_check": {
            "command": list(testing.get("unit_command") or ["python", "-m", "unittest", "discover"]),
            "expected_exit_codes": [0],
            "covers_acceptance_ids": acceptance_ids,
            "timeout_seconds": 120,
        },
        "user_journeys": _journeys(profile),
        "created_at": created_at or _now(),
    }
    delivery_contract = spec.get("delivery_contract") if isinstance(
        spec.get("delivery_contract"), dict) else {}
    static_web = (manifest["app_type"] == "web"
                  and bool(delivery_contract)
                  and not delivery_contract.get("allows_backend", False))
    if static_web:
        entry = str(assembly.get("entry_file") or delivery_contract.get("entry") or "index.html")
        manifest["entrypoint"] = {
            "path": entry,
            "start_command": ["python", "-c",
                              "import webbrowser; webbrowser.open('" + entry + "')"],
            "readme_path": "README.md",
            "url": "file:///" + entry.lstrip("/"),
            "usage_examples": list(_profile_section(profile, "usage_examples", []) or [
                f"浏览器打开 {entry}（file://）"]),
        }
        manifest["functional_check"]["command"] = [
            "python", "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path('" + entry + "').is_file() else 1)"]
    if delivery_contract:
        manifest["delivery_contract"] = copy.deepcopy(delivery_contract)
    health = _profile_section(profile, "health_check", None)
    usable_health = (isinstance(health, dict)
                     and isinstance(health.get("expected_exit_codes"), list)
                     and health.get("mode") in ("cli_smoke", "http_get", "import_check"))
    if usable_health:
        manifest["health_check"] = copy.deepcopy(health)
    else:
        manifest["health_check"] = {
            "mode": "import_check",
            "expected_exit_codes": [0],
            "timeout_seconds": 15,
        }
    dependencies = _profile_section(profile, "dependencies", None)
    if isinstance(dependencies, dict):
        manifest["dependencies"] = copy.deepcopy(dependencies)
    web_runtime = _profile_section(profile, "web", None)
    if manifest["app_type"] == "web":
        if not isinstance(web_runtime, dict):
            if not static_web:
                raise ScaffoldError("MISSING_WEB_RUNTIME", "Web 成品清单必须包含 web 运行契约")
            web_runtime = {"delivery": delivery_contract.get("delivery", "single_file"),
                           "entry": str(assembly.get("entry_file") or "index.html")}
        manifest["web_runtime"] = copy.deepcopy(web_runtime)
        url = str(web_runtime.get("url") or "")
        if not static_web:
            if "{port}" in url or not url.startswith(("http://", "https://")):
                url = "http://127.0.0.1:8000/"
            manifest["entrypoint"]["url"] = web_entry_url(delivery_contract) or url
    require_valid(manifest, "app-manifest.schema.json", "成品清单")
    return manifest


def revise_scaffold(
    scaffold: dict,
    reason: str,
    *,
    modules: list[dict] | None = None,
    assembly: dict | None = None,
) -> dict:
    """一级自愈中的骨架修订提议：revision + 1 并留痕，结构仍需通过 Schema。"""
    if not str(reason or "").strip():
        raise ScaffoldError("BAD_REVISION_REASON", "骨架修订必须写明理由")
    revised = copy.deepcopy(scaffold)
    revised["revision"] = int(revised.get("revision") or 1) + 1
    revised["revision_reason"] = str(reason).strip()
    if modules is not None:
        revised["modules"] = copy.deepcopy(modules)
        _check_import_graph(revised["modules"])
    if assembly is not None:
        revised["assembly"] = copy.deepcopy(assembly)
    revised["contract_hash"] = _scaffold_contract_hash(revised)
    require_valid(revised, "scaffold-contract.schema.json", "骨架契约")
    return revised


def write_json(path: str | Path, payload: dict) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return target


def write_stage1(
    workspace: str | Path,
    spec: dict,
    *,
    profile: dict | None = None,
    package: str | None = None,
    revision: int = 1,
    created_at: str | None = None,
) -> dict:
    """把阶段 1 的两份契约写进工程目录，返回 structures 与落点。"""
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    scaffold = build_scaffold_contract(
        spec, package=package, revision=revision, created_at=created_at)
    manifest = build_manifest_draft(
        spec, scaffold, profile=profile, created_at=created_at)
    scaffold_path = write_json(root / "scaffold_contract.json", scaffold)
    manifest_path = root / str(scaffold["assembly"]["manifest_path"])
    write_json(manifest_path, manifest)
    return {
        "scaffold": scaffold,
        "manifest": manifest,
        "scaffold_path": scaffold_path.relative_to(root).as_posix(),
        "manifest_path": manifest_path.relative_to(root).as_posix(),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="scaffold_contract.py",
        description="阶段 1：spec.json -> scaffold_contract.json + app_manifest.json(draft)",
    )
    parser.add_argument("spec", help="设计规格 spec.json")
    parser.add_argument("--out", required=True, help="工程目录（阶段 2/3 在同一目录继续）")
    parser.add_argument("--profile", default=None, help="可选产品画像 JSON")
    parser.add_argument("--package", default=None, help="源码包名；缺省从 spec_id 推导")
    args = parser.parse_args(argv)

    spec = _load_json(args.spec)
    profile = _load_json(args.profile) if args.profile else None
    result = write_stage1(args.out, spec, profile=profile, package=args.package)
    print(f"scaffold: {result['scaffold_path']} revision={result['scaffold']['revision']}")
    print(f"manifest: {result['manifest_path']} stage=draft")
    print(f"modules={len(result['scaffold']['modules'])} "
          f"entry={result['scaffold']['assembly']['entry_file']}")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())


def derive_http_contract(spec, profile=None, workspace=None):
    """Read-only projection. Workspace observations can corroborate, never author a route."""
    from urllib.parse import parse_qsl, urlsplit

    routes, conflicts, gaps, hints = {}, [], [], []
    literals = set()
    if workspace:
        for path in Path(workspace).rglob("*.py"):
            if {"tests", ".venv", "venv", "fixtures"} & set(path.parts) or path.is_symlink():
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except (OSError, SyntaxError, UnicodeError):
                continue
            literals.update(n.value for n in ast.walk(tree)
                            if isinstance(n, ast.Constant) and isinstance(n.value, str)
                            and n.value.startswith("/"))

    def add(item, level):
        if not isinstance(item, dict):
            return
        path = item.get("path") or item.get("endpoint") or item.get("route")
        if not isinstance(path, str) or not path.startswith("/"):
            return
        parts = urlsplit(path)
        if parts.path in {"", "/", "/health", "/api/health"}:
            return
        method = str(item.get("method", "GET")).upper()
        key = method, parts.path
        row = routes.setdefault(key, dict(method=method, path=parts.path, source=level,
                                            query_params={}, sample={}))
        params = item.get("query_params") or item.get("query") or {}
        if isinstance(params, list):
            params = {p["name"]: p for p in params if isinstance(p, dict) and p.get("name")}
        if not isinstance(params, dict):
            gaps.append(parts.path)
            return
        for name, desc in params.items():
            previous = row["query_params"].get(name)
            kind = desc.get("type") if isinstance(desc, dict) else desc
            if previous is not None:
                old = previous.get("type") if isinstance(previous, dict) else previous
                if old != kind and kind and old:
                    conflicts.append(f"{method} {parts.path} {name}")
            else:
                row["query_params"][name] = copy.deepcopy(desc)
        seen = {}
        for name, value in parse_qsl(parts.query, keep_blank_values=True):
            if name in seen and seen[name] != value:
                conflicts.append(f"{method} {parts.path} {name}")
            seen[name] = value
            row["sample"].setdefault(name, value)
        for name, value in (item.get("sample") or {}).items():
            row["sample"].setdefault(name, copy.deepcopy(value))

    def declared(source, level):
        delivery = source.get("delivery_contract") or {}
        for container in (source, source.get("web") or {}, delivery,
                          delivery.get("user_io") or {}, *source.get("modules", [])):
            if not isinstance(container, dict):
                continue
            for field in ("http_contract", "routes", "endpoints", "api_endpoints"):
                rows = container.get(field, [])
                if isinstance(rows, dict):
                    rows = rows.get("routes", rows.get("endpoints", []))
                if isinstance(rows, list):
                    for row in rows:
                        add(row, level)

    declared(spec, "L1")
    if profile:
        verified = profile.get("verified") is True or profile.get("stage") == "verified"
        if not verified:
            try:
                from web_project import validate_web_profile
                validate_web_profile(spec, copy.deepcopy(profile), build_scaffold_contract(spec))
                verified = True
            except (ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                hints.append("unverified profile")
        if verified:
            declared(profile, "L2")
            for check in (profile.get("web") or {}).get("checks", []):
                if check.get("type") == "http":
                    add(check, "L2")
    pattern = r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[\w.~%/?=&{}:+-]+)"
    for acc in spec.get("acceptance", []):
        for field in ("input", "request", "expected", "verify", "criterion"):
            value = acc.get(field)
            if isinstance(value, dict):
                add(value.get("request", value), "L3")
            elif isinstance(value, str):
                for method, path in re.findall(pattern, value):
                    add(dict(method=method, path=path), "L3")
    for row in routes.values():
        if row["source"] == "L3" and row["path"] not in literals:
            gaps.append(row["path"])
        for name in row["sample"]:
            if name not in row["query_params"]:
                gaps.append(f"{row['path']}?{name}")
                row["query_params"][name] = None
    hints.extend(sorted(p for p in literals if p.startswith("/api/")
                        and not any(p == key[1] for key in routes))[:30])
    status = ("conflict" if conflicts else "partial" if gaps else
              "verified" if routes else "unknown")
    return dict(status=status, routes=list(routes.values()), conflicts=conflicts,
                gaps=gaps, diagnostics={"L4": hints})
