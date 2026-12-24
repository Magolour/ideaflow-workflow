"""可视化工作台的聚合服务：同端口托管页面，并把两个上游的请求代理过来。

为什么需要它：编排器（成员 1/3/4）与需求模块（成员 2）都没有 CORS 头，
浏览器无法跨源读取；把页面与两个上游放在同一个源上，是最省事、也最接近真实部署的做法。

    python modules/visualization/server.py --port 8080 \
        --orchestrator http://127.0.0.1:8000 \
        --requirements http://127.0.0.1:8001

路由（只做转发，不改语义、不造字段）：

    需求模块                    编排器
    GET  /api/job               GET  /api/progress[?since=&limit=]
    GET  /api/case              POST /api/start
    POST /api/generate          POST /api/events
    GET  /api/download          POST /api/graph/edit
    POST /api/spec/answer       GET  /api/replay[?seq=N]
    PATCH /api/spec/item        GET  /api/summary
                                GET  /api/health

    GET  /api/agg/health        本服务自己实现：一次问两个上游，供顶栏与状态栏用

上游不在线时返回 502 {error: "UPSTREAM_UNAVAILABLE", message, details:{upstream, path}}，
页面据此显示「需求模块不可用 / 编排器不可用」并提供重试，而不是伪装成空数据（文档 4.9）。
"""

from __future__ import annotations

import argparse
import json
from contextvars import ContextVar
import os
import threading
import time
import mimetypes
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 上游都是本机/内网地址：显式禁用代理，避免 Windows 系统代理把 127.0.0.1 也转发出去（表现为 502）。
# 只影响本模块与两个上游之间的请求，不改系统设置、也不影响页面访问外网。
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _hidden_windows_kwargs() -> dict:
    if os.name != "nt":
        return {}
    import subprocess
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": flags, "startupinfo": info}

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"

sys.path.insert(0, str(ROOT.parent))
import llm_profiles

CONFIG_PATH = ROOT.parents[1] / "output" / ".llm_config.json"
SEED_PATH = ROOT.parent / "orchestrator/python/.env"
CLI_CONFIG_PATH = ROOT.parents[1] / "cli-config.local.json"
CONFIG_LOCK = threading.RLock()
SYNC = {}


def _active_cli_config_path() -> Path:
    env_path = os.environ.get("IDEAFLOW_CLI_CONFIG", "").strip()
    if env_path:
        return Path(env_path)
    repo_root = ROOT.parents[1]
    for candidate in (CLI_CONFIG_PATH, repo_root / "output" / "cli-config.local.json",
                      ROOT.parent / "requirements" / "cli-config.local.json"):
        if candidate.is_file():
            return candidate
    return CLI_CONFIG_PATH


def _seed_cli_into_data(data: dict) -> dict:
    """导入本机 cli-config.local.json：没有 CLI 配置时补齐 profile 与绑定；已有 CLI profile 但从未绑定角色时也补齐绑定。"""
    existing_cli = [p for p in data.get("profiles", []) if p.get("mode") == "cli"]
    bound_cli = any(
        any(pid in {p.get("id") for p in existing_cli} for pid in (group or {}).values() if pid)
        for group in (data.get("bindings") or {}).values()
    )
    if existing_cli and bound_cli:
        return data
    path = _active_cli_config_path()
    if not path.is_file():
        return data
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        cli_profiles, cli_bindings = llm_profiles.import_cli_config_data(raw)
    except (OSError, ValueError):
        return data
    if not cli_profiles:
        return data
    if existing_cli:
        # 已有 CLI profile 但绑定仍全部指向 API 默认，保留现有 profile，仅从本机配置补齐绑定。
        cli_profiles = []
        merged_profiles = list(data["profiles"])
    else:
        merged_profiles = [*data["profiles"], *cli_profiles]
    merged_bindings = {m: dict(data["bindings"].get(m, {})) for m in llm_profiles.ROLES}
    for m, group in cli_bindings.items():
        if m not in merged_bindings:
            continue
        for role, pid in group.items():
            if pid in {p.get("id") for p in merged_profiles}:
                merged_bindings[m][role] = pid
    return llm_profiles.normalize({"profiles": merged_profiles, "bindings": merged_bindings}, [])


def model_config(update=None):
    with CONFIG_LOCK:
        existed = CONFIG_PATH.exists()
        data = llm_profiles.load(CONFIG_PATH, SEED_PATH)
        if update is None:
            data = _seed_cli_into_data(data)
        if update is not None:
            data = llm_profiles.normalize(update, data["profiles"])
            llm_profiles.persist(CONFIG_PATH, data)
            exported_cli = llm_profiles.export_cli_config(data)
            SYNC.clear()
            if exported_cli is not None:
                cli_target = _active_cli_config_path()
                llm_profiles.persist(cli_target, exported_cli)
                os.environ.setdefault("IDEAFLOW_CLI_CONFIG", str(cli_target))
                SYNC["cli"] = True
        for module in llm_profiles.ROLES:
            if SYNC.get(module) is True:
                continue
            status, _ = _http_json("POST", Config.upstream(module) + "/api/llm/config",
                                   llm_profiles.resolve(data, module, api_only=True))
            SYNC[module] = status == 200
        return dict(
            llm_profiles.public(data),
            sync=dict(SYNC),
            cli_protocols=list(llm_profiles.CLI_PROTOCOLS),
            cli_efforts=list(llm_profiles.CLI_REASONING_EFFORTS),
        )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_CLI_MODEL_SUGGESTIONS: dict[str, list[str]] = {
    "agy-jsonl": [
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
        "gemini-4-carbon-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-low",
    ],
    "codex-jsonl": ["gpt-6.3-astra", "gpt-5.4", "gpt-5.3-codex", "o3"],
    "claude-jsonl": ["claude-sonnet-4-5", "claude-opus-4-5"],
    "gemini-jsonl": ["gemini-2.5-pro", "gemini-2.5-flash"],
    "workbuddy-jsonl": ["glm-4.7", "deepseek-v4"],
    "qwen-jsonl": ["qwen3-coder-plus", "qwen3-max"],
}


def _list_cli_models(raw_cfg: dict) -> dict:
    import re
    import shutil
    import subprocess
    cfg = llm_profiles.cli_config(raw_cfg)
    protocol = cfg.get("protocol", "json")
    cmd = list(cfg["command"])
    exe = shutil.which(cmd[0])
    started = time.monotonic()
    if not exe:
        return dict(
            ok=False,
            models=[],
            latency_ms=round((time.monotonic() - started) * 1000),
            error=f"找不到本地 CLI 可执行文件：{cmd[0]}",
        )
    if protocol == "agy-jsonl":
        try:
            proc = subprocess.run(
                [exe, "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                stdin=subprocess.DEVNULL,
                **_hidden_windows_kwargs(),
            )
            found: list[str] = []
            for line in (proc.stdout or "").splitlines():
                line = line.strip()
                if not line or line.startswith(("Fetching", "Available", "Usage", "Error")):
                    continue
                token = line.split("\t", 1)[0].split()[0].strip()
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{2,80}", token) and token not in found:
                    found.append(token)
            if found:
                return dict(
                    ok=True,
                    models=found,
                    latency_ms=round((time.monotonic() - started) * 1000),
                    error="",
                )
        except (OSError, subprocess.TimeoutExpired):
            pass
    fallback = list(_CLI_MODEL_SUGGESTIONS.get(protocol, []))
    return dict(
        ok=True,
        models=fallback,
        latency_ms=round((time.monotonic() - started) * 1000),
        error="",
    )


def list_remote_models(payload):
    if not isinstance(payload, dict):
        raise ValueError("探测参数必须为对象")
    if payload.get("mode") == "cli" or "cli_config" in payload:
        return _list_cli_models(payload.get("cli_config", payload))
    if payload.get("profile_id") and not payload.get("api_key"):
        with CONFIG_LOCK:
            data = llm_profiles.load(CONFIG_PATH, SEED_PATH)
        saved = next((p for p in data["profiles"] if p["id"] == payload["profile_id"]), None)
        if not saved:
            raise ValueError("配置不存在")
        if saved.get("mode") == "cli":
            return _list_cli_models(saved["cli_config"])
        if str(payload.get("base_url", saved["base_url"])).rstrip("/") != saved["base_url"]:
            raise ValueError("更换地址后请重新输入 Key")
        raw = dict(saved, timeout=payload.get("timeout", saved["timeout"]), model="__probe__")
    else:
        src = payload.get("llm", payload)
        raw = dict(src, model="__probe__")
    profile = llm_profiles.connection(raw)
    base = profile["base_url"]
    candidates = [base + "/models"]
    if not base.endswith("/v1"):
        candidates.append(base + "/v1/models")
    timeout = min(float(profile["timeout"]), 20.0)
    started = time.monotonic()
    models: list[str] = []
    error = ""
    opener = urllib.request.build_opener(NoRedirect())
    for idx, url in enumerate(candidates):
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": "Bearer " + profile["api_key"],
            },
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = json.load(resp)
            items = body.get("data") if isinstance(body, dict) else None
            if not isinstance(items, list):
                error = "服务未返回标准 models 列表"
                break
            models = sorted({
                str(item["id"]).strip()
                for item in items
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
            })
            error = ""
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and idx + 1 < len(candidates):
                continue
            error = f"模型服务返回 HTTP {exc.code}"
            break
        except (OSError, ValueError, KeyError, TypeError):
            error = "连接失败、超时或响应格式错误"
            break
    return dict(
        ok=not error,
        models=models,
        latency_ms=round((time.monotonic() - started) * 1000),
        error=error,
    )


def _probe_cli(raw_cfg: dict) -> dict:
    import re
    import shutil
    import subprocess
    cfg = llm_profiles.cli_config(raw_cfg)
    cmd = list(cfg["command"])
    exe = shutil.which(cmd[0])
    started = time.monotonic()
    if not exe:
        return dict(
            ok=False,
            latency_ms=round((time.monotonic() - started) * 1000),
            model=cfg.get("model", ""),
            reply="",
            error=f"找不到本地 CLI 可执行文件：{cmd[0]}",
        )
    version = ""
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            stdin=subprocess.DEVNULL,
            **_hidden_windows_kwargs(),
        )
        out = (proc.stdout or proc.stderr or "").strip()
        match = re.search(r"\d+\.\d+(?:\.\d+)?", out)
        version = match.group(0) if match else (out.splitlines()[0][:40] if out else "")
    except (OSError, subprocess.TimeoutExpired):
        version = ""
    detail = f"已就绪 · {Path(exe).name}" + (f" ({version})" if version else "")
    return dict(
        ok=True,
        latency_ms=round((time.monotonic() - started) * 1000),
        model=cfg.get("model", "") or cfg.get("protocol", "json"),
        reply=detail,
        error="",
    )


def probe(payload):
    if not isinstance(payload, dict):
        raise ValueError("探针参数必须为对象")
    if payload.get("mode") == "cli" or "cli_config" in payload:
        return _probe_cli(payload.get("cli_config", payload))
    if payload.get("profile_id"):
        with CONFIG_LOCK:
            data = llm_profiles.load(CONFIG_PATH, SEED_PATH)
        profile = next((p for p in data["profiles"] if p["id"] == payload["profile_id"]), None)
        if not profile:
            raise ValueError("配置不存在")
        if profile.get("mode") == "cli":
            return _probe_cli(profile["cli_config"])
        if str(payload.get("base_url", profile["base_url"])).rstrip("/") != profile["base_url"]:
            raise ValueError("更换地址后请重新输入 Key")
        profile = llm_profiles.connection(dict(profile, **{k: payload[k] for k in
            ("model", "timeout", "extra_body") if k in payload}))
    else:
        profile = llm_profiles.connection(payload.get("llm", payload))
    model = profile["model"]
    body = dict(profile["extra_body"], model=model, max_tokens=5,
                messages=[{"role": "user", "content": "Reply OK"}])
    req = urllib.request.Request(profile["base_url"] + "/chat/completions",
                                 data=json.dumps(body).encode(), headers={
                                     "Content-Type": "application/json",
                                     "Authorization": "Bearer " + profile["api_key"]})
    started = time.monotonic()
    reply = error = ""
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=profile["timeout"]) as resp:
            reply = json.load(resp)["choices"][0]["message"]["content"] or ""
            reply = str(reply).replace(profile["api_key"], "••••")[:200]
    except urllib.error.HTTPError as exc:
        error = f"模型服务返回 HTTP {exc.code}"
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        error = "连接失败、超时或响应格式错误"
    return dict(ok=not error, latency_ms=round((time.monotonic()-started)*1000),
                model=model, reply=reply, error=error)


# 路径前缀 → 上游名。顺序敏感：长的放前面。
ROUTES: tuple[tuple[str, str], ...] = (
    ('/api/change/', 'orchestrator'),
    ('/api/delivery/', 'orchestrator'),
    ('/api/feedback', 'orchestrator'),
    ('/api/iterations', 'orchestrator'),
    ('/api/generations', 'orchestrator'),
    ('/api/recovery', 'orchestrator'),
    ('/api/baseline', 'orchestrator'),
    ('/api/policy-migration', 'orchestrator'),
    ('/api/feature', 'orchestrator'),
    ('/api/project', 'orchestrator'),
    ("/api/spec/", "requirements"),
    ("/api/job", "requirements"),
    ("/api/case", "requirements"),
    ("/api/generate", "requirements"),
    ("/api/clarify", "requirements"),
    ("/api/download", "requirements"),
    ("/api/llm", "requirements"),
    ("/api/runs", "requirements"),
    ("/api/run", "requirements"),
    ("/api/req/replay", "requirements"),
    ("/api/req/checkpoints", "requirements"),
    ("/api/req/rollback", "requirements"),
    ("/api/req/suggestions", "requirements"),
    ("/api/req/confirm_snapshot", "requirements"),
    ("/api/progress", "orchestrator"),
    ("/api/projects", "orchestrator"),
    ("/api/saves", "orchestrator"),
    ("/api/start", "orchestrator"),
    ("/api/validate-spec", "orchestrator"),
    ("/api/reset", "orchestrator"),
    ("/api/import", "orchestrator"),
    ("/api/tacc/report", "orchestrator"),
    ("/api/workspace", "orchestrator"),
    ("/api/file", "orchestrator"),
    ("/api/events", "orchestrator"),
    ("/api/graph/edit", "orchestrator"),
    ("/api/replay", "orchestrator"),
    ("/api/summary", "orchestrator"),
    ("/api/health", "orchestrator"),
)

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


class Config:
    orchestrator = "http://127.0.0.1:8000"
    requirements = "http://127.0.0.1:8001"
    timeout = 15.0

    @classmethod
    def upstream(cls, name: str) -> str:
        return cls.orchestrator if name == "orchestrator" else cls.requirements


def _read_json(body: bytes):
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


_request_context = ContextVar("project_headers", default=None)


def _project_headers(headers):
    return {key: headers[key] for key in ("X-IdeaFlow-Project", "X-IdeaFlow-Epoch", "X-IdeaFlow-Approver-Token")
            if headers and key in headers}


def _http_json(method: str, url: str, payload: dict | None = None,
               timeout: float = 3.0, *, headers=None) -> tuple[int, dict | None]:
    """Forward only the project context, never arbitrary client headers."""
    data = None
    if headers is None:
        headers = _request_context.get()
    headers = {"Accept": "application/json", **_project_headers(headers)}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
            return response.status, _read_json(response.read())
    except urllib.error.HTTPError as error:
        return error.code, _read_json(error.read() or b"")
    except (urllib.error.URLError, socket.timeout, ConnectionError):
        return 0, None


def _replay_get(upstream, path, **query):
    suffix = "?" + urllib.parse.urlencode(query) if query else ""
    return _http_json("GET", Config.upstream(upstream).rstrip("/") + path + suffix,
                      timeout=Config.timeout)


def _orchestrator_frames():
    events = []
    since = 0
    first = None
    while True:
        status, data = _replay_get("orchestrator", "/api/progress", since=since, limit=1000)
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("event_log"), list):
            return None, []
        if first is None:
            first = data
        events.extend(data["event_log"])
        if not data.get("has_more"):
            break
        cursor = data.get("next_since")
        if type(cursor) is not int or cursor <= since:
            return None, []
        since = cursor
    if not events:
        return first, []
    approvals = {row.get("decision_id") for row in first.get("decisions") or []
                 if row.get("target_type") == "plan" and row.get("action") == "approve"}
    frames = []
    status, initial = _replay_get("orchestrator", "/api/replay", seq=0)
    if status == 200 and isinstance(initial, dict):
        frames.append({"local_seq": 0, "stage": "plan", "action": "initial",
                       "ts": initial["at"], "summary": "编排实例初态"})
    stage = "plan"
    for event in events:
        action = event["action"]
        kind = event.get("object_type")
        if action == "decision_recorded" and event.get("object_id") in approvals:
            action = "plan_approved"
            stage = "graph"
        elif kind == "graph" or action == "dependency_confirmed":
            stage = "graph"
        elif kind == "plan" and action != "plan_validated":
            stage = "plan"
        elif kind in {"task", "artifact"}:
            stage = "execution"
        elif kind == "delivery":
            stage = "delivery"
        frames.append({"local_seq": event["seq"], "stage": stage, "action": action,
                       "ts": event["ts"], "summary": event.get("detail") or action,
                       "object_type": kind, "object_id": event.get("object_id")})
    return first, frames


def _full_timeline(run_id):
    req = {}
    if run_id:
        status, payload = _replay_get("requirements", "/api/req/replay", run_id=run_id)
        if status == 200 and isinstance(payload, dict):
            req = payload
    frames = [{"source": "requirements", "local_seq": row["seq"],
               **{key: row[key] for key in ("stage", "action", "ts", "summary")}}
              for row in req.get("frames", [])]
    req_count = len(frames)
    spec_ref = req.get("spec_ref")
    progress, orch = (None, []) if req_count and not spec_ref else _orchestrator_frames()
    # A run ID in the URL can point to any historical requirements run. Join only its
    # confirmed edition and the plan built from that edition (SPEC-001 alone is shared).
    if req_count and (not spec_ref or not progress or progress.get("spec_ref") != spec_ref):
        orch = []
    if progress is None and not frames:
        return None
    frames.extend({"source": "orchestrator", **row} for row in orch)
    milestones = dict.fromkeys(("spec_confirm", "plan_approval", "delivery_confirm"))
    marker = {"spec_confirmed": "spec_confirm", "plan_approved": "plan_approval",
              "delivery_confirmed": "delivery_confirm"}
    for seq, row in enumerate(frames):
        row["global_seq"] = seq
        if row["action"] in marker:
            milestones[marker[row["action"]]] = seq
    return {"total": len(frames), "req_count": req_count, "orch_count": len(orch),
            "frames": frames, "milestones": milestones}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "IdeaFlowViz/1.0"

    # ---------------------------------------------------------------- 工具
    def _send(self, status: int, body: bytes, content_type: str,
              disposition: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if not self.path.startswith("/api/llm/"):
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-IdeaFlow-Project, X-IdeaFlow-Epoch, X-IdeaFlow-Approver-Token")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, status: int, code: str, message: str, **details) -> None:
        self._json(status, {"error": code, "message": message,
                            "details": details or {}})

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def log_message(self, fmt: str, *args) -> None:
        return  # 静默：轮询很频繁，日志留给上游

    # ---------------------------------------------------------------- 静态
    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (WEB / rel).resolve()
        if WEB.resolve() not in target.parents or not target.is_file():
            self._error(404, "NOT_FOUND", f"找不到 {path}")
            return
        suffix = target.suffix.lower()
        self._send(200, target.read_bytes(),
                   CONTENT_TYPES.get(suffix) or mimetypes.guess_type(str(target))[0]
                   or "application/octet-stream")

    # ---------------------------------------------------------------- 代理
    def _route(self, path: str) -> str | None:
        for prefix, upstream in ROUTES:
            if path == prefix or path.startswith(prefix):
                return upstream
        return None

    def _tacc_evidence(self, query: dict[str, list[str]]) -> None:
        """按路径读取 T-ACC 证据文件（浏览器截图 / web_evidence.json 等）。

        只允许读取编排器工作区及其同级 ``<name>-tacc-control`` 控制区，避免把任意本机路径暴露给浏览器。
        编排器未提供图片接口，截图由本服务按白名单后缀读取并直接返回二进制。
        """
        raw = (query.get("path") or [""])[0].strip()
        if not raw:
            self._error(400, "MISSING_PATH", "需要 path 参数")
            return
        status, workspace = _http_json(
            "GET", Config.upstream("orchestrator") + "/api/workspace", timeout=Config.timeout)
        if status != 200 or not isinstance(workspace, dict):
            self._error(502, "UPSTREAM_UNAVAILABLE", "编排器不可用")
            return
        root_text = str(workspace.get("root_dir") or workspace.get("root") or "").strip()
        if not root_text:
            self._error(404, "WORKSPACE_NOT_FOUND", "当前工作区不可用")
            return
        root = Path(root_text).resolve()
        control = root.parent / f"{root.name}-tacc-control"
        target = Path(raw)
        if not target.is_absolute():
            target = root / target
        target = target.resolve()
        allowed = any(target == base or base in target.parents for base in (root, control))
        if not allowed or not target.is_file():
            self._error(404, "EVIDENCE_NOT_FOUND", "找不到验收证据文件")
            return
        content_type = {
            ".json": "application/json; charset=utf-8",
            ".txt": "text/plain; charset=utf-8",
            ".md": "text/markdown; charset=utf-8",
            ".log": "text/plain; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
        }.get(target.suffix.lower())
        if not content_type:
            self._error(400, "EVIDENCE_TYPE_UNSUPPORTED", "不支持的验收证据文件类型")
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._error(404, "EVIDENCE_NOT_FOUND", "读取验收证据失败")
            return
        self._send(200, body, content_type)

    def _proxy(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        upstream = self._route(parsed.path)
        if upstream is None:
            self._error(404, "NOT_FOUND", f"没有为 {parsed.path} 配置上游")
            return
        body = self._body() if method in ("POST", "PATCH", "PUT", "DELETE") else b""
        url = Config.upstream(upstream).rstrip("/") + self.path
        headers = {"Accept": "application/json", **_project_headers(self.headers)}
        if body:
            headers["Content-Type"] = (self.headers.get("Content-Type")
                                       or "application/json; charset=utf-8")
        request = urllib.request.Request(url, data=body or None, headers=headers,
                                         method=method)
        timeout = 180.0 if (parsed.path.startswith(("/api/projects", "/api/feedback", "/api/iterations", "/api/delivery", "/api/recovery", "/api/baseline"))
                            or parsed.path in {"/api/start", "/api/saves", "/api/saves/load", "/api/human_op", "/api/packet"}) else Config.timeout
        try:
            with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
                raw = response.read()
                content_type = (response.headers.get("Content-Type")
                                or "application/json; charset=utf-8")
                self._send(response.status, raw, content_type,
                           response.headers.get("Content-Disposition"))
        except urllib.error.HTTPError as error:
            raw = error.read() or b""
            # 上游的错误体原样透传（文档 6.10 #3：{error, message, details}），
            # 页面按错误码渲染，不在代理层改写语义。
            self._send(error.code, raw,
                       error.headers.get("Content-Type")
                       or "application/json; charset=utf-8")
        except (urllib.error.URLError, socket.timeout, ConnectionError) as error:
            self._error(502, "UPSTREAM_UNAVAILABLE",
                        f"{'需求模块' if upstream == 'requirements' else '编排器'}不可用",
                        upstream=upstream, path=parsed.path,
                        reason=str(getattr(error, "reason", error)))

    # ---------------------------------------------------------------- 需求规格直接启动编排
    def _start_from_run(self, query: dict[str, list[str]]) -> None:
        """把需求模块某个 run 的 spec 直接提交给编排器。

        规格在服务端取、服务端提交，避免浏览器来回序列化后再算哈希导致门禁误判。
        """
        run_id = (query.get("run_id") or [""])[0]
        if not run_id:
            self._error(400, "MISSING_RUN_ID", "需要 run_id")
            return
        url = (Config.upstream("requirements")
               + "/api/download?run_id=" + urllib.parse.quote(run_id)
               + "&artifact=spec-input")
        status, spec = _http_json("GET", url)
        if not status or not isinstance(spec, dict) or not spec.get("spec_id"):
            self._error(404, "SPEC_NOT_FOUND", "找不到该运行的规格", run_id=run_id)
            return
        # 计划请求绑定当前工程/运行/规格/尝试；旧请求不得把结果写进切换后的工程。
        binding = {}
        for header, key in (
                ("X-IdeaFlow-Run-Id", "run_id"),
                ("X-IdeaFlow-Spec-Id", "spec_id"),
                ("X-IdeaFlow-Spec-Version", "spec_version"),
                ("X-IdeaFlow-Spec-Hash", "spec_hash"),
                ("X-IdeaFlow-Plan-Attempt", "attempt")):
            value = (self.headers.get(header) or "").strip()
            if value:
                binding[key] = urllib.parse.unquote(value) if key == "run_id" else value
        if binding.get("run_id") and binding["run_id"] != run_id:
            self._error(409, "SPEC_VERSION_STALE", "运行已切换，请刷新后重试",
                        expected_run_id=binding["run_id"], run_id=run_id)
            return
        if binding.get("spec_id") and str(spec.get("spec_id") or "") != binding["spec_id"]:
            self._error(409, "SPEC_VERSION_STALE", "规格已变化，请重新核对后重试",
                        spec_id=spec.get("spec_id"), requested=binding["spec_id"])
            return
        if binding.get("spec_version"):
            try:
                requested_version = int(binding["spec_version"])
            except ValueError:
                requested_version = None
            if requested_version is not None and spec.get("version") != requested_version:
                self._error(409, "SPEC_VERSION_STALE", "规格版本已变化，请重新核对后重试",
                            version=spec.get("version"), requested=requested_version)
                return
        if binding.get("spec_hash") and str(spec.get("hash") or "") != binding["spec_hash"]:
            self._error(409, "SPEC_VERSION_STALE", "规格内容已变化，请重新核对后重试",
                        hash=spec.get("hash"), requested=binding["spec_hash"])
            return
        body = json.dumps(spec, ensure_ascii=False).encode("utf-8")
        codegen = ((query.get("codegen") or ["on"])[0] or "on").strip().lower()
        headers = {"Content-Type": "application/json; charset=utf-8", **_project_headers(self.headers)}
        for header, key in (
                ("X-IdeaFlow-Run-Id", "run_id"),
                ("X-IdeaFlow-Spec-Id", "spec_id"),
                ("X-IdeaFlow-Spec-Version", "spec_version"),
                ("X-IdeaFlow-Spec-Hash", "spec_hash"),
                ("X-IdeaFlow-Plan-Attempt", "attempt")):
            if binding.get(key):
                headers[header] = (urllib.parse.quote(binding[key], safe="")
                                   if key == "run_id" else binding[key])
        if codegen in ("0", "off", "false", "no"):
            headers["X-IdeFlow-Codegen"] = "off"
            headers["X-IdeFlow-Deps"] = "off"  # 离线模式整轮不调模型
        def _post_start(req_headers: dict[str, str]):
            req = urllib.request.Request(
                Config.upstream("orchestrator") + "/api/start", data=body, method="POST",
                headers=req_headers)
            return _NO_PROXY_OPENER.open(req, timeout=180.0)

        try:
            with _post_start(headers) as response:
                self._send(response.status, response.read(),
                           response.headers.get("Content-Type") or "application/json")
        except urllib.error.HTTPError as error:
            raw_err = error.read() or b""
            # 服务重启后尚未启动编排任务的工程默认处于 paused=True，用户主动发起 /api/start-from-run 时自动恢复并重试一次。
            if error.code == 409 and "请先恢复工程" in raw_err.decode("utf-8", "replace"):
                proj_headers = _project_headers(self.headers)
                prog_status, prog = _http_json(
                    "GET", Config.upstream("orchestrator") + "/api/progress", headers=proj_headers)
                if prog_status == 200 and isinstance(prog, dict) and prog.get("paused") and not prog.get("started"):
                    pid = (proj_headers.get("X-IdeaFlow-Project")
                           or prog.get("project_id") or prog.get("active_project_id") or "")
                    if pid:
                        res_status, res_body = _http_json(
                            "POST",
                            Config.upstream("orchestrator") + f"/api/projects/{urllib.parse.quote(str(pid), safe='')}/resume",
                            {},
                            headers=proj_headers,
                        )
                        if res_status == 200:
                            retry_headers = dict(headers)
                            if isinstance(res_body, dict) and res_body.get("active_epoch") is not None:
                                retry_headers["X-IdeaFlow-Epoch"] = str(res_body["active_epoch"])
                            try:
                                with _post_start(retry_headers) as response:
                                    self._send(response.status, response.read(),
                                               response.headers.get("Content-Type") or "application/json")
                                return
                            except urllib.error.HTTPError as retry_err:
                                self._send(retry_err.code, retry_err.read() or b"", "application/json")
                                return
                            except (urllib.error.URLError, socket.timeout, ConnectionError) as retry_err:
                                self._error(502, "UPSTREAM_UNAVAILABLE", "编排器不可用",
                                            reason=str(getattr(retry_err, "reason", retry_err)))
                                return
            self._send(error.code, raw_err, "application/json")
        except (urllib.error.URLError, socket.timeout, ConnectionError) as error:
            self._error(502, "UPSTREAM_UNAVAILABLE", "编排器不可用",
                        reason=str(getattr(error, "reason", error)))

    def _full_replay(self, path, query):
        # All pages of a composite replay must use the caller's project context.
        token = _request_context.set(_project_headers(self.headers))
        try:
            self._send_replay(path, query)
        finally:
            _request_context.reset(token)

    def _send_replay(self, path, query):
        run_id = query.get("run_id", [""])[0]
        if path == "/api/full-replay":
            try:
                seq = int(query.get("seq", [""])[0])
            except ValueError:
                self._error(400, "SEQ_OUT_OF_RANGE", "seq 必须是整数")
                return
        timeline = _full_timeline(run_id)
        if timeline is None:
            self._error(502, "UPSTREAM_UNAVAILABLE", "回放服务不可用")
            return
        if path.endswith("/index"):
            self._json(200, timeline)
            return
        if not 0 <= seq < timeline["total"]:
            self._error(400, "SEQ_OUT_OF_RANGE", "回放序号超出范围", total=timeline["total"])
            return

        position = timeline["frames"][seq]
        requirements = position["source"] == "requirements"
        req_state = None
        if timeline["req_count"]:
            local = position["local_seq"] if requirements else timeline["frames"][timeline["req_count"] - 1]["local_seq"]
            status, frame = _replay_get("requirements", "/api/req/replay", run_id=run_id, seq=local)
            if status != 200 or not isinstance(frame, dict) or not isinstance(frame.get("state"), dict):
                self._error(502, "UPSTREAM_UNAVAILABLE", "需求回放帧不可用")
                return
            req_state = frame["state"]

        if requirements:
            state = {"status": "created", "phase": "", "started": False, "handed_off": False,
                     "total": 0, "done": 0, "running": 0, "pending": 0, "tasks": [],
                     "edges": [], "layers": [], "decisions": [], "waiting_on": None}
            edges = []
        else:
            status, frame = _replay_get("orchestrator", "/api/replay", seq=position["local_seq"])
            if status != 200 or not isinstance(frame, dict) or not isinstance(frame.get("state"), dict):
                self._error(502, "UPSTREAM_UNAVAILABLE", "编排回放帧不可用")
                return
            state, edges = frame["state"], frame.get("edges", [])
        self._json(200, {**position, "req_state": req_state, "orch_state": state, "edges": edges})

    # ---------------------------------------------------------------- 聚合健康
    def _agg_health(self) -> None:
        result = {}
        for name in ("orchestrator", "requirements"):
            status, payload = _http_json("GET", Config.upstream(name) + "/api/health")
            result[name] = {
                "ok": bool(status and 200 <= status < 300),
                "status": status,
                "upstream": Config.upstream(name),
                "payload": payload,
            }
        self._json(200, {"ok": all(item["ok"] for item in result.values()), **result})

    # ---------------------------------------------------------------- 方法
    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, b"", "text/plain")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/llm/config":
            self._models()
        elif path == "/api/agg/health":
            if not all(SYNC.get(m) for m in llm_profiles.ROLES):
                model_config()
            self._agg_health()
        elif path in {"/api/full-replay", "/api/full-replay/index"}:
            self._full_replay(path, urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
        elif path == "/api/start-from-run":
            self._start_from_run(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
        elif path == "/api/tacc/evidence":
            self._tacc_evidence(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
        elif path.startswith("/api/"):
            self._proxy("GET")
        else:
            self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        if urllib.parse.urlsplit(self.path).path in ("/api/llm/config", "/api/llm/test", "/api/llm/models"):
            self._models()
        else:
            self._proxy("POST")

    def do_PUT(self):
        if urllib.parse.urlsplit(self.path).path == "/api/llm/config":
            self._models()
        else:
            self._error(404, "NOT_FOUND", "未知接口")

    def _models(self):
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            self._error(403, "ORIGIN_DENIED", "请通过本机工作台管理模型")
            return
        try:
            if self.command in ("GET", "HEAD"):
                result = model_config()
            else:
                payload = _read_json(self._body())
                if not isinstance(payload, dict):
                    raise ValueError("需要 JSON 对象")
                route = self.path.split("?")[0]
                if route == "/api/llm/config" and "backend" in payload:
                    if set(payload) != {"backend"} or payload["backend"] not in ("api", "cli"):
                        raise ValueError("切换只接受 backend=api 或 cli")
                    status, result = _http_json("POST", Config.orchestrator + route, payload, headers=self.headers)
                    if not status:
                        self._error(502, "UPSTREAM_UNAVAILABLE", "编排器不可用")
                    else:
                        self._json(status, result)
                    return
                if route.endswith("/test"):
                    result = probe(payload)
                elif route.endswith("/models"):
                    result = list_remote_models(payload)
                else:
                    result = model_config(payload)
            self._json(200, result)
        except (ValueError, OSError) as exc:
            self._error(400, "INVALID_CONFIG", str(exc))

    def do_PATCH(self) -> None:  # noqa: N802
        self._proxy("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy("DELETE")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IdeaFlow 可视化工作台（聚合代理）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--orchestrator", default=Config.orchestrator)
    parser.add_argument("--requirements", default=Config.requirements)
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)

    Config.orchestrator = args.orchestrator.rstrip("/")
    Config.requirements = args.requirements.rstrip("/")
    Config.timeout = args.timeout

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    model_config()
    print(f"工作台：http://{args.host}:{args.port}/")
    print(f"  编排器   → {Config.orchestrator}")
    print(f"  需求模块 → {Config.requirements}")
    print("  健康聚合 /api/agg/health")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
