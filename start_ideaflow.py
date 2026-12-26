"""IdeaFlow 统一一键启动入口：同时拉起需求模块、编排器与统一工作台，并自动打开浏览器。

特性：
  1. 自动读取 modules/orchestrator/python/.env，把 AI_API_KEY / AI_BASE_URL / AI_MODEL 等
     同时注入「需求模块 (8011)」与「编排器 (8012)」，网页端无需重复填写 API Key；
  2. 自动检测并使用仓库内 .venv 虚拟环境；
  3. 等待 /api/agg/health 两个上游均就绪后，自动打开浏览器工作台；
  4. 按 Ctrl+C 一键清理全部三个子进程。

用法：
  python start_ideaflow.py                 # 默认真实模型就绪模式（8011 / 8012 / 8080）
  python start_ideaflow.py --mock          # 离线秒跑模式（编排器不调模型）
  python start_ideaflow.py --no-browser    # 不自动弹出浏览器
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / "modules" / "orchestrator" / "python" / ".env"
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _child_hidden_kwargs() -> dict:
    """无控制台启动时隐藏子服务，避免三个服务各自弹出可见终端；终端内启动保持日志可见。"""
    if os.name != "nt":
        return {}
    try:
        import ctypes
        if ctypes.windll.kernel32.GetConsoleWindow():
            return {}
    except (AttributeError, OSError):
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "startupinfo": info}


def _find_python() -> Path:
    candidates = [
        ROOT / ".venv" / "Scripts" / "python.exe",
        ROOT / ".venv" / "bin" / "python",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return Path(sys.executable)


def _apply_windows_system_proxy(env: dict[str, str]) -> None:
    """Windows 开启系统代理但终端未配环境变量时，桥接 HTTP(S)_PROXY 并排除本地回环。"""
    if os.name != "nt":
        return
    if env.get("HTTP_PROXY") or env.get("HTTPS_PROXY") or env.get("http_proxy") or env.get("https_proxy"):
        env.setdefault("NO_PROXY", "127.0.0.1,localhost")
        return
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return
    if not enabled or not isinstance(server, str) or not server.strip():
        return
    proxy = server.strip()
    if "=" in proxy:
        parts = dict(item.split("=", 1) for item in proxy.split(";") if "=" in item)
        proxy = (parts.get("https") or parts.get("http") or "").strip()
    if not proxy:
        return
    if "://" not in proxy:
        proxy = "http://" + proxy
    env["HTTP_PROXY"] = proxy
    env["HTTPS_PROXY"] = proxy
    env.setdefault("NO_PROXY", "127.0.0.1,localhost")


def _load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _wait_health(workbench_port: int, timeout: float = 20.0) -> dict | None:
    url = f"http://127.0.0.1:{workbench_port}/api/agg/health"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with NO_PROXY.open(url, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    return data
        except Exception:
            pass
        time.sleep(0.4)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="IdeaFlow 一键启动三进程工作台")
    parser.add_argument("--req-port", type=int, default=8011, help="需求模块端口（默认 8011）")
    parser.add_argument("--orch-port", type=int, default=8012, help="编排器端口（默认 8012）")
    parser.add_argument("--port", type=int, default=8080, help="统一工作台端口（默认 8080）")
    parser.add_argument("--out", default="output", help="编排器工程根目录（默认 output，工程保存在 projects 子目录）")
    parser.add_argument("--req-out", help="需求运行目录，默认使用需求模块下的 runs")
    parser.add_argument("--cli-config", type=Path, help="需求与编排共享的本地角色 CLI 配置 JSON")
    parser.add_argument("--orch-backend", choices=("api", "cli"), help="编排模型后端，默认 api")
    parser.add_argument("--mock", action="store_true", help="编排器启用 --mock（完全不调模型）")
    parser.add_argument("--answer-timeout", type=float, default=0.0,
                        help="讨论等待人工答复的秒数，0 表示不超时")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    for label, port in (("需求模块", args.req_port), ("编排器", args.orch_port), ("统一工作台", args.port)):
        if _port_in_use(port):
            print(f"[错误] 端口 {port}（{label}）已被占用。请先关闭旧进程，或通过参数指定其他端口。")
            return 1

    py = _find_python()
    dotenv = _load_dotenv(ENV_FILE)
    env = os.environ.copy()
    for key, val in dotenv.items():
        env.setdefault(key, val)
    _apply_windows_system_proxy(env)
    if args.cli_config:
        config_path = args.cli_config.resolve()
        if not config_path.is_file():
            parser.error("找不到 --cli-config 指定的文件")
        env["IDEAFLOW_CLI_CONFIG"] = str(config_path)
    elif not env.get("IDEAFLOW_CLI_CONFIG"):
        # 一键启动优先使用本地配置；不把 example 当默认，避免误用未安装的 CLI。
        for candidate in (
            ROOT / "output" / "cli-config.local.json",
            ROOT / "cli-config.local.json",
            ROOT / "modules" / "requirements" / "cli-config.local.json",
        ):
            if candidate.is_file():
                env["IDEAFLOW_CLI_CONFIG"] = str(candidate.resolve())
                print(f"CLI 配置: 自动使用 {candidate}")
                break

    if env.get("IDEAFLOW_CLI_CONFIG"):
        env["IDEAFLOW_CLI_CONFIG"] = str(Path(env["IDEAFLOW_CLI_CONFIG"]).resolve())
    backend = args.orch_backend or env.get("IDEAFLOW_ORCH_BACKEND") or "api"
    if backend == "cli" and not args.mock and not env.get("IDEAFLOW_CLI_CONFIG"):
        parser.error("CLI 编排需要 --cli-config 或 IDEAFLOW_CLI_CONFIG")

    # 把虚拟环境 Scripts/bin 放到 PATH 最前，确保编排器内子命令调用同一 Python
    venv_bin = py.parent
    env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"

    has_key = bool(env.get("AI_API_KEY") or env.get("DASHSCOPE_API_KEY"))
    print("=" * 64)
    print(f"IdeaFlow 统一启动器 | Python: {py}")
    print("编排后端:", "mock" if args.mock else backend)
    if has_key:
        print(f"模型配置: 已加载（{env.get('AI_MODEL', '未指定')} @ {env.get('AI_BASE_URL', '默认')}）")
    else:
        print("模型配置: 未检测到 AI_API_KEY（可用本地 CLI，或在网页配置 API）")
    print("=" * 64)

    out_dir = (ROOT / args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    orch_env = env.copy()
    orch_env["IDEAFLOW_REQ_URL"] = f"http://127.0.0.1:{args.req_port}"
    orch_env.setdefault("IDE_FLOW_LLM", "0")  # 规格解析默认不调模型，加快进计划速度

    req_cmd = [
        str(py), "-B", "-m", "ideaflow.server",
        "--port", str(args.req_port),
        "--out", str(Path(args.req_out).resolve()) if args.req_out else "runs",
    ]
    if args.answer_timeout > 0:
        req_cmd.extend(["--answer-timeout", str(args.answer_timeout)])
    orch_cmd = [
        str(py), "-B", str(ROOT / "modules" / "orchestrator" / "python" / "agent.py"),
        "serve", "--port", str(args.orch_port),
        "--out", str(out_dir), "--auto-exec", "--backend", backend,
    ]
    if args.mock:
        orch_cmd.append("--mock")
    viz_cmd = [
        str(py), "-B", str(ROOT / "modules" / "visualization" / "server.py"),
        "--port", str(args.port),
        "--orchestrator", f"http://127.0.0.1:{args.orch_port}",
        "--requirements", f"http://127.0.0.1:{args.req_port}",
    ]

    procs: list[tuple[str, subprocess.Popen]] = []
    hidden = _child_hidden_kwargs()
    try:
        procs.append(("需求模块", subprocess.Popen(req_cmd, cwd=ROOT / "modules" / "requirements", env=env, **hidden)))
        procs.append(("编排器", subprocess.Popen(orch_cmd, cwd=ROOT, env=orch_env, **hidden)))
        procs.append(("统一工作台", subprocess.Popen(viz_cmd, cwd=ROOT, env=env, **hidden)))

        print(f"正在等待服务就绪（{args.req_port} / {args.orch_port} / {args.port}）...")
        health = _wait_health(args.port, timeout=20.0)
        if not health:
            print("[错误] 服务启动超时，请检查上方子进程报错信息。")
            return 1

        req_payload = (health.get("requirements") or {}).get("payload") or {}
        llm_ready = "已就绪（" + (req_payload.get("llm_model") or "默认模型") + "）" if req_payload.get("llm_configured") else "未配置 Key"
        url = f"http://127.0.0.1:{args.port}/"
        print(f"[就绪] 工作台地址: {url}（服务端模型: {llm_ready}）")
        print("按 Ctrl+C 可一键停止全部三个服务。")
        if not args.no_browser:
            webbrowser.open(url)

        while True:
            for name, proc in procs:
                code = proc.poll()
                if code is not None:
                    print(f"[警告] {name} 进程已退出（exit={code}），正在停止其余服务...")
                    return code
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n收到停止信号，正在关闭全部服务...")
        return 0
    finally:
        for name, proc in reversed(procs):
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.time() + 5.0
        for _, proc in procs:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=max(0.1, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    proc.kill()
        print("全部服务已关闭。")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    raise SystemExit(main())
