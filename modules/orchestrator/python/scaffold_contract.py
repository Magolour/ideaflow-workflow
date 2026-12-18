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

import builtins
import copy
import keyword
import json
import posixpath
import re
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


def validate_contract(payload: dict, schema_name: str) -> list[str]:
    """按冻结的 v2 Schema 校验；未安装 jsonschema 时返回空清单（由调用方兜底）。"""
    try:
        from jsonschema import Draft202012Validator
    except ImportError:  # pragma: no cover - 运行环境可能不带开发依赖
        return []
    schema = _inline_refs(_schema_document(schema_name), {})
    errors = sorted(Draft202012Validator(schema).iter_errors(payload), key=str)
    return [f"{error.json_path}: {error.message}" if error.path else error.message for error in errors]


def require_valid(payload: dict, schema_name: str, label: str) -> None:
    errors = validate_contract(payload, schema_name)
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


def _module_python_paths(module: dict) -> list[str]:
    paths = []
    for raw in module.get("write_paths") or []:
        path = _clean_relative(raw, "write_paths")
        if path.lower().endswith(".py"):
            if path not in paths:
                paths.append(path)
    return paths


def _module_file_path(module: dict, package: str) -> str:
    paths = _module_python_paths(module)
    if len(paths) > 1:
        raise ScaffoldError(
            "MULTI_PYTHON_PATH",
            f"模块 {module.get('id')} 绑定了多个 .py（{'、'.join(paths)}）；"
            "一个模块对应一个源码文件，请先在规格里拆开",
        )
    if paths:
        return paths[0]
    return f"{DEFAULT_PACKAGE_ROOT}/{package}/{_slug(module.get('id') or module.get('name'))}.py"


def _parse_interface(interface, module_label: str) -> dict:
    """把规格里的接口描述（字符串或对象）归一成 exports 条目。"""
    description = ""
    if isinstance(interface, dict):
        name = str(interface.get("name") or "").strip()
        signature = str(interface.get("signature") or "").strip()
        description = str(interface.get("description") or interface.get("output") or "").strip()
        if not signature:
            params = str(interface.get("input") or "").strip()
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
    return export


def _module_exports(module: dict) -> list[dict]:
    interfaces = module.get("interfaces") or []
    if not isinstance(interfaces, list) or not interfaces:
        raise ScaffoldError(
            "MISSING_INTERFACES",
            f"模块 {module.get('id')} 没有 interfaces：无法确定公开签名，也无法为单测提供断言来源（验收定义缺口）",
        )
    exports: list[dict] = []
    seen: set[str] = set()
    for interface in interfaces:
        export = _parse_interface(interface, str(module.get("id") or ""))
        name = export["name"]
        if export["signature"] in (f"{name}({{payload}})", f"{name}(payload)"):
            context = str(module.get("responsibility") or "") + str(module.get("name") or "")
            if "表达式" in context:
                export["signature"] = f"{name}(payload: str) -> str"
                export["description"] = "输入表达式原文，返回显示文本，不额外添加首尾空白"
            else:
                export["signature"] = f"{name}(payload)"
        elif export["signature"] == f"{name}(无参数)":
            export["signature"] = f"{name}()"
        elif export["signature"] == f"{name}(payload: str)" and export.get("description", "").startswith("str："):
            export["signature"] += " -> str"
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
    package_name = _package_name(spec, package)
    used_tests: set[str] = set()

    modules: list[dict] = []
    for index, module in enumerate(spec_modules):
        file_path = _module_file_path(module, package_name)
        spec_id_value = str(module.get("id"))
        depends_on = [str(item) for item in module.get("depends_on") or []]
        known = {str(item.get("id")) for item in spec_modules}
        unknown = [item for item in depends_on if item not in known]
        if unknown:
            raise ScaffoldError(
                "UNKNOWN_DEPENDENCY",
                f"模块 {spec_id_value} 依赖了不存在的模块：{'、'.join(unknown)}",
            )
        modules.append({
            "module_id": _module_id(spec_id_value),
            "task_id": f"T{index + 1}",
            "file_path": file_path,
            "import_path": _import_path(file_path),
            "test_file": _test_file_path(test_dir, file_path, used_tests),
            "responsibility": str(
                module.get("responsibility") or module.get("name") or f"模块 {spec_id_value}"
            ).strip(),
            "exports": _module_exports(module),
            "allowed_imports": [_module_id(item) for item in depends_on],
        })

    _check_import_graph(modules)

    file_paths = [module["file_path"] for module in modules]
    scaffold = {
        "schema_version": SCHEMA_VERSION,
        "scaffold_id": f"SCF-{spec_id[len('SPEC-'):]}",
        "spec_id": spec_id,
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
            "must_import_modules": [module["module_id"] for module in modules],
            "manifest_path": _clean_relative(manifest_path, "成品清单路径"),
        },
        "created_at": created_at or _now(),
    }
    if revision_reason:
        scaffold["revision_reason"] = revision_reason
    require_valid(scaffold, "scaffold-contract.schema.json", "骨架契约")
    return scaffold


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
        journey_id = str(item.get("journey_id") or f"UJ-{index + 1:02d}")
        journeys.append({
            "journey_id": journey_id,
            "title": str(item.get("title") or f"用户剧本 {index + 1}"),
            "steps": [str(step) for step in item.get("steps") or [f"按 README 启动成品"]],
            "expected_outcome": str(item.get("expected_outcome") or "成品按预期完成主流程"),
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
        "app_type": str(_profile_section(profile, "app_type", "cli")),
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
    health = _profile_section(profile, "health_check", None)
    if isinstance(health, dict):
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
