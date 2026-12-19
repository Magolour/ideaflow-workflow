import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parent
OUT.mkdir(parents=True, exist_ok=True)

backend = '''"""便签后端逻辑：校验内容并维护内存列表，供 Web 入口分发。"""
from __future__ import annotations

NOTES: list[dict] = []


def handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]:
    if path != "/api/notes":
        return 404, {"error": "not found"}
    if method == "GET":
        return 200, {"items": list(NOTES)}
    if method == "POST":
        content = str((payload or {}).get("content") or "").strip()
        if not content:
            return 400, {"error": "内容不能为空"}
        record = {"id": len(NOTES) + 1, "content": content}
        NOTES.append(record)
        return 201, record
    return 405, {"error": "method not allowed"}
'''

html = '''<!doctype html>
<html lang="zh">
<head>
  <meta charset="utf-8">
  <title>Notes</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <h1>Notes</h1>
  <form id="note-form">
    <input id="note-input" name="content" placeholder="输入内容">
    <button id="note-submit" type="submit">提交</button>
  </form>
  <p id="error" role="alert"></p>
  <ul id="note-list"></ul>
  <script src="/app.js"></script>
</body>
</html>
'''

js = '''async function refresh() {
  const res = await fetch('/api/notes');
  const data = await res.json();
  const list = document.getElementById('note-list');
  list.innerHTML = '';
  for (const item of data.items || []) {
    const li = document.createElement('li');
    li.textContent = item.content;
    list.appendChild(li);
  }
}

document.getElementById('note-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const input = document.getElementById('note-input');
  const error = document.getElementById('error');
  error.textContent = '';
  const res = await fetch('/api/notes', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({content: input.value}),
  });
  if (!res.ok) {
    const payload = await res.json().catch(() => ({}));
    error.textContent = payload.error || '提交失败';
    return;
  }
  input.value = '';
  await refresh();
});

refresh();
'''

css = '''body { font-family: sans-serif; margin: 2rem; }
#note-list { list-style: none; padding: 0; }
#note-list li { padding: 0.25rem 0; border-bottom: 1px solid #ddd; }
#error { color: #b00020; }
'''

spec = {
    "spec_id": "SPEC-WEB-NOTES-001",
    "app_type": "web",
    "delivery_contract": {
        "app_type": "web", "capability": "web_service", "supported": True,
        "interaction": "web", "delivery": "service", "entry": "main.py",
        "launch": "http", "offline": False, "allows_backend": True,
        "allows_network": True, "allows_external_dependencies": False,
        "required_artifacts": [], "source": "user_requirement",
        "decisions": [
            {"field": "app_type", "value": "web", "source": "user_requirement",
             "reason": "显式 Web 规格"},
            {"field": "delivery", "value": "service", "source": "user_requirement",
             "reason": "服务型 Web 交付"},
            {"field": "entry", "value": "main.py", "source": "user_requirement",
             "reason": "入口 main.py"},
            {"field": "offline", "value": False, "source": "user_requirement",
             "reason": "本机服务允许网络"},
            {"field": "allows_backend", "value": True, "source": "user_requirement",
             "reason": "服务型 Web 后端"},
            {"field": "allows_network", "value": True, "source": "user_requirement",
             "reason": "本机服务允许网络"},
        ],
        "reviewed": False, "review_status": "not_required", "review": {},
    },
    "version": 1,
    "snapshot_ref": {"snapshot_id": "REQSET-WEB-001", "version": 1, "hash": "a" * 64},
    "review_ref": {"file": "review.json", "hash": "b" * 64},
    "architecture": "Python 标准库 HTTP 后端 + 原生 HTML/CSS/JavaScript 前端。",
    "base_draft": "DRAFT-B",
    "decisions": [{
        "id": "DEC-01", "scope": "便签提交与列表", "choice": "页面提交内容到后端并显示列表",
        "reason": "核心功能", "requirement_ids": ["R-01"], "draft_ids": ["DRAFT-B"],
        "claim_ids": [], "origin": "features", "satisfies": "full",
        "cost_days": 1.0, "needs_human": False,
    }],
    "modules": [
        {
            "id": "M-01", "name": "便签接口逻辑",
            "responsibility": "校验提交内容、维护内存便签列表并实现 handle_request 分发",
            "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
            "interfaces": [{
                "name": "handle_request",
                "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
                "input_contract": "method 为 HTTP 方法，path 为 /api/* 路径，payload 为 JSON 对象",
                "output_contract": "返回 (status, body) 二元组，body 为 JSON 对象",
                "errors": ["ValueError"],
                "caller": "Web 入口",
            }],
            "estimate_days": 1.0, "deliverable": "notes_backend.py",
            "acceptance_items": [
                "POST /api/notes 提交非空内容返回 201 并保存",
                "POST /api/notes 提交空内容返回 400 与错误提示",
                "GET /api/notes 返回已保存列表",
            ],
            "depends_on": [], "write_paths": ["notes_backend.py"], "suggested_role": "ai",
        },
        {
            "id": "M-02", "name": "便签页面",
            "responsibility": "提供包含表单、输入框、提交按钮、错误提示与列表容器的 HTML 页面",
            "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
            "interfaces": [], "estimate_days": 1.0, "deliverable": "web/index.html",
            "acceptance_items": ["页面包含 note-form、note-input、note-submit、error、note-list 元素"],
            "depends_on": [], "write_paths": ["web/index.html"], "suggested_role": "ai",
        },
        {
            "id": "M-03", "name": "便签前端脚本",
            "responsibility": "处理表单提交，调用 /api/notes 接口并刷新列表与错误提示",
            "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
            "interfaces": [], "estimate_days": 1.0, "deliverable": "web/app.js",
            "acceptance_items": ["提交表单调用 POST /api/notes", "刷新列表调用 GET /api/notes", "错误时显示后端错误信息"],
            "depends_on": [], "write_paths": ["web/app.js"], "suggested_role": "ai",
        },
        {
            "id": "M-04", "name": "便签样式",
            "responsibility": "提供页面基础样式",
            "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
            "interfaces": [], "estimate_days": 0.5, "deliverable": "web/style.css",
            "acceptance_items": ["页面包含基础排版与错误提示样式"],
            "depends_on": [], "write_paths": ["web/style.css"], "suggested_role": "ai",
        },
    ],
    "mapping": [{"requirement_id": "R-01", "module_ids": ["M-01", "M-02", "M-03", "M-04"],
                 "decision_ids": ["DEC-01"]}],
    "acceptance": [{
        "id": "ACC-01", "requirement_id": "R-01",
        "criterion": "页面提交非空内容后后端保存并显示列表，空内容返回明确错误",
        "input": "在页面输入 hello 提交；再提交空白内容",
        "expected": "POST /api/notes 返回 201 并保存 hello；空白内容返回 400 与内容不能为空；页面显示提交结果与错误提示",
        "verify": "浏览器与 HTTP 验收",
    }],
    "non_goals": [],
    "open_items": [],
    "not_adopted": [],
    "effort": {
        "rows": [
            {"name": m["name"], "optimistic": 0.5, "likely": 1.0, "pessimistic": 1.5,
             "expected": 1.0, "deviation": 0.2}
            for m in [
                {"name": "便签接口逻辑"}, {"name": "便签页面"},
                {"name": "便签前端脚本"}, {"name": "便签样式"},
            ]
        ],
        "expected_total": 4.0, "deviation_total": 0.8,
        "commit_days": 5.0, "buffer_low": 0.5, "buffer_high": 1.0,
    },
    "hash": "c" * 64,
    "status": "confirmed",
    "created_at": "2026-12-18T10:00:00+08:00",
    "revisions": [],
    "escalation": None,

}

profile = {
    "package": "webnotes",
    "app_name": "便签 Web",
    "app_type": "web",
    "summary": "Python 标准库 HTTP 后端 + 原生 HTML/CSS/JS 前端的便签提交与列表页面。",
    "dependencies": {"runtime": "python>=3.11", "packages": []},
    "web": {
        "start_command": ["python", "main.py"],
        "workdir": ".",
        "env": {},
        "host": "127.0.0.1",
        "port": 0,
        "url": "http://127.0.0.1:{port}",
        "ready_pattern": "READY (?P<url>http://\\S+)",
        "ready_timeout": 15,
        "health_path": "/health",
        "health_expect": {"status": 200, "json": {"ok": True}},
        "stop_command": [],
        "max_log_lines": 2000,
        "backend": {"module": "M-01", "function": "handle_request"},
        "static_dir": "web",
        "checks": [
            {
                "id": "page-home", "type": "page", "path": "/",
                "must_contain": ["id=\"note-form\"", "id=\"note-input\"",
                                 "id=\"note-submit\"", "id=\"note-list\""],
                "acceptance_ids": ["ACC-01"], "category": "normal",
            },
            {
                "id": "api-create", "type": "http", "method": "POST", "path": "/api/notes",
                "json": {"content": "hello"}, "expect_status": 201,
                "expect_json_contains": {"content": "hello"},
                "acceptance_ids": ["ACC-01"], "category": "normal",
            },
            {
                "id": "api-list", "type": "http", "method": "GET", "path": "/api/notes",
                "expect_status": 200, "expect_list_contains": {"items": {"content": "hello"}},
                "acceptance_ids": ["ACC-01"], "category": "normal",
            },
            {
                "id": "api-reject-empty", "type": "http", "method": "POST", "path": "/api/notes",
                "json": {"content": "   "}, "expect_status": 400,
                "expect_json_contains": {"error": "内容不能为空"},
                "acceptance_ids": ["ACC-01"], "category": "error",
            },
            {
                "id": "ui-submit", "type": "browser", "path": "/",
                "fill": {"#note-input": "hello"}, "click": "#note-submit",
                "expect_text": "hello", "screenshot": "after-submit",
                "acceptance_ids": ["ACC-01"], "category": "normal",
            },
            {
                "id": "ui-reject-empty", "type": "browser", "path": "/",
                "fill": {"#note-input": "   "}, "click": "#note-submit",
                "expect_text": "内容不能为空", "screenshot": "after-reject",
                "acceptance_ids": ["ACC-01"], "category": "boundary",
            },
        ],
    },
    "modules": {
        "M-01": {
            "unit_tests": [
                {
                    "category": "error", "name": "a_error_missing", "export": "handle_request",
                    "call": "handle_request('POST', '/api/notes', {})",
                    "expect": [400, {"error": "内容不能为空"}], "acc": ["ACC-01"],
                },
                {
                    "category": "boundary", "name": "b_boundary_blank", "export": "handle_request",
                    "call": "handle_request('POST', '/api/notes', {'content': '   '})",
                    "expect": [400, {"error": "内容不能为空"}], "acc": ["ACC-01"],
                },
                {
                    "category": "normal", "name": "c_normal_create", "export": "handle_request",
                    "call": "handle_request('POST', '/api/notes', {'content': 'hello'})",
                    "expect": [201, {"id": 1, "content": "hello"}], "acc": ["ACC-01"],
                },
            ]
        }
    },
    "health_check": {
        "mode": "http_get", "url": "http://127.0.0.1/health",
        "expected_exit_codes": [0], "timeout_seconds": 15,
    },
    "user_journeys": [{
        "journey_id": "UJ-01", "title": "提交便签并查看列表",
        "steps": ["启动服务", "在页面输入 hello 并提交", "提交空白内容"],
        "expected_outcome": "列表显示 hello；空白内容提示内容不能为空",
    }],
}

transcript = {
    "codegen:MOD-M-01": {"code": backend, "notes": "实现 handle_request 与内存列表"},
    "codegen:MOD-M-02": {"code": html, "notes": "包含表单与列表容器"},
    "codegen:MOD-M-03": {"code": js, "notes": "调用 /api/notes 并刷新页面"},
    "codegen:MOD-M-04": {"code": css, "notes": "基础样式"},
}

(OUT / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
(OUT / "profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
(OUT / "transcript.json").write_text(json.dumps(transcript, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
print("fixture written", OUT)
