"""成员 3 · 阶段 3：显式自动装配（主入口 + 集成测试 + README + 成品清单）。

装配输入：
- `scaffold_contract.json`（阶段 1 图纸）与已落盘的兄弟模块；
- 产品画像 `*.app.json`：产品类型、CLI 参数绑定、使用示例与用户剧本。

装配产物：
- `main.py`：真正 import 并调用 `assembly.must_import_modules` 的主入口（AST 防套壳）；
- `tests/test_integration.py`：跨模块集成测试，覆盖入口调用链与全部上游模块；
- `README.md`：纯外部用户只看说明书就能跑；
- `app_manifest.json`：阶段 3 填实；工程自检全部通过后升级为 `verified`；
- `manifest.json`：G1 可消费的逐文件哈希清单（成员 3 既有交付口径）。

边界：本模块只做“装配 + 自检 + 填清单”，不替代成员 6 的 T-ACC 判定；
`acceptance_report_path` 只登记外部裁判报告，不在这里伪造通过。
"""

from __future__ import annotations

import ast
import pprint
import hashlib
import json
import re
import os
import shutil
import subprocess
import tempfile
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from delivery_files import (canonical_product_files, excluded,
                            unexpected_product_files)
from win_process import hidden_process_kwargs

REPO_ROOT = Path(__file__).resolve().parents[3]
from scaffold_contract import write_json

DEFAULT_PYTHON = "python"
REQUIRED_MODEL = "must_import_modules"


class AssemblyError(Exception):
    """装配失败原因：BAD_PROFILE / UNUSED_MODULE / SHELL_ENTRY 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def module_by_spec_id(scaffold: dict) -> dict[str, dict]:
    return {module["module_id"][4:]: module for module in scaffold.get("modules") or []}


def _profile_cli(profile: dict) -> dict:
    cli = (profile or {}).get("cli")
    if not isinstance(cli, dict):
        raise AssemblyError("BAD_PROFILE", "产品画像缺少 cli 绑定，无法自动生成长期入口")
    for key in ("arguments", "steps", "render"):
        if key not in cli:
            raise AssemblyError("BAD_PROFILE", f"产品画像 cli 缺少 {key}")
    if not isinstance(cli["arguments"], list) or not cli["arguments"]:
        raise AssemblyError("BAD_PROFILE", "cli.arguments 必须是非空数组")
    if not isinstance(cli["steps"], list) or not cli["steps"]:
        raise AssemblyError("BAD_PROFILE", "cli.steps 必须是非空数组")
    return cli


def _module_lookup(lookup: dict[str, dict], spec_module_id: str, label: str) -> dict:
    if spec_module_id not in lookup:
        raise AssemblyError("UNKNOWN_MODULE", f"{label} 引用了图纸之外的模块 {spec_module_id}")
    return lookup[spec_module_id]


def _call_expression(step: dict, lookup) -> tuple[str, str]:
    """把一步绑定渲染成调用表达式，返回 (表达式, 被调函数名)。"""
    spec_module_id = str(step.get("module") or "")
    module = _module_lookup(lookup, spec_module_id, "cli.steps")
    function_name = str(step.get("function") or "")
    if not any(export["name"] == function_name for export in module["exports"]):
        raise AssemblyError(
            "UNKNOWN_EXPORT", f"cli.steps 调用了 {spec_module_id} 未声明的导出 {function_name!r}")
    args = [str(item) for item in step.get("args") or []]
    return f"{function_name}({', '.join(args)})", function_name


def _imports_for(scaffold: dict, profile: dict) -> dict[str, list[str]]:
    """收集入口需要 import 的兄弟模块与函数名。"""
    cli = _profile_cli(profile)
    lookup = module_by_spec_id(scaffold)
    wanted: dict[str, set[str]] = {}
    for step in cli["steps"]:
        _, name = _call_expression(step, lookup)
        module = _module_lookup(lookup, str(step["module"]), "cli.steps")
        wanted.setdefault(module["import_path"], set()).add(name)
    render = cli["render"]
    if isinstance(render, dict) and render.get("module"):
        module = _module_lookup(lookup, str(render["module"]), "cli.render")
        name = str(render.get("function") or "")
        if not any(export["name"] == name for export in module["exports"]):
            raise AssemblyError(
                "UNKNOWN_EXPORT", f"cli.render 调用了未声明的导出 {name!r}")
        wanted.setdefault(module["import_path"], set()).add(name)
    exceptions = cli.get("exceptions", [])
    if not isinstance(exceptions, list) or not all(isinstance(item, dict) for item in exceptions):
        raise AssemblyError("BAD_PROFILE", "cli.exceptions 必须是对象数组")
    for item in exceptions:
        if "module" not in item and "function" not in item:
            continue
        if not item.get("module") or not item.get("function"):
            raise AssemblyError("BAD_PROFILE", "cli.exceptions 必须同时指定 module 和 function")
        module = _module_lookup(lookup, str(item["module"]), "cli.exceptions")
        name = str(item["function"])
        if not any(export["name"] == name for export in module["exports"]):
            raise AssemblyError("UNKNOWN_EXPORT", f"cli.exceptions 调用了未声明的导出 {name!r}")
        wanted.setdefault(module["import_path"], set()).add(name)
    return {path: sorted(names) for path, names in wanted.items()}


def _arg_names(cli: dict) -> list[str]:
    names: list[str] = []
    for index, argument in enumerate(cli["arguments"]):
        name = str(argument.get("name") or "") if isinstance(argument, dict) else ""
        if not name or not re.match(r"^[A-Za-z_]\w*$", name):
            raise AssemblyError("BAD_PROFILE", f"cli.arguments[{index}] 的 name 不是合法标识符")
        names.append(name)
    return names


def _render_lines(cli: dict, lookup, variables: set[str]) -> list[str]:
    render = cli["render"]
    if not isinstance(render, dict):
        raise AssemblyError("BAD_PROFILE", "cli.render 必须是对象")
    if render.get("template"):
        template = str(render["template"])
        placeholders = re.findall(r"\{([A-Za-z_]\w*)\}", template)
        unknown = [name for name in placeholders if name not in variables]
        if unknown:
            raise AssemblyError("BAD_PROFILE", f"render.template 引用了未定义变量：{'、'.join(unknown)}")
        keywords = ", ".join(f"{name}={name}" for name in dict.fromkeys(placeholders))
        return [f"print({template!r}.format({keywords}))" if keywords else f"print({template!r})"]
    module = _lookup_or_error(lookup, str(render.get("module") or ""), "cli.render")
    name = str(render.get("function") or "")
    if not any(export["name"] == name for export in module["exports"]):
        raise AssemblyError("UNKNOWN_EXPORT", f"cli.render 调用了未声明的导出 {name!r}")
    if "args" in render:
        args = [str(item) for item in render["args"]]
    elif "arg" in render:
        args = [str(render["arg"])]
    else:
        raise AssemblyError("BAD_PROFILE", "cli.render 需要 args 或 arg")
    return [f"print({name}({', '.join(args)}))"]


def _lookup_or_error(lookup, spec_module_id: str, label: str) -> dict:
    if spec_module_id not in lookup:
        raise AssemblyError("UNKNOWN_MODULE", f"{label} 引用了图纸之外的模块 {spec_module_id!r}")
    return lookup[spec_module_id]


def _sys_path_roots(modules: list[dict]) -> list[str]:
    """与 scaffold_contract 的 import_path 约定一致：只有 `src/` 需要单独进 sys.path。"""
    roots: list[str] = []
    for module in modules:
        parts = str(module["file_path"]).replace("\\", "/").split("/")
        if len(parts) > 2 and parts[0] == "src":
            root = "src"
            if root not in roots:
                roots.append(root)
    return roots


def _shell_arg(value) -> str:
    """把单个参数渲染成可直接粘进 shell 的形式（含空格/符号时加双引号）。"""
    text = str(value)
    if text and re.fullmatch(r"[A-Za-z0-9_.:/-]+", text):
        return text
    return '"' + text.replace('"', '\\"') + '"'


def _usage_command(entry_file: str, argv: list) -> str:
    return " ".join([f"python {entry_file}", *[_shell_arg(item) for item in argv]])


def generate_entry_source(scaffold: dict, profile: dict) -> str:
    """按产品画像生成入口源码：真实 import + 调用全部上游模块。"""
    cli = _profile_cli(profile)
    lookup = module_by_spec_id(scaffold)
    imports = _imports_for(scaffold, profile)
    exceptions = cli.get("exceptions", [])
    referenced = {str(step["module"]) for step in cli["steps"]}
    referenced.update(str(item["module"]) for item in exceptions if "module" in item)
    if cli["render"].get("module"):
        referenced.add(str(cli["render"]["module"]))
    missing = sorted(set(lookup) - referenced)
    if missing:
        raise AssemblyError(
            "UNUSED_MODULE",
            f"模块 {'、'.join(missing)} 没有接入入口；入口必须真实调用全部上游模块才能过 AST 防套壳检查",
        )
    argument_names = _arg_names(cli)
    app_name = str(profile.get("app_name") or "IdeaFlow App")
    missing_args = cli.get("missing_args") or {}
    missing_stderr = str(missing_args.get("stderr") or "error: missing arguments").rstrip("\r\n")
    missing_exit = int(missing_args.get("exit_code", 2))

    lines = [
        f'"""{app_name} 命令行入口（由 IdeaFlow 阶段 3 自动装配生成，请勿手改）。',
        "",
        "主入口只做参数解析、上游模块编排与错误到退出码的映射；业务逻辑都在兄弟模块里。",
        '"""',
        "from __future__ import annotations",
        "",
        "import sys",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parent",
    ]
    for root in _sys_path_roots(scaffold.get("modules") or []):
        lines.append(f'sys.path.insert(0, str(PROJECT_ROOT / "{root}"))')
    lines.append("")
    for import_path, names in imports.items():
        lines.append(f"from {import_path} import {', '.join(names)}  # noqa: E402")
    lines.extend([
        "",
        "",
        "def main(argv: list[str] | None = None) -> int:",
        "    args = list(sys.argv[1:] if argv is None else argv)",
    ])
    if argument_names:
        lines.append(f"    if len(args) != {len(argument_names)}:")
        lines.append(f"        print({missing_stderr!r}, file=sys.stderr)")
        lines.append(f"        return {missing_exit}")
        for index, name in enumerate(argument_names):
            lines.append(f"    {name} = args[{index}]")
    body: list[str] = []
    variables = set(argument_names)
    for step in cli["steps"]:
        expression, _ = _call_expression(step, lookup)
        if step.get("var"):
            var_name = str(step["var"])
            if not re.match(r"^[A-Za-z_]\w*$", var_name):
                raise AssemblyError("BAD_PROFILE", f"cli.steps.var 不是合法标识符：{var_name!r}")
            body.append(f"{var_name} = {expression}")
            variables.add(var_name)
        else:
            body.append(expression)
    body.extend(_render_lines(cli, lookup, variables))
    if exceptions:
        lines.append("    try:")
        lines.extend(f"        {line}" for line in body)
        for item in exceptions:
            exception_name = str(item.get("exception") or "")
            if not re.match(r"^[A-Za-z_][\w.]*$", exception_name):
                raise AssemblyError("BAD_PROFILE", f"cli.exceptions 的 exception 非法：{exception_name!r}")
            stderr = str(item.get("stderr") or "").rstrip("\r\n")
            exit_code = int(item.get("exit_code", 1))
            if "function" in item:
                lines.extend([
                    f"    except {exception_name} as _exc:",
                    f"        _message = {item['function']}(_exc)",
                    f"        _code = {exit_code}",
                    "        if isinstance(_message, tuple):",
                    "            _message, _code = _message",
                    "        print(_message, file=sys.stderr)",
                    "        return _code",
                ])
                continue
            lines.append(f"    except {exception_name}:")
            if stderr:
                lines.append(f"        print({stderr!r}, file=sys.stderr)")
            lines.append(f"        return {exit_code}")
    else:
        lines.extend(f"    {line}" for line in body)
    lines.extend([
        "    return 0",
        "",
        "",
        'if __name__ == "__main__":',
        "    raise SystemExit(main())",
        "",
    ])
    return "\n".join(lines)


def check_entry_calls(entry_source: str, scaffold: dict) -> list[str]:
    """AST 防套壳：入口必须 import 每个 must 模块的导出，并真实调用它。"""
    try:
        tree = ast.parse(entry_source)
    except SyntaxError as error:
        return [f"入口语法错误：第 {error.lineno} 行 {error.msg}"]
    imported: dict[str, tuple[str | None, str]] = {}
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported[alias.asname or alias.name] = (node.module, alias.name)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called.add(node.func.id)
    problems: list[str] = []
    modules = {module["module_id"]: module for module in scaffold.get("modules") or []}
    for module_id in scaffold["assembly"][REQUIRED_MODEL]:
        module = modules.get(module_id)
        if not module:
            problems.append(f"must_import_modules 引用了不存在的模块 {module_id}")
            continue
        for export in module["exports"]:
            if imported.get(export["name"]) != (module["import_path"], export["name"]):
                problems.append(f"入口没有 import {module_id}.{export['name']}")
            elif export["name"] not in called:
                problems.append(f"入口只 import 未调用 {module_id}.{export['name']}")
    return problems


def _example_output(value: object) -> str:
    return str(value or "").replace("\r\n", "\n").strip()


def _py_literal(value) -> str:
    return repr(value)


def _literal_lines(name: str, value) -> list[str]:
    text = pprint.pformat(value, width=76, sort_dicts=False)
    first, *rest = text.splitlines()
    return [f"{name} = {first}", *(f"    {line}" for line in rest)]


def generate_integration_test_source(scaffold: dict, profile: dict, manifest: dict) -> str:
    """生成跨模块集成测试：AST 防套壳 + 入口调用链 + 黑盒 CLI 示例。"""
    modules = scaffold.get("modules") or []
    examples = []
    for example in profile.get("usage_examples") or []:
        if not isinstance(example, dict) or not isinstance(example.get("argv"), list):
            continue
        examples.append({
            "argv": [str(item) for item in example["argv"]],
            "stdout": _example_output(example.get("stdout")),
            "stderr": _example_output(example.get("stderr")),
            "exit_code": int(example.get("exit_code", 0)),
        })
    if not examples:
        raise AssemblyError("BAD_PROFILE", "产品画像没有 usage_examples，无法生成集成测试")
    export_names = [export["name"] for module in modules for export in module["exports"]]
    import_lines = [f"from {module['import_path']} import "
                    f"{', '.join(export['name'] for export in module['exports'])}  # noqa: E402"
                    for module in modules]
    lines = [
        '"""由 IdeaFlow 阶段 3 自动装配生成的跨模块集成测试。',
        "",
        f"覆盖入口 {scaffold['assembly']['entry_file']} 对全部上游模块的调用链，",
        "并用产品画像里的使用示例做端到端断言（空目录里可直接 unittest 跑）。",
        '"""',
        "from __future__ import annotations",
        "",
        "import ast",
        "import contextlib",
        "import io",
        "import os",
        "import subprocess",
        "import sys",
        "import unittest",
        "from pathlib import Path",
        "",
        "PROJECT_ROOT = Path(__file__).resolve().parents[1]",
        "sys.path.insert(0, str(PROJECT_ROOT))",
    ]
    for root in _sys_path_roots(modules):
        lines.append(f'sys.path.insert(0, str(PROJECT_ROOT / "{root}"))')
    lines.extend([
        "",
        "import main as entry  # noqa: E402",
        *import_lines,
        "",
        *_literal_lines("EXAMPLES", examples),
        *_literal_lines("MUST_IMPORTS", export_names),
        *_literal_lines("MODULES", [{"import_path": module["import_path"], "exports": [
            export["name"] for export in module["exports"]]} for module in modules]),
        "",
        "",
        "class IntegrationTest(unittest.TestCase):",
        '    """入口调用链 + 上游模块覆盖 + 端到端使用示例。"""',
        "",
        "    @staticmethod",
        "    def normalize(text):",
        r'        return text.replace("\r\n", "\n").strip()',
        "",
        "    def run_cli(self, argv):",
        "        out, err = io.StringIO(), io.StringIO()",
        "        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):",
        "            code = entry.main(list(argv))",
        "        return code, self.normalize(out.getvalue()), self.normalize(err.getvalue())",
        "",
        "    def test_entry_imports_and_calls_upstream_modules(self):",
        '        source = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")',
        "        tree = ast.parse(source)",
        "        imported = {alias.name for node in ast.walk(tree)",
        "                    if isinstance(node, ast.ImportFrom) for alias in node.names}",
        "        called = {node.func.id for node in ast.walk(tree)",
        "                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}",
        "        for name in MUST_IMPORTS:",
        "            self.assertIn(name, imported)",
        "            self.assertIn(name, called)",
        "",
        "    def test_upstream_modules_are_importable(self):",
        "        for module in MODULES:",
        "            imported = __import__(module[\"import_path\"], fromlist=module[\"exports\"])",
        "            for name in module[\"exports\"]:",
        "                self.assertTrue(callable(getattr(imported, name)), name)",
        "",
        "    def test_cli_usage_examples(self):",
        "        for example in EXAMPLES:",
        "            code, out, err = self.run_cli(example[\"argv\"])",
        "            self.assertEqual(example[\"exit_code\"], code, example)",
        "            if example[\"stdout\"]:",
        "                self.assertEqual(example[\"stdout\"], out, example)",
        "            if example[\"stderr\"]:",
        "                self.assertEqual(example[\"stderr\"], err, example)",
        "",
        "    def test_entry_runs_as_subprocess(self):",
        "        example = EXAMPLES[0]",
        "        proc = subprocess.run(",
        "            [sys.executable, \"main.py\", *example[\"argv\"]],",
        "            cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=60,",
        '            env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),',
        '            encoding="utf-8", errors="replace",',
        "        )",
        "        self.assertEqual(example[\"exit_code\"], proc.returncode, proc.stderr)",
        "        if example[\"stdout\"]:",
        "            self.assertEqual(example[\"stdout\"], self.normalize(proc.stdout))",
        "        if example[\"stderr\"]:",
        "            self.assertEqual(example[\"stderr\"], self.normalize(proc.stderr))",
        "",
        "",
        'if __name__ == "__main__":',
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)


def _safe_relative(raw: str) -> str:
    value = str(raw or "").replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value) or ".." in value.split("/"):
        raise AssemblyError("UNSAFE_PATH", f"画像附加文件路径不安全：{raw!r}")
    return value


def _clean_replay_dir(root: Path) -> Path:
    """Copy product files into an isolated empty directory for standalone replay."""
    target = Path(tempfile.mkdtemp(prefix="ideaflow-clean-replay-"))
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts or excluded(relative):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
    return target


def _apply_profile_artifacts(root: Path, profile: dict) -> None:
    """Copy explicitly declared support files and run declared acceptance verifiers."""
    for row in profile.get("support_files") or []:
        if not isinstance(row, dict):
            raise AssemblyError("BAD_PROFILE", "support_files 项必须是对象")
        target_rel = _safe_relative(row.get("path"))
        source_rel = _safe_relative(row.get("source"))
        source = (REPO_ROOT / source_rel).resolve()
        if not source.is_file() or REPO_ROOT.resolve() not in source.parents:
            raise AssemblyError("SUPPORT_MISSING", f"找不到附加文件来源：{source_rel}")
        target = root / target_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    for row in profile.get("verify_commands") or []:
        if not isinstance(row, dict) or not isinstance(row.get("command"), list) or not row["command"]:
            raise AssemblyError("BAD_PROFILE", "verify_commands 项必须包含 command 数组")
        display = [str(item) for item in row["command"]]
        clean = bool(row.get("clean_dir"))
        replay_dir = _clean_replay_dir(root) if clean else None
        try:
            result = _run(_resolve_command(display), replay_dir or root, 180)
        finally:
            if replay_dir is not None:
                shutil.rmtree(replay_dir, ignore_errors=True)
        log_rel = _safe_relative(row.get("log") or "eval/verify.log")
        target = root / log_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        header = "$ " + " ".join(display) + "\n"
        if clean:
            header += "cwd: clean replay directory\n"
        stdout = str(result.get("stdout") or "")
        text = (header
                + f"exit_code: {result['exit_code']}\n"
                + "stdout:\n" + stdout + "\n"
                + "stderr:\n" + str(result.get("stderr") or "") + "\n")
        target.write_text(text, encoding="utf-8", newline="\n")
        expected_exit = row.get("expected_exit_code")
        expected_stdout = row.get("expected_stdout_contains")
        if (expected_exit is not None and int(result["exit_code"]) != int(expected_exit)) or (
                expected_stdout and str(expected_stdout) not in stdout):
            raise AssemblyError(
                "VERIFY_FAILED",
                f"验收命令未通过：{' '.join(display)}（exit={result['exit_code']}，日志 {log_rel}）")


def _command_text(command) -> str:
    if isinstance(command, (list, tuple)):
        return " ".join('"' + str(item) + '"' if " " in str(item) else str(item)
                        for item in command)
    return str(command or "")


def _delivery_kind(manifest: dict, scaffold: dict | None = None) -> str:
    """从冻结交付/启动契约统一判定交付类型：static_web / web_app / cli。"""
    entry = manifest.get("entrypoint") if isinstance(manifest.get("entrypoint"), dict) else {}
    entry_path = str(entry.get("path") or "").strip().lower()
    dc = manifest.get("delivery_contract") if isinstance(manifest.get("delivery_contract"), dict) else {}
    if not dc and isinstance(scaffold, dict) and isinstance(scaffold.get("delivery_contract"), dict):
        dc = scaffold["delivery_contract"]
    project_type = str(dc.get("project_type") or (scaffold or {}).get("project_type") or "").strip().lower()
    app_type = str(dc.get("app_type") or manifest.get("app_type") or "").strip().lower()
    if project_type == "static_web" or app_type == "static_web":
        return "static_web"
    if app_type == "web":
        if dc.get("allows_backend") is False or entry_path.endswith((".html", ".htm")):
            return "static_web"
        return "web_app"
    if entry_path.endswith((".html", ".htm")):
        return "static_web"
    return "cli"


def validate_readme_and_manifest(manifest: dict, readme_text: str,
                                 scaffold: dict | None = None) -> list[str]:
    """生成后确定性校验 README 与 app_manifest 的命令、入口和交付类型一致性。"""
    problems: list[str] = []
    kind = _delivery_kind(manifest, scaffold)
    entry = manifest.get("entrypoint") if isinstance(manifest.get("entrypoint"), dict) else {}
    entry_path = str(entry.get("path") or "").strip()
    start_cmd = entry.get("start_command")
    cmd_list = [str(item) for item in start_cmd] if isinstance(start_cmd, list) else []
    url = str(entry.get("url") or "").strip()
    readme = str(readme_text or "")

    if not entry_path:
        problems.append("app_manifest.entrypoint.path 为空")
        return problems

    if kind == "static_web":
        if not entry_path.lower().endswith((".html", ".htm")):
            problems.append(f"static_web 入口必须为 HTML 文件，实际：{entry_path}")
        if len(cmd_list) >= 2 and Path(cmd_list[0]).stem.lower() in {"python", "python3", "py"}:
            if cmd_list[1].replace("\\", "/").lstrip("./") == entry_path.replace("\\", "/").lstrip("./"):
                problems.append(f"static_web 的 start_command 禁止用 python 直接执行 HTML：{cmd_list}")
        if url and not url.lower().startswith("file://"):
            problems.append(f"static_web 的 entrypoint.url 必须为 file:// URI，实际：{url}")
        if "file://" not in readme or entry_path not in readme:
            problems.append(f"static_web 的 README 必须包含 file:// 打开方式与入口 {entry_path}")
        if re.search(rf"\bpython(?:3)?\s+{re.escape(entry_path)}\b", readme, re.IGNORECASE):
            problems.append(f"static_web 的 README 禁止输出 python {entry_path} 命令")
    elif kind == "web_app":
        if not cmd_list:
            problems.append("web_app 缺少 entrypoint.start_command")
        if f"python {entry_path} <参数>" in readme:
            problems.append(f"web_app 的 README 禁止输出 CLI 占位命令：python {entry_path} <参数>")
        if entry_path not in readme and _command_text(cmd_list) not in readme:
            problems.append(f"web_app 的 README 缺少启动命令或入口 {entry_path}")
        health = manifest.get("health_check") if isinstance(manifest.get("health_check"), dict) else {}
        health_path = str(health.get("url") or health.get("path") or "/api/health").strip()
        if health_path and health_path not in readme and "/api/health" not in readme:
            problems.append(f"web_app 的 README 缺少健康探活说明（{health_path}）")
    else:
        if not entry_path.lower().endswith(".py"):
            problems.append(f"cli 入口必须为 Python 文件，实际：{entry_path}")
        if not cmd_list or Path(cmd_list[0]).stem.lower() not in {"python", "python3", "py"}:
            problems.append(f"cli 的 start_command 必须通过 Python 启动，实际：{cmd_list}")
        if f"python {entry_path}" not in readme:
            problems.append(f"cli 的 README 缺少 python {entry_path} 运行说明")
    return problems


def generate_readme(manifest: dict, scaffold: dict, files: list[str],
                    profile: dict | None = None) -> str:
    """面向外部用户的 README：只看这一页就能在空目录里跑起来。"""
    entry = manifest["entrypoint"]
    test_dir = scaffold["testing"]["test_dir"]
    entry_path = str(entry.get("path") or "")
    kind = _delivery_kind(manifest, scaffold)
    static_web = kind == "static_web"
    web_app = kind == "web_app"
    has_tests = bool((scaffold.get("testing") or {}).get("test_dir") and any(
        isinstance(module, dict) and module.get("test_file")
        for module in scaffold.get("modules") or []))
    lines = [
        f"# {manifest['app_name']}",
        "",
        manifest["summary"],
        "",
        "本工程由 IdeaFlow 自动装配生成：业务模块、配对单测、跨模块集成测试、入口与契约清单"
        "由流水线按 `scaffold_contract.json` 落盘，本 README 由 `app_manifest.json` 渲染。",
        "",
        "## 环境要求",
        "",
        f"- {manifest.get('dependencies', {}).get('runtime', 'python>=3.11')}",
        "- 仅需支持 HTML/CSS/JavaScript 的现代浏览器（支持 `file://` 离线打开）" if static_web else "- 无第三方依赖，标准库即可运行",
        "",
        "## 运行",
        "",
    ]
    if static_web:
        file_url = str(entry.get("url") or "").strip()
        lines.extend([
            f"直接双击或用浏览器以 `file://` 方式打开 `{entry_path}`（无需后端服务或命令行参数）。",
            *([] if not file_url else [f"- 本地打开地址：`{file_url}`"]),
            "",
            "## 使用示例",
            "",
        ])
        for item in entry.get("usage_examples") or [f"浏览器打开 {entry_path}（file://）"]:
            lines.append(f"- {item}")
        lines.append("")
    elif web_app:
        start_cmd = _command_text(entry.get("start_command")) or f"python {entry_path}"
        url = str(entry.get("url") or "http://127.0.0.1:8000/").strip()
        health = manifest.get("health_check") if isinstance(manifest.get("health_check"), dict) else {}
        health_ep = str(health.get("url") or health.get("path") or "/api/health").strip()
        if health_ep.startswith("/"):
            health_url = url.rstrip("/") + health_ep
        else:
            health_url = health_ep
        lines.extend([
            "```bash",
            start_cmd,
            "```",
            "",
            f"- 浏览器访问地址：`{url}`",
            f"- 健康检查接口：`{health_url}`（`{health_ep}`）",
            "",
            "## 使用示例",
            "",
        ])
        for item in entry.get("usage_examples") or [f"启动服务后访问 {url}"]:
            lines.append(f"- {item}")
        lines.append("")
        if has_tests:
            lines.extend([
                "## 测试",
                "",
                "```bash",
                f"python -m unittest discover -s {test_dir} -p \"test_*.py\" -v",
                "```",
                "",
            ])
    else:
        lines.extend([
            "```bash",
            f"python {entry_path} <参数>",
            "```",
            "",
            "## 使用示例",
            "",
            "| 命令 | 期望输出 | 退出码 |",
            "| --- | --- | --- |",
        ])
        for example in (profile or {}).get("usage_examples") or []:
            if not isinstance(example, dict) or not isinstance(example.get("argv"), list):
                continue
            command = _usage_command(entry_path, example["argv"])
            output = str(example.get("stdout") or example.get("stderr") or "").strip() or "（无输出）"
            lines.append(f"| `{command}` | `{output}` | {int(example.get('exit_code', 0))} |")
        lines.extend([
            "",
            "## 测试",
            "",
            "```bash",
            f"python -m unittest discover -s {test_dir} -p \"test_*.py\" -v",
            "```",
            "",
            "单测按模块配对生成（`tests/test_<module>.py`），集成测试覆盖入口对全部上游模块的调用链。",
            "",
        ])
    if static_web and not has_tests:
        lines.extend([
            "## 测试",
            "",
            "本工程为静态 Web 页面，验收以 `tests/t_acc_cases.json` 对应的独立浏览器用例与 T-ACC 报告为准。",
            "",
        ])
    verify_rows = [row for row in (profile or {}).get("verify_commands") or []
                   if isinstance(row, dict) and isinstance(row.get("command"), list)]
    if verify_rows:
        lines.extend(["## 规格验收校验", "", "```bash"])
        for row in verify_rows:
            lines.append(" ".join(str(item) for item in row["command"]))
        lines.extend(["```", ""])
        logs = [str(row.get("log") or "") for row in verify_rows if row.get("log")]
        if logs:
            lines.extend(["运行结果记录在：" + "、".join(f"`{path}`" for path in logs) + "。",
                          "上述命令在干净目录独立复跑并留存日志，验收成员可按本 README 复核。", ""])
    lines.extend([
        "## 工程结构",
        "",
        "```text",
        *[f"{path}" for path in files],
        "```",
        "",
        "## 契约",
        "",
        "- `scaffold_contract.json`：阶段 1 工程骨架与共享接口契约；",
        "- `app_manifest.json`：成品运行清单（启动命令、探活、功能测试、用户剧本）；",
        "- `tests/t_acc_cases.json`：ACC 验收项到可执行用例的映射。",
        "",
    ])
    return "\n".join(lines)


def _resolve_command(command: list[str], python: str = sys.executable) -> list[str]:
    resolved = []
    for item in command:
        if item in {"python", "python3", "py"}:
            resolved.append(python)
        else:
            resolved.append(item)
    return resolved


def _run(command: list[str], cwd: Path, timeout: float = 180.0) -> dict:
    started = time.perf_counter()
    try:
        proc = subprocess.run(command, cwd=str(cwd), capture_output=True, text=True,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),
                              encoding="utf-8", errors="replace", timeout=timeout,
                              **hidden_process_kwargs())
        return {
            "command": command,
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }
    except subprocess.TimeoutExpired as error:
        return {
            "command": command,
            "exit_code": -1,
            "stdout": (error.stdout or "") if isinstance(error.stdout, str) else "",
            "stderr": f"TIMEOUT: {timeout}s",
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }
    except OSError as error:
        return {
            "command": command,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"OSError: {error}",
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }


def run_checks(workspace: str | Path, manifest: dict, scaffold: dict,
               profile: dict | None = None, *, python: str | None = None) -> dict:
    """跑工程自检：单元/集成测试 + 探活 + 使用示例（只取证，不替代 T-ACC）。"""
    root = Path(workspace).resolve()
    python = python or sys.executable
    testing = scaffold["testing"]
    unit = _run(_resolve_command(testing["unit_command"], python), root)
    integration = _run(_resolve_command(testing["integration_command"], python), root)
    health = manifest.get("health_check") or {}
    health_result = None
    if health.get("command"):
        health_result = _run(_resolve_command(list(health["command"]), python), root,
                             float(health.get("timeout_seconds") or 60))
        expected = [int(code) for code in health.get("expected_exit_codes") or [0]]
        contains = str(health.get("expected_stdout_contains") or "").replace("\r\n", "\n")
        health_result["passed"] = (
            health_result["exit_code"] in expected
            and (not contains or (contains.rstrip("\n") or contains) in health_result["stdout"])
        )
    example_results = []
    entry_file = str(scaffold["assembly"]["entry_file"])
    for example in (profile or {}).get("usage_examples") or []:
        if not isinstance(example, dict) or not isinstance(example.get("argv"), list):
            continue
        command = [python, entry_file, *[str(item) for item in example["argv"]]]
        result = _run(command, root, 60)
        stdout = _example_output(result["stdout"])
        stderr = _example_output(result["stderr"])
        expected_exit = int(example.get("exit_code", 0))
        expected_stdout = _example_output(example.get("stdout"))
        expected_stderr = _example_output(example.get("stderr"))
        passed = result["exit_code"] == expected_exit
        if expected_stdout:
            passed = passed and stdout == expected_stdout
        if expected_stderr:
            passed = passed and stderr == expected_stderr
        example_results.append({
            "command": command,
            "exit_code": result["exit_code"],
            "stdout": stdout,
            "stderr": stderr,
            "expected_exit_code": expected_exit,
            "expected_stdout": expected_stdout,
            "expected_stderr": expected_stderr,
            "passed": passed,
        })
    problems: list[str] = []
    if unit["exit_code"] != 0:
        problems.append(f"单元测试未通过 exit={unit['exit_code']}")
    if integration["exit_code"] != 0:
        problems.append(f"集成测试未通过 exit={integration['exit_code']}")
    if health_result is not None and not health_result.get("passed"):
        problems.append("探活未通过")
    for item in example_results:
        if not item["passed"]:
            problems.append("使用示例未通过：" + " ".join(item["command"]))
    return {
        "unit": unit,
        "integration": integration,
        "health": health_result,
        "examples": example_results,
        "problems": problems,
    }


def write_g1_manifest(workspace: str | Path, manifest: dict) -> dict:
    """生成成员 3 既有 G1 口径的 `manifest.json`（逐文件哈希 + 启动/冒烟命令）。"""
    root = Path(workspace).resolve()
    tracked = None
    sidecar = root / "project_files.json"
    if sidecar.exists() or sidecar.is_symlink():
        from file_scope import check_fs_structural_conflict, normalize

        check_fs_structural_conflict(root, ["project_files.json"])
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        names = data.get("files") if isinstance(data, dict) else None
        if not isinstance(names, list) or not names or not all(
                isinstance(item, str) and item == normalize(item) for item in names):
            raise ValueError("INVALID_PROJECT_FILES")
        check_fs_structural_conflict(root, names)
        tracked = set(names)
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == "manifest.json" or excluded(Path(relative)):
            continue
        if tracked is not None and relative not in tracked and relative != "app_manifest.json":
            continue
        files.append({
            "path": relative,
            "sha256": _sha256(path),
            "size": path.stat().st_size,
        })
    entry = str(manifest["entrypoint"]["path"])
    health = manifest.get("health_check") or {}
    start_cmd = manifest["entrypoint"].get("start_command")
    run_cmd = _command_text(start_cmd if isinstance(start_cmd, list) and start_cmd
                            else ["python", entry]).replace("python", "{python}", 1)
    smoke = list(health.get("command") or start_cmd or ["python", entry])
    payload = {
        "artifact_type": str(manifest.get("app_type") or "cli"),
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "entry": entry,
        "run_cmd": run_cmd,
        "smoke_cmd": " ".join('"' + str(item) + '"' if " " in str(item) else str(item)
                              for item in smoke).replace("python", "{python}", 1),
        "smoke_expect_stdout": str(health.get("expected_stdout_contains") or ""),
        "lock_sha256": _sha256(root / "requirements.lock")
        if (root / "requirements.lock").is_file() else "",
        "files": files,
    }
    write_json(root / "manifest.json", payload)
    return payload


def verify_g1_manifest(workspace: str | Path) -> list[str]:
    """核对 manifest.json 与真实文件逐字节一致（files_checked 的证据）。"""
    root = Path(workspace).resolve()
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return ["缺少 manifest.json"]
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return [f"manifest.json 不可读：{error}"]
    items = payload.get("files")
    if not isinstance(items, list) or not items:
        return ["manifest.json 的 files 为空"]
    problems: list[str] = []
    listed = set()
    for item in items:
        relative = str(item.get("path") or "")
        target = root / relative
        if not target.is_file():
            problems.append(f"{relative} 缺失")
            continue
        listed.add(relative)
        if _sha256(target) != item.get("sha256"):
            problems.append(f"{relative} 哈希不一致")
        elif target.stat().st_size != item.get("size"):
            problems.append(f"{relative} 大小不一致")
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == "manifest.json" or excluded(Path(relative)):
            continue
        if relative not in listed:
            problems.append(f"{relative} 未写入 manifest")
    return problems


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def assemble(workspace: str | Path, spec: dict, scaffold: dict, profile: dict, *,
             case_mapping: dict | None = None, created_at: str | None = None) -> dict:
    """把已生成的兄弟模块装配成完整可运行工程（主入口/集成测试/README/清单）。"""
    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if not isinstance(profile, dict):
        raise AssemblyError("BAD_PROFILE", "缺少产品画像")
    manifest_path = root / str(scaffold["assembly"]["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    entry_source = generate_entry_source(scaffold, profile)
    problems = check_entry_calls(entry_source, scaffold)
    if problems:
        raise AssemblyError("SHELL_ENTRY", "；".join(problems))
    _write_text(root / str(scaffold["assembly"]["entry_file"]), entry_source)
    _write_text(root / str(scaffold["assembly"]["integration_test_file"]),
                generate_integration_test_source(scaffold, profile, manifest))
    _write_text(root / "tests" / "__init__.py", '"""工程测试包。"""\n')
    for module in scaffold.get("modules") or []:
        package_dir = (root / module["file_path"]).parent
        if package_dir == root:
            continue
        init_file = package_dir / "__init__.py"
        if not init_file.exists():
            _write_text(init_file, f'"""{scaffold["root_package"]} 业务包。"""\n')

    manifest["entrypoint"] = {
        "path": str(scaffold["assembly"]["entry_file"]),
        "start_command": [DEFAULT_PYTHON, str(scaffold["assembly"]["entry_file"])],
        "readme_path": "README.md",
        "usage_examples": [
            _usage_command(str(scaffold["assembly"]["entry_file"]), example["argv"])
            for example in profile.get("usage_examples") or []
            if isinstance(example, dict) and example.get("argv")
        ] or [f"python {scaffold['assembly']['entry_file']}"],
    }
    if profile.get("health_check"):
        manifest["health_check"] = json.loads(json.dumps(profile["health_check"]))
    if profile.get("dependencies"):
        manifest["dependencies"] = json.loads(json.dumps(profile["dependencies"]))
    if profile.get("user_journeys"):
        manifest["user_journeys"] = json.loads(json.dumps(profile["user_journeys"]))
    manifest["functional_check"] = {
        "command": list(scaffold["testing"]["unit_command"]),
        "expected_exit_codes": [0],
        "covers_acceptance_ids": [str(row["id"]) for row in spec.get("acceptance") or []],
        "timeout_seconds": 120,
    }
    write_json(manifest_path, manifest)

    _write_text(root / "requirements.txt", "# 本工程只使用 Python 标准库，无第三方依赖\n")
    _write_text(root / "requirements.lock", "")
    if case_mapping:
        write_json(root / "tests" / "t_acc_cases.json", case_mapping)
    _apply_profile_artifacts(root, profile)
    extra_allowed: set[str] = set()
    for row in profile.get("support_files") or []:
        if isinstance(row, dict) and isinstance(row.get("path"), str):
            extra_allowed.add(Path(row["path"]).as_posix())
    for row in profile.get("verify_commands") or []:
        if isinstance(row, dict) and isinstance(row.get("log"), str):
            extra_allowed.add(Path(row["log"]).as_posix())
    unknown = [path for path in unexpected_product_files(root, scaffold)
               if path not in extra_allowed]
    if unknown:
        raise AssemblyError("UNKNOWN_FILE",
                            "发现不属于本次骨架的未登记文件：" + "、".join(unknown[:8]))
    files = canonical_product_files(root, scaffold)
    files.extend(sorted(path for path in extra_allowed
                        if (root / path).is_file() and path not in files))
    if "README.md" not in files:
        files.append("README.md")
    write_json(root / "project_files.json", {"files": sorted(set(files))})
    readme_text = generate_readme(manifest, scaffold, files, profile)
    doc_problems = validate_readme_and_manifest(manifest, readme_text, scaffold=scaffold)
    if doc_problems:
        raise AssemblyError("DOC_CONTRACT_MISMATCH", "；".join(doc_problems))
    _write_text(root / "README.md", readme_text)
    write_g1_manifest(root, manifest)
    return {
        "manifest": manifest,
        "entry": str(scaffold["assembly"]["entry_file"]),
        "files": files + ["README.md", "manifest.json"],
        "entry_problems": problems,
    }


def _manifest_document(base: dict, *, verified: bool, acceptance_report_path: str | None,
                       verified_at: str | None) -> dict:
    manifest = json.loads(json.dumps(base))
    if verified:
        manifest["stage"] = "verified"
        manifest["verification"] = {
            "files_checked": True,
            "anti_shell_passed": True,
            "functional_passed": True,
            "verified_at": verified_at or _now(),
            "notes": "阶段 3 自动装配：入口调用链 AST 检查、单元/集成测试与探活全部通过；"
                     "对外签收以成员 6 的 T-ACC 报告与成员 1 的最终批准为准。",
        }
        if acceptance_report_path:
            manifest["verification"]["acceptance_report_path"] = acceptance_report_path
    else:
        manifest["stage"] = "draft"
        manifest.pop("verification", None)
    return manifest


def finalize_manifest(workspace: str | Path, scaffold: dict, manifest: dict, *,
                      results: dict, acceptance_report_path: str | None = None,
                      verified_at: str | None = None) -> dict:
    """按自检结果把成品清单填实：全部通过才升级 verified，并重写 G1 清单。

    两遍写盘避免“先写 verified 再发现清单哈希不一致”留下假绿：
    先按 draft 落盘并核对 G1 清单，确认无误后才写 verified 并复核一次。
    """
    from scaffold_contract import require_valid

    root = Path(workspace).resolve()
    manifest_path = root / str(scaffold["assembly"]["manifest_path"])
    passed = not results.get("problems")

    draft = _manifest_document(manifest, verified=False,
                               acceptance_report_path=None, verified_at=None)
    require_valid(draft, "app-manifest.schema.json", "成品清单")
    write_json(manifest_path, draft)
    write_g1_manifest(root, draft)
    file_problems = verify_g1_manifest(root)
    if not passed or file_problems:
        return {
            "manifest": draft,
            "stage": draft["stage"],
            "passed": False,
            "file_problems": file_problems,
            "checks": results,
        }

    final = _manifest_document(manifest, verified=True,
                               acceptance_report_path=acceptance_report_path,
                               verified_at=verified_at)
    require_valid(final, "app-manifest.schema.json", "成品清单")
    write_json(manifest_path, final)
    write_g1_manifest(root, final)
    file_problems = verify_g1_manifest(root)
    if file_problems:  # pragma: no cover - 理论竞态：写盘后文件被外部改动
        write_json(manifest_path, draft)
        write_g1_manifest(root, draft)
        return {
            "manifest": draft,
            "stage": draft["stage"],
            "passed": False,
            "file_problems": file_problems,
            "checks": results,
        }
    return {
        "manifest": final,
        "stage": final["stage"],
        "passed": True,
        "file_problems": [],
        "checks": results,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="assembly.py",
        description="阶段 3：把已落盘的兄弟模块装配成完整独立工程",
    )
    parser.add_argument("--workspace", required=True, help="工程目录（含 scaffold_contract.json）")
    parser.add_argument("--spec", required=True, help="设计规格 spec.json")
    parser.add_argument("--profile", required=True, help="产品画像 JSON")
    parser.add_argument("--check", action="store_true", help="装配后立即跑单元/集成测试与探活")
    args = parser.parse_args(argv)

    root = Path(args.workspace)
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    profile = json.loads(Path(args.profile).read_text(encoding="utf-8"))
    scaffold = json.loads((root / "scaffold_contract.json").read_text(encoding="utf-8"))
    result = assemble(root, spec, scaffold, profile)
    print(f"entry: {result['entry']}；files={len(result['files'])}")
    if args.check:
        checks = run_checks(root, result["manifest"], scaffold, profile)
        for key in ("unit", "integration"):
            print(f"{key}: exit={checks[key]['exit_code']}")
        print("problems:", checks["problems"] or "none")
        return 0 if not checks["problems"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
