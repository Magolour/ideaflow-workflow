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

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"

# 路径前缀 → 上游名。顺序敏感：长的放前面。
ROUTES: tuple[tuple[str, str], ...] = (
    ("/api/spec/", "requirements"),
    ("/api/job", "requirements"),
    ("/api/case", "requirements"),
    ("/api/generate", "requirements"),
    ("/api/clarify", "requirements"),
    ("/api/download", "requirements"),
    ("/api/llm", "requirements"),
    ("/api/runs", "requirements"),
    ("/api/run", "requirements"),
    ("/api/progress", "orchestrator"),
    ("/api/start", "orchestrator"),
    ("/api/reset", "orchestrator"),
    ("/api/import", "orchestrator"),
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


def _http_json(method: str, url: str, payload: dict | None = None,
               timeout: float = 3.0) -> tuple[int, dict | None]:
    """给 /api/agg/health 用的小工具，不参与代理主链路。"""
    data = None
    headers = {"Accept": "application/json"}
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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "IdeaFlowViz/1.0"

    # ---------------------------------------------------------------- 工具
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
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
        if not str(target).startswith(str(WEB.resolve())) or not target.is_file():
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

    def _proxy(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        upstream = self._route(parsed.path)
        if upstream is None:
            self._error(404, "NOT_FOUND", f"没有为 {parsed.path} 配置上游")
            return
        body = self._body() if method in ("POST", "PATCH", "PUT", "DELETE") else b""
        url = Config.upstream(upstream).rstrip("/") + self.path
        headers = {"Accept": "application/json"}
        if body:
            headers["Content-Type"] = (self.headers.get("Content-Type")
                                       or "application/json; charset=utf-8")
        request = urllib.request.Request(url, data=body or None, headers=headers,
                                         method=method)
        timeout = 180.0 if parsed.path == "/api/start" else Config.timeout
        try:
            with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
                raw = response.read()
                content_type = (response.headers.get("Content-Type")
                                or "application/json; charset=utf-8")
                self._send(response.status, raw, content_type)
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
        body = json.dumps(spec, ensure_ascii=False).encode("utf-8")
        codegen = ((query.get("codegen") or ["on"])[0] or "on").strip().lower()
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if codegen in ("0", "off", "false", "no"):
            headers["X-IdeFlow-Codegen"] = "off"
            headers["X-IdeFlow-Deps"] = "off"  # 离线模式整轮不调模型
        request = urllib.request.Request(
            Config.upstream("orchestrator") + "/api/start", data=body, method="POST",
            headers=headers)
        try:
            with _NO_PROXY_OPENER.open(request, timeout=180.0) as response:
                self._send(response.status, response.read(),
                           response.headers.get("Content-Type") or "application/json")
        except urllib.error.HTTPError as error:
            self._send(error.code, error.read() or b"", "application/json")
        except (urllib.error.URLError, socket.timeout, ConnectionError) as error:
            self._error(502, "UPSTREAM_UNAVAILABLE", "编排器不可用",
                        reason=str(getattr(error, "reason", error)))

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
        if path == "/api/agg/health":
            self._agg_health()
        elif path == "/api/start-from-run":
            self._start_from_run(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
        elif path.startswith("/api/"):
            self._proxy("GET")
        else:
            self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        self._proxy("POST")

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
