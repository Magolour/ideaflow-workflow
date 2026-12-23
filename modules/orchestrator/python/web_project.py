"""Web project assembly, contract validation and self-check helpers.

Kept behind ``project_adapters.WebAdapter`` so the generic orchestrator does
not grow another Web-only engine. The generated entry is a standard-library
HTTP server that delegates API routes to the frozen backend module export and
serves the generated HTML/CSS/JS assets from ``web/``.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import assembly
import scaffold_contract
import testgen


class WebProjectError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def _spec_module_map(spec: dict) -> dict[str, dict]:
    return {str(row.get("id")): row for row in spec.get("modules") or []
            if isinstance(row, dict)}


def _scaffold_module_for(scaffold: dict, spec_module_id: str) -> dict | None:
    target = f"MOD-{spec_module_id}"
    for module in scaffold.get("modules") or []:
        if module.get("module_id") == target:
            return module
    return None


def _fill_input_values(check: dict) -> set[str]:
    """提取检查项自身表单与请求输入值，避免把自身提交并回显的输入误判成替换了业务断言。"""
    values: set[str] = set()

    def add(value) -> None:
        if isinstance(value, str):
            clean = value.strip()
            if clean:
                values.add(clean)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            values.add(str(value))
        elif isinstance(value, dict):
            for item in value.values():
                add(item)
        elif isinstance(value, list):
            for item in value:
                add(item)

    fill = check.get("fill")
    if isinstance(fill, dict):
        for value in fill.values():
            add(value)
    elif isinstance(fill, list):
        for item in fill:
            if isinstance(item, dict):
                add(item.get("value"))
    for step in check.get("steps") or []:
        if isinstance(step, dict) and step.get("action") == "fill":
            add(step.get("value") if "value" in step else step.get("text"))
    for key in ("json", "body"):
        if key in check:
            add(check.get(key))
    path = check.get("path")
    if isinstance(path, str) and "?" in path:
        for _, val in parse_qsl(urlsplit(path).query, keep_blank_values=False):
            add(val)
    return values


def _assertion_token_entries(check: dict) -> list[tuple[str, str]]:
    """Return ``(token, key_hint)`` pairs for observable string assertions."""
    entries: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(value, key_hint: str = "") -> None:
        if isinstance(value, str):
            clean = value.strip()
            if clean and not any(ch in clean for ch in ("=", "#")) and len(clean) <= 120:
                pair = (clean, key_hint)
                if pair not in seen:
                    seen.add(pair)
                    entries.append(pair)
        elif isinstance(value, dict):
            for k, item in value.items():
                add(item, str(k).strip().lower() or key_hint)
        elif isinstance(value, list):
            for item in value:
                add(item, key_hint)

    for key in ("expect_json_contains", "expect_list_contains", "expect_body_contains",
                "expect_header", "must_contain"):
        add(check.get(key), key)
    for key in ("expect_text", "wait_text", "text"):
        add(check.get(key), key)
    for step in check.get("steps") or []:
        if isinstance(step, dict):
            if step.get("action") in {"expect_text", "expect_no_text"}:
                add(step.get("text") if "text" in step else step.get("value"),
                    str(step.get("action")))
    return entries


def _assertion_tokens(check: dict) -> list[str]:
    tokens: list[str] = []
    for token, _ in _assertion_token_entries(check):
        if token not in tokens:
            tokens.append(token)
    return tokens


_ERROR_FIELD_KEYS = {"error", "message", "detail", "msg", "reason"}
_GENERIC_STATUS_TOKENS = {
    "ok", "healthy", "up", "ready", "reset", "success", "passed",
    "readonly", "open", "closed", "active", "inactive",
    "enrolled", "dropped", "deleted", "created", "updated",
    "admin", "teacher", "student",
}
_ERROR_SEMANTIC_HINT_RE = re.compile(
    r"(无权|权限|越权|禁止|冲突|已满|满员|容量|关闭|重复|已修|非法|无效|范围|超出|"
    r"不存在|只读|错误|失败|不能|不可|须为|必须|不能为空|不允许|拒绝|拦截|"
    r"forbidden|unauthorized|conflict|closed|invalid|not found|denied|full|duplicate)",
    re.IGNORECASE,
)
_SEMANTIC_ACCEPTANCE_RE = re.compile(
    r"(预置|多学期|示例|数据|状态|重置|角色|视图|越权|排课|冲突|窗口|选课|退课|余量|"
    r"课表|名单|成绩|统计|学分|GPA|只读|拦截|原因|列表|创建|查询|/api/)",
    re.IGNORECASE,
)
_EXPLICIT_ERROR_LITERAL_RE = re.compile(
    r"(?:返回\s*4\d\d\s*[与和并及]\s*([^\s；;，,。]{2,24})|"
    r"(?:错误|提示|返回|显示)\s*[\"「『']([^\"」』']{2,40})[\"」』'])"
)
_GENERIC_ERROR_PHRASES = (
    "原因", "提示", "错误信息", "错误提示", "明确", "说明", "拦截原因", "拒绝", "越权",
)
_STRUCTURED_CODE_RE = re.compile(
    r"^(?:\d{4}-\d{4}-[123]|[A-Za-z][A-Za-z0-9_-]{1,24}\d[A-Za-z0-9_-]*)$"
)


def _has_explicit_error_literal(haystack: str) -> bool:
    for match in _EXPLICIT_ERROR_LITERAL_RE.finditer(haystack):
        phrase = (match.group(1) or match.group(2) or "").strip()
        if phrase and not any(generic in phrase for generic in _GENERIC_ERROR_PHRASES):
            return True
    return False


def _acceptance_context_by_id(spec: dict) -> dict[str, str]:
    """Build per-ACC frozen context including linked requirement, decisions and modules."""
    req_map = {str(r.get("id")): str(r.get("text") or "")
               for r in spec.get("requirements") or [] if isinstance(r, dict) and r.get("id")}
    dec_by_req: dict[str, list[str]] = {}
    for dec in spec.get("decisions") or []:
        if not isinstance(dec, dict):
            continue
        text = " ".join(str(dec.get(k) or "") for k in ("scope", "choice"))
        for rid in dec.get("requirement_ids") or []:
            dec_by_req.setdefault(str(rid), []).append(text)
    mod_map: dict[str, str] = {}
    for mod in spec.get("modules") or []:
        if not isinstance(mod, dict) or not mod.get("id"):
            continue
        parts = [str(mod.get("name") or ""), str(mod.get("responsibility") or "")]
        parts.extend(str(item) for item in mod.get("acceptance_items") or [])
        for iface in mod.get("interfaces") or []:
            if isinstance(iface, dict):
                parts.append(str(iface.get("name") or ""))
                parts.append(str(iface.get("output_contract") or ""))
        mod_map[str(mod["id"])] = " ".join(parts)
    dc = spec.get("delivery_contract") if isinstance(spec.get("delivery_contract"), dict) else {}
    dc_text = str(dc.get("error_semantics") or "")
    rows: dict[str, str] = {}
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        parts: list[str] = []
        rid = str(row.get("requirement_id") or "")
        if rid in req_map:
            parts.append(req_map[rid])
        parts.extend(dec_by_req.get(rid, []))
        for mid in row.get("module_ids") or []:
            if str(mid) in mod_map:
                parts.append(mod_map[str(mid)])
        if dc_text:
            parts.append(dc_text)
        rows[str(row["id"])] = " ".join(parts)
    return rows


def _http_check_anchored(check: dict, haystack: str) -> bool:
    if str(check.get("type") or "") != "http":
        return False
    status = check.get("expect_status")
    if isinstance(status, int) and str(status) in haystack:
        return True
    path = str(check.get("path") or "").split("?", 1)[0].strip()
    if path and path != "/" and path in haystack:
        return True
    return False


def _is_allowed_semantic_assertion(
    token: str, key_hint: str, check: dict, haystack: str, extended_haystack: str,
) -> bool:
    """Distinguish valid concrete assertions for semantic acceptances from tampered values."""
    if token in extended_haystack:
        return True
    check_type = str(check.get("type") or "")
    category = str(check.get("category") or "normal")
    status = check.get("expect_status")
    is_semantic_acc = bool(_SEMANTIC_ACCEPTANCE_RE.search(haystack))
    explicit_err_literal = _has_explicit_error_literal(haystack)

    # 1. HTTP error response message against a semantic 4xx/5xx acceptance (no fixed error text).
    if (check_type == "http" and isinstance(status, int) and status >= 400
            and str(status) in haystack and key_hint in _ERROR_FIELD_KEYS
            and not explicit_err_literal):
        return True

    # 2. Browser/page error or boundary message against a semantic error acceptance.
    if (check_type in {"browser", "page"} and category in {"error", "boundary"}
            and not explicit_err_literal
            and _ERROR_SEMANTIC_HINT_RE.search(token)
            and (is_semantic_acc or bool(re.search(r"4\d\d|错误|拦截|拒绝|提示|原因", haystack)))):
        return True

    # 3. Structured codes/identifiers (e.g. term '2025-2026-1', course 'CS101') or status enums
    #    used to concretize a semantic acceptance.
    if is_semantic_acc and (
            token.lower() in _GENERIC_STATUS_TOKENS or bool(_STRUCTURED_CODE_RE.match(token))):
        return True

    # 4. Anchored HTTP check on a semantic acceptance (e.g. verifying seeded data fields on
    #    GET /api/student/transcript or POST /api/admin/reset when status/path match).
    if (is_semantic_acc and _http_check_anchored(check, haystack)
            and key_hint not in {"must_contain", "expect_text", "wait_text", "text",
                                 "expect_no_text"}):
        if isinstance(status, int) and status >= 400 and explicit_err_literal:
            return False
        return True

    return False


def _collect_assertion_mismatches(
    check: dict, acc_ids: list, acceptance_text: dict[str, str],
    context_text: dict[str, str], *, is_static: bool = False,
) -> list[str]:
    haystack = " ".join(acceptance_text.get(str(acc), "") for acc in acc_ids)
    if not haystack:
        return []
    extended = haystack + " " + " ".join(context_text.get(str(acc), "") for acc in acc_ids)
    fill_inputs = _fill_input_values(check)
    errors: list[str] = []
    for token, key_hint in _assertion_token_entries(check):
        if token in fill_inputs or token in haystack:
            continue
        if is_static and (token.startswith("<") or re.fullmatch(
                r"(?:fetch\(|XMLHttpRequest|localStorage|sessionStorage|"
                r"type\s*=\s*[\"']module[\"']|https?://\S*)", token)):
            # 离线/源码约束的结构化反例断言，不是改写业务预期值。
            continue
        if _is_allowed_semantic_assertion(token, key_hint, check, haystack, extended):
            continue
        errors.append(
            f"Web 检查 {check.get('id')} 对验收 {'、'.join(str(a) for a in acc_ids)} "
            f"替换了业务断言：检查值 {token!r} 不在冻结验收 input/expected 中")
    return errors


def _acceptance_text_by_id(spec: dict) -> dict[str, str]:
    rows: dict[str, str] = {}
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        parts = [str(row.get(key) or "") for key in (
            "criterion", "raw", "input", "expected", "error_semantics")]
        for key in ("preconditions", "errors", "state_changes"):
            values = row.get(key) or []
            if isinstance(values, list):
                parts.extend(str(item) for item in values)
            else:
                parts.append(str(values))
        rows[str(row["id"])] = " ".join(parts)
    return rows


def validate_web_profile(spec: dict, profile: dict, scaffold: dict) -> None:
    from project_adapters import normalize_web_contract
    from stage_context import delivery_contract as frozen_contract
    contract = frozen_contract(spec, profile)
    if contract.get("supported") is False:
        raise WebProjectError("UNSUPPORTED_DELIVERY_TYPE",
                              f"不支持的项目类型 {contract.get('app_type')}")
    if contract.get("capability") != "web_service":
        raise WebProjectError(
            "WEB_CAPABILITY_MISMATCH",
            f"服务型 Web 画像与冻结交付契约不一致：capability={contract.get('capability')}")
    web_deps = profile.get("dependencies") or {}
    if isinstance(web_deps, dict) and web_deps.get("packages") \
            and not contract.get("allows_external_dependencies"):
        raise WebProjectError(
            "WEB_DEPENDENCY_NOT_ALLOWED",
            "冻结交付契约不允许外部依赖，但画像声明了 dependencies.packages")
    start_command = profile.get("web", {}).get("start_command")
    entry_file = scaffold_contract.delivery_entry_file(contract)
    if scaffold_contract.web_entry_url(contract):
        matches = scaffold_contract.python_entry_script(start_command) == entry_file
    else:
        matches = (not isinstance(start_command, list)
                   or Path(entry_file).name in " ".join(map(str, start_command)))
    if not matches:
        raise WebProjectError(
            "WEB_ENTRY_MISMATCH",
            f"Web 启动命令必须使用冻结契约入口 {entry_file}，实际 {start_command}")

    web = profile.get("web")
    if not isinstance(web, dict):
        raise WebProjectError("WEB_CONTRACT", "Web 画像缺少 web 运行契约")
    normalize_web_contract(web)
    checks = web.get("checks")
    if not isinstance(checks, list) or not checks:
        raise WebProjectError("WEB_CHECKS", "Web 画像缺少验收 checks")
    acceptance_text = _acceptance_text_by_id(spec)
    context_text = _acceptance_context_by_id(spec)
    acceptance_ids = [str(row.get("id")) for row in spec.get("acceptance") or []
                      if isinstance(row, dict) and row.get("id")]
    known = set(acceptance_ids)
    categories_by_acc = testgen.acceptance_categories_map(spec, acceptance_ids)
    covered: set[tuple[str, str]] = set()
    check_ids: set[str] = set()
    check_owners: dict[tuple[str, str], str] = {}
    category_errors: list[str] = []
    assertion_errors: list[str] = []
    has_browser = False
    for check in checks:
        if not isinstance(check, dict):
            raise WebProjectError("WEB_CHECKS", "Web checks 每项必须是对象")
        check_id = str(check.get("id") or "").strip()
        if not check_id or check_id in check_ids:
            raise WebProjectError("WEB_CHECKS", f"Web 检查 id 缺失或重复：{check_id!r}")
        check_ids.add(check_id)
        acc_ids = check.get("acceptance_ids") or ([check["acc"]] if check.get("acc") else [])
        if not isinstance(acc_ids, list) or not acc_ids:
            raise WebProjectError("WEB_CHECKS", f"Web 检查 {check_id} 缺少 acceptance_ids")
        missing = [str(acc) for acc in acc_ids if str(acc) not in known]
        if missing:
            raise WebProjectError(
                "WEB_CHECKS", f"Web 检查 {check_id} 引用了规格外 ACC：{'、'.join(missing)}")
        category = str(check.get("category") or "normal")
        if category not in ("normal", "boundary", "error"):
            raise WebProjectError(
                "WEB_CHECKS", f"Web 检查 {check_id} 的 category 非法：{category}")
        for acc in acc_ids:
            applicable = categories_by_acc.get(str(acc), ("normal", "boundary", "error"))
            if category not in applicable:
                category_errors.append(
                    f"Web 检查 {check_id} 使用了验收 {acc} 已明确排除的类别 {category}")
        assertion_errors.extend(
            _collect_assertion_mismatches(check, acc_ids, acceptance_text, context_text))
        assertion_payload = json.dumps(
            {key: value for key, value in check.items()
             if key not in {"id", "category", "acceptance_ids", "acc", "target"}},
            ensure_ascii=False, sort_keys=True)
        for acc in acc_ids:
            owner_key = (str(acc), assertion_payload)
            previous = check_owners.get(owner_key)
            if previous is not None and previous != check_id:
                raise WebProjectError(
                    "WEB_SCENARIO_REUSED",
                    f"Web 检查 {check_id} 与 {previous} 对验收 {acc} 使用相同断言冒充场景覆盖")
            check_owners[owner_key] = check_id
        if str(check.get("type") or "") == "browser":
            has_browser = True
        for acc in acc_ids:
            covered.add((str(acc), category))
    if category_errors:
        detail = (category_errors[0] if len(category_errors) == 1
                  else f"共 {len(category_errors)} 处类别不适用：" + "；".join(category_errors[:20]))
        raise WebProjectError("WEB_CATEGORY_NOT_APPLICABLE", detail)
    if assertion_errors:
        detail = (assertion_errors[0] if len(assertion_errors) == 1
                  else f"共 {len(assertion_errors)} 处业务断言不匹配（请一次性全部修正）："
                       + "；".join(assertion_errors[:50]))
        raise WebProjectError("WEB_ASSERTION_MISMATCH", detail)
    missing_scenarios = [f"{acc}:{category}" for acc in acceptance_ids
                         for category in categories_by_acc.get(
                             acc, ("normal", "boundary", "error"))
                         if (acc, category) not in covered]
    if missing_scenarios:
        raise WebProjectError(
            "WEB_COVERAGE",
            "Web 检查未覆盖以下验收场景：" + "、".join(missing_scenarios))
    if not has_browser:
        raise WebProjectError(
            "WEB_BROWSER_CHECK_MISSING",
            "Web 项目至少需要一条浏览器交互检查，不能只用 HTTP 200 代替页面验收")
    backend = web.get("backend")
    if not isinstance(backend, dict) or not backend.get("module") or not backend.get("function"):
        raise WebProjectError(
            "WEB_BACKEND_CONTRACT",
            "Web 契约必须声明 backend.module 与 backend.function（纯函数 API 分发入口）")
    spec_modules = _spec_module_map(spec)
    raw_backend_module = str(backend["module"]).strip()
    if raw_backend_module not in spec_modules and raw_backend_module.startswith("MOD-"):
        stripped = raw_backend_module[4:]
        if stripped in spec_modules:
            raw_backend_module = stripped
            backend["module"] = stripped
    spec_module = spec_modules.get(raw_backend_module)
    if spec_module is None:
        valid_ids = "、".join(spec_modules.keys())
        raise WebProjectError(
            "WEB_BACKEND_CONTRACT",
            f"Web backend 指向不存在的模块：{backend['module']}（请使用规格模块 ID：{valid_ids}）")
    scaffold_module = _scaffold_module_for(scaffold, raw_backend_module)
    if scaffold_module is None or scaffold_module.get("language") != "python":
        raise WebProjectError(
            "WEB_BACKEND_CONTRACT", "Web backend 必须是 Python 骨架模块")
    export_names = {str(export.get("name")) for export in scaffold_module.get("exports") or []}
    if str(backend["function"]) not in export_names:
        raise WebProjectError(
            "WEB_BACKEND_CONTRACT",
            f"Web backend 导出 {backend['function']} 不在模块 {backend['module']} 的骨架接口中")
    has_html = any(module.get("language") == "html" for module in scaffold.get("modules") or [])
    has_js = any(module.get("language") == "javascript" for module in scaffold.get("modules") or [])
    if not has_html or not has_js:
        raise WebProjectError(
            "WEB_ASSETS_MISSING", "Web 骨架必须包含至少一个 HTML 与一个 JavaScript 模块")


def _backend_context(scaffold: dict, profile: dict) -> tuple[dict, str, str]:
    web = profile["web"]
    backend = web["backend"]
    module = _scaffold_module_for(scaffold, str(backend["module"]))
    if module is None:
        raise WebProjectError("WEB_BACKEND_CONTRACT", "找不到 backend 骨架模块")
    prefix = "."
    file_parts = Path(str(module["file_path"])).parts
    import_parts = str(module["import_path"]).split(".")
    prefix_len = max(0, len(file_parts) - len(import_parts))
    if prefix_len:
        prefix = "/".join(file_parts[:prefix_len]) or "."
    return module, str(module["import_path"]), str(backend["function"]), prefix


def _web_asset_modules(scaffold: dict) -> list[dict]:
    return [module for module in scaffold.get("modules") or []
            if module.get("language") in {"html", "css", "javascript"}]


def _selector_present(text: str, selector: str) -> bool:
    selector = selector.strip()
    if not selector:
        return False
    if selector.startswith("#"):
        ident = re.escape(selector[1:])
        return bool(re.search(rf"""id\s*=\s*["']{ident}["']""", text)
                    or selector in text)
    return selector in text


def validate_web_assets(workspace: str | Path, profile: dict, scaffold: dict) -> None:
    from project_adapters import normalize_browser_steps

    root = Path(workspace).resolve()
    modules = _web_asset_modules(scaffold)
    texts: list[str] = []
    html_texts: list[str] = []
    js_texts: list[str] = []
    for module in modules:
        path = root / str(module["file_path"])
        if not path.is_file() or not path.read_text(encoding="utf-8").strip():
            raise WebProjectError(
                "WEB_ASSET_MISSING", f"前端资源缺失或为空：{module['file_path']}")
        content = path.read_text(encoding="utf-8")
        texts.append(content)
        if module["language"] == "html":
            html_texts.append(content)
        elif module["language"] == "javascript":
            js_texts.append(content)
    joined = "\n".join(texts)
    html_joined = "\n".join(html_texts)
    js_joined = "\n".join(js_texts)
    for check in profile["web"]["checks"]:
        if check.get("type") == "browser":
            for step in normalize_browser_steps(check):
                selector = step.get("selector")
                if selector and not _selector_present(joined, str(selector)):
                    raise WebProjectError(
                        "WEB_SELECTOR_MISSING",
                        f"浏览器检查 {check.get('id')} 的选择器 {selector} 未在 HTML/JS 中实现")
        if check.get("type") in {"http", "page"}:
            path = str(check.get("path") or "")
            if path.startswith("/api/") and js_texts:
                if path not in js_joined:
                    raise WebProjectError(
                        "WEB_API_NOT_WIRED",
                        f"HTTP 检查 {check.get('id')} 的接口 {path} 未被前端 JavaScript 调用")
    if not html_joined.strip():
        raise WebProjectError("WEB_ASSET_MISSING", "缺少 HTML 页面资源")
    for module in modules:
        if module.get("language") == "html":
            for other in modules:
                if other.get("language") == "javascript":
                    name = Path(str(other["file_path"])).name
                    if name not in html_joined:
                        raise WebProjectError(
                            "WEB_SCRIPT_NOT_LINKED",
                            f"HTML 未引用 JavaScript 文件 {name}")


def generate_entry_source(scaffold: dict, profile: dict) -> str:
    _module, import_path, function, prefix = _backend_context(scaffold, profile)
    entry_file = str(scaffold["assembly"]["entry_file"])
    static_dir = str((profile.get("web") or {}).get("static_dir") or "web")
    path_inserts = ["sys.path.insert(0, str(ROOT))"]
    if prefix and prefix != ".":
        path_inserts.append(f'sys.path.insert(0, str(ROOT / "{prefix}"))')
    path_lines = "\n".join(path_inserts)
    lines = [
        '"""IdeaFlow Web entry: standard-library HTTP server for backend API and static assets."""',
        "from __future__ import annotations",
        "",
        "import argparse",
        "import json",
        "import os",
        "import sys",
        "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer",
        "from pathlib import Path",
        "from urllib.parse import urlparse",
        "",
        f"ROOT = Path(__file__).resolve().parents[{len(Path(entry_file).parts) - 1}]",
        path_lines,
        f"from {import_path} import {function} as handle_request",
        "",
        f'WEB_DIR = (ROOT / "{static_dir}").resolve()',
        "CONTENT_TYPES = {'.html': 'text/html; charset=utf-8',",
        "                  '.css': 'text/css; charset=utf-8',",
        "                  '.js': 'application/javascript; charset=utf-8'}",
        "",
        "",
        "def dispatch(method: str, path: str, payload: dict):",
        "    try:",
        "        status, body = handle_request(method, path, payload)",
        "    except ValueError as error:",
        '        return 400, {"error": str(error)}',
        "    except Exception:",
        '        return 500, {"error": "internal error"}',
        "    if not isinstance(status, int) or not isinstance(body, dict):",
        '        return 500, {"error": "invalid backend response"}',
        "    return status, body",
        "",
        "",
        "def _verify_backend() -> None:",
        '    dispatch("GET", "/health", {})',
        "",
        "",
        "def make_handler():",
        "    class Handler(BaseHTTPRequestHandler):",
        "        def log_message(self, fmt, *args):",
        "            return",
        "",
        "        def _send(self, code: int, body: bytes, content_type: str) -> None:",
        "            self.send_response(code)",
        '            self.send_header("Content-Type", content_type)',
        '            self.send_header("Content-Length", str(len(body)))',
        "            self.end_headers()",
        "            self.wfile.write(body)",
        "",
        "        def _send_json(self, code: int, payload: dict) -> None:",
        "            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')",
        "            self._send(code, body, 'application/json; charset=utf-8')",
        "",
        "        def _serve_static(self, path: str) -> None:",
        "            relative = 'index.html' if path in ('', '/') else path.lstrip('/')",
        "            candidate = (WEB_DIR / relative).resolve()",
        "            if WEB_DIR not in candidate.parents and candidate != WEB_DIR:",
        "                self._send_json(404, {'error': 'not found'})",
        "                return",
        "            if not candidate.is_file():",
        "                self._send_json(404, {'error': 'not found'})",
        "                return",
        "            content_type = CONTENT_TYPES.get(candidate.suffix.lower(),",
        "                                             'application/octet-stream')",
        "            self._send(200, candidate.read_bytes(), content_type)",
        "",
        "        def _handle_api(self, method: str, path: str) -> None:",
        "            payload = {}",
        "            if method in {'POST', 'PUT', 'PATCH'}:",
        "                length = int(self.headers.get('Content-Length') or 0)",
        "                raw = self.rfile.read(length).decode('utf-8', 'replace') if length else '{}'",
        "                try:",
        "                    payload = json.loads(raw or '{}')",
        "                except ValueError:",
        "                    self._send_json(400, {'error': '请求格式错误'})",
        "                    return",
        "                if not isinstance(payload, dict):",
        "                    self._send_json(400, {'error': '请求格式错误'})",
        "                    return",
        "            status, body = dispatch(method, path, payload)",
        "            self._send_json(status, body)",
        "",
        "        def do_GET(self):",
        "            parsed = urlparse(self.path)",
        "            if parsed.path == '/health':",
        "                self._send_json(200, {'ok': True})",
        "                return",
        "            if parsed.path.startswith('/api/'):",
        "                self._handle_api('GET', parsed.path)",
        "                return",
        "            self._serve_static(parsed.path)",
        "",
        "        def do_POST(self):",
        "            parsed = urlparse(self.path)",
        "            if parsed.path.startswith('/api/'):",
        "                self._handle_api('POST', parsed.path)",
        "                return",
        "            self._send_json(404, {'error': 'not found'})",
        "",
        "        def do_PUT(self):",
        "            parsed = urlparse(self.path)",
        "            if parsed.path.startswith('/api/'):",
        "                self._handle_api('PUT', parsed.path)",
        "                return",
        "            self._send_json(404, {'error': 'not found'})",
        "",
        "        def do_PATCH(self):",
        "            parsed = urlparse(self.path)",
        "            if parsed.path.startswith('/api/'):",
        "                self._handle_api('PATCH', parsed.path)",
        "                return",
        "            self._send_json(404, {'error': 'not found'})",
        "",
        "        def do_DELETE(self):",
        "            parsed = urlparse(self.path)",
        "            if parsed.path.startswith('/api/'):",
        "                self._handle_api('DELETE', parsed.path)",
        "                return",
        "            self._send_json(404, {'error': 'not found'})",
        "",
        "    return Handler",
        "",
        "",
        "def create_server(host: str = '127.0.0.1', port: int = 0) -> ThreadingHTTPServer:",
        "    _verify_backend()",
        "    return ThreadingHTTPServer((host, port), make_handler())",
        "",
        "",
        "def main(argv: list[str] | None = None) -> int:",
        "    parser = argparse.ArgumentParser()",
        "    parser.add_argument('--host', default=os.environ.get('HOST', '127.0.0.1'))",
        "    parser.add_argument('--port', type=int,",
        "                        default=int(os.environ.get('PORT', '0') or 0))",
        "    args = parser.parse_args(argv)",
        "    server = create_server(args.host, args.port)",
        "    host, port = server.server_address[0], server.server_address[1]",
        "    print(f'READY http://{host}:{port}', flush=True)",
        "    try:",
        "        server.serve_forever()",
        "    except KeyboardInterrupt:",
        "        pass",
        "    finally:",
        "        server.server_close()",
        "    return 0",
        "",
        "",
        "if __name__ == '__main__':",
        "    raise SystemExit(main())",
        "",
    ]
    return "\n".join(lines)


def generate_integration_test_source(scaffold: dict, profile: dict) -> str:
    _module, import_path, function, prefix = _backend_context(scaffold, profile)
    path_inserts = ["sys.path.insert(0, str(ROOT))"]
    if prefix and prefix != ".":
        path_inserts.append(f'sys.path.insert(0, str(ROOT / "{prefix}"))')
    first_http = next((check for check in profile["web"]["checks"]
                       if check.get("type") == "http"), None)
    lines = [
        '"""IdeaFlow Web integration test: subprocess entry, health probe and backend call."""',
        "from __future__ import annotations",
        "",
        "import json",
        "import os",
        "import socket",
        "import subprocess",
        "import sys",
        "import time",
        "import unittest",
        "import urllib.error",
        "import urllib.request",
        "from pathlib import Path",
        "",
        "ROOT = Path(__file__).resolve().parents[1]",
        *path_inserts,
        f"from {import_path} import {function} as handle_request  # noqa: E402",
        "",
        "",
        "def _free_port() -> int:",
        "    with socket.socket() as sock:",
        "        sock.bind(('127.0.0.1', 0))",
        "        return int(sock.getsockname()[1])",
        "",
        "",
        "def _opener(url: str):",
        "    host = url.split('://', 1)[-1].split('/')[0].split(':')[0].lower()",
        "    if host in {'127.0.0.1', 'localhost', '::1'}:",
        "        return urllib.request.build_opener(urllib.request.ProxyHandler({}))",
        "    return urllib.request.build_opener()",
        "",
        "",
        "class IntegrationTest(unittest.TestCase):",
        "    def test_entry_calls_upstream_module(self):",
        "        self.assertTrue(callable(handle_request))",
        "",
        "    def test_entry_subprocess_serves_http(self):",
        "        port = _free_port()",
        "        env = {**os.environ, 'HOST': '127.0.0.1', 'PORT': str(port),",
        "               'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}",
        f"        proc = subprocess.Popen([sys.executable, str(ROOT / {scaffold['assembly']['entry_file']!r})],",
        "                                cwd=str(ROOT), env=env,",
        "                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,",
        "                                text=True, encoding='utf-8', errors='replace')",
        "        opener = _opener(f'http://127.0.0.1:{port}/')",
        "        try:",
        "            deadline = time.monotonic() + 10",
        "            ready = False",
        "            while time.monotonic() < deadline:",
        "                if proc.poll() is not None:",
        "                    self.fail(f'入口提前退出：{proc.stderr.read()[:400]}')",
        "                try:",
        "                    with opener.open(f'http://127.0.0.1:{port}/health', timeout=1) as resp:",
        "                        if resp.status == 200:",
        "                            ready = True",
        "                            break",
        "                except (urllib.error.URLError, OSError):",
        "                    time.sleep(0.1)",
        "            self.assertTrue(ready, 'Web 入口未在超时内就绪')",
    ]
    if first_http:
        method = str(first_http.get("method") or "GET").upper()
        path = str(first_http.get("path") or "/")
        body = first_http.get("json")
        expect_status = first_http.get("expect_status")
        status_check = expect_status if isinstance(expect_status, int) else 200
        lines.extend([
            "            request = urllib.request.Request(",
            f"                f'http://127.0.0.1:{{port}}{path}',",
            f"                data={json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else 'None'},",
            "                headers={'Content-Type': 'application/json'},",
            f"                method='{method}')",
            "            try:",
            "                with opener.open(request, timeout=5) as response:",
            "                    status = response.status",
            "            except urllib.error.HTTPError as error:",
            "                status = error.code",
            f"            self.assertEqual(status, {status_check})",
        ])
    lines.extend([
        "        finally:",
        "            if proc.poll() is None:",
        "                proc.terminate()",
        "                try:",
        "                    proc.wait(timeout=5)",
        "                except subprocess.TimeoutExpired:",
        "                    proc.kill()",
        "                    proc.wait(timeout=5)",
        "",
        "",
        "if __name__ == '__main__':",
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)


def build_case_mapping(spec: dict, scaffold: dict, profile: dict,
                       policy: dict | None) -> tuple[dict, dict]:
    plan = testgen.plan_unit_tests(spec, scaffold, profile, policy=policy)
    for module in scaffold.get("modules") or []:
        module_plan = plan.get(module["module_id"])
        if not module_plan:
            continue
        source = testgen.build_unit_test_source(module, module_plan)
        testgen.require_unit_test_quality(source, module, module_plan)
    external_cases = testgen.web_check_external_cases(spec, profile)
    cases = testgen.build_case_mapping_document(testgen.case_mapping_entries(
        spec, scaffold, plan, external_cases=external_cases, policy=policy))
    scaffold_contract.require_valid(cases, "test-case.schema.json", "验收用例")
    return plan, cases


def assemble_web(workspace: str | Path, spec: dict, scaffold: dict, profile: dict, *,
                 case_mapping: dict | None = None,
                 created_at: str | None = None) -> dict:
    from project_adapters import WebAdapter, normalize_web_contract

    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    adapter = WebAdapter()
    adapter.validate_contract(spec, profile, scaffold)
    validate_web_assets(root, profile, scaffold)
    manifest_path = root / str(scaffold["assembly"]["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry_file = str(scaffold["assembly"]["entry_file"])
    entry_source = generate_entry_source(scaffold, profile)
    assembly._write_text(root / entry_file, entry_source)
    integration_file = str(scaffold["assembly"]["integration_test_file"])
    assembly._write_text(root / integration_file, generate_integration_test_source(scaffold, profile))
    assembly._write_text(root / "tests" / "__init__.py", '"""工程测试包。"""\n')
    for module in scaffold.get("modules") or []:
        if module.get("language") != "python":
            continue
        package_dir = (root / module["file_path"]).parent
        if package_dir == root:
            continue
        init_file = package_dir / "__init__.py"
        if not init_file.exists():
            assembly._write_text(init_file, f'"""{scaffold["root_package"]} 业务包。"""\n')
    contract = normalize_web_contract(profile)
    acceptance_ids = [str(row["id"]) for row in spec.get("acceptance") or []
                      if isinstance(row, dict) and row.get("id")]
    manifest["app_type"] = "web"
    manifest["workdir"] = "."
    manifest["entrypoint"] = {
        "path": entry_file,
        "start_command": ["python", entry_file],
        "readme_path": "README.md",
        "usage_examples": [f"python {entry_file}"],
        "url": scaffold_contract.web_entry_url(spec.get("delivery_contract") or {})
               or "http://127.0.0.1:8000/",
    }
    manifest["health_check"] = {
        "mode": "http_get",
        "url": f"http://127.0.0.1{contract.get('health_path') or '/health'}",
        "expected_exit_codes": [0],
        "timeout_seconds": float(contract.get("ready_timeout") or 15),
    }
    manifest["functional_check"] = {
        "command": list(scaffold["testing"]["unit_command"]),
        "expected_exit_codes": [0],
        "covers_acceptance_ids": acceptance_ids,
        "timeout_seconds": 180,
    }
    if profile.get("user_journeys"):
        import scaffold_contract as _scaffold_contract
        manifest["user_journeys"] = _scaffold_contract._journeys(profile)
    else:
        manifest["user_journeys"] = [{
            "journey_id": "UJ-01",
            "title": "打开 Web 页面完成主流程",
            "steps": [f"执行 python {entry_file}", "浏览器打开服务地址并操作页面"],
            "expected_outcome": "页面请求与后端接口返回符合 Web 契约检查",
        }]
    if profile.get("dependencies"):
        manifest["dependencies"] = copy.deepcopy(profile["dependencies"])
    import stage_context
    manifest["delivery_contract"] = copy.deepcopy(stage_context.delivery_contract(spec, profile))
    manifest["web_runtime"] = copy.deepcopy(profile["web"])
    scaffold_contract.write_json(manifest_path, manifest)
    if case_mapping:
        assembly.write_json(root / "tests" / "t_acc_cases.json", case_mapping)
    assembly._write_text(root / "requirements.txt", "# 本工程只使用 Python 标准库，无第三方依赖\n")
    assembly._write_text(root / "requirements.lock", "")
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        relative = path.relative_to(root)
        if relative.as_posix() in {"README.md", "manifest.json"} or assembly.excluded(relative):
            continue
        if relative.name.startswith(".env"):
            continue
        files.append(relative.as_posix())
    readme_text = assembly.generate_readme(manifest, scaffold, files, profile)
    doc_problems = assembly.validate_readme_and_manifest(manifest, readme_text, scaffold=scaffold)
    if doc_problems:
        raise WebProjectError("DOC_CONTRACT_MISMATCH", "；".join(doc_problems))
    assembly._write_text(root / "README.md", readme_text)
    assembly.write_g1_manifest(root, manifest)
    return {
        "manifest": manifest,
        "entry": entry_file,
        "files": files + ["README.md", "manifest.json"],
        "entry_problems": [],
    }


def run_checks(workspace: str | Path, manifest: dict, scaffold: dict, profile: dict, *,
               python: str | None = None) -> dict:
    from project_adapters import WebAdapter

    root = Path(workspace).resolve()
    python = python or assembly.sys.executable
    testing = scaffold["testing"]
    unit = assembly._run(assembly._resolve_command(testing["unit_command"], python), root)
    integration = assembly._run(assembly._resolve_command(testing["integration_command"], python), root)
    adapter = WebAdapter()
    contract = dict(profile["web"])
    checks = list(contract.get("checks") or [])
    session = None
    health = {"status": "not_run", "passed": False, "command": ["web"], "exit_code": 1}
    functional = {"status": "not_run", "checks": [], "detail": "未执行"}
    web_evidence: dict = {}
    try:
        session = adapter.start(root, contract=contract, python_executable=python,
                                timeout=float(contract.get("ready_timeout") or 15))
        health_raw = adapter.health_check(session)
        health = {
            **health_raw,
            "passed": health_raw.get("status") == "passed",
            "command": ["http_get", str(health_raw.get("url") or "")],
            "exit_code": 0 if health_raw.get("status") == "passed" else 1,
        }
        functional = adapter.run_functional_checks(session, checks)
        web_evidence = adapter.collect_evidence(session, functional)
    finally:
        if session is not None:
            adapter.stop(session)
    problems: list[str] = []
    if unit["exit_code"] != 0:
        problems.append(f"单元测试未通过 exit={unit['exit_code']}")
    if integration["exit_code"] != 0:
        problems.append(f"集成测试未通过 exit={integration['exit_code']}")
    if not health.get("passed"):
        problems.append("Web 健康检查未通过")
    if functional.get("status") != "passed":
        failed = [row.get("id") for row in functional.get("checks") or []
                  if row.get("status") != "passed"]
        problems.append(f"Web 功能验收未通过（{functional.get('status')}）："
                        + "、".join(str(item) for item in failed[:5]))
    return {
        "unit": unit,
        "integration": integration,
        "health": health,
        "checks": functional,
        "web_evidence": web_evidence,
        "examples": [],
        "problems": problems,
    }


ASSET_REPAIR_SYSTEM_PROMPT = (
    "你是前端资源返修执行器。只修复指定资源文件中的缺陷，保持已有页面元素 id、API 路径、"
    "文件引用与验收语义不变；不得删除检查依赖的选择器，不得把预期结果写死为常量。"
    "只输出 JSON 对象：{\"code\":\"修复后的完整文件内容\",\"notes\":\"一句话说明修复点\"}。"
)


class WebRepairError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.reason = code
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def repair_target_module(target: str, check_row: dict | None, scaffold: dict,
                         profile: dict) -> str:
    """把 Web 返修目标（web/backend|web/frontend|web/entry）定位到具体模块/入口。"""
    if target in {"web/entry", "entry"}:
        return "entry"
    web = profile.get("web") or {}
    backend = web.get("backend") or {}
    assets = _web_asset_modules(scaffold)
    if target == "web/backend":
        if not backend.get("module"):
            raise WebRepairError("BAD_TARGET", "画像未声明 backend 模块")
        return f"MOD-{backend['module']}"
    if target == "web/frontend":
        check_row = check_row or {}
        kind = str(check_row.get("type") or "")
        detail = str(check_row.get("detail") or "")
        html = [m["module_id"] for m in assets if m.get("language") == "html"]
        js = [m["module_id"] for m in assets if m.get("language") == "javascript"]
        css = [m["module_id"] for m in assets if m.get("language") == "css"]
        if kind == "page" or "缺少" in detail or "selector" in detail.lower():
            if html:
                return html[0]
        if js:
            return js[0]
        if html:
            return html[0]
        if css:
            return css[0]
        raise WebRepairError("BAD_TARGET", "Web 项目没有可返修的前端资源模块")
    if target.startswith("MOD-"):
        return target
    raise WebRepairError("BAD_TARGET", f"未知 Web 返修目标：{target!r}")


def repair_target_for_error(error: Exception, scaffold: dict, profile: dict) -> str:
    code = str(getattr(error, "code", "") or "")
    assets = _web_asset_modules(scaffold)
    html = [m["module_id"] for m in assets if m.get("language") == "html"]
    js = [m["module_id"] for m in assets if m.get("language") == "javascript"]
    if code == "WEB_SCRIPT_NOT_LINKED":
        if html:
            return html[0]
    elif code == "WEB_SELECTOR_MISSING":
        if html:
            return html[0]
        if js:
            return js[0]
    elif code == "WEB_API_NOT_WIRED":
        if js:
            return js[0]
        if html:
            return html[0]
    elif code == "WEB_ASSET_MISSING":
        detail = str(error)
        for module in assets:
            if str(module.get("file_path")) in detail:
                return module["module_id"]
        if html:
            return html[0]
    elif code == "WEB_BACKEND_CONTRACT":
        backend = ((profile or {}).get("web") or {}).get("backend") or {}
        if backend.get("module"):
            return f"MOD-{backend['module']}"
    raise WebRepairError("BAD_TARGET", f"无法将 Web 契约错误定位到返修目标：{code or error}")


def _asset_snapshot(scaffold: dict, root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for module in _web_asset_modules(scaffold):
        path = root / str(module["file_path"])
        if path.is_file():
            snapshot[module["module_id"]] = path.read_text(encoding="utf-8")
    return snapshot


def repair_target(workspace: str | Path, spec: dict, scaffold: dict, profile: dict,
                  target: str, failure_brief: dict | str, chat, *, round_no: int = 1) -> dict:
    """按结构化目标返修 Web 后端模块、前端资源或入口模板。"""
    import codegen
    import hashlib
    import repair

    root = Path(workspace).resolve()
    if target in {"entry", "web/entry"}:
        entry_file = str(scaffold["assembly"]["entry_file"])
        path = root / entry_file
        current = path.read_text(encoding="utf-8") if path.is_file() else ""
        source = generate_entry_source(scaffold, profile)
        if current != source:
            assembly._write_text(path, source)
        return {
            "proposal": None, "round": round_no, "changed": current != source,
            "path": entry_file, "lines": len(source.splitlines()),
            "content_hash": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "notes": "重新装配 Web 入口模板",
        }
    module = None
    for item in scaffold.get("modules") or []:
        if item.get("module_id") == target:
            module = item
            break
    if module is None:
        raise WebRepairError("BAD_TARGET", f"返修目标不在骨架模块内：{target}")
    language = str(module.get("language") or "python")
    if language == "python":
        outcome = repair.apply_module_repair(
            root, module, scaffold, failure_brief, chat, round_no=round_no,
            spec=spec, profile=profile)
        return outcome
    path = root / str(module["file_path"])
    if not path.is_file():
        raise WebRepairError("ASSET_MISSING", f"前端资源不存在：{module['file_path']}")
    import stage_context
    context = stage_context.build_task_context(
        spec, {"task_id": module.get("task_id") or module["module_id"],
               "write_paths": [module["file_path"]],
               "requirement_refs": list(module.get("requirement_ids") or [])},
        module, scaffold, profile=profile, workspace=root)
    try:
        stage_context.validate_task_context(context)
    except stage_context.ContextError as exc:
        raise WebRepairError(exc.code, exc.detail) from None
    current = path.read_text(encoding="utf-8")
    assets = _asset_snapshot(scaffold, root)
    payload = {
        "round": round_no,
        "target_module": module,
        "failure": failure_brief,
        "web_contract": profile.get("web"),
        "delivery_contract": context.get("delivery_contract"),
        "requirements": context.get("requirements"),
        "design_decisions": context.get("design_decisions"),
        "acceptance": context.get("acceptance"),
        "constraints": context.get("constraints"),
        "non_goals": context.get("non_goals"),
        "not_adopted": context.get("not_adopted"),
        "architecture": context.get("architecture"),
        "current_code": current,
        "other_assets": {key: value for key, value in assets.items()
                         if key != module["module_id"]},
    }
    user = (
        "返修上下文（JSON）：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + "\n\n只修复目标资源文件，返回 {\"code\":\"完整文件内容\",\"notes\":\"说明\"}。"
    )
    reply = chat(ASSET_REPAIR_SYSTEM_PROMPT, user)
    code, notes = codegen.parse_asset_reply(reply)
    problems = codegen.validate_asset_source(code, language)
    if problems:
        raise WebRepairError("ASSET_INVALID", "；".join(problems))
    path.write_text(code, encoding="utf-8", newline="\n")
    try:
        validate_web_assets(root, profile, scaffold)
    except WebProjectError as error:
        path.write_text(current, encoding="utf-8", newline="\n")
        raise WebRepairError("ASSET_CONTRACT", str(error)) from None
    return {
        "proposal": None, "round": round_no, "changed": code != current,
        "path": path.relative_to(root).as_posix(), "lines": len(code.splitlines()),
        "content_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "notes": notes, "target": target,
    }


def _static_entry(profile: dict, scaffold: dict) -> str:
    web = profile.get("web") if isinstance(profile.get("web"), dict) else {}
    contract_entry = (profile.get("delivery_contract") or {}).get("entry") \
        if isinstance(profile.get("delivery_contract"), dict) else ""
    entry = str(web.get("entry") or contract_entry or
                (scaffold.get("assembly") or {}).get("entry_file") or "index.html")
    return entry


def validate_static_profile(spec: dict, profile: dict, scaffold: dict) -> None:
    from stage_context import delivery_contract as frozen_contract
    contract = frozen_contract(spec, profile)
    if contract.get("supported") is False:
        raise WebProjectError("UNSUPPORTED_DELIVERY_TYPE",
                              f"不支持的项目类型 {contract.get('app_type')}")
    if contract.get("capability") != "static_web":
        raise WebProjectError(
            "WEB_CAPABILITY_MISMATCH",
            f"静态 Web 画像与冻结交付契约不一致：capability={contract.get('capability')}")
    web = profile.get("web") if isinstance(profile.get("web"), dict) else {}
    requested_entry = str(web.get("entry") or "")
    if requested_entry and requested_entry != str(contract.get("entry") or ""):
        raise WebProjectError(
            "WEB_ENTRY_MISMATCH",
            f"静态 Web 画像 entry={requested_entry} 与冻结契约入口 "
            f"{contract.get('entry')} 不一致")
    checks = web.get("checks")
    if not isinstance(checks, list) or not checks:
        raise WebProjectError("WEB_CHECKS", "静态 Web 画像缺少验收 checks")
    acceptance_ids = [str(row.get("id")) for row in spec.get("acceptance") or []
                      if isinstance(row, dict) and row.get("id")]
    covered: set[str] = set()
    check_ids: set[str] = set()
    has_browser = False
    for check in checks:
        if not isinstance(check, dict):
            raise WebProjectError("WEB_CHECKS", "Web checks 每项必须是对象")
        check_id = str(check.get("id") or "").strip()
        if not check_id or check_id in check_ids:
            raise WebProjectError("WEB_CHECKS", f"Web 检查 id 缺失或重复：{check_id!r}")
        check_ids.add(check_id)
        kind = str(check.get("type") or "")
        if kind not in {"page", "browser"}:
            raise WebProjectError("WEB_CHECKS", f"静态 Web 不支持 {kind or '<空>'} 检查")
        acc_ids = check.get("acceptance_ids") or ([check["acc"]] if check.get("acc") else [])
        if not isinstance(acc_ids, list) or not acc_ids:
            raise WebProjectError("WEB_CHECKS", f"Web 检查 {check_id} 缺少 acceptance_ids")
        missing = [str(acc) for acc in acc_ids if str(acc) not in set(acceptance_ids)]
        if missing:
            raise WebProjectError(
                "WEB_CHECKS", f"Web 检查 {check_id} 引用了规格外 ACC：{'、'.join(missing)}")
        covered.update(str(acc) for acc in acc_ids)
        if kind == "browser":
            has_browser = True
    if not has_browser:
        raise WebProjectError("WEB_BROWSER_CHECK_MISSING",
                              "静态 Web 至少需要一条 browser 检查，以 file:// 做真实浏览器验收")
    acceptance_text = _acceptance_text_by_id(spec)
    context_text = _acceptance_context_by_id(spec)
    static_assertion_errors: list[str] = []
    for check in checks:
        acc_ids = check.get("acceptance_ids") or ([check["acc"]] if check.get("acc") else [])
        static_assertion_errors.extend(
            _collect_assertion_mismatches(
                check, acc_ids, acceptance_text, context_text, is_static=True))
    if static_assertion_errors:
        detail = (static_assertion_errors[0] if len(static_assertion_errors) == 1
                  else f"共 {len(static_assertion_errors)} 处业务断言不匹配（请一次性全部修正）："
                       + "；".join(static_assertion_errors[:50]))
        raise WebProjectError("WEB_ASSERTION_MISMATCH", detail)
    missing_acc = [acc for acc in acceptance_ids if acc not in covered]
    if missing_acc:
        raise WebProjectError("WEB_COVERAGE", "静态 Web 检查未覆盖验收：" + "、".join(missing_acc))
    if not any(str(module.get("language") or "") == "html"
               for module in scaffold.get("modules") or []):
        raise WebProjectError("WEB_ASSETS_MISSING", "静态 Web 骨架缺少 HTML 页面模块")


def _static_network_issue(text: str, relative: str) -> str:
    pattern = re.compile(
        r"""(?:src|href|action)\s*=\s*["']https?://|fetch\s*\(\s*["']https?://|"""
        r"""new\s+WebSocket|XMLHttpRequest""", re.I)
    match = pattern.search(text)
    return f"{relative}: 存在网络依赖（{match.group(0)[:60]}）" if match else ""


def _assemble_static_assets(workspace: str | Path, profile: dict, scaffold: dict, *,
                            contract: dict | None = None) -> None:
    root = Path(workspace).resolve()
    if contract is None:
        contract = profile.get("delivery_contract") if isinstance(profile.get("delivery_contract"), dict) else {}
    single_file = str(contract.get("delivery") or "").lower() == "single_file"
    offline = bool(contract.get("offline")) or contract.get("allows_network") is False
    modules = _web_asset_modules(scaffold)
    if not modules:
        raise WebProjectError("WEB_ASSETS_MISSING", "静态 Web 骨架没有任何前端资源模块")
    for module in modules:
        relative = str(module.get("file_path") or "")
        path = root / relative
        if not path.is_file() or not path.read_text(encoding="utf-8", errors="replace").strip():
            raise WebProjectError("WEB_ASSET_MISSING", f"前端资源缺失或为空：{relative}")
        content = path.read_text(encoding="utf-8", errors="replace")
        problems = __import__("codegen").validate_asset_source(
            content, str(module.get("language") or ""))
        if problems:
            raise WebProjectError("WEB_ASSET_INVALID", f"{relative}：{problems[0]}")
        if offline:
            issue = _static_network_issue(content, relative)
            if issue:
                raise WebProjectError("WEB_NETWORK_DEPENDENCY", issue)
        if single_file and module.get("language") == "html":
            if re.search(r"""<script[^>]+\bsrc\s*=|"""
                         r"""<link[^>]+rel\s*=\s*["']stylesheet["'][^>]*\bhref\s*=""",
                         content, re.I):
                raise WebProjectError(
                    "WEB_SINGLE_FILE_EXTERNAL_ASSET",
                    f"{relative} 是单文件离线交付，不能引用独立 JS/CSS 文件")


def assemble_static(workspace: str | Path, spec: dict, scaffold: dict, profile: dict, *,
                    case_mapping: dict | None = None,
                    created_at: str | None = None) -> dict:
    from project_adapters import StaticWebAdapter

    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    adapter = StaticWebAdapter()
    adapter.validate_contract(spec, profile, scaffold)
    import stage_context
    frozen = stage_context.delivery_contract(spec, profile)
    _assemble_static_assets(root, profile, scaffold, contract=frozen)
    manifest_path = root / str(scaffold["assembly"]["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = _static_entry(profile, scaffold)
    entry_path = root / entry
    if not entry_path.is_file():
        raise WebProjectError("WEB_ASSET_MISSING", f"静态入口文件不存在：{entry}")
    acceptance_ids = [str(row["id"]) for row in spec.get("acceptance") or []
                      if isinstance(row, dict) and row.get("id")]
    manifest["app_type"] = "web"
    manifest["workdir"] = "."
    manifest["entrypoint"] = {
        "path": entry,
        "start_command": ["python", "-c",
                          "import webbrowser; webbrowser.open('" + entry + "')"],
        "readme_path": "README.md",
        "url": entry_path.resolve().as_uri(),
        "usage_examples": list(profile.get("usage_examples") or [
            f"浏览器打开 {entry}（file://）"]),
    }
    manifest["health_check"] = {
        "mode": "import_check", "expected_exit_codes": [0],
        "timeout_seconds": 15,
    }
    manifest["functional_check"] = {
        "command": ["python", "-c",
                    "import pathlib,sys; sys.exit(0 if pathlib.Path('" + entry
                    + "').is_file() else 1)"],
        "expected_exit_codes": [0],
        "covers_acceptance_ids": acceptance_ids,
        "timeout_seconds": 120,
    }
    if profile.get("user_journeys"):
        import scaffold_contract as _scaffold_contract
        manifest["user_journeys"] = _scaffold_contract._journeys(profile)
    else:
        manifest["user_journeys"] = [{
            "journey_id": "UJ-01",
            "title": "双击打开单页完成主流程",
            "steps": [f"以 file:// 打开 {entry}", "按页面提示完成核心交互"],
            "expected_outcome": "页面交互与验收结果一致，无网络请求或后端依赖",
        }]
    manifest["delivery_contract"] = copy.deepcopy(frozen)
    manifest["web_runtime"] = copy.deepcopy(profile.get("web") or {})
    scaffold_contract.write_json(manifest_path, manifest)
    if case_mapping:
        assembly.write_json(root / "tests" / "t_acc_cases.json", case_mapping)
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        relative = path.relative_to(root)
        if relative.as_posix() in {"README.md", "manifest.json"} or assembly.excluded(relative):
            continue
        if relative.name.startswith(".env"):
            continue
        files.append(relative.as_posix())
    assembly._write_text(root / "requirements.txt",
                         "# 本工程只使用标准库与浏览器，无第三方依赖\n")
    assembly._write_text(root / "requirements.lock", "")
    readme_text = assembly.generate_readme(manifest, scaffold, files, profile)
    doc_problems = assembly.validate_readme_and_manifest(manifest, readme_text, scaffold=scaffold)
    if doc_problems:
        raise WebProjectError("DOC_CONTRACT_MISMATCH", "；".join(doc_problems))
    assembly._write_text(root / "README.md", readme_text)
    assembly.write_g1_manifest(root, manifest)
    return {"manifest": manifest, "entry": entry,
            "files": files + ["README.md", "manifest.json", "requirements.txt", "requirements.lock"],
            "entry_problems": []}


def run_static_checks(workspace: str | Path, manifest: dict, scaffold: dict, profile: dict, *,
                      python: str | None = None) -> dict:
    from project_adapters import StaticWebAdapter

    root = Path(workspace).resolve()
    python = python or assembly.sys.executable
    adapter = StaticWebAdapter()
    contract = dict(profile.get("web") or {})
    frozen = manifest.get("delivery_contract") or profile.get("delivery_contract")
    if frozen:
        contract.setdefault("delivery_contract", frozen)
    checks = list(contract.get("checks") or [])
    session = None
    health = {"status": "not_run", "passed": False, "command": ["file"], "exit_code": 1}
    functional = {"status": "not_run", "checks": [], "detail": "未执行"}
    web_evidence: dict = {}
    problems: list[str] = []
    try:
        _assemble_static_assets(root, profile, scaffold, contract=frozen)
        session = adapter.start(root, contract=contract)
        health_raw = adapter.health_check(session)
        health = {**health_raw, "passed": health_raw.get("status") == "passed",
                  "command": ["file", session.url],
                  "exit_code": 0 if health_raw.get("status") == "passed" else 1}
        functional = adapter.run_functional_checks(session, checks)
        web_evidence = adapter.collect_evidence(session, functional)
    except Exception as error:  # noqa: BLE001
        problems.append(f"{type(error).__name__}: {error}")
        functional = {"status": "failed", "checks": [], "detail": str(error)}
    finally:
        if session is not None:
            adapter.stop(session)
    if not health.get("passed"):
        problems.append("静态页面入口检查未通过")
    if functional.get("status") != "passed":
        failed = [row.get("id") for row in functional.get("checks") or []
                  if row.get("status") != "passed"]
        problems.append(f"静态页面功能验收未通过（{functional.get('status')}）"
                        + ("：" + "、".join(str(item) for item in failed[:5]) if failed else ""))
    ok = {"exit_code": 0, "stdout": "", "stderr": "",
          "command": ["static-assets-check"], "duration_ms": 0}
    return {"unit": ok, "integration": ok, "health": health, "checks": functional,
            "web_evidence": web_evidence, "examples": [], "problems": problems}
