"""Small browser automation driver used by the Web adapter's acceptance checks.

Reads one JSON request from stdin and prints one JSON result line to stdout.
Playwright is optional: when it is not installed the driver exits with code 3
and a ``blocked`` payload, which the adapter reports as blocked instead of
silently falling back to HTTP-only checks.

Install the reproducible dependency with::

    python -m pip install playwright
    python -m playwright install chromium
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules/orchestrator/python"))
from web_quality_probes import network_options, redact_data

BLOCKED_EXIT = 3


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(redact_data(payload), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _blocked(reason: str) -> int:
    _emit({"status": "blocked", "reason": reason, "steps": [],
           "console_errors": [], "screenshots": []})
    return BLOCKED_EXIT


def _file_uri_path(uri: str) -> Path:
    """把合法 file:// URI 转成本机路径；拒绝 file://index.html 这类非法写法。"""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        raise ValueError(f"不是 file URI：{uri!r}")
    if parts.netloc not in {"", "localhost"}:
        raise ValueError(f"非法 file URI（主机部分不能是 {parts.netloc!r}）：{uri!r}")
    if not parts.path.startswith("/"):
        raise ValueError(f"非法 file URI（缺少绝对路径）：{uri!r}")
    raw = unquote(parts.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", raw):
        raw = raw[1:]
    return Path(raw).resolve()


def _base_project_dir(base_parts) -> Path:
    raw = unquote(base_parts.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", raw):
        raw = raw[1:]
    target = Path(raw).resolve()
    # 入口文件（index.html / app.py）取所在目录；目录 URI 取自身
    return target if base_parts.path.endswith("/") or target.is_dir() else target.parent


def _target_url(base: str, path: str, project_root: str | Path | None = None) -> str:
    """结构化解析目标地址：区分空路径复用、相对资源与合法绝对 file:// URI。

    file:// 目标必须落在项目目录内；拒绝 file://index.html 等非法写法。
    """
    base = str(base or "").strip()
    path = str(path or "").strip()
    base_parts = urlsplit(base)
    if base_parts.scheme not in {"http", "https", "file"}:
        raise ValueError(f"浏览器驱动基地址非法：{base!r}")
    if path.startswith("//"):
        raise ValueError(f"非法路径（禁止协议相对地址）：{path!r}")
    if path.startswith(("http://", "https://")):
        return path
    if not path:
        return base

    if path.startswith("file:"):
        resolved = path
    elif base_parts.scheme in {"http", "https"}:
        # http 基地址同样按结构化 URI 解析：基地址带页面路径时相对资源回到同目录
        return urljoin(base if base_parts.path else base + "/", path)
    else:
        # file 基地址：相对资源按入口文件所在目录解析
        resolved = urljoin(base, path)

    if urlsplit(resolved).scheme == "file":
        target = _file_uri_path(resolved)
        root = Path(project_root).resolve() if project_root else _base_project_dir(base_parts)
        if not target.is_relative_to(root):
            raise ValueError(f"file URI 越出项目目录：{resolved!r}（项目目录 {root}）")
    return resolved


def _run(page, request: dict, screenshot_dir: Path) -> dict:
    options = network_options(request)
    pending = {}
    completed, failed, errors = [], [], []
    expected = options.get("expected_network_errors", [])
    origin = urlsplit(request.get("url", ""))
    end = time.monotonic() + (request.get("timeout_ms") or 15000) / 1000

    def describe(req):
        return {"url": req.url, "method": req.method}

    def finish(req):
        completed.append(pending.pop(req, describe(req)))

    def failure(req):
        failed.append({**pending.pop(req, describe(req)), "error": req.failure})

    def response(res):
        if res.status < 400:
            return
        req = res.request
        parts = urlsplit(res.url)
        target = parts.path + ("?" + parts.query if parts.query else "")
        match = dict(method=req.method, path=target, status=res.status)
        local = (origin.scheme, origin.netloc) == (parts.scheme, parts.netloc)
        exempt = local and (match in expected or match == dict(
            method="GET", path="/favicon.ico", status=404))
        errors.append({**describe(req), "status": res.status, "expected": exempt})

    page.on("request", lambda req: pending.update({req: describe(req)}))
    page.on("requestfinished", finish)
    page.on("requestfailed", failure)
    page.on("response", response)
    result = {}
    try:
        result = _run_steps(page, request, screenshot_dir)
    except Exception as exc:
        result = dict(status="error", reason=str(exc))
    finally:
        wait = options.get("wait_for_requests_ms", 300)
        try:
            if wait and hasattr(page, "wait_for_timeout"):
                page.wait_for_timeout(min(wait, max(0, int((end - time.monotonic()) * 1000))))
        except Exception as exc:
            result.update(status="error", reason=str(exc))
        overdue = list(pending.values())
        bad = ((options.get("fail_on_network_error", True)
                and any(not item["expected"] for item in errors))
               or (options.get("fail_on_request_failed", True) and (failed or overdue)))
        if bad and result.get("status") == "passed":
            result.update(status="failed", reason="Browser network request failed or overdue")
        groups = dict(pending=overdue, completed=completed, failed_requests=failed,
                      overdue_requests=overdue, http_errors=errors)
        result["network"] = {k: rows[:20] for k, rows in groups.items()}
        result["network"]["counts"] = {k: len(rows) for k, rows in groups.items()}
    return redact_data(result)


def _run_steps(page, request, screenshot_dir):
    base_url = str(request.get("url") or "")
    project_root = request.get("project_root") or None
    default_timeout = int(request.get("timeout_ms") or 15000)
    steps = request.get("steps") or []
    console_errors: list[str] = []
    fatal_console_errors: list[str] = []

    def record_console(msg) -> None:
        if getattr(msg, "type", "") != "error":
            return
        text = str(getattr(msg, "text", "") or "")
        console_errors.append(text)
        if not text.startswith("Failed to load resource:"):
            fatal_console_errors.append(text)

    page.on("console", record_console)
    page.on("pageerror", lambda err: (
        console_errors.append(f"pageerror: {err}"),
        fatal_console_errors.append(f"pageerror: {err}")))
    screenshots: list[str] = []
    step_results: list[dict] = []

    def screenshot(name: str) -> None:
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        path = screenshot_dir / f"{name}.png"
        page.screenshot(path=str(path), full_page=True)
        screenshots.append(str(path))

    for index, step in enumerate(steps):
        action = str(step.get("action") or "")
        timeout = int(step.get("timeout_ms") or default_timeout)
        entry = {"index": index, "action": action}
        try:
            if action == "goto":
                try:
                    target_url = _target_url(base_url, str(step.get("path") or ""), project_root)
                except ValueError as error:
                    entry["status"] = "error"
                    entry["detail"] = f"RUNNER_URL_INVALID: {error}"
                    step_results.append(entry)
                    return {"status": "error", "code": "RUNNER_URL_INVALID",
                            "reason": str(error), "steps": step_results,
                            "console_errors": console_errors,
                            "screenshots": screenshots}
                page.goto(target_url, wait_until="domcontentloaded", timeout=timeout)
            elif action == "fill":
                page.fill(str(step["selector"]), str(step.get("value", "")), timeout=timeout)
            elif action == "press":
                page.press(str(step.get("selector") or "body"), str(step.get("key") or "Enter"),
                           timeout=timeout)
            elif action == "click":
                page.click(str(step["selector"]), timeout=timeout)
            elif action == "select_option":
                page.select_option(str(step["selector"]), str(step.get("value")),
                                   timeout=timeout)
            elif action == "wait_for":
                page.wait_for_selector(str(step["selector"]), timeout=timeout,
                                       state=str(step.get("state") or "visible"))
            elif action == "expect_selector":
                page.wait_for_selector(str(step["selector"]), timeout=timeout,
                                       state=str(step.get("state") or "visible"))
            elif action == "expect_text":
                token = str(step.get("text") or "")
                deadline = time.monotonic() + timeout / 1000.0
                text = ""
                while time.monotonic() < deadline:
                    text = page.locator(str(step.get("selector") or "body")).inner_text(timeout=timeout)
                    if token in text:
                        break
                    time.sleep(0.1)
                if token not in text:
                    raise AssertionError(f"页面文本未包含 {token!r}")
            elif action == "expect_no_text":
                token = str(step.get("text") or "")
                text = page.locator(str(step.get("selector") or "body")).inner_text(timeout=timeout)
                if token in text:
                    raise AssertionError(f"页面文本不应包含 {token!r}")
            elif action == "expect_value":
                actual = page.input_value(str(step["selector"]), timeout=timeout)
                if actual != str(step.get("value", "")):
                    raise AssertionError(
                        f"控件 {step['selector']} 的值 {actual!r} != {step.get('value')!r}")
            elif action == "expect_url_contains":
                token = str(step.get("text") or step.get("value") or "")
                if token not in page.url:
                    raise AssertionError(f"当前地址 {page.url!r} 未包含 {token!r}")
            elif action == "expect_count":
                count = page.locator(str(step["selector"])).count()
                if count != int(step.get("count", 1)):
                    raise AssertionError(
                        f"选择器 {step['selector']} 数量 {count} != {step.get('count', 1)}")
            elif action == "screenshot":
                screenshot(str(step.get("name") or f"step-{index:02d}"))
            else:
                raise AssertionError(f"未知浏览器动作：{action}")
            entry["status"] = "passed"
        except Exception as error:
            entry["status"] = "failed"
            entry["detail"] = f"{type(error).__name__}: {error}"
            step_results.append(entry)
            try:
                screenshot("failure")
            except Exception:
                pass
            return {"status": "failed", "reason": entry["detail"], "steps": step_results,
                    "console_errors": console_errors, "screenshots": screenshots}
        step_results.append(entry)
    if request.get("fail_on_console_error", True) and fatal_console_errors:
        try:
            screenshot("console-error")
        except Exception:
            pass
        return {"status": "failed",
                "reason": "页面控制台存在错误：" + "；".join(fatal_console_errors[:5]),
                "steps": step_results, "console_errors": console_errors,
                "console_fatal_errors": fatal_console_errors,
                "screenshots": screenshots}
    return {"status": "passed", "reason": "", "steps": step_results,
            "console_errors": console_errors,
            "console_fatal_errors": fatal_console_errors,
            "screenshots": screenshots}


def main() -> int:
    raw = sys.stdin.read()
    try:
        request = json.loads(raw or "{}")
    except ValueError as error:
        _emit({"status": "failed", "reason": f"驱动请求不是合法 JSON：{error}",
               "steps": [], "console_errors": [], "screenshots": []})
        return 1
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return _blocked(
            "浏览器驱动不可用：未安装 playwright，请执行 "
            "python -m pip install playwright 且 python -m playwright install chromium")
    screenshot_dir = Path(str(request.get("screenshot_dir") or "."))
    try:
        with sync_playwright() as playwright:
            browser = None
            launch_error: Exception | None = None
            for kwargs in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
                try:
                    browser = playwright.chromium.launch(headless=True, **kwargs)
                    break
                except Exception as error:  # noqa: BLE001 - 逐个尝试本机浏览器
                    launch_error = error
            if browser is None:
                return _blocked(
                    "浏览器驱动不可用：无法启动 Chromium/Chrome/Edge，请执行 "
                    "python -m playwright install chromium 或安装 Chrome/Edge："
                    f"{type(launch_error).__name__}: {launch_error}")
            try:
                context = browser.new_context()
                page = context.new_page()
                result = _run(page, request, screenshot_dir)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as error:
        _emit({"status": "failed", "reason": f"{type(error).__name__}: {error}",
               "steps": [], "console_errors": [], "screenshots": []})
        return 1
    _emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
