"""Deterministic browser-driver stub for offline pipeline mechanism tests.

It performs real HTTP page/API requests based on the normalized steps, but it
does not execute JavaScript. Real browser verification uses Playwright via
``scripts/browser_driver.py``; evidence produced with this stub is labeled as
such in test reports.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


def _opener(url: str):
    host = (urlparse(url).hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _request(url: str, *, method: str = "GET", payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener(url).open(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


def main() -> int:
    request = json.loads(sys.stdin.read() or "{}")
    base = str(request.get("url") or "").rstrip("/")
    steps = request.get("steps") or []
    screenshot_dir = Path(str(request.get("screenshot_dir") or "."))
    results = []
    screenshots: list[str] = []
    page_text = ""
    form_values: dict[str, str] = {}
    list_items: list[str] = []
    error_text = ""
    for index, step in enumerate(steps):
        action = str(step.get("action") or "")
        entry = {"index": index, "action": action, "status": "passed"}
        try:
            if action == "goto":
                path = str(step.get("path") or "/")
                url = path if path.startswith("http") else base + (path if path.startswith("/") else "/" + path)
                status, body = _request(url)
                if status != 200:
                    raise AssertionError(f"页面 HTTP {status}")
                page_text = body
            elif action == "fill":
                selector = str(step.get("selector") or "")
                form_values[selector] = str(step.get("value") or "")
            elif action == "click":
                selector = str(step.get("selector") or "")
                if selector == "#note-submit":
                    content = form_values.get("#note-input", "")
                    status, body = _request(base + "/api/notes", method="POST",
                                            payload={"content": content})
                    payload = json.loads(body or "{}")
                    if status >= 400:
                        error_text = str(payload.get("error") or "")
                    else:
                        list_items.append(str(payload.get("content") or ""))
                        error_text = ""
            elif action == "expect_text":
                token = str(step.get("text") or "")
                haystack = "\n".join([page_text, error_text, *list_items])
                if token not in haystack:
                    raise AssertionError(f"页面文本未包含 {token!r}")
            elif action == "expect_selector":
                selector = str(step.get("selector") or "")
                token = selector[1:] if selector.startswith("#") else selector
                if token not in page_text:
                    raise AssertionError(f"页面缺少选择器 {selector}")
            elif action == "screenshot":
                screenshot_dir.mkdir(parents=True, exist_ok=True)
                target = screenshot_dir / f"{step.get('name') or 'page'}.png"
                target.write_bytes(b"stub-screenshot")
                entry["screenshot"] = str(target)
                screenshots.append(str(target))
            else:
                raise AssertionError(f"stub 未实现动作：{action}")
        except Exception as error:  # noqa: BLE001
            entry["status"] = "failed"
            entry["detail"] = f"{type(error).__name__}: {error}"
            results.append(entry)
            print(json.dumps({"status": "failed", "reason": entry["detail"],
                              "steps": results, "console_errors": [],
                              "screenshots": screenshots}, ensure_ascii=False))
            return 0
        results.append(entry)
    print(json.dumps({"status": "passed", "reason": "", "steps": results,
                      "console_errors": [], "screenshots": screenshots},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
