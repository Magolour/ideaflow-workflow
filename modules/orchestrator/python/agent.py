"""单 Agent HTTP 编排服务：外部上传任务 JSON 后建图，事件驱动增量迭代。

启动：
    py -3 python/agent.py serve --host 127.0.0.1 --port 8000 --out output/chat_miniapp

服务启动时不读取任务文件；POST /api/start 接收外部 JSON。
工程上传原文保存为 inputs/uploaded_tasks.json；GET /api/progress 查询状态，带 since 查询事件。
"""

import argparse
from copy import deepcopy
from contextlib import contextmanager, nullcontext
from uuid import uuid4
import hashlib
import io
import zipfile
import itertools
import json
import locale
import os
import platform
import queue as queuelib
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit, parse_qs, unquote

import change_control
import feedback_planner
import delivery_packet
import execution_contract as execution
import execution_loop
import agentic_executor
import assembly
import file_scope
import review_gate
import project_review
from process_capture import run_command as _capture_process
from model_failure import (MAX_RETRY_ATTEMPTS, ProviderUnavailable, backoff,
                           format_bad_json_error, mark_disable_thinking,
                           parse_chat_json_response, permanent, retryable,
                           should_disable_thinking, supports_temperature)
import workbench_tacc
from project_manager import ProjectConflict, ProjectManager
from project_store import atomic_write
from checkpoint_store import CheckpointStore
from iteration_store import IterationStore
from cli_provider import CLIError, backend_name, json_provider
from codegen import CodegenError, generate as generate_code, generatable as codegen_generatable
from codegen import target_path as codegen_target_path
from agentic_executor import match_module
from entry import (RequirementsUnavailable, normalize_tasks, parse_start,
                   reviewed_replacement, validate_imported_spec)
from manifest_probe import probe_manifest
from plan_adapter import (configure_models, default_test_command, plan_from_spec,
                          plan_from_spec_llm, resolve_connection, role_config)
from plan_review import review_plan
import scaffold_contract
from scaffold_check import (check_scaffold, load_contract, test_fingerprint,
                            test_mutations)
from spec_gate import SpecGateError, validate_spec_upgrade_continuity
import coordinator
import repair_commit
import t_acc_pipeline
from t_acc_pipeline import MAX_T_ACC_REPAIR_ROUNDS, approve_upgrade, control_root, ensure_baseline, run_t_acc
from win_process import hidden_process_kwargs

PYTHON_DIR = Path(__file__).resolve().parent
ROOT = PYTHON_DIR.parent
UPLOAD_PATH = ROOT / "json" / "uploaded_tasks.json"
WEB_PAGE = ROOT / "web" / "index.html"
DEFAULT_BASE_URL = "https://ws-381dxklyh659xv9g.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash-1017"
_REPO_ROOT = ROOT.parents[1]
_SAVE_SCAN_SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__",
                   ".pytest_cache", ".mypy_cache", "archive"}


def _under_repo_output(path: str | Path | None) -> bool:
    if path is None:
        return False
    try:
        return Path(path).resolve().is_relative_to((_REPO_ROOT / "output").resolve())
    except (OSError, ValueError):
        return False


def _local_save_roots(active_out: str | Path | None = None, *, include_local: bool = False) -> list[Path]:
    roots: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            resolved = Path(path).resolve()
        except OSError:
            return
        if resolved in seen or resolved.is_symlink() or not resolved.is_dir():
            return
        seen.add(resolved)
        roots.append(resolved)

    if active_out is not None:
        add(Path(active_out) / "saves")
    if include_local:
        output = _REPO_ROOT / "output"
        if output.is_dir():
            for dirpath, dirnames, _filenames in os.walk(output):
                current = Path(dirpath)
                try:
                    depth = len(current.relative_to(output).parts)
                except ValueError:
                    continue
                if depth > 7:
                    dirnames[:] = []
                    continue
                dirnames[:] = [name for name in dirnames
                               if not name.startswith(".") and name not in _SAVE_SCAN_SKIP]
                if current.name == "saves" and not current.is_symlink():
                    add(current)
                    dirnames[:] = []
    return roots


def _collect_local_saves(active_out: str | Path | None = None, *,
                         include_local: bool | None = None) -> list[dict]:
    if include_local is None:
        include_local = _under_repo_output(active_out) if active_out is not None else False
    roots = _local_save_roots(active_out, include_local=include_local)
    by_id: dict[str, dict] = {}
    for root in roots:
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for path in children:
            if path.name.startswith(".") or path.is_symlink() or not path.is_dir():
                continue
            try:
                meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            save_id = str(meta.get("save_id") or path.name)
            if save_id in by_id:
                continue
            item = dict(meta)
            item["save_id"] = save_id
            by_id[save_id] = item
    return sorted(by_id.values(),
                  key=lambda row: (str(row.get("saved_at") or ""), str(row.get("save_id") or "")),
                  reverse=True)
EDGE_TYPES = {"force", "data", "resource"}
BLOCKING_EDGE_TYPES = {"force", "data"}  # resource 只表示共享资源，不参与调度阻塞
GRAPH_EDIT_OPS = {"add_edge", "del_edge", "set_edge_type"}
# 任务一旦离开 pending/ready，就不再允许改它的依赖边
GRAPH_EDIT_LOCKED_STATES = {"running", "review", "done", "failed", "blocked", "skipped"}

# 执行证据与终态：产物目录、回放快照目录、总结文件
ARTIFACTS_DIR = "artifacts"
REPLAY_DIR = "replay"
SUMMARY_FILE = "summary.json"
EXEC_TIMEOUT = float(os.getenv("EXEC_TIMEOUT", "120"))
EXEC_IGNORED_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache",
                     "artifacts", "replay", "requirements", "attempts", "changes", "change-packets", "reviews"}
EXEC_IGNORED_FILES = {"runtime_state.json", "events.jsonl", "event_stream_example.json",
                      "decisions.jsonl", "delivery.json", "summary.json",
                      "plan.json", "plan.md", "task_flow.png", "uploaded.json"}
TERMINAL_INSTANCE_STATUSES = {"completed", "blocked", "aborted"}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _file_hash(path: Path) -> str:
    """文件内容哈希；用于代码执行的 content_hash。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _environment() -> str:
    return (f"python {platform.python_version()} / {platform.system()} "
            f"{platform.release()}")


def _model_issue_severity(row) -> str:
    """模型建议定级：明确 high/blocking/critical 才升级为阻断，其余按 minor。"""
    if isinstance(row, dict):
        for key in ("severity", "risk", "risk_level", "level", "priority"):
            value = row.get(key)
            if isinstance(value, str) and value.strip().lower() in {
                    "blocking", "high", "critical", "high_risk", "阻断", "高"}:
                return "blocking"
        for key in ("blocking", "blocking_risk", "is_blocking"):
            if row.get(key) is True:
                return "blocking"
    return "minor"


def _decode_output(data: bytes | str | None) -> str:
    if not isinstance(data, bytes):
        return data or ""
    encodings = ["utf-8", locale.getpreferredencoding(False), "mbcs", "gbk"]
    for encoding in dict.fromkeys(encodings):
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def _run_command_capture(command, *, env, cwd, timeout):
    """运行命令并带超时；超时时结束整棵进程树，避免子进程继续写文件或占用管道。"""
    return _capture_process(command, env=env, cwd=cwd, timeout=timeout)


def _task_command(task: dict) -> str | None:
    """从验收项读取执行命令的过渡约定：`cmd: ...`（也接受 command:）。"""
    for item in task.get("acceptance_items") or []:
        match = re.match(r"^\s*(?:cmd|command)\s*:\s*(.+?)\s*$", str(item), re.I)
        if match:
            return _normalise_command(match.group(1))
    return None


def _codegen_enabled() -> bool:
    """T-19 编码执行器开关：显式设置优先，未设置时有模型 key 才启用。"""
    flag = os.getenv("IDE_FLOW_CODEGEN")
    if flag is not None:
        return flag.strip().lower() not in {"0", "false", "off", "no"}
    return bool(role_config("codegen") or os.getenv("AI_API_KEY") or os.getenv("DASHSCOPE_API_KEY"))


def _codegen_applicable(task: dict, *, mock: bool = False,
                        manual_failure: bool = False, codegen: bool = True) -> bool:
    """只有写了命令才执行；没命令的 code 任务走生成，其余仍记人工证据。

    落点定不下来（多个 .py、非 Python 产物）时不生成，退回人工证据，
    避免"生成不了"被当成"任务失败"卡住整条链。
    """
    if manual_failure or mock or not codegen:
        return False
    if str(task.get("kind") or "") != "code":
        return False
    if _task_command(task):
        return False
    if not codegen_generatable(task):
        return False
    return _codegen_enabled()


def _normalise_command(command: str) -> str:
    """把裸 python 解析到当前解释器，避免 PATH 上的旧解释器（如 Windows 的 Python 2.7）。"""
    match = re.match(r"^\s*(python|python3|py)(?=\s|$)", command)
    if not match:
        return command
    if os.name != "nt" and shutil.which(match.group(1)) is not None:
        return command
    return f'"{sys.executable}"' + command[match.end():]


def _snapshot_files(root: Path) -> dict[str, str]:
    """记录工作目录内普通文件的路径与大小，用于检测越界写入。"""
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part in EXEC_IGNORED_DIRS or part in {"saves", "archive"} for part in relative.parts):
            continue
        if relative.name in EXEC_IGNORED_FILES:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if not path.resolve().is_relative_to(root.resolve()):
            files[relative.as_posix()] = 'LINKED_PATH'
        else:
            files[relative.as_posix()] = _file_hash(path)
    return files


def _path_allowed(relative: str, write_paths: list[str]) -> bool:
    return file_scope.allows(relative, write_paths)


class GraphEditError(Exception):
    """图编辑失败的统一错误：error / message / details 三件套。"""

    def __init__(self, code: str, message: str, details: dict | None = None,
                 status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status


class ReplayError(Exception):
    """回放序号越界；由 HTTP 层转成 400。"""

    code = "SEQ_OUT_OF_RANGE"

    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class SummaryError(Exception):
    """终态总结尚不可用；由 HTTP 层转成 409。"""

    code = "NOT_TERMINAL"

    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


def find_cycle(task_ids: set[str], edges: list[dict]) -> list[str] | None:
    """在阻塞边上找一条环，返回环上的任务序列；无环返回 None。"""
    graph: dict[str, list[str]] = {task_id: [] for task_id in task_ids}
    for edge in edges:
        if edge.get("type") not in BLOCKING_EDGE_TYPES:
            continue
        if edge.get("from") in graph and edge.get("to") in graph:
            graph[edge["from"]].append(edge["to"])

    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for child in graph[node]:
            if state.get(child) == 1:
                return stack[stack.index(child):] + [child]
            if state.get(child, 0) == 0:
                found = visit(child)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for task_id in sorted(graph):
        if state.get(task_id, 0) == 0:
            found = visit(task_id)
            if found:
                return found
    return None


def load_env() -> None:
    env_file = PYTHON_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        if key.strip() and value.strip():
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------- AI 分析 ----------

SYSTEM_PROMPT = (
    "你是任务依赖分析器。根据给定任务清单，分析任务之间的依赖关系，只输出 JSON 对象，不要解释。"
    "依赖只有三类：force（强制前置）、data（数据依赖）、resource（资源共享，不阻塞）。"
    "规则：只允许引用清单中存在的任务编号；禁止自依赖；禁止任何环。"
    "只保留直接前置依赖：若 A 已依赖 B、B 已依赖 C，不要再给出 A 依赖 C 的传递边。"
    "依赖要精简，只保留真正卡住后续任务的边，总边数不超过任务数的 1.5 倍。"
    '输出格式：{"edges":[{"from":"T1","to":"T2","type":"force","reason":"简短理由"}],"summary":"一句话分析结论"}'
)


def _model_candidates() -> list[str]:
    models = [item.strip() for item in os.getenv("AI_MODELS", "").split(",") if item.strip()]
    primary = os.getenv("AI_MODEL", DEFAULT_MODEL).strip()
    if primary and primary not in models:
        models.insert(0, primary)
    return models or [DEFAULT_MODEL]


def chat_json(system: str, user: str, config=None) -> dict:
    config = config or resolve_connection("deps", DEFAULT_BASE_URL, _model_candidates())
    api_key = config["api_key"]
    if not api_key:
        raise SystemExit("未找到 AI_API_KEY，请写入 .env 或使用 --mock")
    base_url = config["base_url"]
    errors: list[str] = []
    for model in config["candidates"]:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
        }
        if supports_temperature(model):
            payload["temperature"] = 0.2
        payload.update(config.get("extra_body", {}))
        if should_disable_thinking(base_url, model, payload):
            payload["reasoning_effort"] = "none"
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
        )
        data = None
        for attempt in range(MAX_RETRY_ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(request, timeout=config["timeout"]) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace").replace(api_key, "••••")[:300]
                if exc.code in {401, 402, 403}:
                    # 认证/配额错误不重试，直接上抛为不可恢复
                    raise ProviderUnavailable('authentication' if exc.code != 402 else 'quota',
                                              f'模型接口 HTTP {exc.code}：{detail}') from None
                if exc.code in {404, 408, 409, 429} or exc.code >= 500:
                    errors.append(f"{model} HTTP {exc.code}: {detail}")
                    if exc.code in {404} or not retryable(exc) or attempt >= MAX_RETRY_ATTEMPTS:
                        break
                    time.sleep(backoff(attempt))
                    continue
                raise SystemExit(f"模型接口 HTTP {exc.code}：{detail}")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                errors.append(f"{model} 不可达: {exc}")
                if not retryable(exc) or attempt >= MAX_RETRY_ATTEMPTS:
                    break
                time.sleep(backoff(attempt))
                continue
        if data is None:
            continue

        parsed, meta = parse_chat_json_response(data)
        if parsed is not None:
            return parsed
        if meta.get("thinking_truncated") and payload.get("reasoning_effort") != "none":
            retry_payload = {**payload, "reasoning_effort": "none"}
            retry_request = urllib.request.Request(
                f"{base_url}/chat/completions",
                data=json.dumps(retry_payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {api_key}"},
            )
            try:
                with urllib.request.urlopen(retry_request, timeout=config["timeout"]) as response:
                    retry_data = json.loads(response.read().decode("utf-8"))
                parsed, retry_meta = parse_chat_json_response(retry_data)
                if parsed is not None:
                    mark_disable_thinking(base_url, model)
                    return parsed
                meta = retry_meta
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
                pass
        raise ValueError(format_bad_json_error(meta))
    raise SystemExit("所有模型均不可用：" + "；".join(errors))


def validate_edges(raw_edges, task_ids: set[str]) -> list[dict]:
    edges, seen = [], set()
    for item in raw_edges or []:
        source, target = str(item.get("from", "")).strip(), str(item.get("to", "")).strip()
        edge_type = str(item.get("type", "force")).strip()
        if source not in task_ids or target not in task_ids:
            raise ValueError(f"依赖边端点不存在：{source} -> {target}")
        if source == target:
            raise ValueError(f"任务不能依赖自身：{source}")
        if edge_type not in EDGE_TYPES:
            raise ValueError(f"依赖类型非法：{edge_type}")
        key = (source, target, edge_type)
        if key in seen:
            continue
        seen.add(key)
        edges.append({"from": source, "to": target, "type": edge_type,
                      "reason": str(item.get("reason") or "")})
    return edges


def topo_layers(task_ids: list[str], edges: list[dict]) -> tuple[list[list[str]], list[str]]:
    """确定性 Kahn 分层；有环直接报错，不自动拆环。"""
    indegree = {task_id: 0 for task_id in task_ids}
    children = {task_id: [] for task_id in task_ids}
    for edge in edges:
        if edge.get("type") not in BLOCKING_EDGE_TYPES:
            continue
        indegree[edge["to"]] += 1
        children[edge["from"]].append(edge["to"])

    layers, remaining = [], set(task_ids)
    while remaining:
        layer = sorted(task_id for task_id in remaining if indegree[task_id] == 0)
        if not layer:
            raise ValueError(f"检测到循环依赖，涉及任务：{sorted(remaining)}")
        layers.append(layer)
        for task_id in layer:
            remaining.discard(task_id)
            for child in children[task_id]:
                indegree[child] -= 1
    return layers, [task_id for layer in layers for task_id in layer]


def planned_edges(tasks: list[dict]) -> list[dict]:
    """计划自带 depends_on 时直接转成 force 边，不再调用模型。"""
    task_ids = {task["task_id"] for task in tasks}
    edges, seen = [], set()
    for task in tasks:
        for source in task.get("depends_on") or []:
            source = str(source).strip()
            if source not in task_ids:
                raise ValueError(f"计划依赖引用了不存在的任务：{source} -> {task['task_id']}")
            key = (source, task["task_id"])
            if key in seen:
                continue
            seen.add(key)
            edges.append({"from": source, "to": task["task_id"],
                          "type": "force", "reason": "计划自带依赖"})
    return edges


def model_dependency_edges(tasks: list[dict], existing: list[dict], provider=None) -> tuple[list[dict], str]:
    """让模型补充缺失的跨模块依赖；只返回候选边，校验交给调用方。"""
    task_ids = [task["task_id"] for task in tasks]
    present = {(edge["from"], edge["to"]) for edge in existing}
    payload = [{"task_id": task["task_id"], "name": task["name"],
                "kind": task.get("kind"), "deliverable": task.get("deliverable")}
               for task in tasks]
    user = json.dumps({"tasks": payload,
                       "existing_edges": [{"from": f, "to": t} for f, t in sorted(present)]},
                      ensure_ascii=False)
    data = (provider(DEP_ANALYZE_PROMPT, user, request_id="deps") if provider
            else chat_json(DEP_ANALYZE_PROMPT, user))
    if provider and (not isinstance(data.get("edges"), list)
                     or not all(isinstance(row, dict) for row in data["edges"])):
        raise CLIError("CLI_INVALID_DAG", "spec_parse", "缺少有效的 edges 数组")
    proposed = []
    for row in data.get("edges") or []:
        source = str(row.get("from") or "").strip()
        target = str(row.get("to") or "").strip()
        if source not in task_ids or target not in task_ids or source == target:
            continue
        if (source, target) in present:
            continue
        proposed.append({"from": source, "to": target, "type": "force",
                         "reason": str(row.get("reason") or "")[:80]})
    if proposed:
        topo_layers(task_ids, list(existing) + proposed)  # 有环会抛 ValueError
    return proposed, str(data.get("summary") or "")


def analyze(tasks: list[dict], mock: bool, use_model: bool = True, provider=None) -> tuple[list[dict], str]:
    if len(tasks) <= 1:
        edges = planned_edges(tasks)
        topo_layers([task["task_id"] for task in tasks], edges)
        return edges, "单任务清单，无需跨任务依赖分析"
    if any(task.get("depends_on") for task in tasks):
        edges = planned_edges(tasks)
        task_ids = [task["task_id"] for task in tasks]
        topo_layers(task_ids, edges)
        if (not use_model or mock
                or os.getenv("IDE_FLOW_DEPS", "1").strip().lower() in {"0", "false", "off", "no"}):
            return edges, "采用计划自带依赖（未调用模型）"
        try:
            extra, summary = model_dependency_edges(tasks, edges, provider)
        except (SystemExit, ValueError, KeyError, TypeError) as exc:
            if provider:
                raise CLIError("CLI_INVALID_DAG", "spec_parse", str(exc)) from None
            print(f"  模型依赖分析跳过：{exc}")
            return edges, "采用计划自带依赖（模型依赖分析不可用）"
        if not extra:
            return edges, "采用计划自带依赖（模型未补充跨模块依赖）"
        return edges + extra, f"计划自带依赖 + 模型补充 {len(extra)} 条跨模块依赖"
    if not use_model:
        return planned_edges(tasks), "采用计划自带依赖（未调用模型）"
    if mock:
        edges = [{"from": tasks[i]["task_id"], "to": tasks[i + 1]["task_id"],
                  "type": "force", "reason": "mock 模式按清单顺序串行"}
                 for i in range(len(tasks) - 1)]
        return edges, "mock 模式：按清单顺序串行（未调用模型）"

    task_ids = {task["task_id"] for task in tasks}
    user = json.dumps({"tasks": tasks}, ensure_ascii=False)
    last_error = None
    for attempt in range(1, 3):
        try:
            data = (provider(SYSTEM_PROMPT, user, request_id="deps") if provider
                    else chat_json(SYSTEM_PROMPT, user))
            edges = validate_edges(data.get("edges"), task_ids)
            topo_layers([task["task_id"] for task in tasks], edges)
            return edges, str(data.get("summary") or "").strip()
        except (ValueError, KeyError, TypeError) as exc:
            last_error = exc
            print(f"  第 {attempt} 次校验未通过：{exc}")
    if provider:
        raise CLIError("CLI_INVALID_DAG", "spec_parse", str(last_error))
    raise SystemExit(f"模型输出连续 2 次未通过校验，转人工：{last_error}")


# ---------- 可视化 ----------

DEP_ANALYZE_PROMPT = """你是研发计划的依赖审查者。给定任务清单和已有依赖边，请只补充“模块之间”的前置依赖（例如持久化应先于依赖它的功能），不要重复已有边，不要自环，不要制造环。最多给 6 条，宁缺毋滥。只输出 JSON：{"edges":[{"from":"T1","to":"T2","reason":"一句话依据"}],"summary":"整体判断"}。"""


def draw_graph(tasks, edges, layers, out_path: Path, summary: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.patches import FancyArrowPatch

    for font_name in ("Microsoft YaHei", "SimHei", "Noto Sans CJK SC"):
        try:
            font_manager.findfont(font_name, fallback_to_default=False)
            plt.rcParams["font.sans-serif"] = [font_name]
            break
        except Exception:
            continue
    plt.rcParams["axes.unicode_minus"] = False

    nodes = {task["task_id"]: task for task in tasks}
    positions, max_rows = {}, max(len(layer) for layer in layers)
    for index, layer in enumerate(layers):
        for row, task_id in enumerate(layer):
            offset = (max_rows - len(layer)) / 2
            positions[task_id] = (index, -(row + offset))

    width = max(8, 2.3 * len(layers) + 3)
    height = max(5, 1.15 * max_rows + 2.6)
    figure, axes = plt.subplots(figsize=(width, height))
    axes.set_xlim(-0.8, len(layers) - 0.2)
    axes.set_ylim(-max_rows - 0.6, 0.9)
    axes.axis("off")

    colors = {"ai": "#4C78A8", "human": "#E45756", "ai+human": "#F58518"}
    for edge in edges:
        start, end = positions[edge["from"]], positions[edge["to"]]
        axes.add_patch(FancyArrowPatch(
            start, end, arrowstyle="-|>", mutation_scale=12,
            color="#9AA0A6" if edge["type"] != "data" else "#7B61FF",
            linewidth=1.2, linestyle="--" if edge["type"] == "data" else "-",
            shrinkA=22, shrinkB=22, connectionstyle="arc3,rad=0.08"))

    for task_id, (x, y) in positions.items():
        task = nodes[task_id]
        color = colors.get(task["suggested_role"], "#4C78A8")
        label = task_id
        axes.text(x, y + 0.06, label, ha="center", va="center", fontsize=10,
                  fontweight="bold", color="white",
                  bbox=dict(boxstyle="round,pad=0.55", facecolor=color,
                            edgecolor="white", linewidth=1.2), zorder=3)
        axes.text(x, y - 0.30, task["name"][:10], ha="center", va="center",
                  fontsize=7.5, color="#333333", zorder=3)

    for index in range(len(layers)):
        axes.text(index, 0.62, f"第 {index + 1} 层", ha="center", fontsize=9, color="#777777")

    axes.set_title(
        f"任务依赖图 · {len(tasks)} 个任务 / {len(layers)} 个并行组 / {len(edges)} 条依赖",
        fontsize=13, fontweight="bold", pad=16)
    if summary:
        figure.text(0.5, 0.02, f"AI 分析：{summary[:80]}", ha="center", fontsize=9, color="#555555")
    figure.tight_layout()
    figure.savefig(out_path, dpi=160, bbox_inches="tight", facecolor="white")
    plt.close(figure)


# ---------- 实时编排运行时（serve 模式） ----------

PRIORITIES = {"high": 0, "medium": 1, "low": 2}
TERMINAL = {"done", "skipped"}
MAX_RETRY = 2
LEVEL1_HEAL_ROUNDS = 3
MAX_FINAL_REVIEW_REPAIR_ROUNDS = 2

IMPACT_PROMPT = (
    "你是变更影响分析器。根据变更描述、现有任务与依赖边，找出受影响任务，必要时补新增任务和依赖，只输出 JSON。"
    '输出格式：{"impacted_task_ids":["T2"],"new_tasks":[{"task_id":"T13","name":"",'
    '"deliverable":"","acceptance_items":[""],"suggested_role":"ai|human|ai+human",'
    '"priority":"high|medium|low","estimate_days":2.0}],'
    '"new_edges":[{"from":"T3","to":"T13","type":"force"}],"summary":"一句话结论"}'
    "规则：不得改动已完成任务编号；新增任务编号从现有最大编号递增；依赖端点必须存在；"
    "禁止自依赖和环；不需要新增就返回空数组。"
)

PM_PROMPT = (
    "你是项目 PM。把用户给出的自然语言需求拆成可执行任务清单，只输出 JSON 对象，不要解释。"
    '输出格式：{"tasks":[{"task_id":"T1","name":"","deliverable":"",'
    '"acceptance_items":[""],"suggested_role":"ai|human|ai+human",'
    '"priority":"high|medium|low"}],"summary":"一句话结论"}'
    "规则：任务 5 到 12 个，编号从 T1 连续递增；每个任务必须有明确交付物和验收项；"
    "需要人工确认的节点用 human 或 ai+human。"
)


def pm_breakdown(requirement: str, mock: bool = False, *, backend=None) -> tuple[list[dict], str]:
    """把自然语言需求拆成任务清单；mock 模式不调用模型。"""
    if mock:
        return [{
            "task_id": "T1", "name": requirement[:40] or "需求拆解",
            "deliverable": "需求拆解文档", "acceptance_items": ["需求可执行"],
            "suggested_role": "ai", "priority": "high",
        }], "mock 模式：按需求文本生成单个占位任务"
    last_error = None
    for attempt in range(1, 3):
        try:
            try:
                data = (json_provider()(PM_PROMPT, requirement, request_id="spec_parse")
                        if backend_name(backend) == "cli" else chat_json(PM_PROMPT, requirement))
            except SystemExit as exc:
                raise ValueError(str(exc))
            tasks, _ = normalize_tasks(data.get("tasks") or [])
            return tasks, str(data.get("summary") or "").strip()
        except (ValueError, KeyError, TypeError) as exc:
            last_error = exc
            print(f"  需求拆解第 {attempt} 次未通过校验：{exc}")
    raise ValueError(f"需求拆解连续 2 次未通过校验：{last_error}")


class RealtimeAgent:
    """按优先级处理数据包，维护实例状态并追加事件流。"""

    def __init__(self, out_dir: Path = ROOT / "output", mock: bool = False,
                 auto_exec: bool = False, upload_path: Path = UPLOAD_PATH, *, provider=None,
                 backend=None, web_quality_policy="legacy") -> None:
        if web_quality_policy not in ("legacy", "v2"):
            raise ValueError("invalid web_quality_policy")
        self.web_quality_policy = web_quality_policy
        self.provider = provider
        self.backend = "mock" if mock else backend_name(backend)
        self._cli = json_provider() if self.backend == "cli" else None
        self._build = None
        self._execution_mode = None
        self.lock = threading.RLock()
        self.out_dir = out_dir
        self.upload_path = upload_path
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = out_dir / "events.jsonl"
        self.decisions_path = out_dir / "decisions.jsonl"
        self.state_path = out_dir / "runtime_state.json"
        self.mock = mock
        self.auto_exec = auto_exec
        self.codegen = True  # 每次运行可按请求头关掉模型生成（离线演示）
        self.auto_deps = True  # 入口 1 离线模式下同时关掉依赖分析，保证整轮不调模型
        self.request_context = {}
        self.run_files_from = 0.0  # 0 表示还没开始运行
        self.instance_id = "INST-2026-0001"
        self.run_id = ""
        self._run_seq = 0
        self.spec_version = "v1.0"
        self.list_version = "v1.0"
        self.graph_id = "G-v1.0"
        self.plan_id: str | None = None
        self.plan: dict | None = None
        self.spec: dict | None = None
        self.plan_review: dict | None = None
        self.auto_execute = False
        self.analysis_summary = ""
        self.tasks: dict[str, dict] = {}
        self.edges: list[dict] = []
        self.layers: list[list[str]] = []
        self.order: list[str] = []
        self.status = "created"
        self.waiting_on: dict | None = None
        self.started = False
        self.last_error = ""
        self.plan_attempts_path = self.out_dir / "plan_attempts.json"
        self.plan_generation: dict | None = None
        if self.plan_attempts_path.is_file():
            try:
                loaded = json.loads(self.plan_attempts_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.plan_generation = loaded
            except (OSError, ValueError):
                self.plan_generation = None
        self.seq = self._last_seq()
        self.log: list[dict] = []
        self.decisions: list[dict] = []
        self.delivery: dict | None = None
        self.delivery_checks: dict | None = None
        self.delivery_seq = 0
        self._input_pin = None
        self._verification_pin = None
        self._change_previews = {}
        self._prepare_revision = False
        self._model_lock = threading.Lock()
        self.model_calls = 0
        self.model_call_log: list[dict] = []
        self.model_budget = max(1, int(os.getenv('IDEAFLOW_MODEL_CALL_BUDGET', '256')))
        self.paused: set[str] = set()
        self.global_paused = False
        self._auto_wakeup = threading.Event()
        self.artifact_seq = 0
        self.replay_dir = out_dir / REPLAY_DIR
        self.replay_dir.mkdir(parents=True, exist_ok=True)
        self.summary_path = out_dir / SUMMARY_FILE
        self.gate_log: list[dict] = []
        # 阻塞型人工门队列：并发失败/人工节点按进入顺序排队，逐个处理，互不覆盖
        self.pending_gates: list[dict] = []
        self._test_baselines: dict[str, dict] = {}
        self._t_acc_round = 0
        self._final_review_round = 0
        self._tacc_baseline: dict | None = None
        self.recovery_diagnostics: dict | None = None
        self._upgrade = None
        self._auto_thread: threading.Thread | None = None
        self.queue: queuelib.PriorityQueue = queuelib.PriorityQueue()
        self._tick = itertools.count()
        self._generation = 0
        self._checkpointing = False
        self._starting = False
        self._active_tasks = 0
        self._package_inflight = set()
        self._idle = threading.Condition(self.lock)
        self._project = None
        self.checkpoint_store = None
        self.iteration_store = IterationStore(self.out_dir)
        self.iteration_id = 'IT-0001'
        self.iteration_phase = 'initial'
        self.iteration_start_seq = self.seq + 1
        self.tacc_attempt_number = self.feedback_revision = 0
        self.assembly_dirty = False
        self._active_feedback_scope: dict | None = None
        self._planning_lock = threading.Lock()
        self._planning_idle = threading.Condition(self._planning_lock)
        self._active_planning_jobs: dict[str, dict] = {}
        self._boot_id = uuid4().hex
        self._restored_paused = False
        self._rollback_required = self._resume_txn = None
        self._delivery_checkpointed = False
        self._execution_held = False
        self._closed = False
        self._draining = False
        self.interrupted = False
        self._auto_busy = False
        self._worker_thread = threading.Thread(target=self._worker, daemon=True,
                                               name="IdeaFlowWorker")
        self._worker_thread.start()

    @classmethod
    def from_project(cls, store, pid, **options):
        state = store.session(pid)
        meta = store.meta(pid)
        agent = cls(store.workspace(pid), upload_path=store.upload(pid), **options)
        try:
            agent._project = (store, pid)
            agent.checkpoint_store = CheckpointStore(store)
            if state:
                agent.restore_state(state)
            else:
                agent.request_context = {k: meta[k] for k in ("idea", "req_run_id")}
                agent._recover_iterations()
            return agent
        except Exception:
            agent.close()
            raise

    def _auto_checkpoint(self, stage, name=None, *, txn_id=None) -> dict | None:
        if self.checkpoint_store:
            return self.checkpoint_store.create(self._project[1], self.export_state(), stage,
                                                name=name, txn_id=txn_id)
        return None

    @property
    def tacc_repair_round(self):
        return self._t_acc_round

    @tacc_repair_round.setter
    def tacc_repair_round(self, value):
        self._t_acc_round = value

    @property
    def final_review_repair_round(self):
        return self._final_review_round

    @final_review_repair_round.setter
    def final_review_repair_round(self, value):
        self._final_review_round = value

    def _archive_terminal_repair_tasks(self, prev_iteration_id):
        with self.lock:
            protected = {gate.get('object_id') for gate in self.pending_gates}
            repairs = {key: task for key, task in self.tasks.items()
                       if key.startswith(('FR-R', 'T-ACC-R')) and task['status'] in TERMINAL
                       and key not in protected}
            if not repairs:
                return
            removed = [edge for edge in self.edges if edge['from'] in repairs or edge['to'] in repairs]
            self.iteration_store.archive_repairs(prev_iteration_id, repairs, removed)
            self.edges = [edge for edge in self.edges if edge not in removed]
            self.order = [key for key in self.order if key not in repairs]
            self.layers = [[key for key in layer if key not in repairs] for layer in self.layers]
            self.layers = [layer for layer in self.layers if layer]
            self.paused.difference_update(repairs)
            for key in repairs:
                del self.tasks[key]

    def begin_iteration(self, phase='executing'):
        with self.lock:
            self._archive_terminal_repair_tasks(self.iteration_id)
            self.iteration_id = self.iteration_store.next_iteration_id()
            self.iteration_phase = phase
            self.iteration_start_seq = self.seq + 1
            self.tacc_attempt_number = self.tacc_repair_round = self.final_review_repair_round = 0
            self.assembly_dirty = False
            self.feedback_revision += 1
            return self.iteration_id

    def _feedback_ready(self):
        expected = {'delivery_pending': 'draft', 'completed': 'confirmed', 'blocked': 'rejected'}
        paused_blocked = self.global_paused and not self._restored_paused
        return (self.started and self.status in expected and bool(self.delivery)
                and self.delivery.get('status') == expected[self.status]
                and not (self._closed or self._starting or paused_blocked or self.interrupted
                         or self._draining or self._checkpointing or self._execution_held
                         or self._active_tasks or self.pending_gates or self.waiting_on
                         or self.queue.unfinished_tasks or self._rollback_required)
                and all(task['status'] in TERMINAL for task in self.tasks.values())
                and not any(row['status'] in {'prepared', 'checkpoint_created', 'applying', 'applied'}
                            for row in self.iteration_store.list_incomplete_transactions()))

    def can_start_feedback(self):
        with self.lock:
            active = self.iteration_store.active_feedback()
            return self._feedback_ready() and (
                not active or active['status'] in {'awaiting_user', 'failed', 'interrupted'}
            )

    def can_confirm_change(self):
        with self.lock:
            active = self.iteration_store.active_feedback()
            return self._feedback_ready() and (not active or active['status'] in {'ready', 'draft', 'awaiting_approval', 'planned'})

    def _recover_iterations(self):
        store = self.iteration_store
        recovered = store.recover_project_state()
        if recovered.get('pending_generation') == self.iteration_id:
            self._t_acc_round = max(self._t_acc_round, recovered['repair_rounds'])
            if recovered['recovery_state'] in coordinator.BLOCKED:
                self.global_paused = self.interrupted = True
                self.last_error = recovered['recovery_reason']
        self._rollback_required = None
        self._resume_txn = None
        active = store.active_feedback()
        if active and active['status'] == 'planning':
            store.update_feedback(active['feedback_id'], status='interrupted')
            self.feedback_revision += 1
        for row in store.list_incomplete_transactions():
            status, txn_id = row['status'], row['txn_id']
            if status in {'prepared', 'checkpoint_created'}:
                fields = {}
                if status == 'prepared' and self._project:
                    checkpoint = self.checkpoint_store.find_by_txn(self._project[1], txn_id)
                    if checkpoint:
                        fields['pre_checkpoint_id'] = checkpoint['checkpoint_id']
                store.update_transaction(txn_id, 'aborted', reason='restart_before_apply', **fields)
            elif status == 'applying':
                self._rollback_required = row.get('pre_checkpoint_id') or txn_id
                self.global_paused = self.interrupted = True
                self.last_error = 'CHANGE_ROLLBACK_REQUIRED: ' + self._rollback_required
            elif row.get('iteration_id') == self.iteration_id and self.status == 'running':
                self.global_paused = True
                self._resume_txn = row

    def _guard_recovery(self):
        blocker = self.iteration_store.generation_snapshot()['recovery_blocker']
        if blocker:
            raise RuntimeError(blocker)
        if self._rollback_required:
            raise RuntimeError('CHANGE_ROLLBACK_REQUIRED: ' + self._rollback_required)

    def _resume_iteration(self):
        self._guard_recovery()
        if self._resume_txn and self._resume_txn['status'] == 'applied':
            self._resume_txn = self.iteration_store.update_transaction(
                self._resume_txn['txn_id'], 'execution_started', iteration_id=self.iteration_id,
                dispatch_id=uuid4().hex)

    @property
    def _assembled(self):
        # A pre-assembly rollback reserves a scope without fabricating a build.
        return bool(self._build and self._build.keys() - {"baseline_scope"})

    def _recover_interrupted_running_tasks(self) -> list[str]:
        """用户显式恢复执行时，回收重启残留的僵尸 running(process_state=unknown) 任务重新派发。"""
        recovered: list[str] = []
        if self._active_tasks:
            return recovered
        for tid, task in self.tasks.items():
            if task.get("historical_retained") is True:
                continue
            row = task.get("execution") or {}
            if (task.get("status") in {"running", "pending"} and row.get("process_state") == "unknown"
                    and tid in self.paused):
                row["process_state"] = "exited"
                row["status"] = "interrupted"
                self.paused.discard(tid)
                task["status"] = "pending"
                recovered.append(tid)
            elif (task.get("kind") == "test" and task.get("status") == "done"
                  and not task.get("evidence_current")):
                # 历史升版残留的无证据 done 测试节点会导致下游 _deps_done 永久阻塞，恢复时重置为 pending 重跑真证据
                parent_id = tid[:-1] if tid.endswith("T") else ""
                has_blocked_downstream = any(
                    edge.get("from") == parent_id
                    and (self.tasks.get(edge.get("to")) or {}).get("status") == "pending"
                    for edge in self.edges
                )
                if parent_id and has_blocked_downstream:
                    task["status"] = "pending"
                    task["attempts"] = 0
                    recovered.append(tid)
        return recovered

    def resume_project(self):
        with self.lock:
            self._guard_recovery()
            self._draining = False
            self.interrupted = False
            if self.global_paused and self.started and self.status == "running":
                # Only a subsequent explicit execution action may restart model work.
                self._execution_held = True
            self.global_paused = False
            self._prune_stale_task_gates()
            recovered = self._recover_interrupted_running_tasks()
            if recovered:
                self._execution_held = False
                self.emit("human:web", "task", recovered[0], "task_reopened",
                          f"恢复重启中断任务并重新派发：{'、'.join(recovered)}")
                self._dispatch_ready()
                self._auto_wakeup.set()
            self.persist_session()

    def _cancel_planning_jobs(self) -> None:
        with self._planning_lock:
            for job in self._active_planning_jobs.values():
                job["cancelled"].set()

    def request_pause(self, *, draining=False, include_idle=False):
        self._cancel_planning_jobs()
        with self.lock:
            self._draining = draining
            if draining:
                self.stop_project_preview()
            if self.started or include_idle:
                self.global_paused = True
                self.interrupted = False
            self._auto_wakeup.set()

    def wait_quiescent(self, timeout=45):
        deadline = time.monotonic() + timeout
        with self._planning_lock:
            ok_plan = self._planning_idle.wait_for(
                lambda: not self._active_planning_jobs,
                timeout=max(0, deadline - time.monotonic()),
            )
        if not ok_plan:
            return False
        lock_timeout = 2.0 if timeout == 0 else max(0, deadline - time.monotonic())
        if not self.lock.acquire(timeout=lock_timeout):
            return False
        try:
            return self._idle.wait_for(
                lambda: not (self._active_tasks or self._auto_busy or self._starting
                             or self._checkpointing or self.queue.unfinished_tasks),
                timeout=max(0, deadline - time.monotonic()))
        finally:
            self.lock.release()

    def _infer_delivery_seq(self) -> int:
        if isinstance(self.delivery, dict):
            match = re.fullmatch(r"DLV-(\d+)", str(self.delivery.get("delivery_id") or ""))
            if match:
                return int(match.group(1))
            return 1
        return 0

    def export_state(self):
        with self.lock:
            fields = {key: getattr(self, key) for key in self._SAVE_FIELDS}
            return deepcopy(dict(fields, paused_tasks=sorted(self.paused),
                                 test_baselines=self._test_baselines,
                                 delivery_checkpointed=self._delivery_checkpointed,
                                 delivery_seq=self.delivery_seq))

    def persist_session(self):
        with self.lock:
            if self._project:
                store, pid = self._project
                store.write_session(pid, self.export_state())

    def _saved_fields(self, data):
        defaults = dict(_build=None, delivery_checks=None, _tacc_baseline=None, _t_acc_round=0,
                        _input_pin=None, _verification_pin=None, _change_previews={}, _upgrade=None,
                        _prepare_revision=False, model_calls=0, model_budget=self.model_budget,
                        model_call_log=[], run_id="", _run_seq=0, _final_review_round=0)
        build = data.get("_build") or {}
        defaults["_execution_mode"] = build.get("mode") or ("legacy" if build.get("scaffold") else None)
        defaults.update(iteration_id='IT-0001', iteration_phase='initial', iteration_start_seq=1,
                        tacc_attempt_number=0, tacc_repair_round=data.get('_t_acc_round', 0),
                        final_review_repair_round=data.get('_final_review_round', 0),
                        assembly_dirty=False, feedback_revision=0)
        values = {**defaults, **data}
        return {key: values[key] for key in self._SAVE_FIELDS}

    def _interrupt_restored_processes(self):
        for task in self.tasks.values():
            row = task.get('execution') or {}
            if not self.mock and row.get('process_state') == 'active':
                row.update(process_state='unknown', status='interrupted')
                self.paused.add(task['task_id'])

    def restore_state(self, state):
        with self.lock:
            fields = deepcopy(self._saved_fields(state))
            for key, value in fields.items():
                setattr(self, key, value)
            self.paused = set(state["paused_tasks"])
            self._interrupt_restored_processes()
            self._test_baselines = deepcopy(state.get("test_baselines", {}))
            # Recovery never schedules work or clears a human gate.
            self.interrupted = bool(self.started and self.status == "running"
                                    and not self.global_paused)
            self.global_paused = self.started or self.global_paused
            self._restored_paused = bool(
                self.started
                and self.status in {"delivery_pending", "completed", "blocked"}
            )
            self._delivery_checkpointed = state.get("delivery_checkpointed", False)
            self.delivery_seq = int(state.get("delivery_seq") or self._infer_delivery_seq())
            build = getattr(self, "_build", None)
            if (isinstance(build, dict) and build.get("mode") == "agentic"
                    and isinstance(self.spec, dict) and self.out_dir):
                old_scaffold = build.get("scaffold") if isinstance(
                    build.get("scaffold"), dict) else {}
                try:
                    fresh = scaffold_contract.build_scaffold_contract(
                        self.spec, created_at=old_scaffold.get("created_at"))
                except Exception as exc:
                    detail = f"{type(exc).__name__}: {exc}"
                    self.recovery_diagnostics = {
                        "status": "failed", "error": detail,
                        "message": "恢复时无法核对旧骨架与当前代码生成结果",
                    }
                    self.delivery_checks = None
                    self._verification_pin = None
                    self.last_error = "RECOVERY_MIGRATION_FAILED: " + detail
                    self.global_paused = True
                else:
                    old_hash = str(old_scaffold.get("contract_hash") or "")
                    fresh_hash = str(fresh.get("contract_hash") or "")
                    if old_hash and fresh_hash and old_hash != fresh_hash:
                        changed = sorted(
                            key for key in set(old_scaffold) | set(fresh)
                            if old_scaffold.get(key) != fresh.get(key))
                        self.recovery_diagnostics = {
                            "status": "migration_required",
                            "old_contract_hash": old_hash,
                            "current_contract_hash": fresh_hash,
                            "changed_fields": changed,
                            "message": "恢复发现旧骨架绑定与当前代码生成结果不一致，需要受控迁移确认",
                        }
                        self.delivery_checks = None
                        self._verification_pin = None
                        self.global_paused = True
                        self.last_error = (
                            "SCAFFOLD_MIGRATION_REQUIRED: 旧绑定与当前代码生成结果不一致："
                            + "、".join(changed[:12]))
                    elif not old_hash:
                        self.recovery_diagnostics = {
                            "status": "legacy_binding",
                            "message": "旧会话缺少骨架绑定哈希，保留旧绑定不自动更新",
                        }
            self._recover_iterations()

    def close(self):
        self._cancel_planning_jobs()
        with self.lock:
            if self._closed:
                return
            self._closed = True
            try:
                self.stop_project_preview()
            except Exception:
                pass
            self._generation += 1
            self._auto_wakeup.set()
            self.queue.put((99, next(self._tick), self._generation, None))
            self._idle.notify_all()
        with self._planning_lock:
            self._planning_idle.wait_for(lambda: not self._active_planning_jobs, timeout=5)
        self._worker_thread.join()
        if self._auto_thread:
            self._auto_thread.join()

    def _freeze_inputs(self):
        auth = (self._upgrade or {}).get("feature_authorization")
        scaffold = load_contract(self.out_dir)
        if auth is not None:
            self._input_pin = execution.execution_input_pin(self.spec, self.plan, scaffold, auth)
        else:
            self._input_pin = execution.inputs(self.spec, self.plan, scaffold)

    def _check_inputs(self):
        if self._input_pin is None:
            return
        if self._input_pin.get("pin_version") == 2:
            if workbench_tacc.read(self.out_dir / "plan.json") != self.plan:
                raise ValueError("INPUT_VERSION_STALE: published plan changed")
        execution.verify_execution_input_pin(self._input_pin, self.spec, self.plan, load_contract(self.out_dir),
                                             (self._upgrade or {}).get("feature_authorization"))
        spec_file = self.out_dir / 'spec.json'
        if self.spec:
            if not spec_file.is_file() or execution.digest(workbench_tacc.read(spec_file)) != execution.digest(self.spec):
                raise ValueError('INPUT_VERSION_STALE: 已确认规格文件发生变化')

    @staticmethod
    def _require_known_process(task):
        if (task.get("execution") or {}).get("process_state") == "unknown":
            raise ValueError("PROCESS_STATE_UNKNOWN: 请先核实旧执行已经退出，不能直接重新派发")

    def _begin_attempt(self, task):
        self._require_known_process(task)
        previous = task.get('execution') or {}
        row = {'dispatch_id': 'DSP-' + uuid4().hex, 'task_id': task['task_id'],
               'retry_of': previous.get('dispatch_id'), 'status': 'queued',
               'input_pin': self._input_pin, 'started_at': now_iso(),
               'process_state': 'not_started', 'file_scope': task.get('write_paths', [])}
        task['execution'] = row
        self._persist_attempt(task)
        row.update(status='running', process_state='active')
        self._persist_attempt(task)
        return row

    def _persist_attempt(self, task):
        row = task.get('execution')
        if row:
            execution.atomic_json(self.out_dir / 'attempts' / (row['dispatch_id'] + '.json'), row)

    def _final_review_required(self) -> bool:
        return bool(not self.mock and self.spec
                    and (self.spec.get("acceptance") or self.spec.get("modules")))

    @staticmethod
    def _final_review_has_blocking(review: dict) -> bool:
        if not isinstance(review, dict):
            return False
        counts = review.get("counts")
        if isinstance(counts, dict):
            try:
                if int(counts.get("blocking") or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        return any(isinstance(row, dict) and row.get("severity") == "blocking"
                   for row in review.get("findings") or [])

    def _delivery_checks_reusable(self) -> bool:
        if not isinstance(self.delivery_checks, dict) or not self.delivery_checks:
            return False
        try:
            return bool(self.delivery_gate().get("technical_verified"))
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def delivery_gate(self):
        required = bool(not self.mock and (self.spec or self._assembled))
        result = execution.gate_status(self.out_dir, self.delivery_checks,
                                       self._verification_pin, required=required,
                                       strict_report=bool((self._input_pin or {}).get("pin_version") == 2
                                                          or (self.spec or {}).get("layout_mode")))
        if required:
            try:
                self._check_inputs()
            except (OSError, ValueError) as exc:
                result['reasons'].append(str(exc))
            if self.pending_gates or any(t['status'] not in TERMINAL for t in self.tasks.values()):
                result['reasons'].append('仍有未完成任务或人工门')
            if self._final_review_required():
                review = (self.delivery_checks or {}).get('final_review') or {}
                status = str(review.get('status') or '')
                has_errors = bool(review.get('errors'))
                wq_status = str((((self.delivery_checks or {}).get('agentic') or {})
                                 .get('web_quality') or {}).get('status') or '')
                uncovered_acc = any(
                    isinstance(row, dict) and row.get('status') not in {'covered', None}
                    for row in (review.get('checked_acceptance') or [])
                )
                advisory_only = (
                    not self._final_review_has_blocking(review)
                    and (
                        status == 'issues_found'
                        or (status == 'manual_required' and not has_errors
                            and wq_status != 'failed' and not uncovered_acc)
                    )
                )
                if not review:
                    result['reasons'].append('缺少最终语义评审结果')
                elif status != 'passed' and not advisory_only:
                    detail = str(review.get('summary') or status or '未通过')
                    errors = review.get('errors') or []
                    if errors:
                        detail += '：' + '；'.join(str(item) for item in errors[:2])
                    result['reasons'].append(f'最终语义评审未通过（{status}）：{detail}')
                else:
                    report_path = Path(str(review.get('report_path') or '__missing__'))
                    if not report_path.is_file():
                        result['reasons'].append('最终语义评审报告缺失')
                    elif _file_hash(report_path) != review.get('report_hash'):
                        result['reasons'].append('最终语义评审报告已变化，需要重新评审')
                    elif advisory_only:
                        result['advisory_only'] = True
                        result['advisory_count'] = int(
                            (review.get('counts') or {}).get('advisory') or 0)
            result['can_confirm'] = result['technical_verified'] = not result['reasons']
        return result

    def preview_change(self, packet):
        with self.lock:
            if not self.started:
                raise ValueError('请先启动项目')
            if not isinstance(packet, dict):
                raise ValueError('变更需要 JSON 对象')
            targets = packet.get('task_ids', [])
            requirements = packet.get('requirement_ids', [])
            files = packet.get('files', [])
            if not all(isinstance(v, list) and all(isinstance(x, str) for x in v)
                       for v in (targets, requirements, files)):
                raise ValueError('影响目标必须是字符串数组')
            replacement = None
            next_plan = None
            if packet.get('spec') is not None:
                if not self.spec:
                    raise ValueError('本轮没有可修订的规格')
                replacement = deepcopy(packet['spec'])
                delta = validate_spec_upgrade_continuity(self.spec, replacement)
                old_modules = {m['id']: m for m in self.spec.get('modules', [])}
                changed_modules = set(delta['modified_modules'] + delta['removed_modules'])
                next_plan = plan_from_spec(replacement, plan_id=self.plan_id,
                                           max_parallel=(self.plan or {}).get('max_parallel', 2))
                next_plan['version'] = (self.plan or {}).get('version', 1) + 1
            if not targets and not requirements and not files and not replacement:
                raise ValueError('请明确任务、需求或文件范围，不能凭自由文本猜测影响')
            plan = change_control.impact(self.tasks.values(), task_ids=targets,
                                         requirements=requirements, files=files)
            baseline = change_control.inspect_project(self.out_dir)
            preview = {**plan, 'change_id': 'CR-' + uuid4().hex,
                       'summary': str(packet.get('summary', ''))[:4000],
                       'classification': change_control.classify(packet.get('signals') or {}),
                       'baseline_hash': baseline['baseline_hash'],
                       'plan_hash': execution.digest(self.plan), 'created_at': now_iso()}
            if replacement:
                feature_modules = set(delta['modified_modules'] + delta['added_modules'])
                if feature_modules and (replacement.get('layout_mode') or any(
                        m.get("scope_kind") in {"package", "asset_bundle"} for m in replacement["modules"])):
                    from plan_adapter import plan_feature_upgrade
                    next_plan = plan_feature_upgrade(replacement, feature_id=preview["change_id"],
                        module_ids=feature_modules, plan_id=self.plan_id, max_parallel=next_plan["max_parallel"])
                    next_plan["version"] = self.plan["version"] + 1
                normalized, _ = normalize_tasks(next_plan)
                graph = self._build_plan_graph(normalized)
                changed_modules.update(change_control.stable_task_identity(self.tasks[tid])[0]
                                       for tid in plan['impacted_task_ids'])
                changed_acc = delta['added_acceptance_ids'] + delta['amended_acceptance_ids']
                for row in replacement['acceptance']:
                    if row['id'] in changed_acc:
                        changed_modules.update(row.get('module_ids') or [])
                        refs = set(row.get('requirement_ids') or []) | {row.get('requirement_id')}
                        changed_modules.update(module['id'] for module in replacement['modules']
                                               if refs.intersection(module.get('requirement_ids') or []))
                diff = change_control.diff_task_graphs(self.tasks, self.edges, normalized, graph[0],
                                                       changed_modules=changed_modules,
                                                       changed_acceptance=changed_acc)
                preview.update(delta, **diff, proposed_spec=replacement, proposed_plan=next_plan,
                               proposed_graph=graph, old_graph_hash=execution.digest(self.edges),
                               impacted_task_ids=sorted(diff['reopened'] + diff['added']),
                               retained_task_ids=diff['retained'], new_tasks=diff['added'],
                               new_edges=diff['added_edges'])
                preview['classification'] = change_control.classify({
                    **(packet.get('signals') or {}), 'modules_touched': len(changed_modules)
                    + len(preview['added_modules']), 'public_api': any(
                        old_modules.get(m['id'], {}).get('interfaces') != m.get('interfaces')
                        for m in replacement['modules'])})
                preview['classification']['required_approvals'] = ['spec_review', 'plan_approval', 'baseline_approval']
                if not self.mock and replacement.get("parent_snapshot_ref"):
                    if delta["removed_modules"]:
                        raise ValueError("SPEC_APPROVAL_REQUIRED")
                    published, authorization = change_control.compile_feature_plan(
                        replacement, next_plan, preview["change_id"], diff["retained"])
                    preview.update(proposed_plan=published, feature_authorization=authorization)
                preview['draft_hash'] = execution.digest(preview)
            if len(self._change_previews) >= 50:
                self._change_previews.pop(next(iter(self._change_previews)))
            self._change_previews[preview['change_id']] = deepcopy(preview)
            execution.atomic_json(self.out_dir / 'changes' / (preview['change_id'] + '.json'), preview)
            return preview

    def confirm_change(self, packet, *, feedback=False, save_checkpoint=True):
        with self.lock:
            self._guard_recovery()
            if not isinstance(packet, dict):
                raise ValueError('变更确认需要 JSON 对象')
            change = self._change_previews.get(packet.get('change_id'))
            if not change or packet.get('expected_baseline') != change['baseline_hash']:
                raise ValueError('CHANGE_VERSION_STALE: 需要匹配的变更预览')
            if packet.get('proposed_spec') or change.get('proposed_spec'):
                if feedback or packet.get('feedback_id') or packet.get('proposed_spec'):
                    raise ValueError('SPEC_UPGRADE_DISABLED')
                reviewed_replacement(self.spec, change['proposed_spec'], check_continuity=True)
                if (packet.get('draft_hash', change['draft_hash']) != change['draft_hash']
                        or change['old_graph_hash'] != execution.digest(self.edges)
                        or execution.digest({key: value for key, value in change.items()
                                             if key != 'draft_hash'}) != change['draft_hash']):
                    raise ValueError('CHANGE_VERSION_STALE: 候选图已变化')
            if (execution.digest(execution.workspace_files(self.out_dir)) != change['baseline_hash']
                    or execution.digest(self.plan) != change['plan_hash']):
                raise ValueError('CHANGE_VERSION_STALE: 工程或计划已变化，请重新预览')
            if self._active_tasks or any(t['status'] == 'running' for t in self.tasks.values()):
                raise ValueError('CHANGE_WRITER_ACTIVE: 等待当前执行结束后再确认变更')
            ids = change['impacted_task_ids']
            if not ids and not change.get('proposed_spec'):
                raise ValueError('变更没有可重开的任务')
            if change.get('proposed_spec'):
                previous = {change_control.stable_task_identity(task): task for task in self.tasks.values()}
                next_spec, next_plan = change['proposed_spec'], change['proposed_plan']
                normalized, _ = normalize_tasks(next_plan)
                edges, analysis, layers, order = change['proposed_graph']
                review = self._review(next_spec, next_plan)
                parent = self._tacc_baseline or {}
                if parent.get('path'):
                    parent = dict(parent, hash=parent.get('hash') or _file_hash(Path(parent['path'])))
                if self._upgrade and parent.get('status') != 'frozen':
                    raise SpecGateError('BASELINE_APPROVAL_REQUIRED', '请先完成上次基线审批', status=422)
                self._prepare_rework(save_checkpoint=save_checkpoint)
                iteration_id = self.begin_iteration(phase="awaiting_plan_approval")
                with coordinator.transaction(self.iteration_store.root) as generation:
                    generation.update(pending_generation=iteration_id, repair_rounds=0, repair_origin=None,
                        absorbed_attempts={}, attempt_id=None, report_path=None,
                        transition_pin=None, repair_path=None, repair_hash=None,
                        feature_change_manifest={k: change.get(k) for k in ("change_id", "added_modules",
                            "modified_modules", "added_acceptance_ids", "amended_acceptance_ids")},
                        authorization_diff=change.get("feature_authorization"))
                    coordinator.set_state(generation, "PENDING")
                self._upgrade = dict(iteration_id=iteration_id, parent=parent.get('path'), parent_hash=parent.get('hash'),
                                     feature_authorization=change.get("feature_authorization"),
                                     old_spec=self.spec, change_id=change['change_id'])
                self._change_previews.pop(change['change_id'])
                self.spec, self.plan = change['proposed_spec'], change['proposed_plan']
                self.tasks = {}
                additive_only = (
                    not change.get('modified_modules')
                    and not change.get('amended_acceptance_ids')
                    and not change.get('removed_modules')
                )
                added_mod_set = set(change.get('added_modules') or ())
                for item in normalized:
                    tid = item['task_id']
                    old = previous.get(change_control.stable_task_identity(item)) or {}
                    item_mods = set(item.get('design_refs') or ())
                    paths_exist = bool(item.get('write_paths')) and all(
                        (self.out_dir / str(p)).is_file() for p in (item.get('write_paths') or [])
                        if not str(p).endswith("/")
                    )
                    untouched_additive = (
                        additive_only and old.get('status') == 'done'
                        and item.get('kind', 'code') == 'code'
                        and bool(item_mods) and not item_mods.intersection(added_mod_set)
                        and paths_exist
                    )
                    # 仅保留未受影响的 code 任务为 done；test 验证节点一律置为 pending 以产出当前版本真实证据，避免阻塞下游 _deps_done
                    preserve = ((tid in change['retained'] and old.get('status') == 'done'
                                 and item.get('kind', 'code') == 'code') or untouched_additive)
                    self.tasks[tid] = {**item, 'status': 'done' if preserve else 'pending',
                                       'attempts': old.get('attempts', 0) if preserve else 0,
                                       'retained_from': old.get('task_id') if preserve else None,
                                       'evidence_current': False,
                                       'change_context': {'change_id': change['change_id'], 'summary': change['summary']}}
                self.spec_version = f"v{self.spec['version']}"
                self.edges, self.analysis_summary, self.layers, self.order = edges, analysis, layers, order
                self.plan_review = review
                self.pending_gates = []
                self._build = self._input_pin = self._tacc_baseline = None
                self._t_acc_round = self._final_review_round = 0
                self._prepare_revision = True
                self._publish_plan_for_approval()
                self.save()
                return self.snapshot()
            self._prepare_rework()
            self._change_previews.pop(change['change_id'])
            # 清理已被本次人工变更取代的旧 T-ACC 失败门与 T-ACC-R* 返修任务，避免用户改完源码还要手动点跳过
            cleared_gates = []
            kept_gates = []
            for gate in list(self.pending_gates or []):
                gt = str(gate.get("gate_type") or "")
                obj = str(gate.get("object_id") or "")
                if gt.startswith("t_acc_") or (gt == "task_failed" and re.fullmatch(r"T-ACC-R\d+", obj)):
                    cleared_gates.append(gate)
                    old_repair = self.tasks.get(obj)
                    if old_repair and old_repair.get("status") == "failed":
                        old_repair["status"] = "skipped"
                else:
                    kept_gates.append(gate)
            if cleared_gates:
                self.pending_gates = kept_gates
                self.waiting_on = kept_gates[0] if kept_gates else None
                self.emit(
                    "system", "instance", self.instance_id, "change_superseded_tacc_gate",
                    "已因用户提交「修改现有工程」自动清理旧验收人工门："
                    + "、".join(str(g.get("object_id") or g.get("gate_type")) for g in cleared_gates),
                )
            for tid in ids:
                task = self.tasks[tid]
                task['change_context'] = {'change_id': change['change_id'], 'summary': change['summary']}
                task['evidence_current'] = False
                if task['status'] not in TERMINAL | {'blocked', 'failed'}:
                    task['status'] = 'blocked'
            if self._assembled:
                affected = {ref for tid in ids for ref in self.tasks[tid].get('design_refs', [])}
                self._build['done'] = [mid for mid in self._build.get('done', [])
                                       if mid.removeprefix('MOD-') not in affected]
            self.status = 'running'
            self._reopen_tasks(ids, change['change_id'], change['summary'], prepared=True)
            self.save()
            return self.snapshot()

    def switch_backend(self, mode):
        with self.lock:
            if self.mock:
                raise ValueError("mock 模式不允许启用模型")
            if self.started or self._checkpointing:
                raise RuntimeError("请先重置工作台，再切换编排后端")
            if mode not in ("api", "cli"):
                raise ValueError("backend 必须为 api 或 cli")
            self._cli = json_provider() if mode == "cli" else None
            self.backend = mode

    def _last_seq(self) -> int:
        if not self.events_path.exists():
            return 0
        last = 0
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last = max(last, int(json.loads(line)["seq"]))
        return last

    def emit(self, actor: str, object_type: str, object_id: str,
             action: str, detail: str) -> dict:
        with self.lock:
            terminal = sum(1 for t in self.tasks.values() if t["status"] in TERMINAL)
            text = f"{detail}｜进度 {terminal}/{len(self.tasks)}" if self.tasks else detail
            self.seq += 1
            event = {"seq": self.seq, "ts": now_iso(), "actor": actor,
                     "object_type": object_type, "object_id": object_id,
                     "action": action, "detail": text}
            with self.events_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            self.log.append(event)
            self._checkpoint_replay(self.seq, event["ts"])
            return event

    # ----- 回放快照 -----

    def _replay_path(self, seq: int) -> Path:
        return self.replay_dir / f"seq-{seq:06d}.json"

    def _checkpoint_replay(self, seq: int, at: str | None = None,
                           *, state: dict | None = None,
                           edges: list[dict] | None = None) -> None:
        """把某一事件序号之后的状态落盘，供 GET /api/replay 读取。

        事件本身只带 detail，无法还原完整状态；这里用与 runtime_state 相同的
        snapshot() 构建状态，因此回放结果和实时落盘使用同一套形态。
        """
        if seq < 0:
            return
        payload = {
            "state": state if state is not None else self.snapshot(),
            "edges": edges if edges is not None else [dict(edge) for edge in self.edges],
            "at": at or now_iso(),
        }
        path = self._replay_path(seq)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    WORKSPACE_SKIP_DIRS = {"saves", "archive", "artifacts", "replay", "requirements", "json", "__pycache__", ".git", "attempts", "changes", "change-packets", "reviews"}
    WORKSPACE_SKIP_FILES = {"events.jsonl", "runtime_state.json", "event_stream_example.json",
                            "decisions.jsonl", "delivery.json", "summary.json",
                            "plan.json", "plan.md", "uploaded.json", "uploaded_tasks.json"}

    def workspace_files(self, limit: int = 200) -> dict:
        """列出运行工作区里的产物文件（生成代码、校验脚本等），供前端预览/下载。"""
        root = self.out_dir.resolve()
        rows = []
        if not self.run_files_from:
            return {"root": str(root), "root_dir": str(root), "files": [], "total": 0}
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(root)
                if any(part in self.WORKSPACE_SKIP_DIRS for part in relative.parts):
                    continue
                if relative.name.lower() in {".env", ".llm_config.json"} or relative.name in self.WORKSPACE_SKIP_FILES or relative.name.startswith("plan-"):
                    continue
                if relative.suffix in {".png", ".pyc"}:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if self.run_files_from and stat.st_mtime + 1 < self.run_files_from:
                    continue  # 运行开始前就存在的文件不是本次产物（例如预置的校验脚本）
                rows.append({"path": relative.as_posix(), "size": stat.st_size})
        rows.sort(key=lambda row: row["path"])
        return {"root": str(root), "root_dir": str(root), "files": rows[:limit], "total": len(rows),
                "instance_id": self.instance_id, "run_id": self.instance_id, "plan_id": self.plan_id or ""}

    def export_workspace_zip(self) -> tuple[str, bytes]:
        root = self.out_dir.resolve()
        excluded = self.WORKSPACE_SKIP_DIRS | self.WORKSPACE_SKIP_FILES | {".env", ".llm_config.json"}

        def allowed(path: Path) -> bool:
            name = path.name.lower()
            return (name not in excluded and not name.startswith(('plan-', '.env'))
                    and not name.endswith(".pyc") and "\\" not in name
                    and not path.is_symlink() and path.resolve().is_relative_to(root)
                    and not (getattr(path.lstat(), "st_file_attributes", 0)
                             & stat.FILE_ATTRIBUTE_REPARSE_POINT))

        buffer = io.BytesIO()
        name = ""
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for directory, dirs, files in os.walk(root):
                folder = Path(directory)
                dirs[:] = sorted(d for d in dirs if allowed(folder / d))
                for filename in sorted(files):
                    path = folder / filename
                    if not allowed(path) or not path.is_file():
                        continue
                    relative = path.relative_to(root).as_posix()
                    if self.run_files_from:
                        try:
                            if path.stat().st_mtime + 1 < self.run_files_from:
                                continue  # 只导出本次运行生成的产物，避免上一轮文件混入
                        except OSError:
                            continue
                    archive.write(path, relative)
                    if relative == "app_manifest.json":
                        try:
                            manifest = json.loads(path.read_text(encoding="utf-8-sig"))
                        except (ValueError, OSError):
                            continue
                        app = manifest.get("app_name") if isinstance(manifest, dict) else None
                        if isinstance(app, str):
                            name = re.sub(r"[^A-Za-z0-9_-]", "", app)
            if not archive.namelist():
                raise FileNotFoundError("当前工作区暂无可下载的成品文件")
            if self.spec or self.plan or self.tasks or self.delivery:
                report_path = ((self.delivery_checks or {}).get('t_acc') or {}).get('report_path')
                report = Path(report_path) if report_path else None
                packet_root = 'docs/changes/' + re.sub(r'[^A-Za-z0-9_-]', '', self.plan_id or self.instance_id)
                views = delivery_packet.documents(self.spec, self.plan, self.tasks.values(),
                                                   self.delivery, self.delivery_gate(), report=report)
                for filename, content in views.items():
                    archive.writestr(packet_root + '/' + filename, content)
                if report and report.is_file():
                    archive.writestr(packet_root + '/acceptance_report.json', report.read_bytes())
                review = (self.delivery_checks or {}).get('final_review') or {}
                for key, target in (('report_json', 'final-review.json'),
                                    ('report_md', 'final-review.md')):
                    source = self.out_dir / str(review.get(key) or '__missing__')
                    if source.is_file():
                        archive.writestr(packet_root + '/' + target, source.read_bytes())
        name = name or re.sub(r"[^A-Za-z0-9_-]", "", self.instance_id)
        return f"ideaflow-{name}-delivery.zip", buffer.getvalue()

    def read_workspace_file(self, relative: str, limit: int = 200_000) -> dict:
        """读取工作区内的文本文件；越界或不存在都拒绝。"""
        root = self.out_dir.resolve()
        target = (root / relative).resolve()
        if (root not in target.parents or not target.is_file()
                or any(part.lower() in {"saves", "archive", ".env", ".llm_config.json"}
                       for part in target.relative_to(root).parts)):
            raise ValueError(f"文件不存在或不在工作区内：{relative}")
        data = target.read_bytes()
        if len(data) > limit:
            raise ValueError(f"文件过大（{len(data)} 字节），请用下载")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("不是 UTF-8 文本文件") from None
        return {"path": relative, "size": len(data), "content": text}

    def stop_project_preview(self) -> dict:
        proc = getattr(self, "_preview_process", None)
        tree = getattr(self, "_preview_tree", None)
        if tree is not None:
            try:
                if not tree.stop():
                    raise OSError("PROCESS_CLEANUP_FAILED: 无法确认预览进程树退出")
            except Exception:
                raise
            finally:
                try:
                    tree.close()
                except Exception:
                    pass
            proc.wait(timeout=5)
            self._preview_tree = None
            self._preview_process = None
            self._preview_url = ""
            return {"ok": True, "stopped": True}
        if proc is None or proc.poll() is not None:
            self._preview_process = None
            self._preview_url = ""
            return {"ok": True, "stopped": False}
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        self._preview_process = None
        self._preview_url = ""
        return {"ok": True, "stopped": True}

    @staticmethod
    def _preview_decode(raw: bytes) -> str:
        if not raw:
            return ""
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode(locale.getpreferredencoding(False), errors="replace")

    def run_project_preview(self, packet) -> dict:
        """Run the delivered project for hands-on verification (CLI args or static web preview)."""
        root = self.out_dir.resolve()
        if not root.is_dir():
            raise ValueError("当前工作区不存在")
        packet = packet if isinstance(packet, dict) else {}
        manifest = None
        try:
            manifest = json.loads((root / "app_manifest.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            manifest = None
        entry = manifest.get("entrypoint") if isinstance(manifest, dict) else None
        entry = entry if isinstance(entry, dict) else {}
        raw_cmd = entry.get("start_command")
        if isinstance(raw_cmd, str):
            cmd = shlex.split(raw_cmd, posix=(os.name != "nt"))
        elif isinstance(raw_cmd, list):
            cmd = [str(item) for item in raw_cmd if str(item)]
        else:
            cmd = []
        app_type = str((manifest.get("app_type") if isinstance(manifest, dict) else "") or "").lower()
        joined = " ".join(cmd).lower()
        has_index = (root / "index.html").is_file()
        entry_path = str(entry.get("path") or "")
        is_web = (has_index and not cmd) or app_type in {"web", "static", "frontend", "site", "http"}             or any(token in joined for token in ("http.server", "uvicorn", "flask", "streamlit", "vite", "npm run dev"))
        if is_web and has_index and (not cmd or "http.server" in joined or app_type in {"web", "static", "frontend", "site"}):
            self.stop_project_preview()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            serve_cmd = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(root)]
            options = dict(cwd=tempfile.gettempdir(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.name == "nt":
                modules = str(Path(__file__).resolve().parents[2])
                if modules not in sys.path:
                    sys.path.insert(0, modules)
                from requirements.ideaflow.cli_process import start_windows_tree
                proc, self._preview_tree = start_windows_tree(serve_cmd, **options)
            else:
                proc = subprocess.Popen(serve_cmd, **options, **hidden_process_kwargs(new_group=True))
            self._preview_process = proc
            deadline = time.time() + 2.5
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    self.stop_project_preview()
                    raise ValueError("静态页面服务启动失败")
                probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        ready = True
                        break
                finally:
                    probe.close()
                time.sleep(0.08)
            if not ready:
                self.stop_project_preview()
                raise ValueError("静态页面服务未就绪")
            page = "/" + entry_path if entry_path and entry_path.lower().endswith(".html") and entry_path.lower() != "index.html" else "/"
            url = f"http://127.0.0.1:{port}{page}"
            self._preview_url = url
            return {"ok": True, "kind": "web", "url": url, "command": serve_cmd, "message": "已启动本地页面预览"}
        web_runtime = manifest.get("web_runtime") if isinstance(manifest, dict) else None
        web_runtime = web_runtime if isinstance(web_runtime, dict) else {}
        if is_web and (web_runtime.get("start_command") or cmd or (root / "main.py").is_file()):
            self.stop_project_preview()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            raw_web_cmd = web_runtime.get("start_command") or cmd or [sys.executable, "main.py", "--host", "127.0.0.1", "--port", "{port}"]
            if isinstance(raw_web_cmd, str):
                base_cmd = shlex.split(raw_web_cmd, posix=(os.name != "nt"))
            else:
                base_cmd = [str(item) for item in raw_web_cmd if str(item)]
            serve_cmd: list[str] = []
            port_replaced = False
            idx = 0
            while idx < len(base_cmd):
                tok = base_cmd[idx]
                if idx == 0 and tok.lower() in {"python", "python3", "py"}:
                    serve_cmd.append(sys.executable)
                elif "{port}" in tok:
                    serve_cmd.append(tok.replace("{port}", str(port)))
                    port_replaced = True
                elif tok in {"--port", "-p"} and idx + 1 < len(base_cmd):
                    serve_cmd.extend([tok, str(port)])
                    port_replaced = True
                    idx += 1
                elif tok.startswith("--port="):
                    serve_cmd.append(f"--port={port}")
                    port_replaced = True
                else:
                    serve_cmd.append(tok)
                idx += 1
            if not port_replaced:
                serve_cmd.extend(["--port", str(port)])
            env = dict(os.environ)
            env.update({"PORT": str(port), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
            options = dict(cwd=str(root), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.name == "nt":
                modules = str(Path(__file__).resolve().parents[2])
                if modules not in sys.path:
                    sys.path.insert(0, modules)
                from requirements.ideaflow.cli_process import start_windows_tree
                proc, self._preview_tree = start_windows_tree(serve_cmd, **options)
            else:
                proc = subprocess.Popen(serve_cmd, **options, **hidden_process_kwargs(new_group=True))
            self._preview_process = proc
            health_path = str(web_runtime.get("health_path") or "/api/health")
            if not health_path.startswith("/"):
                health_path = "/" + health_path
            deadline = time.time() + 10.0
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    self.stop_project_preview()
                    raise ValueError(f"Web 成品服务启动失败（退出码 {proc.returncode}）")
                for probe_path in (health_path, "/"):
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}{probe_path}", timeout=1.0) as resp:
                            if 200 <= resp.status < 400:
                                ready = True
                                break
                    except Exception:
                        continue
                if ready:
                    break
                time.sleep(0.15)
            if not ready:
                self.stop_project_preview()
                raise ValueError("Web 成品服务启动超时未就绪")
            url = f"http://127.0.0.1:{port}/"
            self._preview_url = url
            return {"ok": True, "kind": "web", "url": url, "command": serve_cmd, "message": "已启动本地 Web 成品预览"}
        if not cmd:
            if (root / "main.py").is_file():
                cmd = [sys.executable, "main.py"]
            else:
                raise ValueError("未找到可运行的入口；请确认 app_manifest.json 的 start_command 或工作区存在 index.html / main.py")
        incoming = packet.get("input")
        extra = []
        if isinstance(incoming, list):
            extra = [str(item) for item in incoming]
        elif isinstance(incoming, str) and incoming.strip():
            extra = [incoming.strip()]
        run_cmd = [*cmd, *extra]
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        started = time.monotonic()
        try:
            completed = subprocess.run(run_cmd, cwd=str(root), stdin=subprocess.DEVNULL,
                                       capture_output=True, timeout=15, env=env,
                                       **hidden_process_kwargs())
            duration = round((time.monotonic() - started) * 1000)
            return {"ok": completed.returncode == 0, "kind": "cli", "command": run_cmd,
                    "exit_code": completed.returncode,
                    "stdout": self._preview_decode(completed.stdout),
                    "stderr": self._preview_decode(completed.stderr),
                    "duration_ms": duration, "message": "程序运行完成"}
        except subprocess.TimeoutExpired as exc:
            return {"ok": False, "kind": "cli", "command": run_cmd, "exit_code": -1,
                    "stdout": self._preview_decode(exc.stdout or b""),
                    "stderr": self._preview_decode(exc.stderr or b"") or "程序运行超时（15 秒）",
                    "duration_ms": round((time.monotonic() - started) * 1000), "message": "程序运行超时"}
        except OSError as exc:
            raise ValueError(f"无法启动程序：{exc}")

    def replay(self, seq: int) -> dict:
        if type(seq) is not int or seq < 0 or seq > self.seq:
            raise ReplayError("事件序号超出范围",
                              {"seq": seq, "max_seq": self.seq})
        path = self._replay_path(seq)
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
        elif seq == self.seq:
            payload = {"state": self.snapshot(),
                       "edges": [dict(edge) for edge in self.edges],
                       "at": now_iso()}
        else:
            raise ReplayError("该序号没有可回放的状态快照",
                              {"seq": seq, "max_seq": self.seq})
        return {"state": self.enrich_progress(payload["state"]),
                "edges": payload["edges"], "at": payload["at"]}

    def _record_plan_generation(self, attempts: list[dict], *, started_at: str,
                                status: str, error: Exception | None = None,
                                plan_id: str | None = None,
                                spec_ref: dict | None = None,
                                request_meta: dict | None = None) -> None:
        record = {
            "run_id": self.run_id,
            "started_at": started_at,
            "finished_at": now_iso(),
            "status": status,
            "error": str(error) if error else "",
            "plan_id": plan_id or "",
            "spec_ref": spec_ref,
            "request_meta": dict(request_meta or {}),
            "attempts": attempts,
        }
        self.plan_generation = record
        try:
            target = self.plan_attempts_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(record, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        except OSError:
            pass

    # ----- 启动 -----

    def start(self, data, raw: bytes, request_meta: dict | None = None) -> dict:
        with self.lock:
            if self.global_paused and self._project:
                raise RuntimeError("请先恢复工程")
            if self._closed or self._checkpointing or self._starting:
                raise RuntimeError("正在处理存档或启动")
            if self.started:
                raise RuntimeError("实例已启动，不能重复输入任务清单")
            self._starting = True
            self.last_error = ""
            stale = self._has_run_outputs()
            if stale:
                self._archive_outputs("stale")
                self.seq = 0
                self.log = []
                self.decisions = []
                self.replay_dir.mkdir(parents=True, exist_ok=True)
            self._run_seq += 1
            self.run_id = f"{self.instance_id}-R{self._run_seq:02d}"
            self.run_files_from = time.time()  # 产物列表只认这之后写入的文件
            use_llm = (not self.mock and self.auto_deps
                       and (self._cli is not None or os.getenv("IDE_FLOW_LLM", "1").strip().lower()
                            not in {"0", "false", "off", "no"}))
            req_out = self.out_dir / "requirements"
            list_version = self.list_version
            cli_provider = self._cli
            instance_id = self.instance_id
        attempt_log: list[dict] = []
        plan_started_at = now_iso()
        try:
            try:
                entry = parse_start(data, req_out, list_version,
                                    use_llm=use_llm, provider=cli_provider,
                                    attempt_log=attempt_log)
            except Exception as exc:
                self._record_plan_generation(attempt_log, started_at=plan_started_at,
                                             status="failed", error=exc,
                                             request_meta=request_meta)
                raise
            self._record_plan_generation(
                attempt_log, started_at=plan_started_at, status="ok",
                plan_id=entry.plan_id, spec_ref=(entry.plan or {}).get("spec_ref"),
                request_meta=request_meta)
            tasks, spec_obj = entry.tasks, entry.spec
            if self.checkpoint_store and spec_obj and spec_obj.get("status") == "confirmed":
                with self.lock:
                    self.spec = spec_obj
                    self.spec_version = entry.spec_version
                    atomic_write(self.upload_path, raw)
                    atomic_write(self.out_dir / "spec.json", json.dumps(spec_obj, ensure_ascii=False).encode())
                    self._auto_checkpoint("spec_confirmed")
            spec_version, requirement, pm_summary = entry.spec_version, entry.requirement, entry.summary
            if spec_obj:
                try:
                    from import_provenance import record_import
                    record_import(self.out_dir, spec_obj, raw,
                                  source="requirement_entry1" if requirement else "entry2_import",
                                  workspace=self.out_dir)
                except OSError:
                    pass
            plan_id = entry.plan_id or f"PLAN-{instance_id}"
            if not re.fullmatch(r"PLAN-[A-Za-z0-9_-]+", plan_id):
                raise ValueError("计划 ID 格式无效")
            plan = entry.plan or {"spec_ref": None, "tasks": tasks, "created_at": now_iso()}
            version = plan.get("version", 1)
            if type(version) is not int or version < 1:
                raise ValueError("计划版本必须是正整数")
            plan = {**plan, "plan_id": plan_id, "version": version, "status": "validated"}
            edges, summary, layers, order = self._build_plan_graph(tasks)
            plan_review = self._review(spec_obj, plan)
            with self.lock:
                if self.started:
                    raise RuntimeError("实例已启动，不能重复输入任务清单")
                self.last_error = ""
                self.plan_review = plan_review
                self.plan, self.spec = plan, spec_obj
                self.plan_id, self.list_version = plan_id, entry.list_version
                self.spec_version = spec_version
                self.auto_execute = self.auto_exec

                self.tasks = {
                    task["task_id"]: {**task, "status": "pending", "attempts": 0,
                                      "kind": task.get("kind") or "code",
                                      "started_at": None, "finished_at": None}
                    for task in tasks
                }
                self.edges, self.layers, self.order = edges, layers, order
                self.analysis_summary = f"{pm_summary}｜{summary}".strip("｜") if pm_summary else summary
                self.started = True
                self._emit_test_policy(tasks)
                if self._project:
                    store, pid = self._project
                    atomic_write(store.upload(pid), raw)
                else:
                    self.upload_path.parent.mkdir(parents=True, exist_ok=True)
                    self.upload_path.write_bytes(raw)
                self._checkpoint_replay(0, now_iso())
                self.emit("system", "instance", self.instance_id, "created",
                          f"实例创建，绑定计划 {self.plan_id}（规格 {spec_version}）"
                          if self.plan_id else f"实例创建，绑定规格 {spec_version}")
                if requirement:
                    self.emit("system", "task_list", f"TL-{self.list_version}",
                              "requirement_parsed",
                              f"PM Agent 拆解需求为 {len(tasks)} 个任务：{pm_summary or requirement[:40]}")
                self.emit("system", "task_list", f"TL-{self.list_version}",
                          "dependency_confirmed",
                          f"确认 {len(edges)} 条依赖边（AI 分析：{summary or '无'}）")
                self.emit("system", "graph", self.graph_id, "graph_built",
                          f"建图完成：{len(tasks)} 个任务、{len(layers)} 个并行组、无环")
                self._publish_plan_for_approval()
                return self.snapshot()
        except SpecGateError:
            raise
        except Exception as exc:
            with self.lock:
                self.last_error = str(exc)
                try:
                    self.save()
                except OSError:
                    pass
            raise
        finally:
            with self.lock:
                self._starting = False
                self._idle.notify_all()

    def _build_plan_graph(self, tasks):
        try:
            edges, summary = analyze(tasks, self.mock, use_model=self.auto_deps, provider=self._cli)
        except SystemExit as exc:
            raise RuntimeError(str(exc)) from None
        layers, order = topo_layers([task["task_id"] for task in tasks], edges)
        return edges, summary, layers, order

    def _review(self, spec, plan):
        if spec is None:
            return None
        # 模型高风险建议策略：模型未标级时按 minor 提示；明确标 high/blocking/critical
        # 的建议升级为阻断项，由人工在计划门决定是否退回，不再静默当普通建议。
        review = review_plan(spec, plan)
        if self._cli and self.auto_deps:
            extra = self._provider(
                '检查计划的规格覆盖、依赖与风险。只输出 {"summary":"简评","issues":[{"message":"建议"}]}。',
                json.dumps({"spec": spec, "plan": plan}, ensure_ascii=False), request_id="plan_review")
            if not isinstance(extra, dict):
                extra = {"summary": str(extra or ""), "issues": []}
            raw_issues = extra.get("issues", [])
            if isinstance(raw_issues, str):
                raw_issues = [raw_issues]
            if not isinstance(raw_issues, list):
                raw_issues = []
            summary = extra.get("summary", "")
            review["summary"] = summary if isinstance(summary, str) else str(summary or "")
            for row in raw_issues:
                message = ""
                if isinstance(row, str):
                    message = row
                elif isinstance(row, dict):
                    for key in ("message", "issue", "detail", "description",
                                "suggestion", "text", "title"):
                        value = row.get(key)
                        if isinstance(value, str) and value.strip():
                            message = value
                            break
                    if not message and row:
                        message = json.dumps(row, ensure_ascii=False)
                elif row is not None:
                    message = str(row)
                message = message.strip()
                if not message:
                    continue
                severity = _model_issue_severity(row)
                review["issues"].append({"code": "CLI_REVIEW", "severity": severity,
                                         "source": "model", "message": message[:500]})
                review["counts"][severity] = review["counts"].get(severity, 0) + 1
                review["counts"]["total"] += 1
            review["policy"] = {"model_default": "minor",
                                "model_high_risk": "blocking",
                                "rule": "模型明确标记 high/blocking/critical 的风险建议升级为阻断项"}
        return review

    def _publish_plan_for_approval(self) -> None:
        if self.spec is not None:
            spec_json = json.dumps(self.spec, ensure_ascii=False, indent=2)
            for name in ("spec.json", f"spec.v{self.spec['version']}.json"):
                (self.out_dir / name).write_text(spec_json, encoding="utf-8")
            review = self.plan_review
            (self.out_dir / "plan_review.json").write_text(
                json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
            blocking = int((review.get("counts") or {}).get("blocking") or 0)
            self.emit("system", "plan", self.plan_id, "plan_validated",
                      f"计划质量检查：{len(review['issues'])} 个问题（阻断 {blocking} 项）"
                      if review["issues"] else "计划质量检查通过")
        self._open_gate("plan_approval", self.plan_id,
                        f"计划 {self.plan_id} v{self.plan['version']} 待批准")
        self.save(update_graph=True)
        self._write_plan_artifacts(self.plan)
        self._auto_checkpoint("plan_ready")

    def _waiting_for_plan(self) -> bool:
        return bool(self.waiting_on and self.waiting_on["gate_type"] == "plan_approval")

    # ----- 队列与处理 -----

    def enqueue(self, packet: dict) -> int:
        if (packet.get('type') == 'ai_report' and not self.mock and self.spec
                and not packet.get('dispatch_id')):
            raise ValueError('DISPATCH_REQUIRED: 外部回报必须包含当前 dispatch_id')
        if (packet.get("type") == "human_op" and packet.get("action") == "approve"
                and "plan_id" not in packet and "plan_version" not in packet):
            with self.lock:
                if self._waiting_for_plan():
                    packet = {**packet, "plan_id": self.plan_id,
                              "plan_version": self.plan["version"]}
        priority = PRIORITIES.get(str(packet.get("priority", "medium")), 1)
        with self.lock:
            if self._closed:
                raise RuntimeError("实例已关闭")
            self._check_project_pause(packet)
            self.queue.put((priority, next(self._tick), self._generation, packet))
        return self.queue.qsize()

    def _worker(self) -> None:
        while True:
            _, _, generation, packet = self.queue.get()
            try:
                with self.lock:
                    self._idle.wait_for(lambda: self._closed or not self._checkpointing)
                    if self._closed:
                        return
                    if generation != self._generation:
                        continue
                    if packet is None:
                        self._dispatch_ready()
                    else:
                        self.process(packet)
                    self.last_error = ""
                    self.save(update_graph=bool(packet and packet.get("type") == "change"))
            except Exception as exc:  # 处理失败留在 last_error，等待人工介入
                self.last_error = str(exc)
                print(f"数据包处理失败：{exc}")
            finally:
                with self.lock:
                    self.queue.task_done()
                    self._idle.notify_all()

    def _check_project_pause(self, packet):
        if (self._project and self.global_paused and not
                (packet.get("type") == "human_op" and packet.get("action") in {"resume_all", "pause_all"})):
            raise RuntimeError("请先恢复工程")

    def process(self, packet: dict) -> None:
        if not self.started:
            raise ValueError("实例尚未启动，请先 POST /api/start")
        kind = str(packet.get("type") or "")
        self._check_project_pause(packet)
        if kind == "ai_report":
            self._ai_report(packet)
        elif kind == "human_op":
            self._human_op(packet)
        elif kind == "change":
            if self._waiting_for_plan():
                raise ValueError("计划批准前不能变更或派发任务")
            self._apply_change(packet)
        else:
            raise ValueError(f"未知数据包类型：{kind}")

    def _ai_report(self, packet: dict) -> None:
        task_id = str(packet.get("task_id") or "")
        if task_id in self._package_inflight:
            raise ValueError("OCC_BATCH_IN_PROGRESS")
        task = self.tasks.get(task_id)
        if not task:
            raise ValueError(f"AI 回报引用了不存在的任务：{task_id}")
        self._require_known_process(task)
        attempt = task.get('execution') or {}
        supplied = packet.get('dispatch_id')
        if supplied and supplied != attempt.get('dispatch_id'):
            raise ValueError('STALE_DISPATCH: 回执属于旧执行尝试')
        if supplied and task['status'] == 'done' and attempt.get('status') in {'succeeded', 'acknowledged'}:
            return
        if task["status"] != "running":
            raise ValueError(
                f"任务 {task_id} 当前状态为 {task['status']}，只有 running 的 AI 任务可以回报")
        detail = str(packet.get("detail") or "")
        if str(packet.get("result")) == "done":
            evidence = self._execute_task(task)
            task["last_error"] = ""
            self._finish_task(task, evidence, failure_detail=detail)
        else:
            task["attempts"] += 1
            task["last_error"] = (detail or "执行失败")[:400]
            if task["attempts"] <= MAX_RETRY and (self.global_paused or task_id in self.paused):
                task["status"] = "pending"
            elif task["attempts"] <= MAX_RETRY:
                if attempt:
                    attempt.update(status='failed', process_state='exited', finished_at=now_iso())
                    self._persist_attempt(task)
                self._begin_attempt(task)
                task["repair_round"] = int(task.get("repair_round", 0)) + 1
                self.emit("ai", "task", task_id, "task_self_heal",
                          f"第 {task['repair_round']}/{MAX_RETRY} 轮定向自修：{task['last_error']}")
                self.emit("ai", "task", task_id, "task_retried",
                          f"{detail or '执行失败'}，第 {task['attempts']} 次自动重试")
                self.emit("system", "task", task_id, "task_dispatched",
                          f"重新派发 {task['name']}")
                restarted = self.emit("system", "task", task_id, "task_started",
                                      f"任务 {task_id} 重新开始")
                task["started_at"] = restarted["ts"]
            else:
                evidence = self._execute_task(task, manual_failure=True, detail=detail)
                self._finish_task(task, evidence, failure_detail=detail,
                                  manual_failure=True)
        self._dispatch_ready()

    def _human_op(self, packet: dict) -> None:
        action = str(packet.get("action") or "")
        if action in {"pause_all", "resume_all"}:
            if self.status in {"completed", "blocked", "aborted", "error"}:
                raise ValueError("实例已结束")
            paused = action == "pause_all"
            if not paused and self._draining:
                raise RuntimeError("工程切换中，不能恢复执行")
            if not paused:
                self._resume_iteration()
            if self.global_paused != paused or (not paused and self._execution_held):
                self._execution_held = False
                self.global_paused = paused
                self.interrupted = False
                operator = packet.get("operator") or "demo"
                self.emit(f"human:{operator}", "instance", self.instance_id,
                          "instance_paused" if paused else "instance_resumed",
                          "暂停实例" if paused else "继续实例")
                if not paused:
                    self._dispatch_ready()
                    if self.auto_execute and not self._waiting_for_plan():
                        self._start_auto_executor()
                    self._auto_wakeup.set()
            return
        if action in {"pause", "resume"}:
            self._pause_op(packet, action)
            return
        if action != "retry" and (
                self._waiting_for_plan() or "plan_id" in packet
                or "plan_version" in packet or action == "return"):
            self._plan_op(packet)
            return
        if action not in {"approve", "reject", "skip", "retry"}:
            raise ValueError(f"非法人工操作：{action}")
        reason = str(packet.get("reason") or "")
        if action in {"reject", "skip"} and not reason.strip():
            raise ValueError("驳回或跳过必须填写理由")
        operator = str(packet.get("operator") or "demo")
        gate = self.pending_gates[0] if self.pending_gates else None
        if gate is None:
            if (self.status == "delivery_pending" and self.delivery
                    and self.delivery["status"] == "draft" and action in {"approve", "reject"}):
                self._decide_delivery(action, reason, operator, expected_evidence=packet.get('evidence_hash'))
                return
            req_tid = str(packet.get("task_id") or "")
            req_task = self.tasks.get(req_tid)
            if (action == "retry" and req_tid.startswith("FR-R")
                    and isinstance(req_task, dict) and req_task.get("status") == "failed"):
                self._record_decision("approve", req_tid, reason or "人工重试最终评审返修", operator, "task")
                self.tasks.pop(req_tid, None)
                self.order = [tid for tid in self.order if tid != req_tid]
                self.layers = [
                    layer for layer in ([t for t in row if t != req_tid] for row in self.layers)
                    if layer
                ]
                self._final_review_round = max(0, self._final_review_round - 1)
                self.delivery_checks = None
                if self._assembled and (self._build or {}).get("mode") == "agentic":
                    agentic_executor.refresh_agentic_g1(self.out_dir)
                self.status = "running"
                self.emit(f"human:{operator}", "task", req_tid, "task_reopened",
                          f"人工重试最终评审返修 {req_tid}，重新执行交付检查与返修")
                self._maybe_complete()
                return
            raise ValueError("当前没有等待中的人工节点")
        task_id = gate["object_id"]
        if gate['gate_type'] == 'baseline_approval':
            raise ValueError('BASELINE_APPROVAL_REQUIRED: 请使用独立基线审批接口')
        task = self.tasks.get(task_id)
        if action == "approve" and task and "_repair_proposal" in task:
            action = "retry"
        recheck = gate["gate_type"].startswith("t_acc_") or gate["gate_type"] == "scaffold_failed"
        if recheck and action == "retry":
            action = "approve"
        if action == "retry" and (
                gate["gate_type"] != "task_failed" or not task
                or task["status"] not in {"failed", "pending"} or packet.get("task_id", task_id) != task_id):
            raise ValueError("只能重试队首失败人工门对应的任务")

        if recheck:
            target_type = "plan" if gate["gate_type"] == "scaffold_failed" else "task"
            decision = self._record_decision(action, task_id, reason, operator, target_type)
            self._gate_pop(decision["actor"], decision["decision_id"])
            if action != "approve":
                self.status = "blocked"
                self.emit(f"human:{operator}", "instance", self.instance_id, "human_gate_rejected", reason)
                return
            self.emit(f"human:{operator}", "instance", self.instance_id, "human_gate_exited",
                      f"人工授权重新检查 {task_id}")
            self.status = "running"
            if gate["gate_type"] == "scaffold_failed":
                self._prepare_project()
                if self.pending_gates:
                    return
                self._freeze_inputs()
                if self.auto_execute:
                    self._start_auto_executor()
            self._dispatch_ready()
            return

        self.status = "running"
        if task:
            task["status"] = {"approve": "done", "reject": "blocked",
                              "skip": "skipped", "retry": "pending"}[action]
        # v2 决策枚举使用 approve 记录人工授权，具体操作由理由和事件保留。
        decision_action = action
        decision_reason = reason
        if action == "retry":
            decision_action = "approve"
            decision_reason = f"批准重试：{reason}" if reason else "批准重试"
            task["finished_at"] = None
            task["attempts"] += 1
        decision = self._record_decision(decision_action, task_id, decision_reason, operator)
        if action == "retry" and task.get("kind") == "test" and task.get("repair_round"):
            task["_approved_retry"] = {**task.pop("_repair_proposal", {}),
                                       "decision_id": decision["decision_id"], "reason": decision_reason}
        self._gate_pop(decision["actor"], decision["decision_id"])
        if self.pending_gates:
            self.status = "waiting_human"
            nxt = self.pending_gates[0]
            self.emit("system", "instance", self.instance_id, "human_gate_entered",
                      f"下一个人工门：{nxt['gate_type']} {nxt['object_id']}")
        exited = self.emit(f"human:{operator}", "instance",
                           self.instance_id, "human_gate_exited",
                           f"{action} {task_id}" + (f"：{reason}" if reason else ""))
        if task and action in {"reject", "skip"}:
            task["finished_at"] = exited["ts"]
        if task and action == "approve":
            done = self.emit(f"human:{operator}", "task", task_id,
                             "task_done", f"人工确认完成 {task['name']}")
            task["finished_at"] = done["ts"]
        if action == "reject":
            self._cascade_blocked(task_id)
        if action == "retry":
            self.emit(f"human:{operator}", "task", task_id, "task_retried",
                      decision_reason)
        self._dispatch_ready()
        if action == "retry":
            self._auto_wakeup.set()

    def _pause_op(self, packet: dict, action: str) -> None:
        """暂停/恢复单个任务：暂停期间不派发，任务状态保持不变。"""
        task_id = str(packet.get("task_id") or "")
        task = self.tasks.get(task_id)
        if not task:
            raise ValueError(f"暂停/恢复引用了不存在的任务：{task_id}")
        operator = str(packet.get("operator") or "demo")
        if action == "pause":
            if task["status"] in TERMINAL or task["status"] in {"failed", "blocked"}:
                raise ValueError(f"任务 {task_id} 已结束，不能暂停")
            self.paused.add(task_id)
            self.emit(f"human:{operator}", "task", task_id, "task_paused",
                      f"暂停 {task['name']}，恢复前不再派发")
        else:
            if task_id not in self.paused:
                raise ValueError(f"任务 {task_id} 未处于暂停状态")
            self.paused.discard(task_id)
            row = task.get("execution") or {}
            if task.get("status") in {"running", "pending"} and row.get("process_state") == "unknown":
                row["process_state"] = "exited"
                task["status"] = "pending"
            self.emit(f"human:{operator}", "task", task_id, "task_resumed",
                      f"恢复 {task['name']}")
            self._dispatch_ready()
            self._ensure_auto_executor()

    def _agentic_runner(self, stage, task_id):
        # CLI runs under the workspace lock. Never acquire the scheduler lock here.
        def run(out_dir, prompt, timeout):
            return self._provider("", prompt, request_id=f"{stage}:{task_id}",
                                  agentic_call=lambda: agentic_executor._run_cli(
                                      out_dir=out_dir, prompt=prompt, timeout=timeout))
        return run

    def _provider(self, system, user, request_id=None, *, agentic_call=None):
        with self._model_lock:
            if self.model_calls >= self.model_budget:
                raise ProviderUnavailable('budget', 'MODEL_BUDGET_EXHAUSTED: 本轮模型调用额度已耗尽')
            self.model_calls += 1
            sequence = self.model_calls
        request = str(request_id or 'codegen')
        stage = request.split(':', 1)[0]
        role = {'profile': 'product_profile', 'deps': 'spec_parse'}.get(stage, stage)
        input_hash = hashlib.sha256(
            (str(system) + '|' + str(user)).encode('utf-8')).hexdigest()
        started_at = now_iso()
        started = time.perf_counter()
        config_box = {'value': None}

        def record(status, reply=None, error=''):
            rendered = ''
            if reply is not None:
                rendered = reply if isinstance(reply, str) else json.dumps(
                    reply, ensure_ascii=False, sort_keys=True)
            config = config_box.get('value')
            entry = {
                'call_id': f'CALL-{sequence:04d}',
                'run_id': self.run_id or self.instance_id, 'plan_id': self.plan_id or '',
                'request_id': request_id, 'stage': stage, 'role': role,
                'task_id': request.split(':', 1)[1] if ':' in request else '',
                'provider': ('agentic_cli' if agentic_call else 'cli' if self._cli is not None else
                             getattr(self.provider, 'name', type(self.provider).__name__)
                             if self.provider is not None else 'api'),
                'model': ((config or {}).get('model') if isinstance(config, dict)
                          else getattr(self.provider, 'model', '') or ''),
                'cli_session': str(getattr(self._cli, 'session_id', '') or ''),
                'input_sha256': input_hash,
                'output_sha256': (hashlib.sha256(rendered.encode('utf-8')).hexdigest()
                                  if rendered else ''),
                'output_chars': len(rendered), 'status': status, 'error': error[:300],
                'started_at': started_at,
                'duration_ms': max(0, int((time.perf_counter() - started) * 1000)),
            }
            with self._model_lock:
                self.model_call_log.append(entry)
                if len(self.model_call_log) > 500:
                    del self.model_call_log[:-500]

        call_id = f'CALL-{sequence:04d}'
        task_id = request.split(':', 1)[1] if ':' in request else ''
        if self.started and not agentic_call:
            self.emit('system', 'model_call', call_id, 'model_call_started',
                      f'调用模型：{role}（{task_id or stage}）')
        try:
            if agentic_call:
                reply = agentic_call()
                config_box['value'] = {"model": reply.get("model", "")}
                if reply.get("exit_code") != 0:
                    record("error", reply=reply, error=f"exit_code={reply.get('exit_code')}")
                    return reply
            elif self._cli is not None:
                reply = self._cli(system, user, request_id=request_id)
            elif self.provider is not None:
                reply = self.provider(system, user, request_id=request_id)
            else:
                config_box['value'] = resolve_connection(role, DEFAULT_BASE_URL, _model_candidates())
                reply = chat_json(system, user, config_box['value'])
        except (Exception, SystemExit) as exc:
            record('error', error=f'{type(exc).__name__}: {exc}')
            if self.started and not agentic_call:
                self.emit('system', 'model_call', call_id, 'model_call_failed',
                          f'模型调用失败：{role}（{type(exc).__name__}）')
            raise
        record('ok', reply=reply)
        if self.started and not agentic_call:
            self.emit('system', 'model_call', call_id, 'model_call_finished',
                      f'模型返回：{role}（{task_id or stage}）')
        return reply

    def _prepare_project(self):
        spec = self.spec or {}
        mode = self._execution_mode or ("agentic" if agentic_executor.is_agentic_mode() else "legacy")
        agentic = mode == "agentic"
        if (self.mock or not self.codegen or spec.get("status") != "confirmed"
                or not spec.get("modules") or not spec.get("acceptance")
                or (not agentic and (self.out_dir / "scaffold_contract.json").exists() and not self._prepare_revision)
                or not (agentic or self._cli or self.provider or _codegen_enabled())):
            return
        self._execution_mode = mode
        out_dir = self.out_dir
        use_paired = True
        provider = self._provider
        released = self._release_lock_if_owned(self.lock)
        try:
            if workbench_tacc.read(out_dir / "spec.json") != spec:
                raise ValueError("落盘规格与批准版本不符")
            def _emit_profile_retry(attempt_no: int, error_text: str, scope: str) -> None:
                detail = f"产品画像第 {attempt_no} 次校验未通过（定点补丁 {scope}）：{error_text}"[:500]
                with self.lock:
                    self.emit("system", "scaffold", self.plan_id,
                              "profile_validation_failed", detail)

            if agentic:
                build = agentic_executor.prepare_agentic(
                    out_dir, spec, web_quality_policy=self.web_quality_policy)
            else:
                build = workbench_tacc.prepare(out_dir, spec, provider,
                                               use_paired=use_paired,
                                               on_retry=_emit_profile_retry)
            build["baseline_scope"] = (self._build or {}).get("baseline_scope") or uuid4().hex
            if self._upgrade:
                build['upgrade_from'] = self._upgrade['old_spec']
            if self._prepare_revision:
                for task in self.tasks.values():
                    if task.get('status') != 'done' or task.get('kind') != 'code':
                        continue
                    module = match_module(build['scaffold'], task)
                    if module:
                        if agentic or str(module.get('language') or 'python') != 'python':
                            build['done'].append(module['module_id'])
                            continue
                        source = workbench_tacc.testgen.build_unit_test_source(
                            module, build['plan'][module['module_id']])
                        test_path = file_scope.resolve_inside(self.out_dir, module['test_file'])
                        test_path.parent.mkdir(parents=True, exist_ok=True)
                        if not test_path.exists():
                            test_path.write_text(source, encoding='utf-8', newline='\n')
                        build['done'].append(module['module_id'])
                if agentic:
                    with self.lock:
                        self._assemble_if_ready(build)
                elif len(build['done']) == len(build['scaffold']['modules']):
                    workbench_tacc.assemble_project(
                        out_dir, spec, build['scaffold'], build['profile'],
                        case_mapping=build['cases'])
                self._prepare_revision = False
        except (Exception, SystemExit) as exc:
            if released:
                self._reacquire_lock(self.lock, released)
                released = 0
            detail = f"自动装配准备失败：{type(exc).__name__}: {exc}"[:400]
            self.emit("system", "scaffold", self.plan_id, "scaffold_failed", detail)
            self._open_gate("scaffold_failed", self.plan_id, detail, reason=detail)
            return
        finally:
            if released:
                self._reacquire_lock(self.lock, released)
        self._build = build
        self._emit_test_policy(list(self.tasks.values()))

    def _plan_op(self, packet: dict) -> None:
        if not self._waiting_for_plan():
            raise ValueError("当前没有待批准的计划")
        plan = self.plan
        action = packet.get("action")
        if action == "return" or "plan_id" in packet or "plan_version" in packet:
            version = packet.get("plan_version")
            if (packet.get("plan_id") != self.plan_id or type(version) is not int
                    or version != plan["version"]):
                raise ValueError("计划 ID 或版本已变更，请刷新后再操作")
        operator = str(packet.get("operator") or "demo")
        if action == "approve":
            auth = (self._upgrade or {}).get("feature_authorization")
            if auth is not None:
                if workbench_tacc.read(self.out_dir / "plan.json") != plan:
                    raise ValueError("INPUT_VERSION_STALE: published plan changed")
                execution.execution_input_pin(self.spec, plan,
                                              scaffold_contract.build_scaffold_contract(self.spec), auth)
            plan["status"] = "approved"
            self._write_plan_artifacts(plan)
            decision = self._record_decision("approve", self.plan_id, "", operator,
                                             target_type="plan",
                                             target_version=plan["version"])
            self._gate_pop(decision["actor"], decision["decision_id"])
            self.status = "running"
            self.emit(f"human:{operator}", "instance", self.instance_id, "human_gate_exited",
                      f"计划 {self.plan_id} v{plan['version']} 已批准")
            self._prepare_project()
            if self.pending_gates:
                return
            self._freeze_inputs()
            self._dispatch_ready()
            if self.auto_execute:
                self._start_auto_executor()
            return
        if action != "return":
            raise ValueError("待批准计划只接受批准或定向退回")
        self._return_plan(packet, operator)

    def _return_plan(self, packet: dict, operator: str) -> None:
        target = packet.get("return_to")
        reason = str(packet.get("reason") or "").strip()
        if target not in {"spec", "plan"} or not reason:
            raise ValueError("退回必须指定 spec 或 plan 并填写理由")
        old_plan, old_spec = self.plan, self.spec
        spec = old_spec
        if target == "spec":
            if old_spec is None:
                raise ValueError("本次运行没有可退回的规格正文")
            spec = reviewed_replacement(old_spec, packet.get("spec"), check_continuity=bool(self._upgrade))

        if spec is None:
            plan = {**old_plan, "created_at": now_iso()}
        else:
            parallel = old_plan.get("max_parallel", 2)
            if self._cli and self.auto_deps:
                plan = plan_from_spec_llm(spec, plan_id=self.plan_id, max_parallel=parallel,
                                          provider=self._cli)
            else:
                plan = plan_from_spec(spec, plan_id=self.plan_id, max_parallel=parallel)
        plan = {**plan, "version": old_plan["version"] + 1, "status": "validated"}
        auth = (self._upgrade or {}).get("feature_authorization")
        if auth is not None:
            if target == "spec" and validate_spec_upgrade_continuity(old_spec, spec)["removed_modules"]:
                raise ValueError("SPEC_APPROVAL_REQUIRED")
            plan, auth = change_control.compile_feature_plan(spec, plan, auth["feature_id"])
        tasks, _ = normalize_tasks(plan)
        edges, summary, layers, order = self._build_plan_graph(tasks)
        self.plan_review = self._review(spec, plan)
        artifact = old_spec if target == "spec" else old_plan
        target_id = artifact["spec_id"] if target == "spec" else self.plan_id
        decision = self._record_decision("return", target_id, reason, operator,
                                         target_type=target,
                                         target_version=artifact["version"],
                                         return_to=target)
        self._gate_close(decision["actor"], decision["decision_id"])
        self.emit(f"human:{operator}", target, target_id, f"{target}_returned",
                  f"{target_id} v{artifact['version']} 已退回：{reason}")
        if auth is not None:
            self._upgrade["feature_authorization"] = auth
        self.plan, self.spec = plan, spec
        if spec is not None:
            self.spec_version = f"v{spec['version']}"
        self.tasks = {task["task_id"]: {**task, "status": "pending", "attempts": 0} for task in tasks}
        self.edges, self.layers, self.order = edges, layers, order
        self.analysis_summary = summary
        self.graph_id = self._bump(self.graph_id, "G-v")
        self._publish_plan_for_approval()

    def _record_decision(self, action: str, target_id: str, reason: str,
                         operator: str, target_type: str = "task",
                         target_version: int = 1, return_to: str | None = None) -> dict:
        decision = {
            "decision_id": f"DEC-{len(self.decisions) + 1:04d}",
            "target_type": target_type,
            "target_id": target_id,
            "target_version": target_version,
            "action": action,
            "actor": f"human:{operator}",
            "created_at": now_iso(),
        }
        if reason:
            decision["reason"] = reason
        if return_to:
            decision["return_to"] = return_to
        self.decisions.append(decision)
        with self.decisions_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(decision, ensure_ascii=False) + "\n")
        self.emit(f"human:{operator}", "decision", decision["decision_id"],
                  "decision_recorded", f"{action} {target_id}" + (f"：{reason}" if reason else ""))
        return decision

    def _cascade_blocked(self, root: str) -> list[str]:
        """驳回后把下游未开始的任务一并置为 blocked，避免工作流静默卡死。"""
        queue, blocked = [root], []
        while queue:
            current = queue.pop(0)
            for edge in self.edges:
                if edge["from"] != current or edge.get("type") not in BLOCKING_EDGE_TYPES:
                    continue
                child_id, child = edge["to"], self.tasks[edge["to"]]
                if child["status"] != "pending":
                    continue
                child["status"] = "blocked"
                child["attempts"] = 0
                blocked.append(child_id)
                self.emit("system", "task", child_id, "task_blocked",
                          f"上游 {current} 已驳回，任务 {child['name']} 置为 blocked")
                queue.append(child_id)
        return blocked

    # ----- 变更与增量重排 -----

    def _apply_change(self, packet: dict) -> None:
        summary = str(packet.get("summary") or "").strip()
        change_id = str(packet.get("change_id") or f"CR-{datetime.now():%Y%m%d%H%M%S}")
        change_type = str(packet.get("change_type") or "task")
        if packet.get("reopen"):
            self._reopen_tasks([str(item) for item in packet["reopen"]],
                               change_id, summary)
            return
        if packet.get("tasks") is not None:
            summary = summary or "人工调整任务与依赖"
            self.emit("human:demo", "change_request", change_id, "change_submitted",
                      f"人工调整提交（{change_type}）：{summary}")
            self._apply_manual_graph(packet["tasks"], packet.get("edges") or [],
                                     change_id)
            return
        if not summary:
            raise ValueError("变更包缺少 summary")
        self.emit("human:demo", "change_request", change_id, "change_submitted",
                  f"变更提交（{change_type}）：{summary}")

        if change_type == "repair":
            return  # 无指定目标时只登记返修意见，不擅自改图
        impact = self._impact_analysis(summary)
        if (impact["impacted_task_ids"] or impact["new_tasks"]) and (
                self.delivery is not None or self.status in {"blocked", "completed", "delivery_pending"}):
            self._prepare_rework(save_checkpoint=True)
        self.emit("human:demo", "change_request", change_id, "change_confirmed",
                  f"变更确认：影响 {len(impact['impacted_task_ids'])} 个任务，"
                  f"新增 {len(impact['new_tasks'])} 个任务、{len(impact['new_edges'])} 条依赖")

        if change_type == "spec":
            self.spec_version = self._bump(self.spec_version, "v")
            self.emit("system", "spec", "SPEC-2026-002", "baseline_refrozen",
                      f"规格升版至 {self.spec_version}，旧基线 superseded")
        self.list_version = self._bump(self.list_version, "v")
        self.graph_id = self._bump(self.graph_id, "G-v")

        reset = []
        for task_id in impact["impacted_task_ids"]:
            task = self.tasks[task_id]
            if task["status"] not in TERMINAL:
                task["status"] = "pending"
                task["attempts"] = 0
                reset.append(task_id)
        for task in impact["new_tasks"]:
            self.tasks[task["task_id"]] = {**task, "status": "pending", "attempts": 0}

        merged = self.edges + impact["new_edges"]
        self.edges = list({(e["from"], e["to"], e["type"]): e for e in merged}.values())
        self.layers, self.order = topo_layers(list(self.tasks), self.edges)
        self.emit("system", "graph", self.graph_id, "replan_done",
                  f"增量重排完成：重置 {len(reset)} 个任务，"
                  f"当前 {len(self.tasks)} 个任务、{len(self.layers)} 个并行组")
        self._dispatch_ready()

    def _prepare_rework(self, *, save_checkpoint: bool = True) -> None:
        """返修/变更重开前保存检查点，清空旧交付并恢复运行态。"""
        if save_checkpoint and self.checkpoint_store and self._project:
            cp = self._auto_checkpoint("pre_repair")
            if not cp or not cp.get("checkpoint_id"):
                raise RuntimeError("CHECKPOINT_REQUIRED")
        self._verification_pin = self.delivery_checks = None
        self._delivery_checkpointed = False
        if self.delivery is not None:
            self.delivery_seq = max(self.delivery_seq, self._infer_delivery_seq())
            self.delivery = None
            for row in self.gate_log:
                if row.get("pending") and row.get("gate_type") == "delivery_confirm":
                    row.update({"pending": False, "exited_at": now_iso(), "actor": "system"})
        if not self.pending_gates and not self.global_paused:
            self.status = "running"

    def _ensure_auto_executor(self) -> None:
        """在自动执行模式下，确保恢复/重开后的 AI 任务有活跃执行线程消费。"""
        if (self.started and self.auto_execute and not self.global_paused
                and not self._waiting_for_plan()
                and self.status not in TERMINAL_INSTANCE_STATUSES | {"delivery_pending"}):
            self._start_auto_executor()
            self._auto_wakeup.set()

    def _reopen_tasks(self, task_ids: list[str], change_id: str, summary: str, *, prepared=False) -> None:
        """把已终态任务重置回 pending，重新进入调度（变更/返工入口）。"""
        targets = []
        for task_id in task_ids:
            task = self.tasks.get(task_id)
            if not task:
                raise ValueError(f"恢复操作引用了不存在的任务：{task_id}")
            if task["status"] not in {"blocked", "failed", "done", "skipped"}:
                continue
            if task_id not in targets:
                targets.append(task_id)
        if not targets:
            raise ValueError("没有可重新打开的任务（blocked / failed / done / skipped）")

        if not prepared:
            self._prepare_rework()
        reopened = []
        for task_id in targets:
            task = self.tasks[task_id]
            # Confirmed rework (prepared=True: /api/change/confirm or feedback apply)
            # and manual T-ACC-R* repairs close stale task_failed gates up front;
            # legacy /api/events change-reopen keeps failure review separate from delivery.
            if prepared or (task.get("suggested_role") == "human" and task_id.startswith("T-ACC-R")):
                for gate in list(self.pending_gates):
                    if gate["object_id"] == task_id and gate["gate_type"] == "task_failed":
                        self._gate_close("human:web", row=gate)
            task["status"] = "pending"
            task["attempts"] = 0
            self.paused.discard(task_id)
            exec_row = task.get("execution")
            if isinstance(exec_row, dict) and exec_row.get("process_state") == "unknown":
                exec_row["process_state"] = "exited"
            if summary:
                existing_ctx = task.get("change_context")
                if not isinstance(existing_ctx, dict) or existing_ctx.get("change_id") != change_id:
                    task["change_context"] = {
                        "change_id": change_id,
                        "summary": summary,
                    }
            reopened.append(task_id)
        if not self.pending_gates and self.status == "waiting_human" and not self.global_paused:
            self.status = "running"

        self.list_version = self._bump(self.list_version, "v")
        self.graph_id = self._bump(self.graph_id, "G-v")
        self.emit("human:demo", "change_request", change_id, "change_submitted",
                  f"恢复提交：{summary or '恢复被阻塞任务'}")
        self.emit("system", "task", reopened[0], "task_reopened",
                  f"恢复 {len(reopened)} 个任务为 pending：{'、'.join(reopened)}")
        self.emit("system", "graph", self.graph_id, "replan_done",
                  f"恢复后重新调度：{len(self.tasks)} 个任务、{len(self.layers)} 个并行组")
        self._dispatch_ready()

    def _apply_manual_graph(self, raw_tasks, raw_edges, change_id: str) -> None:
        """采用人工提交的任务与依赖，校验后重算拓扑层和执行顺序。"""
        tasks, _ = normalize_tasks(raw_tasks)
        incoming = {task["task_id"]: task for task in tasks}
        protected, dropped = [], []
        for task_id in self.tasks:
            if task_id in incoming:
                continue
            if self.tasks[task_id]["status"] in TERMINAL:
                protected.append(task_id)
            else:
                dropped.append(task_id)

        merged = {}
        for task_id, task in incoming.items():
            old = self.tasks.get(task_id)
            merged[task_id] = {**task,
                               "status": old["status"] if old else "pending",
                               "attempts": old["attempts"] if old else 0}
        for task_id in protected:
            merged[task_id] = self.tasks[task_id]

        edges = validate_edges(raw_edges, set(merged))
        layers, order = topo_layers(list(merged), edges)
        if any(row["status"] not in TERMINAL for row in merged.values()) and (
                self.delivery is not None or self.status in {"blocked", "completed", "delivery_pending"}):
            self._prepare_rework(save_checkpoint=True)
        self.tasks, self.edges, self.layers, self.order = merged, edges, layers, order
        self.list_version = self._bump(self.list_version, "v")
        self.graph_id = self._bump(self.graph_id, "G-v")
        self.emit("human:demo", "change_request", change_id, "change_applied",
                  f"人工调整已采用：{len(merged)} 个任务、{len(edges)} 条依赖"
                  + (f"，删除 {len(dropped)} 个未终态任务" if dropped else "")
                  + (f"，保留 {len(protected)} 个已终态任务" if protected else ""))
        self.emit("system", "graph", self.graph_id, "replan_done",
                  f"按人工调整重排：{len(self.tasks)} 个任务、{len(self.layers)} 个并行组")
        self._dispatch_ready()

    def _impact_analysis(self, summary: str) -> dict:
        if self.mock:
            pending = [task_id for task_id in self.order
                       if self.tasks[task_id]["status"] == "pending"]
            return {"impacted_task_ids": pending, "new_tasks": [],
                    "new_edges": [], "summary": "mock 模式：仅重排未开始任务"}
        payload = {
            "change": summary,
            "tasks": [{"task_id": t["task_id"], "name": t["name"],
                       "deliverable": t["deliverable"], "status": t["status"]}
                      for t in self.tasks.values()],
            "edges": [{"from": e["from"], "to": e["to"], "type": e["type"]}
                      for e in self.edges],
        }
        last_error = None
        for attempt in range(1, 3):
            try:
                prompt = json.dumps(payload, ensure_ascii=False)
                data = (self._provider(IMPACT_PROMPT, prompt, request_id="impact")
                        if self._cli else chat_json(IMPACT_PROMPT, prompt))
                if self._cli and not isinstance(data.get("impacted_task_ids"), list):
                    raise CLIError("CLI_INVALID_IMPACT", "impact", "缺少 impacted_task_ids 数组")
                raw_new = data.get("new_tasks") or []
                new_tasks, _ = normalize_tasks(raw_new) if raw_new else ([], "")
                overlap = {t["task_id"] for t in new_tasks} & set(self.tasks)
                if overlap:
                    raise ValueError(f"新增任务编号冲突：{sorted(overlap)}")
                all_ids = list(self.tasks) + [t["task_id"] for t in new_tasks]
                new_edges = validate_edges(data.get("new_edges") or [], set(all_ids))
                topo_layers(all_ids, self.edges + new_edges)
                impacted = [str(x) for x in data.get("impacted_task_ids") or []]
                unknown = [x for x in impacted if x not in self.tasks]
                if unknown:
                    raise ValueError(f"影响集合含未知任务：{unknown}")
                return {"impacted_task_ids": impacted, "new_tasks": new_tasks,
                        "new_edges": new_edges,
                        "summary": str(data.get("summary") or "")}
            except (ValueError, KeyError, TypeError) as exc:
                last_error = exc
                print(f"  影响分析第 {attempt} 次校验未通过：{exc}")
        raise RuntimeError(f"影响分析连续 2 次未通过校验，转人工：{last_error}")

    @staticmethod
    def _bump(version: str, prefix: str) -> str:
        match = re.match(rf"({prefix})(\d+)\.(\d+)$", version)
        if not match:
            return f"{prefix}1.0"
        return f"{match.group(1)}{match.group(2)}.{int(match.group(3)) + 1}"

    # ----- 调度与状态 -----

    def _deps_done(self, task_id: str) -> bool:
        parents = {edge['from'] for edge in self.edges
                   if edge['to'] == task_id and edge.get('type') in BLOCKING_EDGE_TYPES}
        if not all(self.tasks[parent]['status'] in TERMINAL for parent in parents):
            return False
        if self._assembled:
            for parent in parents:
                verifier_id = parent + 'T'
                verifier = self.tasks.get(verifier_id)
                if verifier and verifier.get("historical_retained") is True:
                    continue
                if (verifier and verifier_id != task_id and self.tasks[parent].get('kind') == 'code'
                        and task_id != parent + 'R'):
                    if verifier.get('status') != 'done' or self._own_acceptance(verifier) != 'passed':
                        return False
        return True

    def _unit_spec(self, task: dict, *, check_file: bool = False) -> list[str] | str | None:
        contract = load_contract(self.out_dir) or {}
        module = match_module(contract, task)
        if task.get("feature_id") and len(task.get("design_refs", [])) > 1:
            return (contract.get("testing") or {}).get("unit_command")
        if module and module.get("test_file"):
            path = Path(module["test_file"])
            if check_file:
                # discover 在目标缺失时会以 0 个测试成功退出。
                target = (self.out_dir / path).resolve()
                if not target.is_relative_to(self.out_dir.resolve()) or not target.is_file():
                    raise ValueError(f"模块测试文件缺失或越界：{path}")
            return ["python", "-B", "-m", "unittest", "discover",
                    "-s", str(path.parent), "-p", path.name, "-v"]
        return (contract.get("testing") or {}).get("unit_command")

    def _unit_command(self, task: dict) -> str:
        unit = self._unit_spec(task)
        if isinstance(unit, list) and unit and all(isinstance(s, str) for s in unit):
            return subprocess.list2cmdline(unit) if os.name == "nt" else shlex.join(unit)
        return unit.strip() if isinstance(unit, str) else ""

    def _static_web_contract(self) -> dict | None:
        if not self._build or not self.spec:
            return None
        try:
            import stage_context
            contract = stage_context.delivery_contract(
                self.spec, (self._build or {}).get("profile"))
        except Exception:  # noqa: BLE001 - 兼容旧标准规格
            return None
        return contract if contract.get("capability") == "static_web" else None

    def _execute_static_asset_check(self, task: dict) -> dict:
        import web_project

        started = time.perf_counter()
        contract = self._static_web_contract() or {}
        try:
            web_project._assemble_static_assets(
                self.out_dir, (self._build or {}).get("profile") or {},
                (self._build or {}).get("scaffold") or {}, contract=contract)
            exit_code, detail = 0, "离线静态资源检查通过"
        except Exception as exc:  # noqa: BLE001
            exit_code, detail = 1, f"{type(exc).__name__}: {exc}"
        return {
            "command": "static-asset-check",
            "exit_code": exit_code,
            "stdout_tail": self._tail(detail),
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
            "environment": _environment(),
            "content_hash": _sha256_text(detail),
            "check_kind": "static_assets",
        }

    def _effective_command(self, task: dict) -> str | None:
        """test 任务优先用骨架契约的真实单测命令，避免退化成 py_compile。"""
        base = _task_command(task)
        if str(task.get("kind") or "") != "test":
            return base
        if self._static_web_contract() is not None:
            return None
        unit = self._unit_command(task)
        if unit:
            return _normalise_command(unit.strip())
        return base

    def _emit_test_policy(self, tasks: list[dict]) -> None:
        """启动时说明测试命令来源；无骨架契约时显式标记降级，不静默。"""
        if not any(str(task.get("kind") or "") == "test" for task in tasks):
            return
        if self._static_web_contract() is not None:
            self.emit("system", "task_list", f"TL-{self.list_version}", "test_command_bound",
                      "静态资源检查后通过浏览器执行验收")
            return
        commands = dict.fromkeys(self._unit_command(t) for t in tasks if t.get("kind") == "test")
        if all(commands):
            action, detail = "test_command_bound", "测试任务使用契约单测命令：" + "；".join(commands)
        else:
            action, detail = "test_command_degraded", "未找到 scaffold_contract.testing.unit_command，测试任务暂用规格命令"
        self.emit("system", "task_list", f"TL-{self.list_version}", action, detail)

    def _dispatch_ready(self) -> None:
        if not self.started or self._waiting_for_plan() or self._rollback_required:
            return
        if self.global_paused or self._checkpointing:
            return
        progressed = True
        while progressed:
            progressed = False
            for task_id in self.order:
                if self.global_paused or self._checkpointing:
                    break
                task = self.tasks[task_id]
                if task.get("historical_retained") is True:
                    continue
                if task["status"] != "pending" or not self._deps_done(task_id):
                    continue
                if task_id in self.paused:
                    continue
                limit = (self.plan or {}).get('max_parallel', 32)
                active = [t for t in self.tasks.values() if t['status'] == 'running']
                if len(active) >= limit:
                    continue
                scope = list(task.get('write_paths') or [])
                file_scope.validate_scopes(self.out_dir, scope)
                writes = bool(scope) or (task.get('kind') or 'code') == 'code'
                blocking = [t for t in active
                            if (t.get('write_paths') or []) or (t.get('kind') or 'code') == 'code']

                def scope_conflict(other):
                    if task.get("package_root") and other.get("package_root"):
                        if file_scope.overlaps([task["package_root"]], [other["package_root"]]):
                            return True
                    other_scope = list(other.get('write_paths') or [])
                    if scope and other_scope:
                        return file_scope.overlaps(scope, other_scope)
                    return bool(self.spec and not self.mock)

                if writes and any(scope_conflict(other) for other in blocking):
                    continue
                if ((task.get("kind") or "") == "review" and self.spec and not self.mock
                        and not self._review_target(task)[0]):
                    if self.pending_gates:
                        continue
                    self._open_gate("task_execution", task_id,
                                    f"评审任务 {task_id} 需要人工评审：未找到可验证的骨架或源码")
                    continue
                if "human" in task["suggested_role"]:
                    if self.pending_gates:
                        continue
                    self._open_gate("task_execution", task_id,
                                    f"人工节点 {task_id}：{task['name']}，等待人工操作")
                    continue
                self._require_known_process(task)
                task["status"] = "running"
                self._begin_attempt(task)
                self.emit("system", "task", task_id, "task_dispatched",
                          f"派发 {task['name']}（{task['suggested_role']}）")
                started = self.emit("system", "task", task_id, "task_started",
                                    f"任务 {task_id} 开始执行")
                task["started_at"] = started["ts"]
                if self._effective_command(task):
                    if str(task.get("kind") or "") == "code":
                        self._test_baselines.setdefault(
                            task_id, test_fingerprint(self.out_dir, load_contract(self.out_dir) or {}))
                    self._run_task_with_command(task)
                progressed = True
        self._maybe_complete()
        self._ensure_auto_executor()

    def _gate_start(self, gate_type: str, object_id: str,
                    blocking: bool = True, *, reason: str = "") -> dict:
        """登记人工门；blocking 门进入队列，按进入顺序逐个处理。

        非阻塞门（如交付确认）只记 gate_log，由实例状态驱动，不占用 waiting_on。
        """
        row = {
            "gate_type": gate_type,
            "object_id": object_id,
            "entered_at": now_iso(),
            "pending": True,
        }
        if reason:
            row.update(detail=reason, reason=reason)
        self.gate_log.append(row)
        if blocking:
            for existing in list(self.pending_gates):
                if existing.get("gate_type") == gate_type and existing.get("object_id") == object_id:
                    self._gate_close(actor="system", row=existing)
            self.pending_gates.append(row)
            self._gate_sync_waiting()
        return row

    def _prune_stale_task_gates(self, task_id: str | None = None) -> int:
        """清理指向已终态（done/skipped）任务的陈旧 task_failed 僵尸人工门。"""
        closed = 0
        for row in list(self.pending_gates):
            if row.get("gate_type") != "task_failed":
                continue
            oid = str(row.get("object_id") or "")
            if task_id is not None and oid != task_id:
                continue
            target = self.tasks.get(oid)
            if target and target.get("status") in TERMINAL:
                self._gate_close(actor="system", row=row)
                closed += 1
        return closed

    def _gate_sync_waiting(self) -> None:
        """waiting_on 始终指向队首门；队列清空后置空，避免互相覆盖。"""
        if self.pending_gates:
            head = self.pending_gates[0]
            self.waiting_on = {"gate_type": head["gate_type"], "waiting_for": "human",
                               "object_id": head["object_id"],
                               "since": head["entered_at"]}
            if head.get("reason"):
                self.waiting_on.update(detail=head["detail"], reason=head["reason"])
        else:
            self.waiting_on = None

    def _gate_close(self, actor: str = "system",
                    decision_id: str | None = None,
                    row: dict | None = None) -> None:
        """关闭指定门；不传 row 时关闭全部进行中的门（兼容旧调用）。"""
        if row is not None:
            targets = [row]
        else:
            targets = [item for item in self.gate_log if item.get("pending")]
        for item in targets:
            if not item.get("pending"):
                continue
            item.update({"pending": False, "exited_at": now_iso(), "actor": actor})
            if decision_id:
                item["decision_id"] = decision_id
                decision_id = None
        self.pending_gates = [item for item in self.pending_gates
                              if item.get("pending")]
        self._gate_sync_waiting()

    def _gate_pop(self, actor: str, decision_id: str | None = None) -> dict | None:
        """处理队首门并推进到下一个，返回刚关闭的门。"""
        if not self.pending_gates:
            return None
        head = self.pending_gates[0]
        self._gate_close(actor=actor, decision_id=decision_id, row=head)
        return head

    def _open_gate(self, gate_type: str, object_id: str, detail: str, *,
                   reason: str = "") -> None:
        self._gate_start(gate_type, object_id, reason=reason)
        self.status = "waiting_human"
        self.emit("system", "instance", self.instance_id, "human_gate_entered", detail)
        if len(self.pending_gates) > 1:
            self.emit("system", "instance", self.instance_id, "human_gate_queued",
                      f"人工门排队中：当前待处理 {len(self.pending_gates)} 个")

    def _maybe_complete(self) -> None:
        """收口实例状态：人工门开着时优先 waiting_human，全部终态后转交付。"""
        if self.global_paused or self._checkpointing:
            return
        states = [task["status"] for task in self.tasks.values()]
        if not states:
            return
        all_terminal = all(state in TERMINAL for state in states)
        if all(state in TERMINAL or state in {"blocked", "failed"} for state in states):
            if all_terminal:
                if self.delivery is None:
                    if not self.pending_gates:
                        if not self._delivery_checks_reusable():
                            if not self._delivery_checkpointed and self.checkpoint_store:
                                self._auto_checkpoint("pre_delivery")
                                self._delivery_checkpointed = True
                            self._run_delivery_checks()
                    if self.pending_gates:
                        self.status = "waiting_human"
                        return
                    if any(row["status"] not in TERMINAL for row in self.tasks.values()):
                        if self.pending_gates:
                            self.status = "waiting_human"
                        elif all(row["status"] in TERMINAL | {"blocked", "failed"}
                                 for row in self.tasks.values()):
                            self.status = "blocked"
                            self.emit("system", "instance", self.instance_id, "instance_blocked",
                                      "存在失败或阻塞任务，等待人工处理")
                            self._write_summary()
                        else:
                            self.status = "running"
                        return
                    self._create_delivery()
                self.status = {
                    "draft": "delivery_pending",
                    "confirmed": "completed",
                    "rejected": "blocked",
                }[self.delivery["status"]]
                if self.pending_gates:
                    self.status = "waiting_human"
            elif self.pending_gates:
                self.status = "waiting_human"
            else:
                self.status = "blocked"
                self.emit("system", "instance", self.instance_id, "instance_blocked",
                          "存在失败或阻塞任务，等待人工处理")
                self._write_summary()
            return
        if not self.pending_gates:
            self.status = "running"

    # ----- 产物与交付 -----

    @staticmethod
    def _tail(text: str, limit: int = 2000) -> str:
        return text[-limit:] if len(text) > limit else text

    @staticmethod
    def _archive_old_evidence(folder: Path) -> None:
        """同一产物重跑时保留旧证据：evidence.json → evidence.vN.json。"""
        current = folder / "evidence.json"
        if not current.exists():
            return
        index = 1
        while (folder / f"evidence.v{index}.json").exists():
            index += 1
        current.rename(folder / f"evidence.v{index}.json")

    def _record_evidence(self, task: dict, evidence: dict) -> str:
        """落盘 artifacts/ART-xxxx/evidence.json，并同步任务证据摘要。

        同一任务重跑时复用该任务的产物目录，先把旧证据归档为 evidence.vN.json，
        再写本次 evidence.json。
        """
        existing_ids = list(task.get("artifact_ids") or [])
        if existing_ids:
            artifact_id = existing_ids[-1]
        else:
            self.artifact_seq += 1
            artifact_id = f"ART-{self.artifact_seq:04d}"
        folder = self.out_dir / ARTIFACTS_DIR / artifact_id
        folder.mkdir(parents=True, exist_ok=True)
        self._archive_old_evidence(folder)

        payload = {
            "artifact_id": artifact_id,
            "task_id": task["task_id"],
            "kind": task.get("kind") or "code",
            "command": evidence.get("command") or "manual",
            "exit_code": int(evidence.get("exit_code", -1)),
            "stdout_tail": self._tail(str(evidence.get("stdout_tail") or "")),
            "duration_ms": max(0, int(evidence.get("duration_ms", 0))),
            "environment": evidence.get("environment") or _environment(),
            "content_hash": evidence.get("content_hash") or _sha256_text(""),
            "dispatch_id": (task.get('execution') or {}).get('dispatch_id'),
            "check_kind": execution.command_kind(evidence.get('command'), task),
            "input_pin": self._input_pin,
        }
        if "occ" in evidence:
            payload["occ"] = evidence["occ"]
        if "candidate_repair" in evidence:
            payload["candidate_repair"] = evidence["candidate_repair"]
        task['evidence_current'] = True
        (folder / "evidence.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        record = {
            "artifact_id": artifact_id,
            "task_id": task["task_id"],
            "kind": "record",
            "summary": task.get("deliverable") or task["name"],
            "created_at": now_iso(),
        }
        (folder / "artifact.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

        if artifact_id not in existing_ids:
            task.setdefault("artifact_ids", []).append(artifact_id)
        summary = {
            "artifact_id": artifact_id,
            "kind": payload["kind"],
            "exit_code": payload["exit_code"],
            "duration_ms": payload["duration_ms"],
        }
        # 同一产物重跑时只保留最新摘要；旧证据已在磁盘归档。
        task["evidence"] = [
            row for row in (task.get("evidence") or [])
            if row.get("artifact_id") != artifact_id
        ]
        task["evidence"].append(summary)
        task["_latest_evidence"] = dict(payload)

        self.emit("system", "artifact", artifact_id, "artifact_created",
                  f"任务 {task['task_id']} 产出 {artifact_id}")
        self.emit(
            "system", "artifact", artifact_id, "evidence_recorded",
            f"artifact_id={artifact_id} exit_code={payload['exit_code']} "
            f"duration_ms={payload['duration_ms']}",
        )
        return artifact_id

    def _manual_evidence(self, task: dict, *, failed: bool = False,
                         detail: str = "") -> dict:
        text = detail or ("manual failure" if failed else "manual completion")
        return {
            "command": "manual",
            # manual 不是真实执行成功；-1 避免下游把 evidence 读成跑通。
            "exit_code": -1,
            "stdout_tail": self._tail(text),
            "duration_ms": 0,
            "environment": _environment(),
            "content_hash": _sha256_text(text),
        }

    @staticmethod
    def _release_lock_if_owned(lock) -> int:
        """执行长耗时外部操作时完全释放当前线程持有的 RLock（含嵌套重入），避免阻塞 /api/progress。"""
        is_owned = getattr(lock, "_is_owned", None)
        if is_owned is None:
            return 0
        count = 0
        while is_owned():
            lock.release()
            count += 1
        return count

    @staticmethod
    def _reacquire_lock(lock, count) -> None:
        for _ in range(int(count or 0)):
            lock.acquire()

    @contextmanager
    def _without_lock(self):
        """在长耗时装配/验收/评审期间释放 self.lock，确保 /api/progress 轮询始终低延迟响应。"""
        with self.lock:
            self._active_tasks += 1
        released = self._release_lock_if_owned(self.lock)
        try:
            yield
        finally:
            if released:
                self._reacquire_lock(self.lock, released)
            with self.lock:
                self._active_tasks -= 1
                self._idle.notify_all()

    def _execute_command(self, task: dict, command: str) -> dict:
        """执行命令并生成证据；路径越界、超时、启动失败统一记为 -1。"""
        cwd = self.out_dir
        cwd.mkdir(parents=True, exist_ok=True)
        before = _snapshot_files(cwd)
        started = time.perf_counter()
        exit_code = -1
        output = ""
        released = self._release_lock_if_owned(self.lock)
        try:
            try:
                shell_command = _normalise_command(command)
                unit = None
                if task.get("kind") == "test":
                    unit = self._unit_spec(task, check_file=True)
                if isinstance(unit, list) and unit and all(isinstance(s, str) for s in unit):
                    # Keep argv boundaries (including wildcards) without a command shell.
                    shell_command = list(unit)
                    if unit[0] in {"python", "python3", "py"}:
                        shell_command[0] = sys.executable
                elif os.name == "nt":
                    cmd = os.environ.get("ComSpec") or str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
                    # 必须用归一化后的命令，否则 Windows 上的解释器替换不会生效
                    shell_command = f'"{cmd}" /d /s /c "{shell_command}"'
                env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
                src = cwd / "src"
                if src.is_dir():
                    paths = [str(src), str(cwd)]
                    if env.get("PYTHONPATH"):
                        paths.append(env["PYTHONPATH"])
                    env["PYTHONPATH"] = os.pathsep.join(paths)
                # 无参读 stdin 的任务会一直等待输入；_run_command_capture 内部显式关闭 stdin。
                completed = _run_command_capture(
                    shell_command, env=env, cwd=cwd, timeout=EXEC_TIMEOUT)
            finally:
                if released:
                    self._reacquire_lock(self.lock, released)
            exit_code = int(completed.returncode)
            stdout = _decode_output(completed.stdout)
            stderr = _decode_output(completed.stderr)
            output = (stdout + "\n" + stderr).strip()
            lowered = output.lower()
            missing_command = (
                "is not recognized as an internal or external command" in output
                or "不是内部或外部命令" in output
                or "系统找不到指定的文件" in output
                or "the system cannot find the file specified" in lowered
                or "cannot find the file" in lowered
                or "command not found" in lowered
                or ": not found" in lowered
            )
            if missing_command:
                exit_code = -1
        except subprocess.TimeoutExpired as exc:
            diagnostics = getattr(exc, "diagnostics", None) or {
                "kind": "CLI_TIMEOUT", "timeout_seconds": float(EXEC_TIMEOUT),
                "command": command, "cwd": str(cwd),
                "session": {"pid": None, "cwd": str(cwd)},
                "process_tree": [], "stdout_tail": _decode_output(exc.stdout),
                "stderr_tail": _decode_output(exc.stderr),
            }
            try:
                folder = cwd / "artifacts" / "timeouts"
                folder.mkdir(parents=True, exist_ok=True)
                safe_task = "".join(ch if ch.isalnum() or ch in "-_" else "_"
                                    for ch in str(task.get("task_id") or "task"))
                path = folder / f"{safe_task}-{int(time.time() * 1000)}.json"
                path.write_text(json.dumps(diagnostics, ensure_ascii=False, indent=2),
                                encoding="utf-8")
                diagnostics_path = str(path)
            except OSError:
                diagnostics_path = ""
            stdout = _decode_output(exc.stdout)
            stderr = _decode_output(exc.stderr)
            tree = diagnostics.get("process_tree") or []
            summary = (
                f"TIMEOUT after {EXEC_TIMEOUT:.0f}s\n"
                f"DIAGNOSTICS: kind={diagnostics.get('kind')} "
                f"timeout={diagnostics.get('timeout_seconds')}s "
                f"session={json.dumps(diagnostics.get('session') or {}, ensure_ascii=False)} "
                f"process_tree={json.dumps(tree[:20], ensure_ascii=False)}"
                + (f"\nLOG: {diagnostics_path}" if diagnostics_path else "")
            )
            output = f"{summary}\n{stdout}\n{stderr}".strip()
        except OSError as exc:
            output = f"START_FAILED: {exc}"
        except Exception as exc:  # 执行器不允许吞异常
            output = f"EXEC_ERROR: {exc}"
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))

        after = _snapshot_files(cwd)
        changed = sorted(path for path in before.keys() | after.keys()
                         if before.get(path) != after.get(path))
        write_paths = [str(path) for path in task.get("write_paths") or []]
        violations = [path for path in changed if not _path_allowed(path, write_paths)]
        if violations:
            exit_code = -1
            output = (output + "\nPATH_VIOLATION: " + ", ".join(violations[:20])).strip()

        content_hash = _sha256_text(output)
        for relative in changed:
            if _path_allowed(relative, write_paths):
                candidate = cwd / relative
                if candidate.is_file():
                    content_hash = _file_hash(candidate)
                    break
        return {
            "command": command,
            "exit_code": exit_code,
            "stdout_tail": self._tail(output),
            "duration_ms": duration_ms,
            "environment": _environment(),
            "content_hash": content_hash,
        }

    def _execute_codegen(self, task: dict) -> dict:
        """T-19：调用模型生成单文件代码；生成成功也只记 unverified。"""
        agentic = (self._build or {}).get("mode") == "agentic"
        config = None if agentic or self._cli or (self._assembled and self.provider) else resolve_connection(
            "codegen", DEFAULT_BASE_URL, _model_candidates())
        model = config["model"] if config else getattr(self._cli or self.provider, "name", "injected")
        started = time.perf_counter()
        generated = None
        failure_kind = None
        failure_category = ""
        released = self._release_lock_if_owned(self.lock)
        try:
            try:
                if agentic:
                    model = "agentic"
                    build = self._build
                    result = None
                    latest = self._latest_evidence(task) or {}
                    if str(latest.get("command") or "") == "assemble:agentic":
                        module = agentic_executor.match_module(build["scaffold"], task)
                        target = str((module or {}).get("file_path") or "")
                        entry_file = str(((build.get("scaffold") or {}).get("assembly") or {}).get("entry_file") or "")
                        latest_tail = str(latest.get("stdout_tail") or "")
                        entry_probe_failed = bool(
                            target and target == entry_file
                            and any(code in latest_tail for code in (
                                "WEB_PROBE_FAILED", "WEB_HEALTH_FAILED", "WEB_EXITED",
                                "WEB_WIRING_FAILED", "WEB_REDIRECT_", "WEB-SINGLE-THREADED-SERVER",
                            ))
                        )
                        path = Path(self.out_dir) / target if target else None
                        if path is not None and path.is_file() and not entry_probe_failed:
                            try:
                                data = path.read_bytes()
                                compile(data, target, "exec")
                            except (OSError, SyntaxError, ValueError):
                                data = b""
                            if data:
                                result = {
                                    "path": target, "lines": len(data.splitlines()),
                                    "content_hash": hashlib.sha256(data).hexdigest(),
                                    "notes": "复用已生成文件，仅重新执行装配探测",
                                    "changed_files": [], "changed": False,
                                }
                    if result is not None:
                        pass
                    elif task.get("repair_round") and task.get("last_error"):
                        result = agentic_executor.repair_task(
                            self.out_dir, self.spec, build, task, latest,
                            runner=self._agentic_runner("repair", task["task_id"]),
                            test_runner=self._agentic_runner("test_revision", task["task_id"]))
                    else:
                        try:
                            result = agentic_executor.execute_code_task(
                                self.out_dir, self.spec, build, task,
                                runner=self._agentic_runner("codegen", task["task_id"]))
                        except agentic_executor.AgenticExecutionError as exc:
                            if getattr(exc, "code", "") != "SYNTAX_ERROR":
                                raise
                            result = agentic_executor.repair_task(
                                self.out_dir, self.spec, build, task,
                                {"command": "codegen:agentic", "stdout_tail": str(exc)},
                                runner=self._agentic_runner("repair", task["task_id"]),
                                test_runner=self._agentic_runner("test_revision", task["task_id"]))
                    if result.get("status") in {"failed", "rejected", "stalled", "diagnosis"}:
                        raise ValueError(result.get("failure_summary") or result["detail"])
                    if build.get("assembled") and (
                            task.get("change_context") or (self.out_dir / "manifest.json").is_file()):
                        # 基线尚未冻结时若重开任务补充了新模块单测，同步刷新 t_acc_cases.json（保留父基线既有顺序）
                        if (self._tacc_baseline or {}).get("status") != "frozen":
                            cases = agentic_executor.build_agentic_case_mapping(
                                self.out_dir, self.spec, build["scaffold"], build["profile"])
                            assembly.write_json(
                                file_scope.resolve_inside(self.out_dir, "tests/t_acc_cases.json"),
                                cases)
                        # 已装配工程通过「修改现有工程」重开单任务完成后，同步刷新 G1 清单哈希，避免进入 T-ACC 报哈希不一致
                        agentic_executor.refresh_agentic_g1(self.out_dir)
                        if (self.waiting_on or {}).get("gate_type") == "baseline_approval":
                            self._refresh_pending_baseline_candidate()
                    generated = result
                elif self._assembled:
                    generated = workbench_tacc.generate(
                        self.out_dir, self.spec, self._build, task, self._provider)
                else:
                    generated = generate_code(task, self.out_dir, model=model,
                                              chat=self._cli or (lambda system, user: chat_json(system, user, config)))
            except CodegenError as exc:
                output = f"CODEGEN_FAILED: {exc}"
            except SystemExit as exc:  # 未配置模型 key
                output = f"CODEGEN_FAILED: {exc}"
                failure_kind = 'provider'
                failure_category = 'not_configured'
            except Exception as exc:  # 网络或解析异常也要留证据
                output = f"CODEGEN_ERROR: {exc}"
                failure_kind = 'provider' if permanent(exc) else 'generation'
                if getattr(exc, "code", "") in {"FROZEN_FILE_TAMPERED", "PATH_VIOLATION"}:
                    failure_kind = "integrity"
                if failure_kind == 'provider':
                    failure_category = str(getattr(exc, 'category', '') or type(exc).__name__)
        finally:
            if released:
                self._reacquire_lock(self.lock, released)
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))
        if generated is not None:
            output = (f"CODEGEN {generated['path']} lines={generated['lines']} "
                      f"sha256={generated['content_hash'][:12]} model={model}")
            if generated.get("notes"):
                output += f"\n{generated['notes']}"
            self.emit("ai", "task", task["task_id"], "task_codegen",
                      f"生成 {generated['path']}（{generated['lines']} 行，{model}）")
        return {
            "command": f"codegen:{model}",
            "failure_kind": failure_kind,
            "failure_category": failure_category,
            "exit_code": 0 if generated is not None else -1,
            "stdout_tail": self._tail(output),
            "duration_ms": duration_ms,
            "environment": _environment(),
            "content_hash": (generated["content_hash"] if generated is not None
                             else _sha256_text(output)),
        }

    def _review_targets(self, task: dict) -> list[dict]:
        if not self._build:
            return []
        scaffold = self._build.get("scaffold") or {}
        modules = agentic_executor.logical_modules(scaffold)
        refs: list[str] = []
        for key in ("review_targets", "artifact_targets", "target_modules", "design_refs"):
            for item in task.get(key) or []:
                if isinstance(item, dict):
                    value = item.get("module_id") or item.get("id") or item.get("file_path")
                else:
                    value = item
                if str(value or "").strip():
                    refs.append(str(value).strip())
        selected: list[dict] = []
        for ref in refs:
            for module in modules:
                candidates = {str(module.get("module_id") or ""),
                              str(module.get("module_id") or "")[4:],
                              str(module.get("file_path") or ""),
                              str(module.get("task_id") or "")}
                if ref in candidates and module not in selected:
                    selected.append(module)
        if selected:
            return selected
        candidates: list[str] = []
        task_id = str(task.get("task_id") or "")
        if task_id.endswith("R"):
            candidates.append(task_id[:-1])
        for dep in task.get("depends_on") or []:
            if dep not in candidates:
                candidates.append(str(dep))
        index = 0
        while index < len(candidates):
            current = self.tasks.get(candidates[index])
            index += 1
            if not current:
                continue
            for dep in current.get("depends_on") or []:
                if dep not in candidates:
                    candidates.append(str(dep))
        for candidate in candidates:
            owner = self.tasks.get(candidate)
            if owner and (owner.get("kind") or "code") == "code":
                module = match_module(scaffold, owner)
                if module:
                    return [module]
        module = match_module(scaffold, task)
        return [module] if module else []

    def _review_target(self, task: dict):
        modules = self._review_targets(task)
        if not modules:
            return None, None
        module = modules[0]
        for owner in self.tasks.values():
            if (owner.get("kind") or "code") == "code" and match_module(
                    (self._build or {}).get("scaffold") or {}, owner) is module:
                return module, owner
        return module, task

    def _can_edit_test(self):
        directory = control_root(self.out_dir) / "baseline"
        scope = self._build.get("baseline_scope")
        if scope:
            directory /= scope
        return ((self._tacc_baseline or {}).get("status") != "frozen"
                and not any(directory.glob("baseline-v*.json")))

    def _repair_review_test(self, module, issues, rounds, agentic):
        name = module["test_file"]
        scaffold = self._build["scaffold"]

        def edit(work):
            path = file_scope.resolve_inside(work, name)
            prompt = ("仅修复测试格式或顶层导入，保持全部用例、断言和执行逻辑。"
                      + json.dumps(issues, ensure_ascii=False))
            if agentic:
                prompt = f"仅允许写入 write_paths={json.dumps([name])}\n" + prompt
                reply = self._agentic_runner("review_test", module["task_id"])(work, prompt, 360)
                if reply["exit_code"]:
                    raise RuntimeError(str(reply))
            else:
                reply = self._provider(prompt + " 返回 JSON 的 code 字段。", path.read_text(encoding="utf8"),
                                       request_id=f"repair:review-test:{module['module_id']}:{rounds}")
                path.write_text(reply["code"], encoding="utf8", newline="\n")
            return {}

        with agentic_executor._workspace_lock(self.out_dir):
            result = execution_loop.verify_candidate_repair(
                self.out_dir, module, edit, round_no=rounds, timeout=EXEC_TIMEOUT,
                can_edit_test=self._can_edit_test,
                test_review=lambda old, new: review_gate.validate_test_edit(old, new, module, scaffold))
            if agentic and result.get("changed") and self._build.get("assembled"):
                agentic_executor.refresh_agentic_g1(self.out_dir)
            return result

    def _execute_review(self, task: dict) -> dict:
        started = time.perf_counter()
        targets = self._review_targets(task)
        if not targets:
            return self._manual_evidence(task, detail="需人工评审：未找到可验证的骨架模块或源码")
        scaffold = self._build["scaffold"]
        profile = self._build.get("profile") or {}
        task_id = str(task.get("task_id") or "")

        def run_review() -> dict:
            module_arg = targets if len(targets) > 1 else targets[0]
            return review_gate.review_module(
                self.out_dir, module_arg, scaffold, task_id=task_id,
                spec=self.spec, profile=profile, web_quality_policy=self.web_quality_policy)

        self.emit("system", "review", task_id, "review_started",
                  f'审查开始：{task_id}（{len(targets)} 个目标）')
        report = run_review()
        review_path = review_gate.write_report(self.out_dir, task_id, report)
        self.emit("system", "review", task_id,
                  "review_passed" if report["status"] == "passed" else "review_failed",
                  f'审查结果：{report["status"]}')
        rounds = 0
        repair_error = ""
        provider_failure = ""
        agentic = self._build.get("mode") == "agentic"
        while (report["status"] == "failed" and rounds < 2 and self.auto_execute
               and self.codegen and (agentic or self._cli or self.provider or _codegen_enabled())
               and not provider_failure):
            rounds += 1
            changed_any = False
            self.emit("system", "repair", task_id, "repair_dispatched",
                      f'审查未通过，定向返修第 {rounds} 轮')
            for module in targets:
                language = str(module.get("language") or "python")
                related_files = {module["file_path"], *module.get("additional_files", []),
                                 *module.get("owned_paths", [])}
                if module.get("test_file"):
                    related_files.add(module["test_file"])
                module_issues = [row for row in report.get("issues") or []
                                 if row.get("file") in related_files or not row.get("file")]
                if not module_issues:
                    continue
                test_issues = [row for row in module_issues if module.get("test_file")
                               and row.get("severity") == "blocking"
                               and row.get("file") == module.get("test_file")
                               and (row.get("rule", "").startswith("STYLE-")
                                    or row.get("rule") == "TEST-QUALITY")]
                try:
                    if test_issues:
                        if not self._can_edit_test():
                            repair_error = "TEST_EDIT_FORBIDDEN"
                            continue
                        with self._without_lock():
                            result = self._repair_review_test(module, test_issues, rounds, agentic)
                        if not result.get("changed"):
                            repair_error = result["detail"][:300]
                        changed_any |= result["changed"]
                        continue
                    if agentic:
                        with self._without_lock():
                            result = agentic_executor.repair_task(
                                self.out_dir, self.spec, self._build,
                                {"task_id": module["task_id"], "name": module["responsibility"],
                                 "write_paths": agentic_executor._asset_paths(module), "repair_round": rounds},
                                {"command": "review:deterministic",
                                 "stdout_tail": json.dumps(module_issues, ensure_ascii=False)},
                                runner=self._agentic_runner("review_repair", task_id))
                    elif language != "python":
                        import web_project
                        owner_profile = profile if isinstance(profile.get("web"), dict) else {}
                        if not owner_profile:
                            continue
                        result = web_project.repair_target(
                            self.out_dir, self.spec or {}, scaffold, profile,
                            str(module.get("module_id") or ""),
                            {"review_issues": module_issues,
                             "summary": "前端资产评审未通过"},
                            (lambda system, user: self._provider(
                                system, user, request_id=f"repair:review:{module.get('module_id')}:{rounds}")),
                            round_no=rounds)
                    else:
                        repair_task = {
                            "task_id": str(module.get("task_id") or task.get("task_id") or ""),
                            "name": module.get("responsibility") or "",
                            "write_paths": [module.get("file_path")],
                            "design_refs": [module.get("module_id")],
                            "requirement_refs": list(module.get("requirement_ids") or []),
                            "repair_round": rounds,
                        }
                        result = workbench_tacc.repair_module(
                            self.out_dir, self._build, repair_task, self._provider, {},
                            failure={"review_issues": module_issues,
                                     "summary": "模块结构/行为评审未通过"})
                except Exception as exc:
                    if permanent(exc):
                        provider_failure = str(getattr(exc, "category", "") or type(exc).__name__)
                        break
                    if agentic or test_issues:
                        repair_error = str(exc)[:300]
                        break
                    if language == "python":
                        try:
                            import repair as module_repair
                            result = module_repair.apply_module_repair(
                                self.out_dir, module, scaffold,
                                {"review_issues": module_issues,
                                 "summary": "模块结构/行为评审未通过"},
                                (lambda system, user, _rid=f"repair:review:{module.get('module_id')}:{rounds}":
                                 self._provider(system, user, request_id=_rid)),
                                round_no=rounds, spec=self.spec, profile=profile)
                        except Exception as fallback:
                            if permanent(fallback):
                                provider_failure = str(getattr(fallback, "category", "")
                                                       or type(fallback).__name__)
                                break
                            repair_error = f"{type(fallback).__name__}: {fallback}"[:300]
                            continue
                    else:
                        repair_error = f"{type(exc).__name__}: {exc}"[:300]
                        continue
                if result.get("status") in {"rejected", "failed"}:
                    repair_error = result["detail"][:300]
                if result.get("changed"):
                    self._record_module_repair(result)
                    changed_any = True
            if not changed_any:
                break
            self.emit("system", "repair", task_id, "repair_applied",
                      f'审查返修已写入，重新检查：{task_id}')
            self.emit("system", "review", task_id, "recheck_started",
                      f'返修后复核：{task_id}')
            report = run_review()
            review_path = review_gate.write_report(self.out_dir, task_id, report)
            self.emit("system", "review", task_id,
                      "review_passed" if report["status"] == "passed" else "review_failed",
                      f'复核结果：{report["status"]}')
        passed = report["status"] == "passed" and not provider_failure
        payload = {"review_path": review_path, "status": report["status"],
                   "counts": report["counts"], "issues": report["issues"][:50],
                   "structure": report.get("structure"), "behavior": report.get("behavior"),
                   "repair_rounds": rounds, "repair_error": repair_error}
        evidence = {
            "command": "review:deterministic",
            "exit_code": 0 if passed else 1,
            "stdout_tail": self._tail(json.dumps(payload, ensure_ascii=False)),
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
            "environment": _environment(),
            "content_hash": review_gate.report_hash(report),
        }
        if provider_failure:
            evidence["failure_kind"] = "provider"
            evidence["failure_category"] = provider_failure
        return evidence

    def _mock_skips_syntax_check(self, task: dict, command: str) -> bool:
        """离线演示没有生成源码时，把自动语法检查留作未验证。"""
        deps = task.get("depends_on") or []
        if not self.mock or task.get("kind") != "test" or len(deps) != 1:
            return False
        source = self.tasks.get(deps[0])
        if not source or source.get("kind") != "code":
            return False
        expected, note = default_test_command(source)
        expected = _normalise_command(expected)
        if command != expected or note not in task.get("acceptance_items", []):
            return False
        evidence = self._latest_evidence(source) or {}
        path = command.split(maxsplit=4)[-1]
        return (evidence.get("command") == "manual"
                and not (self.out_dir / path).is_file())

    def _execute_task(self, task: dict, *, manual_failure: bool = False,
                      detail: str = "", candidate_repair: dict | None = None) -> dict:
        with self.lock if not self.lock._is_owned() else nullcontext():
            self._active_tasks += 1
            try:
                self._require_known_process(task)
                if (task.get('execution') or {}).get('status') != 'running':
                    self._begin_attempt(task)
                try:
                    self._check_inputs()
                except (ValueError, OSError) as exc:
                    evidence = {'command': 'input-check', 'exit_code': -1, 'stdout_tail': str(exc)}
                    if candidate_repair:
                        evidence["candidate_repair"] = candidate_repair
                    self._record_evidence(task, evidence)
                    return evidence
                command = self._effective_command(task)
                if (not manual_failure and (self._build or {}).get("mode") == "agentic"
                        and task.get("kind") == "code" and self.codegen):
                    evidence = self._execute_codegen(task)
                elif (not manual_failure and task.get("kind") == "test"
                        and self._static_web_contract() is not None):
                    evidence = self._execute_static_asset_check(task)
                elif command and not manual_failure:
                    if self._mock_skips_syntax_check(task, command):
                        evidence = self._manual_evidence(
                            task, detail="离线演示未生成源码，语法检查未执行")
                    elif (self._build or {}).get("mode") == "agentic":
                        # Release the workspace before reacquiring the scheduler lock.
                        released = self._release_lock_if_owned(self.lock)
                        try:
                            with agentic_executor._workspace_lock(self.out_dir), \
                                    agentic_executor.protect_files(self.out_dir, tests=True):
                                evidence = self._execute_command(task, command)
                        except agentic_executor.AgenticExecutionError as exc:
                            evidence = {"command": command, "exit_code": -1,
                                        "failure_kind": "integrity", "stdout_tail": str(exc)}
                        finally:
                            if released:
                                self._reacquire_lock(self.lock, released)
                    else:
                        evidence = self._execute_command(task, command)
                elif (not manual_failure and task.get("kind") == "review"
                      and self._assembled):
                    evidence = self._execute_review(task)
                elif (not manual_failure and self.codegen and task.get("kind") == "code"
                      and (self._assembled or (self._cli and codegen_generatable(task)))):
                    evidence = self._execute_codegen(task)
                elif _codegen_applicable(task, mock=self.mock, manual_failure=manual_failure,
                                        codegen=self.codegen):
                    evidence = self._execute_codegen(task)
                else:
                    evidence = self._manual_evidence(task, failed=manual_failure, detail=detail)
                if candidate_repair:
                    evidence["candidate_repair"] = candidate_repair
                self._record_evidence(task, evidence)
                return evidence
            finally:
                self._active_tasks -= 1
                self._idle.notify_all()

    def _assemble_if_ready(self, build):
        codes = [t for t in self.tasks.values() if t.get("kind") == "code"]
        if not codes or not all(t["status"] == "done" for t in codes):
            return
        if self.assembly_dirty:
            scope = self._active_feedback_scope or {}
            allowed = scope.get("allowed_write_paths") or []
            baseline = scope.get("baseline_files")
            out_dir = self.out_dir
            with self._without_lock():
                with agentic_executor._workspace_lock(out_dir):
                    if allowed and isinstance(baseline, dict):
                        agentic_executor.refresh_agentic_g1_controlled(
                            out_dir, allowed, baseline)
                    else:
                        agentic_executor.refresh_agentic_g1(out_dir)
            self.assembly_dirty = False
            build["assembled"] = True
            return
        if not build.get("assembled") and not build.get("_assembling"):
            build["_assembling"] = True
            out_dir, spec = self.out_dir, self.spec
            runner = self._agentic_runner("assembly", "ASSEMBLE")
            try:
                with self._without_lock():
                    agentic_executor.assemble_agentic(out_dir, spec, build, runner)
                build["assembled"] = True
                if not self.mock and not build.get("_ui_polished"):
                    import ui_polish
                    if ui_polish.is_enabled() and ui_polish.select_polish_targets(out_dir, build):
                        build["_ui_polished"] = True
                        polish_runner = self._agentic_runner("ui_polish", "UI-POLISH")
                        with self._without_lock():
                            polish_res = ui_polish.run_ui_polish(
                                out_dir, spec or {}, build, runner=polish_runner)
                        self.emit(
                            "system", "delivery", self.plan_id or self.instance_id,
                            f"ui_polish_{polish_res.get('status', 'skipped')}",
                            "前端独立美化：" + (
                                "、".join(polish_res.get("changed_files") or [])
                                or str(polish_res.get("reason") or polish_res.get("status"))
                            ),
                        )
            finally:
                build["_assembling"] = False

    def build_feedback_checks(self, items: list[dict], *, auto_results: dict | None = None) -> list[dict]:
        """为每条用户意见 FI-xx 生成独立验证记录，无自动脚本时显式标为 manual_pending(exit_code=-1)。"""
        results = auto_results or {}
        checks = []
        for idx, item in enumerate(items or [], start=1):
            fid = str(item.get("id") or f"FI-{idx:02d}")
            auto = results.get(fid)
            if isinstance(auto, dict):
                checks.append({
                    "feedback_item_id": fid,
                    "title": str(item.get("title") or ""),
                    "status": str(auto.get("status") or "failed"),
                    "exit_code": int(auto.get("exit_code", 1)),
                    "command": str(auto.get("command") or ""),
                    "evidence": str(auto.get("evidence") or ""),
                })
            else:
                checks.append({
                    "feedback_item_id": fid,
                    "title": str(item.get("title") or ""),
                    "status": "manual_pending",
                    "exit_code": -1,
                    "command": "",
                    "evidence": "需用户在预览体验中人工核对确认",
                })
        return checks

    def is_iteration_technically_verified(self) -> bool:
        """P0-12 硬门禁：delivery_pending 不等于技术验收通过，必须五项全满足。"""
        gate = self.delivery_gate()
        checks = self.delivery_checks or {}
        t_acc = checks.get("t_acc") or {}
        final_review = checks.get("final_review") or {}
        return bool(
            gate.get("technical_verified") is True
            and gate.get("can_confirm") is True
            and t_acc.get("status") == "passed"
            and t_acc.get("exit_code") == 0
            and final_review.get("status") == "passed"
        )

    def base_revision_snapshot(self, *, active_epoch: int | None = None) -> dict:
        with self.lock:
            ws_hash = execution.digest(execution.workspace_files(self.out_dir))
            plan_hash = execution.digest(self.plan)
            graph_hash = execution.digest(self.edges)
            delivery = self.delivery or {}
            spec = self.spec or {}
            tacc_base = self._tacc_baseline or {}
            gate = self.delivery_gate() if self.started else {}
            return {
                "project_id": self._project[1] if self._project else None,
                "active_epoch": active_epoch,
                "agent_generation": self._generation,
                "process_boot_id": self._boot_id,
                "run_id": self.run_id,
                "iteration_id": self.iteration_id,
                "revision": self.feedback_revision,
                "delivery_id": delivery.get("delivery_id"),
                "delivery_status": delivery.get("status"),
                "workspace_hash": ws_hash,
                "baseline_hash": ws_hash,
                "spec_ref": {
                    "spec_id": spec.get("spec_id"),
                    "version": spec.get("version"),
                    "hash": spec.get("hash"),
                },
                "plan_hash": plan_hash,
                "graph_hash": graph_hash,
                "tacc_baseline_hash": tacc_base.get("hash") or tacc_base.get("baseline_hash"),
                "evidence_hash": gate.get("evidence_hash"),
            }

    def _planner_budget_hook(self, role: str) -> None:
        with self.lock:
            if self.model_budget and self.model_calls >= self.model_budget:
                raise feedback_planner.PlannerError(
                    "PROVIDER_UNAVAILABLE", "模型调用预算已耗尽，请调整预算后重试", status=503
                )
            self.model_calls += 1

    def list_feedback(self) -> dict:
        store = self.iteration_store
        active = store.active_feedback()
        items = store._rows("feedback")
        iterations = store._rows("iterations")
        return {
            "active_feedback": active,
            "items": list(reversed(items)),
            "iterations": list(reversed(iterations)),
            "can_start_feedback": self.can_start_feedback(),
            "model_usage": {"calls": self.model_calls, "budget": self.model_budget},
        }

    def get_feedback_detail(self, feedback_id: str) -> dict:
        store = self.iteration_store
        fb = store.get_feedback(feedback_id)
        draft = None
        if fb.get("active_change_id"):
            try:
                draft = store.get_draft(fb["active_change_id"])
            except OSError:
                draft = None
        txn = None
        if fb.get("active_txn_id"):
            try:
                txn = json.loads((store.root / "transactions" / f"{fb['active_txn_id']}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                txn = None
        return {"feedback": fb, "draft": draft, "transaction": txn}

    def get_iteration_detail(self, iteration_id: str) -> dict:
        store = self.iteration_store
        path = store._path("iterations", iteration_id)
        if not path.is_file():
            raise FileNotFoundError(iteration_id)
        row = json.loads(path.read_text(encoding="utf-8"))
        txn = None
        if row.get("txn_id"):
            try:
                txn = json.loads((store.root / "transactions" / f"{row['txn_id']}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                txn = None
        return {"iteration": row, "transaction": txn}

    def discard_feedback(self, feedback_id: str) -> dict:
        self._cancel_planning_jobs()
        store = self.iteration_store
        fb = store.get_feedback(feedback_id)
        if fb.get("status") in {"executing", "verifying", "applying"}:
            raise feedback_planner.PlannerError("CHANGE_WRITER_ACTIVE", "当前迭代正在执行中，请使用回滚而非放弃草案", status=409)
        if fb.get("active_change_id"):
            try:
                store.update_draft(fb["active_change_id"], status="discarded")
            except OSError:
                pass
        updated = store.update_feedback(feedback_id, status="discarded", updated_at=now_iso())
        store.append_audit("feedback_discarded", {"feedback_id": feedback_id})
        with self.lock:
            self.feedback_revision += 1
        return {"feedback": updated}

    def start_feedback_plan(self, packet: dict, *, active_epoch: int | None = None,
                            planner_provider=None, reviewer_provider=None) -> dict:
        if not isinstance(packet, dict):
            raise feedback_planner.PlannerError("INVALID_FEEDBACK", "请求体必须是 JSON 对象", status=400)
        items = feedback_planner.sanitize_feedback_items(packet.get("items"))
        with self.lock:
            if not self.can_start_feedback():
                raise feedback_planner.PlannerError(
                    "CHANGE_WRITER_ACTIVE",
                    "当前工程状态不允许发起新反馈（需处于待确认交付/已完成/已驳回且无暂停或阻塞）",
                    status=409,
                )
            active = self.iteration_store.active_feedback()
            if active and active.get("status") in {"awaiting_user", "failed", "interrupted"}:
                self.iteration_store.update_feedback(
                    active["feedback_id"],
                    status="superseded_by_next_feedback",
                    updated_at=now_iso(),
                )
            base_rev = self.base_revision_snapshot(active_epoch=active_epoch)
            job_id = "JOB-" + uuid4().hex[:12]
            fb = self.iteration_store.create_feedback(
                status="planning",
                project_id=base_rev["project_id"],
                run_id=self.run_id,
                revision=1,
                source_delivery_id=base_rev["delivery_id"],
                items=items,
                active_job_id=job_id,
                active_change_id=None,
                active_txn_id=None,
                iteration_id=None,
                pre_checkpoint_id=None,
                result_delivery_id=None,
                created_at=now_iso(),
                updated_at=now_iso(),
            )
            self.feedback_revision += 1
            out_dir = self.out_dir
            spec_copy = deepcopy(self.spec)
            tasks_copy = deepcopy(self.tasks)
            token = {
                "project_id": base_rev["project_id"],
                "active_epoch": active_epoch,
                "agent_generation": self._generation,
                "process_boot_id": self._boot_id,
                "run_id": self.run_id,
                "iteration_id": self.iteration_id,
                "job_id": job_id,
            }
            cancel_event = threading.Event()
            with self._planning_lock:
                self._active_planning_jobs[job_id] = {"cancelled": cancel_event, "token": token}
            effective_provider = planner_provider
            effective_reviewer = reviewer_provider
            if effective_provider is None and not self.mock and (self._cli or self.provider):
                raw_chat = self._cli or self.provider
                req_id = f"impact:{fb['feedback_id']}"

                def _readonly_provider(sys_prompt: str, usr_prompt: str):
                    try:
                        return raw_chat(sys_prompt, usr_prompt, request_id=req_id)
                    except TypeError:
                        return raw_chat(sys_prompt, usr_prompt)

                effective_provider = _readonly_provider
            if effective_reviewer is None and not self.mock and (self._cli or self.provider):
                raw_rev = self._cli or self.provider
                rev_id = f"plan_review:{fb['feedback_id']}"

                def _independent_reviewer(sys_prompt: str, usr_prompt: str):
                    try:
                        return raw_rev(sys_prompt, usr_prompt, request_id=rev_id)
                    except TypeError:
                        return raw_rev(sys_prompt, usr_prompt)

                effective_reviewer = _independent_reviewer

        def _worker():
            try:
                if cancel_event.is_set():
                    return
                draft = feedback_planner.plan_feedback(
                    out_dir, spec_copy, tasks_copy, items,
                    feedback_id=fb["feedback_id"],
                    feedback_revision=fb["revision"],
                    base_revision=base_rev,
                    provider=effective_provider,
                    reviser_provider=effective_provider,
                    reviewer_provider=effective_reviewer,
                    production=not self.mock,
                    budget_hook=self._planner_budget_hook if effective_provider is not None else None,
                    audit_hook=lambda ev, pl: self.iteration_store.append_audit(ev, pl),
                )
                if cancel_event.is_set() or self._closed:
                    return
                with self.lock:
                    if (cancel_event.is_set() or self._closed
                            or self._generation != token["agent_generation"]
                            or self.run_id != token["run_id"]
                            or self.iteration_id != token["iteration_id"]):
                        return
                    cur_fb = self.iteration_store.get_feedback(fb["feedback_id"])
                    if cur_fb.get("status") != "planning" or cur_fb.get("active_job_id") != job_id:
                        return
                    self.iteration_store.save_draft(draft)
                    self.iteration_store.update_feedback(
                        fb["feedback_id"],
                        status="ready",
                        active_change_id=draft["change_id"],
                        updated_at=now_iso(),
                    )
                    self.feedback_revision += 1
            except feedback_planner.PlannerError as exc:
                if cancel_event.is_set() or self._closed:
                    return
                with self.lock:
                    if self._generation != token["agent_generation"]:
                        return
                    try:
                        cur_fb = self.iteration_store.get_feedback(fb["feedback_id"])
                        if cur_fb.get("status") == "planning":
                            self.iteration_store.update_feedback(
                                fb["feedback_id"],
                                status="failed",
                                error_code=exc.code,
                                error_message=str(exc),
                                updated_at=now_iso(),
                            )
                            self.feedback_revision += 1
                    except OSError:
                        pass
            except Exception as exc:
                if cancel_event.is_set() or self._closed:
                    return
                with self.lock:
                    if self._generation != token["agent_generation"]:
                        return
                    try:
                        cur_fb = self.iteration_store.get_feedback(fb["feedback_id"])
                        if cur_fb.get("status") == "planning":
                            self.iteration_store.update_feedback(
                                fb["feedback_id"],
                                status="failed",
                                error_code="PLANNER_FAILED",
                                error_message=str(exc)[:400],
                                updated_at=now_iso(),
                            )
                            self.feedback_revision += 1
                    except OSError:
                        pass
            finally:
                with self._planning_lock:
                    self._active_planning_jobs.pop(job_id, None)
                    self._planning_idle.notify_all()

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return {"feedback_id": fb["feedback_id"], "job_id": job_id, "status": "planning"}

    def confirm_feedback(self, feedback_id: str, packet: dict, *, manager=None,
                         active_epoch: int | None = None, runner=None) -> dict:
        if not isinstance(packet, dict):
            raise feedback_planner.PlannerError("INVALID_FEEDBACK", "确认请求必须是 JSON 对象", status=400)
        change_id = str(packet.get("change_id") or "").strip()
        idem_key = str(packet.get("idempotency_key") or "").strip()
        if not change_id or not idem_key:
            raise feedback_planner.PlannerError("INVALID_FEEDBACK", "缺少 change_id 或 idempotency_key", status=400)

        store = self.iteration_store
        existing_txn = store.find_by_idempotency_key(idem_key)
        if existing_txn:
            if existing_txn["change_id"] != change_id:
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "idempotency_key 与其他草案冲突", status=409)
            return {"txn_id": existing_txn["txn_id"], "status": existing_txn["status"],
                    "iteration_id": existing_txn.get("iteration_id"),
                    "pre_checkpoint_id": existing_txn.get("pre_checkpoint_id")}

        with self.lock:
            if not self.can_confirm_change():
                raise feedback_planner.PlannerError("CHANGE_WRITER_ACTIVE", "当前状态不允许确认变更", status=409)
            fb = store.get_feedback(feedback_id)
            if fb.get("status") != "ready" or fb.get("active_change_id") != change_id:
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "反馈草案已过期或不是当前活跃草案", status=409)
            draft = store.get_draft(change_id)
            if draft.get("status") != "ready":
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "变更草案不可确认", status=409)
            if draft.get("mode") not in {"repair", "feature"}:
                raise feedback_planner.PlannerError("SPEC_APPROVAL_REQUIRED", "不支持的变更模式", status=422)
            if draft.get("mode") == "feature" and not isinstance(draft.get("proposed_spec"), dict):
                raise feedback_planner.PlannerError("SPEC_APPROVAL_REQUIRED", "功能升版草案缺少已复审的新版规格", status=422)
            # 版本与防篡改校验
            if (packet.get("expected_draft_hash") != draft.get("draft_hash")
                    or change_control.compute_draft_hash(draft) != draft.get("draft_hash")):
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "草案内容哈希不匹配", status=409)
            if packet.get("expected_feedback_revision") is not None and packet.get("expected_feedback_revision") != fb.get("revision"):
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "反馈版本已变化", status=409)
            cur_base = self.base_revision_snapshot(active_epoch=active_epoch)
            if packet.get("expected_workspace_hash") != cur_base["workspace_hash"]:
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "工作区已变化，请重新规划", status=409)
            if packet.get("expected_delivery_id") and packet.get("expected_delivery_id") != cur_base["delivery_id"]:
                raise feedback_planner.PlannerError("CHANGE_VERSION_STALE", "交付版本已变化，请重新规划", status=409)

            txn = store.create_transaction(
                idem_key, change_id,
                feedback_id=feedback_id,
                source_delivery_id=cur_base["delivery_id"],
                expected_workspace_hash=cur_base["workspace_hash"],
                created_at=now_iso(),
            )
            store.update_feedback(feedback_id, active_txn_id=txn["txn_id"], updated_at=now_iso())

        def _apply_worker():
            from contextlib import nullcontext
            ctx = (manager.exclusive_operation("feedback_confirm", self._project[1] if self._project else None)
                   if manager is not None else nullcontext())
            new_iter = None
            reopen_ids: list[str] = []
            try:
                with ctx:
                    # 1. 停止预览进程树（失败则事务 aborted 且记录 PREVIEW_STOP_FAILED，原交付不变）
                    try:
                        self.stop_project_preview()
                    except Exception as exc:
                        store.update_transaction(
                            txn["txn_id"], "aborted",
                            error_code="PREVIEW_STOP_FAILED",
                            detail=str(exc)[:400],
                        )
                        store.append_audit("preview_stop_failed", {"txn_id": txn["txn_id"], "error": str(exc)[:400]})
                        return

                    # 2. 创建唯一保护快照并绑定 txn_id
                    cp = self._auto_checkpoint("pre_repair", name=f"返修前快照({feedback_id})", txn_id=txn["txn_id"])
                    if not cp or not cp.get("checkpoint_id"):
                        raise RuntimeError("CHECKPOINT_REQUIRED")
                    cp_id = cp["checkpoint_id"]
                    store.update_transaction(txn["txn_id"], "checkpoint_created", pre_checkpoint_id=cp_id)

                    # 3. applying → 应用变更、归档旧返修任务、开启新迭代
                    store.update_transaction(txn["txn_id"], "applying")
                    if draft.get("mode") == "feature":
                        proposed_spec = draft["proposed_spec"]
                        with self.lock:
                            self.global_paused = False
                            self._restored_paused = False
                            preview = self.preview_change({"spec": proposed_spec, "summary": draft["summary"]})
                            self.confirm_change({
                                "change_id": preview["change_id"],
                                "expected_baseline": preview["baseline_hash"],
                                "draft_hash": preview["draft_hash"],
                            }, save_checkpoint=False)
                            new_iter = self._upgrade["iteration_id"]
                            store.update_draft(change_id, status="consumed")
                            store.update_feedback(
                                feedback_id,
                                status="awaiting_plan_approval",
                                iteration_id=new_iter,
                                pre_checkpoint_id=cp_id,
                                updated_at=now_iso(),
                            )
                            iter_record = {
                                "iteration_id": new_iter,
                                "feedback_id": feedback_id,
                                "change_id": change_id,
                                "txn_id": txn["txn_id"],
                                "mode": "feature",
                                "status": "awaiting_plan_approval",
                                "start_seq": self.iteration_start_seq,
                                "pre_checkpoint_id": cp_id,
                                "source_delivery_id": cur_base["delivery_id"],
                                "result_delivery_id": None,
                                "spec_diff": draft.get("spec_diff"),
                                "verification": {
                                    "feedback_checks": self.build_feedback_checks(fb.get("items") or []),
                                    "t_acc": None,
                                    "final_review": None,
                                    "delivery_gate": None,
                                },
                                "created_at": now_iso(),
                            }
                            store._path("iterations", new_iter).write_text(
                                json.dumps(iter_record, ensure_ascii=False, indent=2), encoding="utf-8"
                            )
                            self.save()
                        store.update_transaction(txn["txn_id"], "applied", iteration_id=new_iter)
                        store.update_transaction(txn["txn_id"], "execution_started", iteration_id=new_iter, dispatch_id=uuid4().hex)
                        return

                    with self.lock:
                        self.global_paused = False
                        self._restored_paused = False
                        new_iter = self.begin_iteration(phase="executing")
                        baseline_files = execution.workspace_files(self.out_dir)
                        self._active_feedback_scope = {
                            "feedback_id": feedback_id,
                            "change_id": change_id,
                            "allowed_write_paths": list(draft["allowed_write_paths"]),
                            "baseline_files": baseline_files,
                        }
                        self._prepare_rework(save_checkpoint=False)
                        store.update_draft(change_id, status="consumed")
                        reopen_ids = [
                            tid for tid in draft["impact"]["reopened_task_ids"]
                            if tid in self.tasks and self.tasks[tid].get("kind", "code") == "code"
                        ]
                        instr_by_task = {row.get("task_id"): row for row in (draft.get("repair_instructions") or []) if isinstance(row, dict)}
                        for tid in reopen_ids:
                            t = self.tasks[tid]
                            t["execution_mode"] = "feedback_repair"
                            t["last_error"] = ""
                            t["repair_round"] = 0
                            t["evidence_current"] = False
                            t["change_context"] = {
                                "change_id": change_id,
                                "feedback_id": feedback_id,
                                "mode": "repair",
                                "summary": draft["summary"],
                                **(instr_by_task.get(tid) or {}),
                            }
                        store.update_feedback(
                            feedback_id,
                            status="executing",
                            iteration_id=new_iter,
                            pre_checkpoint_id=cp_id,
                            updated_at=now_iso(),
                        )
                        iter_record = {
                            "iteration_id": new_iter,
                            "feedback_id": feedback_id,
                            "change_id": change_id,
                            "txn_id": txn["txn_id"],
                            "mode": "repair",
                            "status": "executing",
                            "start_seq": self.iteration_start_seq,
                            "pre_checkpoint_id": cp_id,
                            "source_delivery_id": cur_base["delivery_id"],
                            "result_delivery_id": None,
                            "verification": {
                                "feedback_checks": self.build_feedback_checks(fb.get("items") or []),
                                "t_acc": None,
                                "final_review": None,
                                "delivery_gate": None,
                            },
                            "created_at": now_iso(),
                        }
                        store._path("iterations", new_iter).write_text(
                            json.dumps(iter_record, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                        self.save()
                    store.update_transaction(txn["txn_id"], "applied", iteration_id=new_iter)
                    dispatch_id = uuid4().hex
                    store.update_transaction(txn["txn_id"], "execution_started", iteration_id=new_iter, dispatch_id=dispatch_id)

                # 4. 释放 exclusive_operation 后执行耗时返修、装配与完整回归验证，绝不阻塞 /api/progress
                is_agentic = False
                with self.lock:
                    is_agentic = bool(self._build and self._build.get("mode") == "agentic" and not self.mock)
                    if is_agentic:
                        reopen_tasks = [deepcopy(self.tasks[tid]) for tid in reopen_ids if tid in self.tasks]
                        spec_snap = deepcopy(self.spec)
                        build_snap = self._build
                        target_paths = list(draft["allowed_write_paths"])
                        eff_runner = runner or self._agentic_runner("repair", new_iter)
                if is_agentic:
                    agentic_executor.execute_feedback_repair_batch(
                        self.out_dir, spec_snap, build_snap, reopen_tasks, target_paths,
                        runner=eff_runner,
                    )
                    with self.lock:
                        for tid in reopen_ids:
                            if tid in self.tasks:
                                self.tasks[tid]["status"] = "done"
                        self.assembly_dirty = True
                        self._assemble_if_ready(self._build)
                        self.iteration_phase = "verifying"
                        store.update_feedback(feedback_id, status="verifying", updated_at=now_iso())
                        self.save()
                    self._run_delivery_checks()
                    with self.lock:
                        verified = self.is_iteration_technically_verified()
                        gate_snap = self.delivery_gate()
                        checks_snap = deepcopy(self.delivery_checks or {})
                        if verified:
                            self._create_delivery()
                            self.status = "delivery_pending"
                            self.iteration_phase = "awaiting_user"
                            dlv_id = (self.delivery or {}).get("delivery_id")
                            store.update_feedback(
                                feedback_id, status="awaiting_user",
                                result_delivery_id=dlv_id,
                                updated_at=now_iso(),
                            )
                            iter_status = "awaiting_user"
                        else:
                            self.iteration_phase = "failed"
                            dlv_id = None
                            store.update_feedback(feedback_id, status="failed", updated_at=now_iso())
                            iter_status = "failed"
                        iter_path = store._path("iterations", new_iter)
                        if iter_path.is_file():
                            rec = json.loads(iter_path.read_text(encoding="utf-8"))
                            rec["status"] = iter_status
                            rec["result_delivery_id"] = dlv_id
                            rec["verification"]["t_acc"] = checks_snap.get("t_acc")
                            rec["verification"]["final_review"] = checks_snap.get("final_review")
                            rec["verification"]["delivery_gate"] = gate_snap
                            rec["updated_at"] = now_iso()
                            iter_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                        self.save()
                else:
                    with self.lock:
                        self._reopen_tasks(reopen_ids, change_id, draft["summary"], prepared=True)
                        self.save()
            except Exception as exc:
                try:
                    cur_txn = json.loads((store.root / "transactions" / f"{txn['txn_id']}.json").read_text(encoding="utf-8"))
                    if cur_txn.get("status") not in {"aborted", "execution_started"}:
                        store.update_transaction(txn["txn_id"], "aborted", error_code="APPLY_FAILED", detail=str(exc)[:400])
                except Exception:
                    pass
                try:
                    store.update_feedback(feedback_id, status="failed", error_message=str(exc)[:400], updated_at=now_iso())
                except Exception:
                    pass

        thread = threading.Thread(target=_apply_worker, daemon=True)
        thread.start()
        return {"txn_id": txn["txn_id"], "status": "preparing"}

    def _finish_task(self, task: dict, evidence: dict, *,
                     failure_detail: str = "", manual_failure: bool = False) -> None:
        with self.lock:
            build = self._build or {}
            if (build.get("mode") == "agentic" and task.get("kind") == "code"
                    and (evidence["exit_code"] == 0 or
                         (evidence.get("command") == "manual" and not manual_failure))):
                task["status"] = "done"
                module = match_module(build["scaffold"], task)
                if module and module["module_id"] not in build["done"]:
                    build["done"].append(module["module_id"])
                try:
                    self._assemble_if_ready(build)
                except Exception as exc:
                    failure_detail = f"Agentic 装配失败：{exc}"
                    evidence = dict(command="assemble:agentic", exit_code=-1, stdout_tail=failure_detail,
                                    failure_kind="provider" if permanent(exc) else "assembly")
                    task["status"] = "failed"
                    manual_failure = True
                    self._record_evidence(task, evidence)
            self._finish_locked(task, evidence, failure_detail=failure_detail, manual_failure=manual_failure)

    def _finish_locked(self, task: dict, evidence: dict, *,
                     failure_detail: str = "", manual_failure: bool = False) -> None:
        """按证据结果收口任务状态并写事件；失败任务开门等待人工接管。"""
        task_id = task["task_id"]
        if task.get('execution'):
            task['execution'].update(status=('succeeded' if evidence.get('exit_code') == 0 else
                                             'acknowledged' if evidence.get('command') == 'manual' and not manual_failure else 'failed'),
                                     process_state='exited', finished_at=now_iso())
            self._persist_attempt(task)
        manual_ok = (str(evidence.get("command") or "") == "manual"
                     and not manual_failure)
        if evidence["exit_code"] == 0 or manual_ok:
            task["status"] = "done"
            if self._prune_stale_task_gates(task_id):
                # A successful change-driven rerun still needs its own decision.
                self._open_gate("task_execution", task_id, f"Review rerun of {task_id}")
            done = self.emit("ai", "task", task_id, "task_done",
                             failure_detail or f"完成 {task['name']}")
            task["finished_at"] = done["ts"]
            self.emit("system", "task", task_id, "task_finished",
                      f"任务 {task_id} 结束")
            return
        task["status"] = "failed"
        output = str(evidence.get("stdout_tail") or "").strip()
        summary = str(failure_detail or evidence.get("failure_summary") or "").strip()
        if not summary or summary == "自动执行完成（--auto-exec）":
            summary = f"退出码 {evidence['exit_code']}"
            brief = self._summarize_failure_output(output)
            if brief:
                summary += f"：{brief}"
        summary = summary.splitlines()[0][:400]
        if evidence.get('failure_kind') == 'provider':
            category = str(evidence.get('failure_category') or 'provider')
            detail_text = f"模型调用不可用（{category}）：{summary}"
            self.global_paused = True
            task["status"] = "failed"
            task["last_error"] = detail_text[:400]
            self.emit("system", "instance", self.instance_id, "provider_unavailable", detail_text)
            failed = self.emit("ai", "task", task_id, "task_failed", detail_text)
            task["finished_at"] = failed["ts"]
            self.emit("system", "task", task_id, "task_finished", f"任务 {task_id} 结束")
            self._open_gate("task_failed", task_id,
                            f"任务 {task_id} 失败，等待人工接管：{detail_text}", reason=detail_text)
            return
        # 自动执行模式下，命令类失败先做定向自修（重新派发），超限再转人工门。
        if (not manual_failure and evidence.get('failure_kind') not in {'provider', 'integrity'}
                and self.auto_execute and self._effective_command(task)
                and task.get("kind") in {"code", "test"}
                and task["attempts"] < LEVEL1_HEAL_ROUNDS):
            baseline = self._test_baselines.get(task_id)
            if task.get("kind") == "code" and baseline:
                changed = test_mutations(self.out_dir, baseline)
                if changed:
                    task["status"] = "failed"
                    detail = f"一级自修期间测试文件被改动，已阻止放水：{', '.join(changed)}"
                    self.emit("ai", "task", task_id, "test_mutation_blocked", detail)
                    self._open_gate("task_failed", task_id, detail, reason=detail)
                    return
            task["attempts"] += 1
            task["repair_round"] = int(task.get("repair_round", 0)) + 1
            task["last_error"] = summary
            task["status"] = "pending"
            # 进入自修前先把基线冻结在工程外，后面 T-ACC 才能拿到 --baseline
            if not self._upgrade:
                self._ensure_tacc_baseline()
            self.emit("ai", "task", task_id, "task_self_heal",
                      f"第 {task['repair_round']}/{LEVEL1_HEAL_ROUNDS} 轮定向自修：{summary}")
            self.emit("system", "task", task_id, "task_retried",
                      f"{task_id} 失败后重新排队（第 {task['attempts']} 次）")
            return
        failed = self.emit("ai", "task", task_id, "task_failed", summary)
        task["finished_at"] = failed["ts"]
        self.emit("system", "task", task_id, "task_finished",
                  f"任务 {task_id} 结束")
        self._open_gate("task_failed", task_id,
                        f"任务 {task_id} 失败，等待人工接管：{summary}", reason=summary)

    @staticmethod
    def _summarize_failure_output(output: str) -> str:
        """从截断后的命令输出尾部提取有意义的报错摘要，避开截断残片和 ^^^^ 下划线。"""
        lines = [line.strip() for line in str(output or "").splitlines() if line.strip()]
        if not lines:
            return ""
        meaningful = [line for line in lines if not re.fullmatch(r"[\^~\-=._\s]+", line)]
        if not meaningful:
            return lines[-1]
        for line in reversed(meaningful):
            if re.match(r"^[A-Za-z_][\w.]*(?:Error|Exception)\s*:", line):
                return line
        for line in reversed(meaningful):
            if re.match(r"^(?:FAIL|ERROR|FAILED|TIMEOUT|PATH_VIOLATION|START_FAILED|EXEC_ERROR|CODEGEN_FAILED|CODEGEN_ERROR)\b", line):
                return line
        return meaningful[-1]

    def _record_module_repair(self, result: dict) -> None:
        """仅为返修路径与返修哈希均匹配的代码任务换版证据。"""
        if not result.get("changed"):
            return
        root = self.out_dir.resolve()
        target = (root / result["path"]).resolve()
        round_no = (result.get("round") or result.get("repair_round")
                    or getattr(self, "_final_review_round", 0) or 1)
        for owner in self.tasks.values():
            if owner.get("kind") != "code":
                continue
            previous = self._latest_evidence(owner) or {}
            if (previous.get("exit_code") == 0
                    and str(previous.get("command")).startswith("codegen:")
                    and self._verified_codegen_file(root, owner, result) == target):
                content_hash = result.get("content_hash") or (
                    _file_hash(target) if target.is_file() else "")
                self._record_evidence(owner, {
                    "command": "codegen:repair",
                    "exit_code": 0,
                    "content_hash": content_hash,
                    "stdout_tail": f"Level 1 repair {result['path']} round={round_no}",
                })
                return

    def _run_task_with_command(self, task: dict) -> None:
        self._require_known_process(task)
        candidate = None
        agentic = (self._build or {}).get("mode") == "agentic"
        if (not self.mock and self._assembled and task.get("kind") == "test"
                and task.get("repair_round") and task.get("last_error")):
            latest = self._latest_evidence(task) or {}
            previous = latest.get("candidate_repair") or {}
            if not latest or str(latest.get("command") or "") == "repair":
                # 返修记录不能替代测试 traceback。重测已落盘，失败时沿用本次派发返修。
                latest = self._attach_test_result(self._execute_task(task))
                if latest.get("exit_code") == 0:
                    self._finish_task(task, latest)
                    return
                if (latest.get("failure_kind") in {"provider", "integrity"}
                        or latest.get("command") in {"input-check", "manual"}):
                    self._finish_task(task, latest, manual_failure=True)
                    return
            if agentic or os.getenv("IDEAFLOW_CANDIDATE_REPAIR") == "1":
                module = match_module(self._build["scaffold"], task)
                if agentic or (module and (module.get("language") or "python") == "python"):
                    candidate = module
            released = self._release_lock_if_owned(self.lock)
            try:
                if agentic:
                    self._check_inputs()
                    result = agentic_executor.repair_task(
                        self.out_dir, self.spec, self._build, task, latest,
                        runner=self._agentic_runner("repair", task["task_id"]),
                        test_runner=self._agentic_runner("test_revision", task["task_id"]))
                elif candidate:
                    self._check_inputs()
                    result = execution_loop.verify_candidate_repair(
                        self.out_dir, candidate,
                        lambda work: workbench_tacc.repair_candidate(
                            work, self._build, task, self._provider, latest),
                        round_no=task["repair_round"], timeout=EXEC_TIMEOUT,
                        test_files=[m["test_file"] for m in self._build["scaffold"]["modules"]
                                    if m.get("test_file")])
                else:
                    result = workbench_tacc.repair_module(
                        self.out_dir, self._build, task, self._provider, latest)
            except (Exception, SystemExit) as exc:
                if isinstance(exc, SystemExit) and not candidate:
                    raise
                if released:
                    self._reacquire_lock(self.lock, released)
                    released = 0
                reason = f"单模块返修失败：{exc}"[:400]
                evidence = {"command": "repair", "exit_code": 1, "stdout_tail": reason}
                if (agentic or candidate) and permanent(exc):
                    evidence.update(failure_kind="provider", failure_category=(
                        getattr(exc, "category", None) or getattr(exc, "code", type(exc).__name__)))
                self._record_evidence(task, evidence)
                self._finish_task(task, evidence, manual_failure=True, failure_detail=reason)
                return
            finally:
                if released:
                    self._reacquire_lock(self.lock, released)
            if candidate and result.get("status") == "passed" and result.get("changed"):
                if (self._build or {}).get("assembled"):
                    try:
                        agentic_executor.refresh_agentic_g1(self.out_dir)
                    except Exception as exc:
                        self.emit("system", "manifest", "G1", "g1_refresh_failed",
                                  f"返修提交后刷新 G1 清单失败：{type(exc).__name__}: {exc}")
            if candidate and result["status"] not in {"passed", "unchanged"}:
                fingerprint = result.get("failure_fingerprint")
                repeated = bool(fingerprint and fingerprint == previous.get("failure_fingerprint"))
                if result.get("proposal") is not None:
                    task["_repair_proposal"] = {"proposal": result["proposal"],
                                                "failure": latest.get("stdout_tail", "")}
                detail = result.get("failure_summary") or result.get("detail") or "候选返修未通过"
                prefix = "连续两轮候选返修无进展：" if repeated else "候选返修未通过："
                if result.get("status") in {"stalled", "diagnosis", "rejected"}:
                    prefix = ""
                detail = prefix + detail
                evidence = {"command": "repair",
                            "exit_code": result.get("unit_test_exit_code") or 1,
                            "stdout_tail": detail, "failure_summary": detail,
                            "candidate_repair": result}
                self._record_evidence(task, evidence)
                self._finish_task(task, evidence,
                                  manual_failure=repeated or result["status"] != "failed",
                                  failure_detail=detail)
                return
            self._record_module_repair(result)
        evidence = self._execute_task(task, candidate_repair=result) if candidate else self._execute_task(task)
        evidence = self._attach_test_result(evidence)
        self._finish_task(task, evidence)

    def _attach_test_result(self, evidence: dict) -> dict:
        if not isinstance(evidence, dict) or int(evidence.get("exit_code", 0)) == 0:
            return evidence
        output = str(evidence.get("stdout_tail") or "")
        command = str(evidence.get("command") or "")
        if "unittest" not in command and "FAIL:" not in output and "ERROR:" not in output:
            return evidence
        parsed = execution_loop.parse_unittest_output(output)
        if parsed.get("failures"):
            evidence["test_result"] = parsed
            evidence["failure_summary"] = execution_loop.unittest_failure_summary(parsed)
            reason = execution_loop.classify_unittest_result(parsed, {}, scaffold=None)
            evidence["failure_identities"] = reason.get("failure_identities") or []
        return evidence

    def enrich_progress(self, payload: dict) -> dict:
        """HTTP Progress 额外带命令原文与输出尾部，供前端展开证据。"""
        for task in payload.get("tasks") or []:
            rows = []
            for summary in task.get("evidence") or []:
                row = dict(summary)
                artifact_id = str(row.get("artifact_id") or "")
                meta = task.get("_latest_evidence")
                if not (meta and meta.get("artifact_id") == artifact_id):
                    path = self.out_dir / ARTIFACTS_DIR / artifact_id / "evidence.json"
                    try:
                        meta = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        meta = None
                if meta:
                    row["command"] = str(meta.get("command") or "manual")
                    row["stdout_tail"] = str(meta.get("stdout_tail") or "")
                    for key in ('dispatch_id', 'check_kind', 'input_pin'):
                        row[key] = meta.get(key)
                rows.append(row)
            task["evidence"] = rows
        return payload

    def _latest_evidence(self, task: dict) -> dict | None:
        """取任务最新一次证据；task["evidence"] 只保留当前摘要。"""
        evidence = list(task.get("evidence") or [])
        if not evidence:
            return None
        latest = evidence[-1]
        cached = task.get("_latest_evidence")
        if cached and cached.get("artifact_id") == latest.get("artifact_id"):
            return cached
        path = (self.out_dir / ARTIFACTS_DIR / str(latest.get("artifact_id"))
                / "evidence.json")
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {"artifact_id": latest.get("artifact_id"), "command": "manual",
                "exit_code": int(latest.get("exit_code", 0))}

    def _own_acceptance(self, task: dict) -> str:
        """只看本任务自己的证据，不借用下游验证。"""
        if task["status"] == "skipped":
            return "skipped"
        if task["status"] == "failed":
            return "failed"
        latest = self._latest_evidence(task)
        if latest is None or task.get('evidence_current') is False:
            return "unverified"
        command = str(latest.get("command") or "manual")
        # manual 的 exit_code 固定为 -1，但它是人工证据，不是执行失败。
        if command == "manual" or command.startswith("codegen"):
            return "unverified"
        if int(latest.get("exit_code", 0)) != 0:
            return "failed"
        if command.startswith("review:"):
            return "passed"
        if self.spec and not self.mock:
            if task.get('kind') == 'code' or execution.command_kind(command, task) != 'test':
                return 'unverified'
        return "passed"

    def _acceptance_verifier(self, task: dict) -> str | None:
        """下游任务跑过指向本任务产物的命令并取得退出码 0，返回该任务号。"""
        if self.spec and not self.mock:
            return ('T-ACC' if task.get('kind') in {'code', 'test'}
                    and self.delivery_gate()['technical_verified'] else None)
        names = {Path(str(path)).name for path in (task.get("write_paths") or []) if path}
        deliverable = Path(str(task.get("deliverable") or "").strip()).name
        if deliverable and "." in deliverable:
            names.add(deliverable)
        if not names and task.get("kind") != "code":
            return None
        for other_id in self.order or list(self.tasks):
            other = self.tasks.get(other_id) or {}
            if task["task_id"] not in (other.get("depends_on") or []):
                continue
            if other.get("status") != "done" or self._own_acceptance(other) != "passed":
                continue
            # unittest discover 等测试命令不一定包含被测源码名。
            if task.get("kind") == "code" and other.get("kind") == "test":
                return other_id
            command = str((self._latest_evidence(other) or {}).get("command") or "")
            if any(name in command for name in names):
                return other_id
        return None

    def _acceptance_for_task(self, task: dict) -> str:
        own = self._own_acceptance(task)
        if own != "unverified":
            return own
        return "passed" if self._acceptance_verifier(task) else "unverified"

    def require_baseline_approval(self):
        state = self._tacc_baseline or {}
        if state.get('status') == 'pending_approval':
            raise SpecGateError(state['error'], state['detail'], status=422,
                                details={'diff_summary': state['diff_summary']})

    def _refresh_pending_baseline_candidate(self):
        if (self.waiting_on or {}).get("gate_type") != "baseline_approval":
            return
        if (self._tacc_baseline or {}).get("status") != "pending_approval":
            return
        try:
            refreshed = self._ensure_tacc_baseline()
        except Exception:
            return
        if not isinstance(refreshed, dict) or refreshed.get("status") != "pending_approval":
            return
        self._tacc_baseline = refreshed
        dc = dict(self.delivery_checks or {})
        t_acc = {k: refreshed[k] for k in ("status", "http_status", "error", "detail", "diff_summary") if k in refreshed}
        t_acc.update(
            candidate_hash=(refreshed.get("candidate") or {}).get("candidate_hash"),
            policy_migration_hash=(refreshed.get("candidate") or {}).get("policy_migration_hash"),
            test_source_diff=(refreshed.get("diff_summary") or {}).get("test_source_diff"),
        )
        dc["t_acc"] = t_acc
        self.delivery_checks = dc
        self.save()

    def approve_baseline(self, iteration_id, packet):
        with self.lock:
            self._guard_recovery()
            state = self._tacc_baseline or {}
            receipt = {k: packet.get(k) for k in ("candidate_hash", "approved_by", "reason")}
            if (iteration_id == self.iteration_id and state.get("status") == "frozen"
                    and receipt == state.get("approval_receipt") and state.get("hash")
                    and _file_hash(Path(state["path"])) == state["hash"]):
                return dict(baseline=state, progress=self.snapshot())
            expected_candidate_hash = (state.get("candidate") or {}).get("candidate_hash")
            candidate_mismatch = bool(
                (packet.get("candidate_hash") and expected_candidate_hash
                 and packet.get("candidate_hash") != expected_candidate_hash)
                or (self._upgrade and expected_candidate_hash
                    and receipt["candidate_hash"] != expected_candidate_hash)
            )
            if (candidate_mismatch or iteration_id != self.iteration_id or self._active_tasks
                    or (self.waiting_on or {}).get('gate_type') != 'baseline_approval'
                    or state.get('status') != 'pending_approval'):
                raise SpecGateError('BASELINE_APPROVAL_REQUIRED', '当前迭代没有待批基线', status=422)
            if not str(packet.get('approved_by') or '').strip() or not str(packet.get('reason') or '').strip():
                raise SpecGateError('BASELINE_APPROVAL_REQUIRED', '必须提供批准人与理由', status=422,
                                    details=state.get('diff_summary'))
            try:
                approved = approve_upgrade(self.out_dir, state, packet.get('approved_by'), packet.get('reason'))
            except (ValueError, OSError, KeyError, TypeError) as exc:
                raise SpecGateError('BASELINE_APPROVAL_REQUIRED', str(exc), status=422,
                                    details=state.get('diff_summary')) from exc
            approved["approval_receipt"] = receipt
            self._tacc_baseline = approved
            self._verification_pin = None
            self.delivery_checks = None
            self._gate_pop(packet['approved_by'])
            self.status = 'running'
            self.emit(packet['approved_by'], 't_acc', 'T-ACC', 'baseline_approved', packet['reason'])
            self.save()
            self._maybe_complete()
            self.save()
            return dict(baseline=approved, progress=self.snapshot())


    def _approved_test_revisions(self, test_file: str, candidate_hash: str,
                                 original_hash: str) -> list[dict]:
        folder = control_root(self.out_dir) / "test-revisions"
        rows = []
        if not folder.is_dir():
            return rows
        for path in sorted(folder.glob("*/*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if (str(record.get("test_file") or "").replace("\\", "/") == test_file
                    and str(record.get("candidate_hash") or "") == candidate_hash
                    and str(record.get("original_hash") or "") == original_hash
                    and record.get("status") in {"reviewed", "committed"}):
                rows.append(record)
        return rows

    def _baseline_drift_review(self, baseline: dict) -> dict | None:
        baseline_path = baseline.get("path")
        if not baseline_path or baseline.get("status") != "frozen":
            return None
        if not Path(baseline_path).is_file():
            return None
        try:
            issues = t_acc_pipeline.baseline_drift(
                self.out_dir, baseline_path, self.out_dir / "spec.json")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"status": "error", "detail": f"基线漂移检查失败：{type(exc).__name__}: {exc}"}
        if not issues:
            return None
        changed = []
        for issue in issues:
            path = str(issue.get("path") or "").replace("\\", "/")
            kind = str(issue.get("kind") or "")
            if not path.startswith("tests/") or kind != "modified":
                return {"status": "unreviewed",
                        "detail": "基线漂移包含未审查变更：" + f"{path}({kind})",
                        "issues": issues}
            target = self.out_dir / path
            if not target.is_file():
                return {"status": "unreviewed", "detail": f"测试文件缺失：{path}", "issues": issues}
            current_hash = _file_hash(target)
            original_hash = str(issue.get("expected") or "")
            records = self._approved_test_revisions(path, current_hash, original_hash)
            if not records:
                return {"status": "unreviewed",
                        "detail": f"测试基线漂移缺少已复核修订记录：{path}",
                        "issues": issues}
            changed.append({"path": path, "expected": original_hash,
                            "actual": current_hash, "revision": records[-1].get("version")})
        try:
            state = ensure_baseline(
                self.out_dir, self.out_dir / "spec.json",
                parent_baseline_path=baseline_path,
                legacy_same_spec=True)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"status": "error", "detail": f"基线候选生成失败：{type(exc).__name__}: {exc}"}
        state["changed_tests"] = changed
        return state

    def _classify_t_acc_failures(self, t_acc: dict) -> dict:
        failures = [row for row in (t_acc.get("failures") or []) if isinstance(row, dict)]
        groups = {"baseline": [], "environment": [], "contract": [], "coverage": [],
                  "behavior": [], "integration": []}
        for row in failures:
            code = str(row.get("code") or "")
            category = str(row.get("category") or "contract")
            if code == "BASELINE_DRIFT" or "baseline" in code.lower():
                groups["baseline"].append(row)
            elif category in {"environment", "runner"} or code.startswith("WEB_"):
                groups["environment"].append(row)
            elif category == "coverage":
                groups["coverage"].append(row)
            elif category == "integration":
                groups["integration"].append(row)
            elif category == "behavior":
                groups["behavior"].append(row)
            else:
                groups["contract"].append(row)
        input_blockers = len(groups["baseline"]) + len(groups["environment"]) + len(
            groups["contract"]) + len(groups["coverage"])
        if not failures:
            # 旧报告没有结构化失败明细时沿用原有返修路径；有明细时只按明确分类派发。
            repairable = True
        else:
            repairable = bool(groups["behavior"] or groups["integration"]) and not input_blockers
        return {
            "groups": groups,
            "input_blockers": input_blockers,
            "code_repairable": repairable,
            "summary": "；".join(
                f"{name}={len(rows)}" for name, rows in groups.items() if rows),
        }

    def _quality_binding(self):
        if self.web_quality_policy == "v2" or (self._build or {}).get("web_quality_policy") == "v2":
            capability = ((self.spec or {}).get("delivery_contract") or {}).get("capability")
            return dict(policy_version="v2", capability=capability)
        return {}

    def _ensure_tacc_baseline(self) -> dict:
        """第一次自修前把可信基线冻结到工程外的控制区，整个 run 只冻一次。"""
        if not self._tacc_baseline or self._tacc_baseline.get("status") != "frozen":
            spec = self.out_dir / "spec.json"
            options = {"scope": (self._build or {}).get("baseline_scope"), **self._quality_binding()}
            if self._upgrade:
                if not self._upgrade.get('parent'):
                    raise ValueError('规格升版缺少可信父基线，禁止重新冻结 v1')
                options.update(parent_baseline_path=self._upgrade['parent'], parent_hash=self._upgrade['parent_hash'])
            state = ensure_baseline(self.out_dir, spec if spec.is_file() else None, **options)
            self._tacc_baseline = state
            if state.get('status') == 'pending_approval':
                return state
            if state.get("status") == "frozen":
                self.emit("system", "t_acc", "T-ACC", "t_acc_baseline_frozen",
                          f"自修前基线已冻结：{state.get('path')}")
            else:
                self.emit("system", "t_acc", "T-ACC", "t_acc_baseline_missing",
                          f"基线未冻结：{state.get('detail')}")
        return self._tacc_baseline

    def _run_project_review(self) -> dict:
        """Call the independent reviewer model on the whole project after T-ACC passes."""
        started = time.perf_counter()
        calls_before = self.model_calls
        context = project_review.build_context(
            self.out_dir, self.spec or {}, plan=self.plan,
            scaffold=(self._build or {}).get("scaffold"),
            tasks=list(self.tasks.values()),
            delivery_checks=self.delivery_checks)
        with self._without_lock():
            summary, _report = project_review.run_review(
                self._provider, self.out_dir, self.spec or {},
                context=context, request_id="final_review")
        summary["duration_ms"] = max(0, int((time.perf_counter() - started) * 1000))
        summary["model_calls"] = self.model_calls - calls_before
        status = str(summary.get("status") or "manual_required")
        action = {"passed": "final_review_passed", "issues_found": "final_review_failed"}.get(
            status, "final_review_manual")
        blocking = (summary.get("counts") or {}).get("blocking", 0)
        self.emit("system", "final_review", self.plan_id or self.instance_id, action,
                  f"最终语义评审：{status}（blocking {blocking}）")
        return summary

    def _refresh_agentic_cases(self) -> None:
        previous = (self.delivery_checks or {}).get("t_acc") or {}
        if previous.get("status") == "passed" or not self._can_edit_test():
            return
        build = self._build
        doc = agentic_executor.build_agentic_case_mapping(
            self.out_dir, self.spec, build["scaffold"], build["profile"], write=False)
        path = file_scope.resolve_inside(self.out_dir, "tests/t_acc_cases.json")
        if not path.exists() or json.loads(path.read_bytes()) != doc:
            # Never sign unrelated workspace changes while refreshing the mapping.
            problems = assembly.verify_g1_manifest(self.out_dir)
            if problems:
                raise ValueError("；".join(problems[:5]))
            scaffold_contract.write_json(path, doc)
            agentic_executor.refresh_agentic_g1(self.out_dir)
        build["cases"] = doc

    def _run_delivery_checks(self) -> None:
        """Agentic 冒烟通过后，两条路线共用独立验收、证据绑定和最终评审。"""
        checks = {}
        if (self._build or {}).get("mode") == "agentic":
            self._verification_pin = None
            try:
                self._check_inputs()
                out_dir, spec, build = self.out_dir, self.spec, self._build
                with self._without_lock():
                    with agentic_executor._workspace_lock(out_dir):
                        self._refresh_agentic_cases()
                    tested = execution.workspace_files(out_dir)
                    report = agentic_executor.verify_agentic_delivery(out_dir, spec, build)
                    if tested != execution.workspace_files(out_dir):
                        raise ValueError("工程在验收期间变化，需重新验收")
            except (OSError, RuntimeError, ValueError) as exc:
                report = {"status": "failed", "detail": str(exc)}
            checks["agentic"] = report
            if report.get("web_quality"):
                checks["web_quality"] = report["web_quality"]
            self.delivery_checks = checks
            status = report["status"]
            detail = str(report.get("detail") or report.get("report_path") or status)
            self.emit("system", "delivery", self.plan_id, f"agentic_checks_{status}", detail)
            if status != "passed":
                unit_fail = next(
                    (c for c in (report.get("checks") or [])
                     if isinstance(c, dict) and c.get("kind") == "unittest" and c.get("status") != "passed"),
                    None,
                )
                if (unit_fail and self._final_review_round > 0
                        and self._t_acc_round < MAX_T_ACC_REPAIR_ROUNDS + self._final_review_round
                        and self.auto_execute and not self.mock):
                    fr_task = self.tasks.get(f"FR-R{self._final_review_round}") or {}
                    fr_blob = json.dumps(fr_task, ensure_ascii=False)
                    target_mod = next(
                        (m for m in (build.get("scaffold", {}).get("modules") or [])
                         if isinstance(m, dict) and m.get("file_path") and str(m["file_path"]).endswith(".py")
                         and (str(m["file_path"]) in fr_blob or Path(str(m["file_path"])).name in fr_blob)),
                        None,
                    )
                    if target_mod is None:
                        target_mod = agentic_executor._resolve_repair_module_from_evidence(
                            build.get("scaffold") or {}, unit_fail)
                    if target_mod is not None and target_mod.get("file_path"):
                        self._t_acc_round += 1
                        repair_id = f"T-ACC-R{self._t_acc_round}"
                        repair_task = {
                            "task_id": repair_id,
                            "name": (f"修复 {target_mod['file_path']} 以恢复全量单测"
                                     "（必须保证 python -B -m unittest discover -s tests 全部通过，禁止修改测试文件）"),
                            "write_paths": [target_mod["file_path"]],
                            "design_refs": [target_mod["module_id"]] if target_mod.get("module_id") else [],
                            "requirement_refs": list(target_mod.get("requirement_ids") or []),
                            "repair_round": self._t_acc_round,
                        }
                        self.emit("system", "t_acc", "T-ACC", "t_acc_repair_dispatched",
                                  f"全量单测回归失败，自动派发 {repair_id} 修复 {target_mod['file_path']}")
                        try:
                            runner = self._agentic_runner("repair", repair_id)
                            with self._without_lock():
                                with agentic_executor._workspace_lock(out_dir):
                                    agentic_executor._execute(
                                        out_dir, spec, build, repair_task, runner,
                                        agentic_executor._default_timeout(), failure=unit_fail)
                                    agentic_executor.refresh_agentic_g1(out_dir)
                            self._run_delivery_checks()
                            return
                        except Exception as exc:
                            detail = f"{detail}；自动回归返修失败：{exc}"
                self._open_gate("t_acc_failed", "T-ACC", detail, reason=detail)
                return
        out_dir = self.out_dir
        with self._without_lock():
            scaffold = check_scaffold(out_dir)
        if (self._upgrade and 'agentic' not in checks and self._build
                and self._build['scaffold'].get('app_type') == 'web'
                and self._build['scaffold']['assembly']['entry_file'].endswith('.py')):
            try:
                spec_copy, build_copy = self.spec, self._build
                with self._without_lock():
                    checks['upgrade_web'] = agentic_executor.probe_upgrade(out_dir, spec_copy, build_copy, 15)
            except (RuntimeError, OSError, ValueError, SyntaxError) as exc:
                self._open_gate('t_acc_failed', 'T-ACC', str(exc), reason=str(exc))
                return
        with self._without_lock():
            manifest = probe_manifest(out_dir)
        for kind, report, prefix in (
                ("scaffold", scaffold, "scaffold_check"),
                ("manifest", manifest, "manifest_probe")):
            status = str(report.get("status") or "missing")
            issues = report.get("issues") or []
            if status == "passed":
                detail = f"{prefix} 通过"
            elif status in {"missing", "skipped"}:
                detail = f"{prefix} 跳过：{issues[0] if issues else '未提供契约或清单'}"
            else:
                detail = f"{prefix} 未通过：{'；'.join(str(item) for item in issues[:3])}"
                if kind == "manifest" and report.get("stderr_tail"):
                    detail += f"｜stderr: {report['stderr_tail'].splitlines()[-1][:160]}"
            self.emit("system", kind, kind, f"{prefix}_{status}", detail)

        if "agentic" in checks:
            checks.update(scaffold=scaffold, manifest=manifest)
            problems = assembly.verify_g1_manifest(self.out_dir)
            for item in (scaffold, manifest):
                if item["status"] not in {"passed", "skipped"}:
                    problems.extend(item.get("issues") or [item["status"]])
            concrete_artifacts = [
                item.strip().replace("\\", "/")
                for item in (self._build["profile"]["delivery_contract"].get("required_artifacts") or [])
                if agentic_executor._is_concrete_artifact_path(item)
            ]
            for name in ("tests/t_acc_cases.json", "README.md", "requirements.lock", *concrete_artifacts):
                if not file_scope.resolve_inside(self.out_dir, name).is_file():
                    problems.append(f"缺少 {name}")
            if problems:
                detail = "；".join(problems[:5])
                self._open_gate("t_acc_input_error", "T-ACC", detail, reason=detail)
                return
        try:
            baseline = self._ensure_tacc_baseline()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._open_gate('t_acc_input_error', 'T-ACC', str(exc), reason=str(exc))
            return
        drift = self._baseline_drift_review(baseline)
        if drift:
            if drift.get("status") == "pending_approval":
                self._tacc_baseline = drift
                self.delivery_checks = dict(
                    checks, scaffold=scaffold, manifest=manifest,
                    baseline_candidate={key: drift.get(key) for key in
                                        ("status", "error", "detail", "diff_summary",
                                         "parent_path", "spec_path", "changed_tests")})
                self._open_gate("baseline_approval", self.iteration_id,
                                drift.get("detail") or "测试基线漂移待审批",
                                reason=drift.get("error") or "BASELINE_APPROVAL_REQUIRED")
                return
            detail = str(drift.get("detail") or "测试基线漂移需要人工差异审查")
            self._open_gate("t_acc_input_error", "T-ACC", detail, reason=detail)
            return
        if baseline.get('status') == 'pending_approval':
            self.delivery_checks = dict(checks, scaffold=scaffold, manifest=manifest,
                                        t_acc={key: baseline[key] for key in
                                               ('status', 'http_status', 'error', 'detail', 'diff_summary')})
            self.delivery_checks['t_acc'].update(candidate_hash=baseline['candidate']['candidate_hash'],
                policy_migration_hash=baseline['candidate'].get('policy_migration_hash'),
                test_source_diff=baseline['diff_summary']['test_source_diff'])
            self._open_gate('baseline_approval', self.iteration_id, baseline['detail'], reason=baseline['error'])
            return
        transition_pin = {}
        if self._assembled:
            try:
                transition_pin = workbench_tacc.refresh_delivery_manifest(self.out_dir)
            except (OSError, ValueError, KeyError, TypeError, scaffold_contract.ScaffoldError) as exc:
                self._verification_pin = None
                self._open_gate("t_acc_input_error", "T-ACC", str(exc), reason=str(exc))
                return
        tested_files = execution.workspace_files(self.out_dir)
        verification_inputs = {str(path.resolve()): _file_hash(path) for path in (
            workbench_tacc.POLICY_PATH, Path(baseline.get('path') or '__missing_baseline__'))
            if Path(path).is_file()}
        attempt_no = self._t_acc_round + 1
        self.tacc_attempt_number = attempt_no
        self.emit("system", "t_acc", "T-ACC", "t_acc_started",
                  f"开始独立验收（attempt {attempt_no}）")
        strict = (self._input_pin or {}).get("pin_version") == 2
        if strict:
            baseline = dict(baseline, coordinator_dir=str(self.iteration_store.root),
                            transition_pin=transition_pin, generation=self.iteration_id)
        with self._without_lock():
            t_acc = run_t_acc(out_dir, spec_path=out_dir / "spec.json",
                              attempt=attempt_no, baseline=baseline, **self._quality_binding())
        unchanged = execution.workspace_files(self.out_dir) == tested_files
        if strict:
            if not unchanged:
                with coordinator.transaction(self.iteration_store.root) as record:
                    coordinator.set_state(record, "RECOVERY_REQUIRED", "WORKSPACE_CHANGED")
            state = self.iteration_store.recover_project_state()
            if (not state.get("absorbed_attempts", {}).get(state.get("attempt_id")) or
                    state["recovery_state"] != {0: "T_ACC_PASSED", 1: "T_ACC_FAILED",
                        2: "T_ACC_INPUT_ERROR", 3: "T_ACC_INTERNAL_ERROR"}.get(t_acc.get("exit_code"))):
                t_acc.update(status="internal_error", exit_code=3, detail="RECOVERY_REQUIRED")
        if (t_acc.get('status') == 'passed' and t_acc.get('exit_code') == 0
                and not unchanged):
            t_acc = {**t_acc, 'status': 'input_error', 'exit_code': 2,
                     'detail': '工程在验收期间变化，本次报告不能绑定当前工程'}
        self._verification_pin = None
        if t_acc.get("web_quality"):
            checks["web_quality"] = t_acc["web_quality"]
        self.delivery_checks = {**checks, "scaffold": scaffold, "manifest": manifest, "t_acc": t_acc}
        status = str(t_acc.get("status") or "skipped")
        failures = t_acc.get("failures") or []
        brief = "；".join(
            str(row.get("code") or row.get("target") or "未知失败") for row in failures[:3]
        ) or str(t_acc.get("detail") or "见 acceptance_report.json")
        if status == "passed" and t_acc.get("exit_code") == 0:
            report = Path(t_acc.get('report_path') or '__missing_report__')
            verified_at = now_iso()
            if self._assembled:
                try:
                    intent = workbench_tacc.mark_manifest_verified(self.out_dir, transition_pin, t_acc)
                    verification_inputs.update(transition_pin)
                    sidecar = self.out_dir / "project_files.json"
                    if sidecar.is_file():
                        verification_inputs[str(sidecar.resolve())] = _file_hash(sidecar)
                    verified_at = intent["verified_at"]
                    for key in ("inventory_revision", "sealed_inventory_sha256", "product_payload_sha256"):
                        t_acc[key] = intent[key]
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    t_acc.update(status="error", exit_code=3, detail=str(exc))
                    self._open_gate("t_acc_input_error", "T-ACC", str(exc), reason=str(exc))
                    return
            self._verification_pin = ({'workspace_hash': execution.digest(execution.workspace_files(self.out_dir)),
                                       'report_hash': _file_hash(report), 'verified_at': verified_at,
                                       'verification_inputs': verification_inputs, **self._quality_binding()}
                                      if report.is_file() else None)
            if report.is_file():
                try:
                    from import_provenance import update_verification_scopes
                    update_verification_scopes(self.out_dir, workspace=self.out_dir,
                                               report_path=report)
                except OSError:
                    pass
            if self._final_review_required():
                self.emit("system", "final_review", self.plan_id or self.instance_id,
                          "final_review_started", "T-ACC 通过，开始最终语义评审")
                try:
                    self.delivery_checks["final_review"] = self._run_project_review()
                except Exception as exc:
                    self.delivery_checks["final_review"] = {
                        "status": "manual_required", "verdict": "manual_required",
                        "summary": "最终语义评审未完成", "counts": {"blocking": 0, "total": 0},
                        "errors": [f"{type(exc).__name__}: {exc}"],
                    }
                review = self.delivery_checks.get("final_review") or {}
                if (str(review.get("status") or "") == "issues_found"
                        and not self._final_review_has_blocking(review)):
                    review["advisory_only"] = True
                    self.emit("system", "final_review", self.plan_id or self.instance_id,
                              "final_review_advisory_recorded",
                              f"最终语义评审仅含 {int((review.get('counts') or {}).get('advisory') or 0)} 条建议，"
                              "不进入代码返修，报告保留并交由交付确认")
                elif (str(review.get("status") or "") == "issues_found"
                        and self.auto_execute and self.codegen and self._build
                        and self._final_review_round < MAX_FINAL_REVIEW_REPAIR_ROUNDS):
                    self._final_review_round += 1
                    try:
                        repaired = self._schedule_final_review_repair(review)
                    except Exception as exc:  # noqa: BLE001 - 返修失败保留原评审结果
                        repaired = False
                        fr_tid = f"FR-R{self._final_review_round}"
                        if fr_tid in self.tasks and self.tasks[fr_tid].get("status") == "running":
                            self.tasks[fr_tid]["status"] = "failed"
                            self.tasks[fr_tid]["finished_at"] = now_iso()
                            self.tasks[fr_tid]["error"] = f"{type(exc).__name__}: {exc}"
                        self.emit("system", "final_review", self.plan_id or self.instance_id,
                                  "final_review_repair_error",
                                  f"最终评审返修失败：{type(exc).__name__}: {exc}")
                    if repaired:
                        self._t_acc_round += 1
                        self._run_delivery_checks()
                        return
            detail = "T-ACC 通过：run_t_acc.py 退出码 0，门禁报告已落盘"
        elif status == "failed" and t_acc.get("exit_code") == 1:
            detail = f"T-ACC 未通过（退出码 1）：{brief}"
            classes = self._classify_t_acc_failures(t_acc)
            self.emit("system", "t_acc", "T-ACC", "t_acc_failure_classified",
                      f"失败分类：{classes['summary'] or brief}")
            if classes["groups"]["baseline"]:
                baseline_state = self._ensure_tacc_baseline()
                drift = self._baseline_drift_review(baseline_state)
                if drift and drift.get("status") == "pending_approval":
                    self._tacc_baseline = drift
                    self.delivery_checks = {**checks, "t_acc": t_acc,
                                            "baseline_candidate": {
                                                key: drift.get(key) for key in
                                                ("status", "error", "detail", "diff_summary",
                                                 "parent_path", "spec_path", "changed_tests")}}
                    self._open_gate("baseline_approval", self.iteration_id,
                                    drift.get("detail") or "测试基线漂移待审批",
                                    reason=drift.get("error") or "BASELINE_APPROVAL_REQUIRED")
                    return
                detail = str((drift or {}).get("detail")
                             or "测试基线漂移需要差异审查，未派发代码返修")
                self.emit("system", "t_acc", "T-ACC", "t_acc_repair_skipped", detail)
                self._open_gate("t_acc_input_error", "T-ACC", detail, reason=detail)
                return
            if classes["input_blockers"] or not classes["code_repairable"]:
                gate = "t_acc_internal_error" if classes["groups"]["environment"] else "t_acc_input_error"
                detail = (f"T-ACC 失败均为不可代码返修类别（{classes['summary']}）：{brief}；"
                          "未创建 T-ACC 返修任务，不消耗模型返修额度")
                self.emit("system", "t_acc", "T-ACC", "t_acc_repair_skipped", detail)
                if classes["groups"]["contract"] or classes["groups"]["coverage"]:
                    gate = "t_acc_failed"
                self._open_gate(gate, "T-ACC", detail, reason=detail)
                return
            if self._t_acc_round < MAX_T_ACC_REPAIR_ROUNDS:
                self._t_acc_round += 1
                self.emit("system", "t_acc", "T-ACC", "t_acc_failed", detail)
                if self._schedule_t_acc_repair(detail, t_acc=t_acc):
                    self._run_delivery_checks()
                return
            else:
                detail += "（已超二级自修额度）"
                self._open_gate("t_acc_failed", "T-ACC", detail, reason=detail)
        elif status == "input_error":
            # 退出码 2：输入缺失/缺锁/缺基线，派返修没有意义，交人工补齐后换新 attempt
            detail = f"T-ACC 输入错误（退出码 2），补齐输入后换新 attempt：{brief}"
            self._open_gate("t_acc_input_error", "T-ACC", detail, reason=detail)
        elif status == "internal_error":
            # 退出码 3：环境/裁判故障，保留证据，恢复后重跑，不改产物
            detail = f"T-ACC 环境或裁判故障（退出码 3），恢复后重跑：{brief}"
            self._open_gate("t_acc_internal_error", "T-ACC", detail, reason=detail)
        else:
            detail = f"T-ACC 未完成：{brief}"
            if self._assembled or status != "skipped":
                self._open_gate("t_acc_internal_error", "T-ACC", detail, reason=detail)
        self.emit("system", "t_acc", "T-ACC", f"t_acc_{status}", detail)

    def _schedule_final_review_repair(self, review: dict) -> bool:
        """把最终语义评审的 blocking finding 派发给既有定向返修并重新验收。"""
        import repair as module_repair
        import web_project

        if not self._final_review_has_blocking(review):
            self.emit("system", "final_review", self.plan_id or self.instance_id,
                      "final_review_advisory_recorded",
                      "最终语义评审没有 blocking finding，仅记录建议，不派发代码返修")
            return False
        task_key = f"FR-R{self._final_review_round}"
        if task_key in self.tasks:
            return False
        self._check_inputs()
        scaffold = (self._build or {}).get("scaffold") or {}
        modules = [item for item in scaffold.get("modules") or [] if isinstance(item, dict)]
        profile = (self._build or {}).get("profile") or {}
        report: dict = {}
        report_path = Path(str(review.get("report_path") or review.get("report_json") or ""))
        if report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = {}
        findings = [row for row in (report.get("findings") or review.get("findings") or [])
                    if isinstance(row, dict) and row.get("severity") == "blocking"]
        checked = report.get("checked_acceptance") or review.get("checked_acceptance") or []
        entry_file = str((scaffold.get("assembly") or {}).get("entry_file") or "main.py")
        module_by_id = {str(item.get("module_id")): item for item in modules}
        spec_acceptance = {str(row.get("id")): row for row in (self.spec or {}).get("acceptance") or []
                           if isinstance(row, dict)}
        groups: dict[str, dict] = {}
        unrepairable: list[str] = []

        def add_target(identifier: str, module: dict | None, finding: dict) -> None:
            group = groups.setdefault(identifier, {"module": module, "findings": [],
                                                   "acceptance_failures": []})
            group["findings"].append(finding)

        spec_write_paths_by_mid: dict[str, set[str]] = {}
        for smod in (self.spec or {}).get("modules") or []:
            if isinstance(smod, dict) and smod.get("id"):
                spec_write_paths_by_mid[f"MOD-{smod['id']}"] = {
                    str(p).replace("\\", "/").lstrip("./")
                    for p in (smod.get("write_paths") or []) if isinstance(p, str)
                }
        covered_acc_by_finding: set[str] = set()
        for finding in findings:
            raw_file = str(finding.get("file") or "").replace("\\", "/").lstrip("./")
            target_module = None
            for module in modules:
                mid = str(module.get("module_id") or "")
                files = {
                    str(module.get("file_path") or "").replace("\\", "/").lstrip("./"),
                    str(module.get("test_file") or "").replace("\\", "/").lstrip("./"),
                    *{str(p).replace("\\", "/").lstrip("./") for p in module.get("write_paths") or []},
                    *{str(p).replace("\\", "/").lstrip("./") for p in agentic_executor._asset_paths(module)},
                    *spec_write_paths_by_mid.get(mid, set()),
                }
                if raw_file and raw_file in files:
                    target_module = module
                    break
            if raw_file == entry_file:
                add_target("entry", None, finding)
                covered_acc_by_finding.update(str(a) for a in (finding.get("acceptance_refs") or []) if a)
            elif target_module is not None:
                if raw_file == str(target_module.get("test_file") or ""):
                    unrepairable.append(raw_file)
                    continue
                add_target(str(target_module["module_id"]), target_module, finding)
                covered_acc_by_finding.update(str(a) for a in (finding.get("acceptance_refs") or []) if a)
            else:
                det_kind = workbench_tacc.classify_deterministic_review_finding(
                    finding, scaffold, root=self.out_dir)
                if det_kind:
                    add_target(det_kind, None, finding)
                    covered_acc_by_finding.update(str(a) for a in (finding.get("acceptance_refs") or []) if a)
                elif raw_file:
                    unrepairable.append(raw_file)
        for row in checked:
            if not isinstance(row, dict) or row.get("status") == "covered":
                continue
            acc_id = str(row.get("acceptance_id") or "")
            if acc_id and acc_id in covered_acc_by_finding:
                continue
            acc = spec_acceptance.get(acc_id) or {}
            module_ids = [str(item) for item in acc.get("module_ids") or []]
            for spec_module_id in module_ids:
                module = module_by_id.get(f"MOD-{spec_module_id}")
                if module is None:
                    continue
                synthetic = {
                    "severity": "blocking", "rule": "FINAL-REVIEW-ACCEPTANCE",
                    "file": module.get("file_path"), "line": 1,
                    "evidence": f"{row.get('acceptance_id')}: {row.get('status')} — {row.get('evidence')}",
                    "suggestion": "按冻结验收补齐实现与测试",
                    "acceptance_refs": [row.get("acceptance_id")],
                }
                add_target(str(module["module_id"]), module,
                           synthetic)
                groups[str(module["module_id"])]["acceptance_failures"].append(row)

        if not groups:
            if unrepairable:
                self.emit("system", "final_review", self.plan_id or self.instance_id,
                          "final_review_unrepairable",
                          "最终评审问题无法定位到可修复模块：" + "、".join(unrepairable[:5]))
            return False
        task_id = f"FR-R{self._final_review_round}"
        task = {
            "task_id": task_id,
            "name": f"最终评审返修（第 {self._final_review_round}/{MAX_FINAL_REVIEW_REPAIR_ROUNDS} 轮）",
            "kind": "assembly",
            "priority": 1,
            "suggested_role": "ai",
            "status": "running",
            "attempts": 0,
            "repair_round": self._final_review_round,
            "last_error": "",
            "deliverable": "按最终语义评审修复的工程代码",
            "acceptance_items": ["回复最终评审 blocking finding 并重新验收"],
            "artifact_ids": [],
            "evidence": [],
        }
        self.tasks[task_id] = task
        self.order.append(task_id)
        self.layers.append([task_id])
        self.emit("system", "task", task_id, "final_review_repair_dispatched",
                  f"最终语义评审发现问题，派发定向返修 {task_id}")
        changed_paths: list[str] = []
        failures: list[str] = []
        rechecks: list[dict] = []
        proposals: list[dict] = []
        formal = (self._input_pin or {}).get("pin_version") == 2
        work = self._begin_formal_repair("final_review_issues") if formal else self.out_dir
        agentic = bool(self._build and self._build.get("mode") == "agentic" and not self.mock)
        entry_file = str((scaffold.get("assembly") or {}).get("entry_file")
                         or profile.get("entry_file") or "")
        import execution_contract
        before_work = execution_contract.workspace_files(work)
        has_pure_css_group = False
        batch_allowed_paths: set[str] | None = set()
        batch_aborted = False
        for identifier, group in groups.items():
            module = group["module"]
            failure = {
                "final_review": {
                    "summary": review.get("summary") or "",
                    "findings": group["findings"],
                    "acceptance_failures": group["acceptance_failures"],
                },
                "summary": review.get("summary") or "最终语义评审发现问题",
            }
            group_finding_files = [
                str(f.get("file") or "").replace("\\", "/").lstrip("./")
                for f in group["findings"]
                if isinstance(f, dict) and str(f.get("file") or "").strip()
            ]
            is_pure_css_group = (
                identifier not in {"deterministic:docs", "deterministic:artifacts"}
                and bool(group_finding_files)
                and all(p.lower().endswith(".css") for p in group_finding_files)
            )
            css_whitelist: list[str] = []
            before_group: dict[str, str] = {}
            before_group_bytes: dict[str, bytes] = {}
            if is_pure_css_group:
                has_pure_css_group = True
                if not agentic:
                    unrepairable.append(f"{identifier}: 非 Agentic 路径未证明纯样式写入隔离，已停止自动返修转人工")
                    failures.append(f"{identifier}: 纯样式返修需人工处理（非 Agentic 路径）")
                    continue
                try:
                    for rel in dict.fromkeys(group_finding_files):
                        resolved = file_scope.resolve_inside(work, rel)
                        norm_rel = resolved.relative_to(Path(work).resolve()).as_posix()
                        if norm_rel not in css_whitelist:
                            css_whitelist.append(norm_rel)
                except ValueError as exc:
                    failures.append(f"{identifier}: PATH_VIOLATION 非法样式路径：{exc}")
                    batch_aborted = True
                    break
                before_group = execution_contract.workspace_files(work)
                if not formal:
                    before_group_bytes = {
                        rel: (Path(work) / rel).read_bytes()
                        for rel in before_group
                        if (Path(work) / rel).is_file()
                    }
                if batch_allowed_paths is not None:
                    batch_allowed_paths.update(css_whitelist)
            else:
                # Non-CSS group: record known module/entry paths if finite, else disable union narrowing for non-CSS
                if batch_allowed_paths is not None:
                    known_paths: set[str] = set(group_finding_files)
                    if module is not None:
                        if module.get("file_path"):
                            known_paths.add(str(module["file_path"]).replace("\\", "/").lstrip("./"))
                        for p in module.get("write_paths") or []:
                            if isinstance(p, str) and p.strip():
                                known_paths.add(p.replace("\\", "/").lstrip("./"))
                        for p in agentic_executor._asset_paths(module):
                            known_paths.add(str(p).replace("\\", "/").lstrip("./"))
                    elif identifier == "entry" and entry_file:
                        known_paths.add(entry_file.replace("\\", "/").lstrip("./"))
                    if known_paths and identifier not in {"deterministic:docs", "deterministic:artifacts"}:
                        batch_allowed_paths.update(known_paths)
                    else:
                        batch_allowed_paths = None
            is_non_python_entry = (
                identifier == "entry"
                and bool(entry_file)
                and Path(entry_file).suffix.lower() != ".py"
            )
            try:
                if is_pure_css_group:
                    repair_task = {
                        "task_id": str((module or {}).get("task_id") or identifier),
                        "name": (str((module or {}).get("responsibility") or identifier)
                                 + "（纯样式返修：严禁修改非 CSS 文件与后端 .py 代码）"),
                        "write_paths": list(css_whitelist),
                        "design_refs": ([module["module_id"]]
                                        if module and module.get("module_id") else []),
                        "requirement_refs": list((module or {}).get("requirement_ids") or []),
                        "repair_round": self._final_review_round,
                    }
                    result = agentic_executor.repair_task(
                        work, self.spec or {}, self._build, repair_task,
                        {"command": "repair:final_review",
                         "stdout_tail": json.dumps(failure["final_review"], ensure_ascii=False)},
                        runner=self._agentic_runner("repair", f"{task_id}:{identifier}"))
                elif identifier in {"deterministic:docs", "deterministic:artifacts"}:
                    result = workbench_tacc.apply_deterministic_review_repair(
                        work, scaffold, profile, identifier,
                        round_no=self._final_review_round)
                elif is_non_python_entry:
                    target_mod = module
                    if target_mod is None:
                        for cand in scaffold.get("modules") or []:
                            if (cand.get("file_path") == entry_file
                                    or entry_file in (cand.get("write_paths") or [])):
                                target_mod = cand
                                break
                    if agentic:
                        write_paths = (agentic_executor._asset_paths(target_mod)
                                       if target_mod is not None else [entry_file])
                        repair_task = {
                            "task_id": str((target_mod or {}).get("task_id") or task_id),
                            "name": (target_mod or {}).get("responsibility") or f"修复入口 {entry_file}",
                            "write_paths": write_paths or [entry_file],
                            "design_refs": ([target_mod["module_id"]]
                                            if target_mod and target_mod.get("module_id") else []),
                            "requirement_refs": list((target_mod or {}).get("requirement_ids") or []),
                            "repair_round": self._final_review_round,
                        }
                        with agentic_executor._workspace_lock(work):
                            result = agentic_executor._execute(
                                work, self.spec or {}, self._build, repair_task,
                                self._agentic_runner("repair", f"{task_id}:entry"),
                                agentic_executor._default_timeout(),
                                failure={"command": "repair:final_review",
                                         "stdout_tail": json.dumps(failure["final_review"], ensure_ascii=False)},
                                target_paths=repair_task["write_paths"])
                    elif isinstance(profile.get("web"), dict) and target_mod is not None:
                        result = web_project.repair_target(
                            work, self.spec or {}, scaffold, profile,
                            str(target_mod.get("module_id") or identifier),
                            {"final_review": failure["final_review"]},
                            lambda system, user, _rid=f"repair:{task_id}:entry": self._provider(
                                system, user, request_id=_rid),
                            round_no=self._final_review_round)
                    else:
                        failures.append(f"entry: 非 Python 入口 {entry_file} 缺少 Agentic 或 Web 画像，无法返修")
                        continue
                elif identifier == "entry":
                    if agentic and entry_file:
                        repair_task = {
                            "task_id": f"{task_id}:entry",
                            "name": f"修复入口 {entry_file}（修复最终评审 blocking finding，禁止破坏既有路由与测试）",
                            "write_paths": [entry_file],
                            "design_refs": [],
                            "requirement_refs": [],
                            "repair_round": self._final_review_round,
                        }
                        with agentic_executor._workspace_lock(work):
                            result = agentic_executor._execute(
                                work, self.spec or {}, self._build, repair_task,
                                self._agentic_runner("repair", f"{task_id}:entry"),
                                agentic_executor._default_timeout(),
                                failure={"command": "repair:final_review",
                                         "stdout_tail": json.dumps(failure["final_review"], ensure_ascii=False)},
                                target_paths=[entry_file])
                    else:
                        result = module_repair.apply_integration_repair(
                            work, scaffold, failure,
                            lambda system, user, _rid=f"repair:{task_id}:entry": self._provider(
                                system, user, request_id=_rid),
                            round_no=self._final_review_round, preferred_target="entry",
                            spec=self.spec, profile=profile)
                elif str(module.get("language") or "python") != "python":
                    if agentic:
                        repair_task = {
                            "task_id": str(module.get("task_id") or identifier),
                            "name": module.get("responsibility") or identifier,
                            "write_paths": agentic_executor._asset_paths(module) or [module.get("file_path")],
                            "design_refs": [module["module_id"]] if module.get("module_id") else [],
                            "requirement_refs": list(module.get("requirement_ids") or []),
                            "repair_round": self._final_review_round,
                        }
                        with agentic_executor._workspace_lock(work):
                            result = agentic_executor._execute(
                                work, self.spec or {}, self._build, repair_task,
                                self._agentic_runner("repair", f"{task_id}:{identifier}"),
                                agentic_executor._default_timeout(),
                                failure={"command": "repair:final_review",
                                         "stdout_tail": json.dumps(failure["final_review"], ensure_ascii=False)},
                                target_paths=repair_task["write_paths"])
                    elif not isinstance(profile.get("web"), dict):
                        failures.append(f"{identifier}: 缺少 Web 画像，无法返修前端资源")
                        continue
                    else:
                        result = web_project.repair_target(
                            work, self.spec or {}, scaffold, profile, identifier,
                            {"final_review": failure["final_review"]},
                            lambda system, user, _rid=f"repair:{task_id}:{identifier}": self._provider(
                                system, user, request_id=_rid),
                            round_no=self._final_review_round)
                else:
                    finding_files = [
                        str(f.get("file") or "").replace("\\", "/").lstrip("./")
                        for f in group["findings"]
                        if isinstance(f, dict) and f.get("file")
                    ]
                    mod_assets = set(agentic_executor._asset_paths(module)) | {str(module.get("file_path") or "")}
                    target_paths = [p for p in dict.fromkeys(finding_files) if p in mod_assets]
                    if not target_paths:
                        target_paths = [module.get("file_path")]
                    # 若 finding 明确要求补齐 delivery_contract 冻结的非测试必需产物（如 seed/terms.json），允许该模块一并写入
                    finding_text = " ".join(
                        f"{f.get('evidence') or ''} {f.get('suggestion') or ''}"
                        for f in group["findings"] if isinstance(f, dict)
                    )
                    for art in (profile.get("delivery_contract") or {}).get("required_artifacts") or []:
                        norm_art = str(art or "").replace("\\", "/").lstrip("./")
                        if (norm_art and agentic_executor._is_concrete_artifact_path(norm_art)
                                and not norm_art.startswith("tests/")
                                and norm_art in finding_text
                                and norm_art not in target_paths):
                            target_paths.append(norm_art)
                            if batch_allowed_paths is not None:
                                batch_allowed_paths.add(norm_art)
                    repair_task = {
                        "task_id": str(module.get("task_id") or identifier),
                        "name": (str(module.get("responsibility") or identifier)
                                 + "（修复最终评审 blocking finding，必须保证全量 python -B -m unittest discover -s tests 通过，禁止修改测试文件）"),
                        "write_paths": target_paths,
                        "design_refs": [module.get("module_id")],
                        "requirement_refs": list(module.get("requirement_ids") or []),
                        "repair_round": self._final_review_round,
                    }
                    if agentic:
                        with agentic_executor._workspace_lock(work):
                            result = agentic_executor._execute(
                                work, self.spec or {}, self._build, repair_task,
                                self._agentic_runner("repair", f"{task_id}:{identifier}"),
                                agentic_executor._default_timeout(),
                                failure={"command": "repair:final_review",
                                         "stdout_tail": json.dumps(failure["final_review"], ensure_ascii=False)},
                                target_paths=target_paths)
                    else:
                        try:
                            result = workbench_tacc.repair_module(
                                work, self._build, repair_task, self._provider, {},
                                failure=failure)
                        except Exception:
                            result = module_repair.apply_module_repair(
                                work, module, scaffold, failure,
                                lambda system, user, _rid=f"repair:{task_id}:{identifier}": self._provider(
                                    system, user, request_id=_rid),
                                round_no=self._final_review_round,
                                spec=self.spec, profile=profile)
            except Exception as exc:  # noqa: BLE001 - 保留失败原因，继续尝试其他目标
                if is_pure_css_group:
                    # First line of defense: check whether work was already mutated outside whitelist before exception
                    after_exc = execution_contract.workspace_files(work)
                    bad_exc = sorted(
                        rel for rel in (before_group.keys() | after_exc.keys())
                        if before_group.get(rel) != after_exc.get(rel)
                        and rel not in set(css_whitelist)
                    )
                    if bad_exc:
                        if not formal and before_group_bytes:
                            for rel in sorted(set(after_exc) - set(before_group)):
                                stray = Path(work) / rel
                                if stray.is_file():
                                    try:
                                        stray.unlink()
                                    except OSError:
                                        pass
                            for rel, data in before_group_bytes.items():
                                dst = Path(work) / rel
                                if not dst.is_file() or dst.read_bytes() != data:
                                    dst.parent.mkdir(parents=True, exist_ok=True)
                                    dst.write_bytes(data)
                        failures.append(f"{identifier}: PATH_VIOLATION 纯样式返修越权修改：{', '.join(bad_exc[:10])}")
                        batch_aborted = True
                        break
                failures.append(f"{identifier}: {type(exc).__name__}: {exc}")
                continue
            if is_pure_css_group:
                # Defense Layer 1 (per-group diff gate): strictly verify mutations against THIS group's CSS whitelist
                after_group = execution_contract.workspace_files(work)
                allowed_group_set = set(css_whitelist)
                bad_paths: list[str] = []
                for rel in sorted(before_group.keys() | after_group.keys()):
                    if before_group.get(rel) == after_group.get(rel):
                        continue
                    try:
                        file_scope.resolve_inside(work, rel)
                    except ValueError:
                        bad_paths.append(rel)
                        continue
                    if rel not in allowed_group_set:
                        bad_paths.append(rel)
                if bad_paths:
                    if not formal and before_group_bytes:
                        for rel in sorted(set(after_group) - set(before_group)):
                            stray = Path(work) / rel
                            if stray.is_file():
                                try:
                                    stray.unlink()
                                except OSError:
                                    pass
                        for rel, data in before_group_bytes.items():
                            dst = Path(work) / rel
                            if not dst.is_file() or dst.read_bytes() != data:
                                dst.parent.mkdir(parents=True, exist_ok=True)
                                dst.write_bytes(data)
                    failures.append(f"{identifier}: PATH_VIOLATION 纯样式返修越权修改非白名单文件：{', '.join(bad_paths[:10])}")
                    batch_aborted = True
                    break
            if result.get("proposal"):
                proposals.append({"target": identifier, "proposal": result["proposal"]})
                failures.append(f"{identifier}: 返修需要上游契约修订，不能直接编码修复")
                continue
            if result.get("changed"):
                if result.get("path"):
                    self._record_module_repair(result)
                    changed_paths.append(str(result["path"]))
                for extra in result.get("files") or []:
                    if isinstance(extra, dict) and extra.get("path"):
                        changed_paths.append(str(extra["path"]))
                # Re-run deterministic checks on every affected module/file.
                if module is not None and str(module.get("language") or "python") == "python":
                    try:
                        import review_gate
                        report = review_gate.review_module(
                            work, module, scaffold,
                            task_id=f"{task_id}:{identifier}", spec=self.spec,
                            profile=profile, run_tests=True, web_quality_policy=self.web_quality_policy)
                        rechecks.append({
                            "target": identifier,
                            "module_id": module.get("module_id"),
                            "status": report.get("status"),
                            "structure": report.get("structure"),
                            "behavior": report.get("behavior"),
                            "issues": [row.get("rule") for row in report.get("issues") or []],
                        })
                    except Exception as exc:  # noqa: BLE001
                        rechecks.append({"target": identifier, "status": "failed",
                                         "detail": f"{type(exc).__name__}: {exc}"})
        changed_any = bool(changed_paths) and not batch_aborted
        failed_rechecks = [row for row in rechecks if row.get("status") not in {"passed", None}]
        if not batch_aborted and has_pure_css_group and batch_allowed_paths is not None:
            # Defense Layer 2 (batch pre-commit diff gate)
            after_work = execution_contract.workspace_files(work)
            batch_bad = sorted(
                rel for rel in (before_work.keys() | after_work.keys())
                if before_work.get(rel) != after_work.get(rel)
                and rel not in batch_allowed_paths
            )
            if batch_bad:
                failures.append(f"batch: PATH_VIOLATION 提交前全量校验发现越权文件：{', '.join(batch_bad[:10])}")
                batch_aborted = True
                changed_any = False
        if formal and changed_any and not failed_rechecks and not proposals and not batch_aborted:
            if failures:
                changed_any = False
            else:
                repair_commit.commit_repair(self.out_dir, self.iteration_store.root, work)
        task["status"] = "done" if changed_any and not failed_rechecks and not proposals and not batch_aborted else "failed"
        if not changed_any:
            task["last_error"] = "；".join(failures)[:400] or "返修未产生有效变更"
        elif failed_rechecks:
            task["last_error"] = "返修复核未通过：" + "、".join(
                str(row.get("target")) for row in failed_rechecks)
        elif proposals:
            task["last_error"] = "；".join(failures)[:400]
        task["recheck"] = rechecks
        task["proposals"] = proposals
        evidence = {
            "command": "repair:final_review",
            "exit_code": 0 if changed_any and not failed_rechecks and not proposals else 1,
            "stdout_tail": json.dumps({
                "changed": sorted(set(changed_paths)), "failures": failures,
                "unrepairable": unrepairable[:10], "rechecks": rechecks,
                "proposals": proposals,
            }, ensure_ascii=False),
        }
        if proposals:
            self.emit("system", "final_review", task_id,
                      "final_review_upstream_revision_required",
                      "最终评审返修需要上游契约修订，已停止直接编码修复")
        self._record_evidence(task, evidence)
        task["finished_at"] = now_iso()
        self.emit("ai", "task", task_id, "task_done" if changed_any else "task_failed",
                  "最终评审返修改动：" + "、".join(sorted(set(changed_paths)))
                  if changed_any else task["last_error"])
        succeeded = bool(changed_any and not failed_rechecks and not proposals)
        if changed_any and not formal and self._build and (self.out_dir / "app_manifest.json").is_file():
            workbench_tacc.refresh_delivery_manifest(self.out_dir)
        self.delivery = None
        if succeeded:
            if isinstance(self.delivery_checks, dict):
                self.delivery_checks.pop("final_review", None)
        else:
            self._open_gate(
                "task_failed", task_id,
                f"最终评审返修 {task_id} 未能自动修复：{task['last_error']}",
                reason=task["last_error"],
            )
        return succeeded

    def tacc_report(self):
        meta = (self.delivery_checks or {}).get("t_acc") or {}
        return workbench_tacc.latest(self.out_dir, meta)

    def _begin_formal_repair(self, origin):
        scaffold = self._build["scaffold"]
        allowed = {scaffold["assembly"]["entry_file"], "README.md"}
        for module in scaffold["modules"]:
            paths = list(module.get("owned_paths") or [])
            paths.extend(agentic_executor._asset_paths(module))
            for rel in paths:
                norm = str(rel or "").replace("\\", "/").lstrip("./")
                if norm and not norm.startswith("tests/"):
                    allowed.add(norm)
        return repair_commit.begin_repair(self.out_dir, self.iteration_store.root, origin,
            exit_code=self.delivery_checks["t_acc"]["exit_code"], allowed=allowed,
            inventory_dir=control_root(self.out_dir) / "inventory")

    def _repair_attempt(self):
        if (self._input_pin or {}).get("pin_version") == 2:
            work = self._begin_formal_repair("t_acc_failed")
            result = workbench_tacc.repair(self.out_dir, self.delivery_checks["t_acc"],
                self._build["profile"], self._provider, candidate=work)
            if result["status"] == "repaired":
                repair_commit.commit_repair(self.out_dir, self.iteration_store.root, work)
            return result
        return workbench_tacc.repair(self.out_dir, self.delivery_checks["t_acc"],
                                     (self._build or {}).get("profile", {}), self._provider)

    def _schedule_t_acc_repair(self, detail: str, *, t_acc: dict | None = None) -> bool:
        """二级自愈：仅在确认属于实现缺陷时创建 T-ACC 返修任务。"""
        if isinstance(t_acc, dict):
            classes = self._classify_t_acc_failures(t_acc)
            if classes["input_blockers"] or not classes["code_repairable"]:
                self.emit("system", "t_acc", "T-ACC", "t_acc_repair_skipped",
                          f"全部或存在阻断性非代码返修失败（{classes['summary']}），不创建返修任务")
                return False
        task_id = f"T-ACC-R{self._t_acc_round}"
        if task_id in self.tasks:
            self._open_gate("t_acc_failed", "T-ACC", "返修任务编号冲突")
            return False
        auto = self.auto_execute and not self.mock and self.codegen
        task = {
            "task_id": task_id,
            "name": f"T-ACC 集成返修（第 {self._t_acc_round}/{MAX_T_ACC_REPAIR_ROUNDS} 轮）",
            "kind": "assembly",
            "priority": 1,
            "suggested_role": "ai" if auto else "human",
            "status": "pending",
            "attempts": 0,
            "repair_round": self._t_acc_round,
            "last_error": detail,
            "deliverable": "返修后的工程代码",
            "acceptance_items": ["按失败报告返修，等待独立验收"] if auto else [f"manual: {detail}"],
            "artifact_ids": [],
            "evidence": [],
        }
        self.tasks[task_id] = task
        self.order.append(task_id)
        self.delivery = None
        self.layers.append([task_id])
        self.emit("system", "task", task_id, "t_acc_repair_dispatched",
                  f"T-ACC 失败，派发二级返修任务 {task_id}：{detail}")
        if not auto:
            self._dispatch_ready()
            return False
        task["status"] = "running"
        task["started_at"] = now_iso()
        started = time.perf_counter()
        try:
            result = self._repair_attempt()
        except (Exception, SystemExit) as exc:
            result = {"status": "failed", "detail": f"{type(exc).__name__}: {exc}"[:400]}
        ok = result.get("status") == "repaired"
        reason = f"{result.get('status')}: {result.get('detail', '')}"
        task["last_error"] = "" if ok else reason
        if not ok:
            task["suggested_role"] = "human"
        evidence = {"command": "tacc_repair", "exit_code": 0 if ok else 1, "stdout_tail": reason,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "content_hash": _sha256_text(reason)}
        self._record_evidence(task, evidence)
        self._finish_task(task, evidence, failure_detail=reason)
        return ok

    def _create_delivery(self) -> None:
        items = []
        for task_id in self.order or list(self.tasks):
            task = self.tasks[task_id]
            if task["status"] not in TERMINAL:
                continue
            acceptance = self._acceptance_for_task(task)
            item = {
                "task_id": task_id,
                "artifact_ids": list(task.get("artifact_ids") or []),
                "acceptance": acceptance,
            }
            if acceptance == "passed" and self._own_acceptance(task) != "passed":
                verifier = self._acceptance_verifier(task)
                if verifier:
                    item["note"] = f"由 {verifier} 的验收命令验证"
            items.append(item)
        self.delivery_seq = self.iteration_store.next_delivery_seq(
            floor=max(self.delivery_seq, self._infer_delivery_seq()))
        delivery = {
            "delivery_id": f"DLV-{self.delivery_seq:04d}",
            "instance_id": self.instance_id,
            "items": items,
            "status": "draft",
            "created_at": now_iso(),
        }
        if self.plan_id:
            delivery["plan_id"] = self.plan_id
        if self.delivery_checks is not None:
            delivery["checks"] = self.delivery_checks
        self.iteration_store.archive_delivery(dict(delivery, iteration_id=self.iteration_id))
        self.delivery = delivery
        self._write_delivery()
        self._gate_start("delivery_confirm", delivery["delivery_id"], blocking=False)
        self.emit("system", "delivery", delivery["delivery_id"], "delivery_created",
                  f"交付记录 {delivery['delivery_id']} 待人工确认（{len(items)} 项）")

    def _write_delivery(self) -> None:
        if self.delivery is None:
            return
        (self.out_dir / "delivery.json").write_text(
            json.dumps(self.delivery, ensure_ascii=False, indent=2), encoding="utf-8")

    def _decide_delivery(self, action: str, reason: str, operator: str, *, expected_evidence=None) -> None:
        delivery = self.delivery
        approved = action == "approve"
        if approved:
            gate = self.delivery_gate()
            if not gate['can_confirm']:
                raise ValueError('DELIVERY_BLOCKED: ' + '；'.join(gate['reasons']))
            if gate['technical_verified'] and expected_evidence != gate.get('evidence_hash'):
                raise ValueError('DELIVERY_VERSION_STALE: 请确认页面中当前报告的版本')
        if approved and gate["technical_verified"]:
            if (self._input_pin or {}).get("pin_version") == 2:
                layer = (self.spec or {}).get("data_layer")
                hooks = getattr(self, "database_migration", {})
                if isinstance(layer, dict) and layer.get("enabled", True) and not hooks:
                    raise ValueError("DB_MIGRATION_HOOKS_REQUIRED")
                coordinator.activate(self.iteration_store.root, gate, **hooks)
            else:
                with coordinator.transaction(self.iteration_store.root) as state:
                    state.update(last_delivered_generation=self.iteration_id,
                                 active_generation=self.iteration_id, pending_generation=None)
                    coordinator.set_state(state, "DELIVERED")
        decision = self._record_decision(action, delivery["delivery_id"], reason,
                                         operator, target_type="delivery")
        self._gate_close(decision["actor"], decision["decision_id"])
        delivery.update({
            "status": "confirmed" if approved else "rejected",
            "decided_by": decision["actor"],
            "decided_at": decision["created_at"],
            "decision_id": decision["decision_id"],
        })
        self._write_delivery()
        self.status = "completed" if approved else "blocked"
        active_fb = self.iteration_store.active_feedback()
        if active_fb and active_fb.get("status") in {"awaiting_user", "verifying"}:
            next_fb_status = "completed" if approved else "rejected_by_user"
            self.iteration_store.update_feedback(
                active_fb["feedback_id"],
                status=next_fb_status,
                result_delivery_id=delivery["delivery_id"],
                updated_at=now_iso(),
            )
            self.iteration_store.append_audit(
                "delivery_decided",
                {"feedback_id": active_fb["feedback_id"], "action": action, "delivery_id": delivery["delivery_id"]},
            )
            self.feedback_revision += 1
        self.emit(decision["actor"], "delivery", delivery["delivery_id"],
                  "delivery_confirmed" if approved else "delivery_rejected",
                  f"交付 {delivery['delivery_id']} 已确认" if approved
                  else f"交付 {delivery['delivery_id']} 已驳回：{reason}")
        self._write_summary()

    def _package_ready(self, task):
        return (self.codegen and self._assembled and not self.mock
                and self._build.get("mode") != "agentic"
                and (self.spec or {}).get("layout_mode") == "package"
                and task.get("kind") == "code" and not task.get("feature_id")
                and task.get("scope_kind") in {"package", "asset_bundle"}
                and task["status"] == "running" and task["task_id"] not in self.paused
                and not self._effective_command(task))

    def _run_packages(self):
        tasks = [t for t in self.tasks.values() if self._package_ready(t)]
        started = time.perf_counter()
        batch = deepcopy(tasks)
        self._package_inflight.update(t["task_id"] for t in batch)
        self._active_tasks += len(tasks)
        results = {}
        try:
            self._check_inputs()
            for task in tasks:
                self._require_known_process(task)
            self.lock.release()
            try:
                results = workbench_tacc.generate_packages(
                    self.out_dir, self.spec, self._build, batch, self._provider,
                    self.plan["max_parallel"], self._check_inputs)
            finally:
                self.lock.acquire()
        except (Exception, SystemExit) as exc:
            failure = dict(command="codegen:package", exit_code=-1, stdout_tail=str(exc),
                           failure_kind="provider" if permanent(exc) else "generation")
        finally:
            self._package_inflight.clear()
            self._active_tasks -= len(tasks)
            self._idle.notify_all()
        for task in tasks:
            if results:
                record = results[task["task_id"]]
                generated = record.pop("result")
                evidence = dict(command="codegen:package", exit_code=0, occ=record,
                                content_hash=generated["content_hash"], stdout_tail=generated["path"],
                                duration_ms=int((time.perf_counter() - started) * 1000))
                task["last_error"] = ""
                self.emit("ai", "task", task["task_id"], "task_codegen", generated["path"])
            else:
                evidence = dict(failure)
            self._record_evidence(task, evidence)
            self._finish_task(task, evidence)
        self._dispatch_ready()

    def _start_auto_executor(self) -> None:
        """自动执行器：把 running 的 AI 任务逐个收尾，仅在 --auto-exec 时启用。"""
        if self._closed or (self._auto_thread is not None and self._auto_thread.is_alive()):
            return

        generation = self._generation

        def run() -> None:
            while True:
                self._auto_wakeup.wait(0.05)
                self._auto_wakeup.clear()
                with self.lock:
                    if self._generation != generation:
                        return
                    if (not self.started or self.global_paused or self._execution_held
                            or self._checkpointing or self._rollback_required):
                        continue
                    if self.status in {"delivery_pending", "completed", "blocked", "aborted"}:
                        return
                    task = next((item for item in self.tasks.values()
                                 if (item["status"] == "running" and item["task_id"] not in self.paused
                                     and not _task_command(item))), None)
                    if task is None:
                        continue
                    self._auto_busy = True
                    try:
                        if self._package_ready(task):
                            self._run_packages()
                        else:
                            self._ai_report({"task_id": task["task_id"], "result": "done",
                                             "detail": "自动执行完成（--auto-exec）"})
                        self.save()
                    except Exception as exc:  # 自动执行失败留在 last_error，等人工介入
                        self.last_error = str(exc)
                    finally:
                        self._auto_busy = False
                        self._idle.notify_all()

        self._auto_thread = threading.Thread(target=run, daemon=True)
        self._auto_thread.start()

    # ----- 图编辑 -----

    def edit_graph(self, packet: dict) -> dict:
        """按 ops 改依赖图：成功则升版、回待批、写两条事件；失败不产生任何事件。"""
        with self.lock:
            if not self.started or not self.plan:
                raise GraphEditError("PLAN_VERSION_STALE",
                                     "实例尚未启动，没有可编辑的计划", status=409)

            plan_id = str(packet.get("plan_id") or "")
            if plan_id and plan_id != self.plan_id:
                raise GraphEditError("PLAN_VERSION_STALE",
                                     f"计划 ID 不匹配：{plan_id}，当前 {self.plan_id}",
                                     {"plan_id": self.plan_id})

            current = int(self.plan.get("version") or 1)
            version = packet.get("plan_version")
            if type(version) is not int or version != current:
                raise GraphEditError("PLAN_VERSION_STALE",
                                     f"计划版本已变更，当前 v{current}",
                                     {"current_version": current, "given_version": version})

            ops = packet.get("ops")
            if not isinstance(ops, list) or not ops:
                raise GraphEditError("INVALID_OP", "ops 必须是非空数组", status=422)

            task_ids = set(self.tasks)
            edges = [dict(edge) for edge in self.edges]

            def ensure_editable(task_id: str) -> None:
                task = self.tasks.get(task_id)
                if task and task["status"] in GRAPH_EDIT_LOCKED_STATES:
                    raise GraphEditError("GRAPH_TASK_STARTED",
                                         f"任务 {task_id} 已开始，不能改它的依赖边",
                                         {"task_id": task_id})

            for op in ops:
                if not isinstance(op, dict):
                    raise GraphEditError("INVALID_OP", "每个 op 必须是对象", status=422)
                kind = str(op.get("op") or "")
                if kind not in GRAPH_EDIT_OPS:
                    raise GraphEditError("INVALID_OP", f"不支持的 op：{kind or '(空)'}",
                                         {"op": kind}, status=422)

                source = str(op.get("from") or "").strip()
                target = str(op.get("to") or "").strip()
                if not source or not target:
                    raise GraphEditError("INVALID_OP", f"{kind} 缺少 from/to",
                                         {"op": kind}, status=422)
                if source == target:
                    raise GraphEditError("GRAPH_SELF_DEP", f"{source} 不能依赖自身",
                                         {"task_id": source})
                missing = [node for node in (source, target) if node not in task_ids]
                if missing:
                    raise GraphEditError("GRAPH_DANGLING", "依赖边端点不存在",
                                         {"missing": missing})

                if kind == "add_edge":
                    edge_type = str(op.get("type") or "force")
                    if edge_type not in EDGE_TYPES:
                        raise GraphEditError("INVALID_OP", f"边类型非法：{edge_type}",
                                             {"op": kind, "type": edge_type}, status=422)
                    if any(e["from"] == source and e["to"] == target for e in edges):
                        raise GraphEditError("GRAPH_EDGE_EXISTS",
                                             f"边已存在：{source} → {target}",
                                             {"from": source, "to": target})
                    ensure_editable(target)
                    edges.append({"from": source, "to": target, "type": edge_type,
                                  "reason": str(packet.get("reason") or "")})
                else:
                    matches = [e for e in edges
                               if e["from"] == source and e["to"] == target]
                    if not matches:
                        raise GraphEditError("GRAPH_DANGLING",
                                             f"边不存在：{source} → {target}",
                                             {"missing": [source, target]})
                    ensure_editable(target)
                    if kind == "del_edge":
                        edges = [e for e in edges
                                 if not (e["from"] == source and e["to"] == target)]
                    else:
                        edge_type = str(op.get("type") or "")
                        if edge_type not in EDGE_TYPES:
                            raise GraphEditError("INVALID_OP", f"边类型非法：{edge_type}",
                                                 {"op": kind, "type": edge_type}, status=422)
                        for edge in matches:
                            edge["type"] = edge_type

            cycle = find_cycle(task_ids, edges)
            if cycle:
                raise GraphEditError("GRAPH_CYCLE", "依赖成环：" + " → ".join(cycle),
                                     {"cycle": cycle})

            layers, order = topo_layers(sorted(task_ids), edges)
            deps: dict[str, list[str]] = {task_id: [] for task_id in task_ids}
            for edge in edges:
                if edge.get("type") in BLOCKING_EDGE_TYPES:
                    deps[edge["to"]].append(edge["from"])

            for task_id, task in self.tasks.items():
                task["depends_on"] = deps[task_id]
            new_version = current + 1
            self.plan = {
                **self.plan,
                "version": new_version,
                "tasks": [{**task, "depends_on": deps[task["task_id"]]}
                          for task in self.plan.get("tasks") or []],
            }
            self.edges, self.layers, self.order = edges, layers, order

            actor = str(packet.get("actor") or "human:unknown")
            self.emit(actor, "plan", self.plan_id, "plan_edited",
                      f"计划编辑 {len(ops)} 个操作，升版 v{new_version}")
            self.emit("system", "graph", self.graph_id, "graph_validated",
                      f"图校验通过：{len(edges)} 条依赖边、{len(layers)} 个并行组")
            self._gate_close(actor=actor)
            self.waiting_on = None
            self._open_gate("plan_approval", self.plan_id,
                            f"计划 {self.plan_id} v{new_version} 待批准")
            self.save(update_graph=True)
            self._write_plan_artifacts(self.plan)
            return {
                "plan": {"plan_id": self.plan_id, "version": new_version},
                "edges": [dict(edge) for edge in self.edges],
                "layers": [list(layer) for layer in self.layers],
            }

    # ----- 计划产物 -----

    def _write_plan_artifacts(self, plan: dict) -> None:
        """plan.json / plan.md / 依赖图共用同一个 plan_id + version，便于核对同版。"""
        plan_id = str(plan.get("plan_id") or self.plan_id or "PLAN-UNKNOWN")
        version = int(plan.get("version") or 1)
        stem = f"{plan_id}-v{version}"
        payload = {**plan, "plan_id": plan_id, "version": version}
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        (self.out_dir / "plan.json").write_text(text, encoding="utf-8")
        (self.out_dir / f"plan-{stem}.json").write_text(text, encoding="utf-8")
        markdown = self._plan_markdown(payload, plan_id, version)
        (self.out_dir / "plan.md").write_text(markdown, encoding="utf-8")
        (self.out_dir / f"plan-{stem}.md").write_text(markdown, encoding="utf-8")
        png = self.out_dir / "task_flow.png"
        if png.exists():
            (self.out_dir / f"task_flow-{stem}.png").write_bytes(png.read_bytes())

    @staticmethod
    def _plan_markdown(plan: dict, plan_id: str, version: int) -> str:
        spec_ref = plan.get("spec_ref") or {}
        lines = [
            f"# 计划 {plan_id} · v{version}",
            "",
            f"- 计划号：{plan_id}",
            f"- 计划版本：v{version}",
            f"- 规格：{spec_ref.get('spec_id', '')} v{spec_ref.get('version', '')}",
            f"- 任务数：{len(plan.get('tasks') or [])}",
            "",
            "| 任务 | 名称 | 角色 | 预估天数 | 依赖 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for task in plan.get("tasks") or []:
            lines.append(
                f"| {task.get('task_id', '')} | {task.get('name', '')} | "
                f"{task.get('suggested_role', '')} | {task.get('estimate_days', '')} | "
                f"{'、'.join(task.get('depends_on') or [])} |")
        return "\n".join(lines) + "\n"

    # ----- 对外输出 -----

    def _phase(self) -> str:
        """Progress.phase：编排器不参与上游讨论，只覆盖能观测到的阶段。"""
        if not self.started:
            return "spec" if self.spec is not None else "plan"
        if self.delivery is not None and self.status in {
                "delivery_pending", "completed", "blocked"}:
            return "delivery"
        if self._waiting_for_plan():
            return "graph"
        if self.status in TERMINAL_INSTANCE_STATUSES and self.delivery is None:
            return "execution"
        return "execution" if self.status in {"running", "waiting_human"} else "plan"

    def _spec_summary(self) -> dict | None:
        if self.spec is None:
            return None
        spec = self.spec
        review = spec.get("review") or {}
        audit = review.get("audit") or {}
        counts = audit.get("counts") or {}
        summary = {
            "spec_id": str(spec.get("spec_id") or ""),
            "version": int(spec.get("version") or 1),
            "status": str(spec.get("status") or "draft"),
        }
        if spec.get("hash"):
            summary["hash"] = spec["hash"]
        if review.get("status"):
            summary["review_status"] = review["status"]
        summary["audit_counts"] = {
            key: int(counts.get(key, 0))
            for key in ("blocking", "major", "minor", "total")
        }
        return summary

    def _progress_stats(self) -> dict:
        """C-03 通用统计：占位、未验证、真实产物与排队人工门数量。"""
        manual = unverified = 0
        generated: set[Path] = set()
        root = self.out_dir.resolve()
        for task in self.tasks.values():
            evidence = self._latest_evidence(task) or {}
            command = str(evidence.get("command") or "manual")
            if task["status"] == "done" and command == "manual":
                manual += 1
            if task["status"] in TERMINAL and self._acceptance_for_task(task) == "unverified":
                unverified += 1
            if (task["status"] in {"done", "failed"} and command.startswith("codegen:")
                    and type(evidence.get("exit_code")) is int and evidence["exit_code"] == 0):
                target = self._verified_codegen_file(root, task, evidence)
                if target is not None:
                    generated.add(target)
        return {
            "manual_placeholder_count": manual,
            "unverified_count": unverified,
            "generated_file_count": len(generated),
            "pending_gate_count": len(self.pending_gates),
        }

    @staticmethod
    def _verified_codegen_file(root: Path, task: dict, evidence: dict) -> Path | None:
        """按 run_audit 的口径，只统计哈希与生成证据一致的工作区文件。"""
        try:
            relative = codegen_target_path(task)
            path = PureWindowsPath(relative)
            if path.anchor or ".." in path.parts:
                return None
            target = (root / relative).resolve()
            if (root in target.parents and target.is_file()
                    and _file_hash(target) == evidence.get("content_hash")):
                return target
        except (OSError, ValueError, RuntimeError, CodegenError):
            pass
        return None

    def snapshot(self) -> dict:
        feedback = self.iteration_store.active_feedback() or {}
        counts = {state: sum(1 for t in self.tasks.values() if t["status"] == state)
                  for state in ["pending", "running", "done", "failed", "blocked", "skipped"]}
        terminal = counts["done"] + counts["skipped"]
        total = len(self.tasks)
        baseline_state = self._tacc_baseline or {}
        baseline_approval = None
        if baseline_state.get("status") == "pending_approval":
            baseline_approval = {key: baseline_state.get(key) for key in (
                "status", "http_status", "error", "detail", "diff_summary",
                "parent_path", "spec_path", "changed_tests", "summary")}
            baseline_approval.update(required=True, iteration_id=self.iteration_id)
            candidate = baseline_state.get("candidate")
            if isinstance(candidate, dict):
                baseline_approval["baseline_version"] = candidate.get("version")
                baseline_approval["candidate_hash"] = candidate.get("candidate_hash")
                if candidate.get("policy_migration_hash"):
                    baseline_approval["policy_migration_hash"] = candidate.get("policy_migration_hash")
            diff = baseline_state.get("diff_summary")
            if isinstance(diff, dict):
                baseline_approval["modified_tests"] = list(diff.get("modified") or [])
                baseline_approval["added_tests"] = list(diff.get("added") or [])
                baseline_approval["changed_files"] = sorted({
                    *(diff.get("added") or []), *(diff.get("modified") or []),
                    *(diff.get("deleted") or [])})
        return {
            **self.iteration_store.generation_snapshot(),
            "instance_id": self.instance_id,
            "run_id": self.run_id or self.instance_id,
            "status": self.status,
            "mode": "mock" if self.mock else "live",
            "phase": self._phase(),
            "spec": self._spec_summary(),
            "waiting_on": self.waiting_on,
            "spec_version": self.spec_version,
            "plan_id": self.plan_id,
            "plan_version": self.plan["version"] if self.plan else None,
            "plan_review": self.plan_review,
            "spec_ref": self.plan.get("spec_ref") if self.plan else None,
            "can_return_spec": self.spec is not None and self._waiting_for_plan(),
            "list_version": self.list_version,
            "graph_id": self.graph_id,
            "paused": self.global_paused,
            "paused_tasks": sorted(self.paused),
            "total": total,
            "done": counts["done"],
            "failed": counts["failed"],
            "blocked": counts["blocked"],
            "skipped": counts["skipped"],
            "running": counts["running"],
            "pending": counts["pending"],
            "percent": round(100 * terminal / total, 1) if total else 0.0,
            **self._progress_stats(),
            "analysis": self.analysis_summary,
            "last_error": self.last_error,
            "recovery_diagnostics": self.recovery_diagnostics,
            "plan_generation": self.plan_generation,
            "tasks": [
                {"task_id": t["task_id"], "name": t["name"], "status": t["status"],
                 "kind": t.get("kind") or "code",
                 "started_at": t.get("started_at"),
                 "finished_at": t.get("finished_at"),
                 "attempts": t["attempts"], "suggested_role": t["suggested_role"],
                 "repair_round": int(t.get("repair_round", 0)),
                 "last_error": str(t.get("last_error") or ""),
                 "priority": t["priority"], "deliverable": t["deliverable"],
                 "acceptance_items": t["acceptance_items"],
                 "requirement_refs": t.get("requirement_refs", []),
                 "design_refs": t.get("design_refs", []),
                 "depends_on": t.get("depends_on", []),
                 "write_paths": t.get("write_paths", []),
                 "review_required": t.get("review_required", False),
                 "artifact_ids": list(t.get("artifact_ids") or []),
                 "evidence": [dict(row) for row in (t.get("evidence") or [])],
                 "execution": t.get('execution'),
                 "evidence_current": t.get('evidence_current', False),
                 "change_context": t.get('change_context'),
                 "failure_diagnosis": t.get("failure_diagnosis"),
                 "repair_state": t.get("repair_state"),
                 **({"estimate_days": t["estimate_days"]} if "estimate_days" in t else {})}
                for t in self.tasks.values()
            ],
            "layers": self.layers,
            "execution_order": self.order,
            "decisions": list(self.decisions),
            "delivery": self.delivery,
            "delivery_gate": self.delivery_gate(),
            "input_pin": self._input_pin,
            "model_usage": {'calls': self.model_calls, 'budget': self.model_budget,
                            'tokens': None, 'cost': None},
            "model_call_log": list(self.model_call_log),
            "feedback_revision": self.feedback_revision,
            "active_feedback_id": feedback.get('feedback_id'),
            "feedback_status": feedback.get('status'),
            "iteration_id": self.iteration_id,
            "iteration_phase": self.iteration_phase,
            "baseline_approval": baseline_approval,
            "iteration_start_seq": self.iteration_start_seq,
            "rollback_required": self._rollback_required,
            "change_previews": [{key: value for key, value in preview.items()
                                 if key not in {'proposed_spec', 'proposed_plan'}}
                                for preview in self._change_previews.values()],
        }

    def event_stream(self) -> dict:
        with self.lock:
            return {
                "schema_version": "1.1",
                "note": "实时编排运行时：完整事件流，顶层为当前状态",
                "instance_id": self.instance_id,
                "run_id": self.run_id or self.instance_id,
                "spec_version": self.spec_version,
                "plan_id": self.plan_id,
                "graph_id": self.graph_id,
                "status": self.status,
                "waiting_on": self.waiting_on,
                "event_log": list(self.log),
            }

    # ----- 终态总结 -----

    @staticmethod
    def _parse_ts(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    def _gate_waits(self) -> list[dict]:
        rows = []
        now = datetime.now(timezone.utc).astimezone()
        for gate in self.gate_log:
            start = self._parse_ts(gate.get("entered_at"))
            end = self._parse_ts(gate.get("exited_at"))
            if start is None:
                continue
            seconds = max(0.0, ((end or now) - start).total_seconds())
            row = {"gate_type": gate.get("gate_type") or "task_execution",
                   "object_id": gate.get("object_id") or "",
                   "seconds": round(seconds, 3),
                   "entered_at": gate["entered_at"]}
            if end is not None:
                row["exited_at"] = gate["exited_at"]
            if gate.get("actor"):
                row["actor"] = gate["actor"]
            if gate.get("decision_id"):
                row["decision_id"] = gate["decision_id"]
            if gate.get("pending"):
                row["pending"] = True
            rows.append(row)
        return rows

    def _bound_snapshot_requirements(self) -> set[str]:
        """规格绑定快照里的 requirement 编号；找不到快照时退回 spec 映射。"""
        if self.spec is None:
            return set()
        ref = self.spec.get("snapshot_ref") or {}
        root = self.out_dir / "requirements"
        if ref and root.exists():
            for path in root.rglob("snapshot*.json"):
                try:
                    snapshot = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(snapshot, dict):
                    continue
                if ref.get("snapshot_id") and snapshot.get("snapshot_id") != ref["snapshot_id"]:
                    continue
                if ref.get("version") is not None and int(snapshot.get("version") or 1) != int(ref["version"]):
                    continue
                if ref.get("hash") and snapshot.get("hash") not in (None, ref["hash"]):
                    continue
                return {str(item.get("id")) for item in snapshot.get("items", [])
                        if item.get("type") == "requirement" and item.get("id")}
        requirement_ids = set()
        for row in self.spec.get("mapping") or []:
            if row.get("requirement_id"):
                requirement_ids.add(str(row["requirement_id"]))
        for module in self.spec.get("modules") or []:
            requirement_ids.update(str(value) for value in module.get("requirement_ids") or [])
        return requirement_ids

    def _coverage(self) -> dict | str:
        requirements = self._bound_snapshot_requirements()
        if not requirements:
            return "not_applicable"
        spec = self.spec or {}
        with_module: set[str] = set()
        module_requirements: dict[str, set[str]] = {}
        for module in spec.get("modules") or []:
            refs = {str(value) for value in module.get("requirement_ids") or []}
            with_module.update(refs & requirements)
            if module.get("id"):
                module_requirements[str(module["id"])] = refs
        with_acceptance = {
            str(row.get("requirement_id"))
            for row in spec.get("acceptance") or []
            if row.get("requirement_id") in requirements
        }
        with_evidence: set[str] = set()
        for task in self.tasks.values():
            latest = self._latest_evidence(task)
            if not latest:
                continue
            # manual/codegen 都不是真实命令验证，不能算已验证覆盖。
            command = str(latest.get("command") or "manual")
            if (command == "manual" or command.startswith("codegen")
                    or int(latest.get("exit_code", 0)) != 0):
                continue
            refs = {str(value) for value in task.get("requirement_refs") or []}
            for design_ref in task.get("design_refs") or []:
                refs.update(module_requirements.get(str(design_ref), set()))
            with_evidence.update(refs & requirements)
        return {
            "requirements": len(requirements),
            "with_module": len(with_module),
            "with_acceptance": len(with_acceptance),
            "with_evidence": len(with_evidence),
        }

    def _failure_rows(self) -> list[dict]:
        rows = []
        for task in self.tasks.values():
            latest = self._latest_evidence(task)
            command = str((latest or {}).get("command") or "manual")
            failed_evidence = bool(
                latest and command != "manual" and not command.startswith("codegen")
                and int(latest.get("exit_code", 0)) != 0)
            if task.get("status") != "failed" and not failed_evidence:
                continue
            detail = task.get("name") or task.get("deliverable") or ""
            if failed_evidence:
                detail = f"{detail} (exit_code={latest.get('exit_code')})"
            row = {
                "task_id": task["task_id"],
                "code": "TEST_FAILED" if task.get("kind") == "test" else "TASK_FAILED",
            }
            if detail:
                row["detail"] = str(detail)[:500]
            rows.append(row)
        return rows

    def _build_summary(self) -> dict:
        terminal = self.status in TERMINAL_INSTANCE_STATUSES
        events = list(self.log)
        start_ts = next((row.get("ts") for row in events
                         if row.get("action") == "created"), None)
        if start_ts is None and events:
            start_ts = events[0].get("ts")
        end_ts = events[-1].get("ts") if events and terminal else None
        start = self._parse_ts(start_ts)
        end = self._parse_ts(end_ts)
        seconds = max(0.0, (end - start).total_seconds()) if start and end else 0.0
        actions = [row.get("action") for row in events]
        summary = {
            "run_id": self.instance_id,
            "status": self.status,
            "duration": {
                "start": start_ts or now_iso(),
                "end": end_ts,
                "seconds": round(seconds, 3),
            },
            "gate_waits": self._gate_waits(),
            "rework": {
                "retries": actions.count("task_retried"),
                "returns": actions.count("plan_returned") + actions.count("spec_returned"),
                "changes": actions.count("change_submitted"),
            },
            "failures": self._failure_rows(),
            "coverage": self._coverage(),
            "open_items": [
                {"id": str(row.get("id") or ""),
                 "question": str(row.get("question") or ""),
                 **({"blocking": bool(row.get("blocking"))} if "blocking" in row else {})}
                for row in ((self.spec or {}).get("open_items") or [])
                if row.get("id") and row.get("question")
            ],
        }
        return summary

    def _write_summary(self) -> dict:
        summary = self._build_summary()
        self.summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary

    def summary(self) -> dict:
        if self.status not in TERMINAL_INSTANCE_STATUSES:
            raise SummaryError("实例尚未进入终态", {"status": self.status})
        if self.summary_path.exists():
            try:
                return json.loads(self.summary_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return self._write_summary()

    def reset(self) -> dict:
        """清空当前实例并把本次输出归档，供同一进程反复演示。"""
        with self.lock:
            if self._active_tasks or self._checkpointing:
                raise RuntimeError("正在执行任务或处理存档，请稍后重置")
            self._execution_mode = None
            if not self.started:
                if self._has_stale_outputs():
                    archived = self._archive_outputs("stale")
                    self._build = self.delivery_checks = self._tacc_baseline = None
                    self._upgrade = None
                    self._t_acc_round = self._final_review_round = 0
                    self._test_baselines.clear()
                    self._input_pin = self._verification_pin = None
                    self._change_previews = {}
                    self._prepare_revision = False
                    self.model_calls = 0
                    self.plan_generation = None
                    try:
                        self.plan_attempts_path.unlink()
                    except OSError:
                        pass
                    self.replay_dir.mkdir(parents=True, exist_ok=True)
                    return {"reset": True, "status": "created", "archived_to": str(archived)}
                return {"reset": False, "status": "created",
                        "message": "当前没有运行实例"}
            previous = {"instance_id": self.instance_id, "status": self.status,
                        "plan_id": self.plan_id, "total": len(self.tasks)}
            self._generation += 1
            self._delivery_checkpointed = self._execution_held = False
            self._input_pin = self._verification_pin = None
            self._change_previews = {}
            self._prepare_revision = False
            self.model_calls = 0
            self.status = "aborted"  # 先让自动执行线程退出
            self.started = False
            archived = self._archive_outputs(previous["instance_id"])
            self._build = self.delivery_checks = self._tacc_baseline = None
            self._upgrade = None
            self._t_acc_round = self._final_review_round = 0
            self._test_baselines.clear()
            self.spec = None
            self.plan = None
            self.plan_id = None
            self.plan_review = None
            self.auto_execute = False
            self.analysis_summary = ""
            self.tasks = {}
            self.edges = []
            self.layers = []
            self.order = []
            self.waiting_on = None
            self.last_error = ""
            self.log = []
            self.decisions = []
            self.delivery = None
            self.delivery_seq = 0
            self.paused = set()
            self.global_paused = False
            self.interrupted = False
            self._auto_wakeup.set()
            self.gate_log = []
            self.pending_gates = []
            self.artifact_seq = 0
            self.spec_version = "v1.0"
            self.list_version = "v1.0"
            self.graph_id = "G-v1.0"
            self.plan_generation = None
            try:
                self.plan_attempts_path.unlink()
            except OSError:
                pass
            self.codegen = True      # 新的一轮恢复默认：允许生成与依赖分析
            self.auto_deps = True
            self.run_files_from = 0.0
            self.request_context = {}
            if self._project:
                store, pid = self._project
                meta = store.meta(pid)
                self.request_context = {k: meta.get(k) for k in ("idea", "req_run_id", "req_job_id")}
            self._auto_thread = None  # 上一轮的自动执行线程已退出，新一轮要能重新启动
            self.seq = 0
            self.run_id = ""
            self.status = "created"
            # 注意：不能换队列对象——工作线程阻塞在 queue.get() 上，换掉后新队列没人消费
            while True:
                try:
                    self.queue.get_nowait()
                    self.queue.task_done()
                except queuelib.Empty:
                    break
            self.replay_dir.mkdir(parents=True, exist_ok=True)
            for path in (self.summary_path,):
                try:
                    path.unlink()
                except OSError:
                    pass
            self.persist_session()
            return {"reset": True, "previous": previous, "archived_to": str(archived)}

    def _has_run_outputs(self) -> bool:
        """启动前只有真实运行产物才触发归档，工作区预置的验收脚本需保留。"""
        markers = ("runtime_state.json", "events.jsonl", "decisions.jsonl",
                   "plan.json", "plan.md", "spec.json", "scaffold_contract.json",
                   "app_manifest.json")
        if any((self.out_dir / name).exists() for name in markers):
            return True
        for folder in ("artifacts", "attempts", "changes"):
            path = self.out_dir / folder
            try:
                if path.is_dir() and any(path.iterdir()):
                    return True
            except OSError:
                continue
        return False

    def _has_stale_outputs(self) -> bool:
        keep = {"archive", "saves", ".env", ".llm_config.json"}
        try:
            entries = list(self.out_dir.iterdir())
        except OSError:
            return False
        for entry in entries:
            if entry.name in keep:
                continue
            if entry.name == "replay" and entry.is_dir():
                try:
                    if not any(entry.iterdir()):
                        continue
                except OSError:
                    continue
            return True
        return False

    def _archive_outputs(self, instance_id: str) -> Path:
        """把上一轮运行文件挪进 archive/，保留非运行文件（如验收脚本）。"""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = self.out_dir / "archive" / f"{stamp}-{instance_id}"
        keep = {".llm_config.json", ".env"}
        moved = False
        for entry in list(self.out_dir.iterdir()):
            if entry.name in {"archive", "saves", *keep}:
                continue
            target.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(str(entry), str(target / entry.name))
                moved = True
            except OSError:
                continue
        return target if moved else self.out_dir

    _SAVE_FIELDS = (
        "instance_id", "spec_version", "list_version", "graph_id", "plan_id", "plan",
        "spec", "plan_review", "auto_execute", "analysis_summary", "tasks", "edges",
        "layers", "order", "status", "waiting_on", "started", "last_error", "seq",
        "log", "decisions", "delivery", "global_paused", "artifact_seq", "gate_log",
        "pending_gates", "_build", "delivery_checks", "_tacc_baseline", "_t_acc_round", "_final_review_round",
        "codegen", "auto_deps", "run_files_from", "request_context",
        "_input_pin", "_verification_pin", "_change_previews",
        "_prepare_revision", "_execution_mode", "_upgrade",
        "iteration_id", "iteration_phase", "iteration_start_seq", "tacc_attempt_number",
        "tacc_repair_round", "final_review_repair_round", "assembly_dirty", "feedback_revision",
        "model_calls", "model_budget", "model_call_log", "run_id", "_run_seq",
    )
    _SAVE_EXCLUDE = {"archive", "saves", ".env", "cli-config.local.json", ".llm_config.json", ".git", "__pycache__"}

    @contextmanager
    def _checkpoint_boundary(self):
        with self.lock:
            if self._checkpointing:
                raise RuntimeError("另一个存档操作正在进行")
            self._checkpointing = True
            generation = self._generation
            was_active = self._active_tasks
            try:
                if not self._idle.wait_for(lambda: not self._active_tasks, timeout=45):
                    raise RuntimeError("当前任务仍在收尾，请稍后重试")
                yield
            finally:
                self._checkpointing = False
                self._idle.notify_all()
                if was_active and generation == self._generation and self.status == "running":
                    self.queue.put((1, next(self._tick), generation, None))

    def _save_path(self, save_id):
        if not isinstance(save_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,100}", save_id):
            raise ValueError("无效存档 ID")
        root = self.out_dir / "saves"
        path = root / save_id
        if (root.is_symlink() or path.is_symlink() or root.resolve().parent != self.out_dir.resolve()
                or path.resolve().parent != root.resolve()):
            raise ValueError("无效存档路径")
        return path

    @classmethod
    def _copy_run(cls, source, target):
        def ignore(folder, names):
            parent = Path(folder).resolve()
            return [name for name in names if name.lower() in cls._SAVE_EXCLUDE
                    or (parent / name).is_symlink()
                    or (parent / name).resolve().parent != parent]

        shutil.copytree(source, target, ignore=ignore, dirs_exist_ok=True)

    @staticmethod
    def _remove_save_tree(path):
        def retry_readonly(func, failed_path, exc_info):
            error = exc_info[1]
            if not isinstance(error, PermissionError) or func not in (os.unlink, os.remove, os.rmdir):
                raise error
            os.chmod(failed_path, os.stat(failed_path).st_mode | stat.S_IWRITE)
            func(failed_path)

        shutil.rmtree(path, onerror=retry_readonly)

    def create_save(self, request):
        name = request.get("name")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 160:
            raise ValueError("存档名称须为 1–160 个字符")
        context = {key: str(request.get(key) or self.request_context.get(key) or "")[:4000]
                   for key in ("req_run_id", "req_job_id", "idea")}
        job = request.get("req_job")
        if isinstance(job, dict):
            context["req_job"] = {key: job[key] for key in
                                  ("id", "idea", "constraints", "live_progress", "state", "paused", "live")
                                  if key in job}
        elif self.request_context.get("req_job"):
            context["req_job"] = self.request_context["req_job"]
        with self._checkpoint_boundary():
            if not self.started and not context["req_job_id"] and not context["req_run_id"]:
                raise RuntimeError("当前没有可保存的运行")
            if self.started:
                self.save(update_graph=True)
            progress = self.snapshot()
            saved_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")
            save_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:12]
            path = self._save_path(save_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            staged = path.with_name("." + save_id)
            meta = {key: progress[key] for key in
                    ("status", "phase", "paused", "done", "total", "instance_id", "plan_id", "plan_version")}
            meta.update(context, name=name.strip(), saved_at=saved_at, save_id=save_id)
            if not self.started and job:
                meta.update(status=job.get("state", "created"), paused=bool(job.get("paused")),
                            phase=(job.get("live_progress") or {}).get("phase", "discussion"))
            state = self.export_state()
            state["request_context"] = context
            try:
                self._copy_run(self.out_dir, staged / "files")
                for file, data in (("meta.json", meta), ("state.json", state)):
                    (staged / file).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                staged.rename(path)
            finally:
                if staged.exists():
                    self._remove_save_tree(staged)
            return meta

    def _resolve_save_dir(self, save_id):
        if not isinstance(save_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,100}", save_id):
            raise ValueError("无效存档 ID")
        for root in _local_save_roots(self.out_dir, include_local=_under_repo_output(self.out_dir)):
            try:
                if root.is_symlink() or not root.is_dir():
                    continue
                path = root / save_id
                if path.is_symlink() or not path.is_dir():
                    continue
                if path.resolve().parent != root.resolve():
                    continue
                if (path / "meta.json").is_file():
                    return path
            except OSError:
                continue
        raise FileNotFoundError("存档不存在")

    def list_saves(self):
        with self.lock:
            return _collect_local_saves(self.out_dir)

    def delete_save(self, save_id):
        with self.lock:
            path = self._resolve_save_dir(save_id)
            self._remove_save_tree(path)

    def load_save(self, save_id):
        with self._checkpoint_boundary():
            path = self._resolve_save_dir(save_id)
            meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
            data = json.loads((path / "state.json").read_text(encoding="utf-8"))
            state = self._saved_fields(data)
            paused = set(data["paused_tasks"])
            if state["status"] == "running":
                state["global_paused"] = True

            # Prepare the incoming copy before moving the active workspace.
            stage = path.parent / (".restore-" + uuid4().hex)
            archive = self.out_dir / "archive" / ("before-load-" + uuid4().hex)
            moved, installed = [], []
            try:
                self._copy_run(path / "files", stage)
                runtime_file = stage / self.state_path.name
                if runtime_file.is_file():
                    runtime = json.loads(runtime_file.read_text(encoding="utf-8"))
                    runtime["state"]["paused"] = state["global_paused"]
                    runtime_file.write_text(json.dumps(runtime, ensure_ascii=False, indent=2), encoding="utf-8")
                archive.mkdir(parents=True)
                for entry in self.out_dir.iterdir():
                    if entry.name.lower() not in self._SAVE_EXCLUDE:
                        entry.rename(archive / entry.name)
                        moved.append(entry.name)
                for entry in stage.iterdir():
                    entry.rename(self.out_dir / entry.name)
                    installed.append(entry.name)
            except OSError:
                for name in installed:
                    (self.out_dir / name).rename(stage / name)
                for name in moved:
                    (archive / name).rename(self.out_dir / name)
                raise
            finally:
                if stage.exists():
                    self._remove_save_tree(stage)
                if archive.is_dir() and not any(archive.iterdir()):
                    archive.rmdir()

            self._generation += 1
            self._auto_thread = None
            for key, value in state.items():
                setattr(self, key, value)
            self._delivery_checkpointed = data.get("delivery_checkpointed", bool(self.delivery_checks))
            self.delivery_seq = int(data.get("delivery_seq") or self._infer_delivery_seq())
            self._execution_held = False
            self._test_baselines = data.get("test_baselines", {})
            self.interrupted = False
            self.paused = paused
            self._interrupt_restored_processes()
            self._recover_iterations()
            if (self.started and self.spec
                    and self.status not in {"waiting_human", "created"}):
                try:
                    current_pin = execution.inputs(
                        self.spec, self.plan, load_contract(self.out_dir))
                except Exception:  # noqa: BLE001 - 契约不可读也不能默认已验证
                    current_pin = None
                if not self._input_pin or current_pin != self._input_pin:
                    self._verification_pin = None
                    self.delivery_checks = None
                    self.delivery = None
                    self.global_paused = True
                    self.status = "blocked"
                    self.last_error = (
                        "SOURCE_BINDING_MISMATCH: 存档缺少或与当前规格/计划/骨架不一致的输入版本绑定；"
                        "受控恢复需要重新确认来源，不能沿用旧验收证据")
                    self.emit("system", "instance", self.instance_id,
                              "source_binding_blocked", self.last_error)
            self.replay_dir.mkdir(exist_ok=True)
            self._auto_wakeup.set()
            if self.started and self.auto_execute and self.status not in TERMINAL_INSTANCE_STATUSES | {"delivery_pending"}:
                self._start_auto_executor()
            self.persist_session()
            return {"meta": meta, "progress": self.enrich_progress(self.snapshot())}

    def save(self, update_graph: bool = False) -> None:
        with self.lock:
            self.persist_session()
            payload = {"state": self.enrich_progress(self.snapshot()), "edges": self.edges,
                       "updated_at": now_iso()}
            execution.atomic_json(self.state_path, payload)
            self._checkpoint_replay(self.seq, now_iso(),
                                    state=payload["state"], edges=self.edges)
            if self.status in TERMINAL_INSTANCE_STATUSES and self.started:
                self._write_summary()
            elif self.summary_path.exists():
                self.summary_path.unlink(missing_ok=True)
            if self.started:
                (self.out_dir / "event_stream_example.json").write_text(
                    json.dumps(self.event_stream(), ensure_ascii=False, indent=2),
                    encoding="utf-8")
                if update_graph:
                    try:
                        draw_graph(list(self.tasks.values()), self.edges, self.layers,
                                   self.out_dir / "task_flow.png", self.analysis_summary)
                    except ImportError:
                        pass  # 图形是本地可选产物，缺 matplotlib 不影响编排


class AgentHandler(BaseHTTPRequestHandler):
    agent: RealtimeAgent = None
    protocol_version = "HTTP/1.1"
    timeout = 10

    def _send(self, code: int, payload: dict) -> None:
        manager = getattr(self.server, "manager", None)
        if manager and code < 300 and self.command == "POST":
            manager.sync_lifecycle()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(code, body)

    def _send_raw(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-IdeaFlow-Project, X-IdeaFlow-Epoch")
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-IdeaFlow-Project, X-IdeaFlow-Epoch")
        self.end_headers()

    def _send_error(self, code: int, error: str, message: str,
                    details: dict | None = None) -> None:
        self._send(code, {"error": error, "message": message,
                          "details": details or {}})

    def _body(self) -> tuple[object, bytes]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}"), raw

    def do_OPTIONS(self) -> None:
        self._send_empty(204)

    def _send_page(self) -> None:
        if not WEB_PAGE.exists():
            self._send(404, {"error": "web/index.html 不存在"})
            return
        body = WEB_PAGE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _dispatch(self):
        manager = getattr(self.server, "manager", None)
        method = self.command
        path = urlsplit(self.path).path
        handler = getattr(self, "_legacy_" + method, None)
        if manager is None:
            return handler() if handler else self._send(404, {"error": "not found"})
        if method == "GET" and path == "/api/saves":
            active_out = manager.agent.out_dir if manager.agent is not None else None
            include_local = _under_repo_output(getattr(manager.store, "output", None))
            self._send(200, {"saves": _collect_local_saves(active_out, include_local=include_local)})
            return
        if path == "/api/projects" or path.startswith("/api/projects/"):
            with manager.lock:
                conflict = manager.conflict(self.headers)
            if conflict:
                self.close_connection = True
                return self._send(409, conflict)
            try:
                body = self._body()[0] if method in {"POST", "PATCH"} else {}
                status, result = manager.route(method, path, body, headers=self.headers)
            except FileNotFoundError:
                return self._send_error(404, "PROJECT_NOT_FOUND", "工程不存在")
            except ValueError as exc:
                return self._send_error(400, "INVALID_PROJECT", str(exc))
            except CLIError as exc:
                return self._send(422, {"error": exc.code, "role": exc.role, "message": str(exc),
                                        "plan_generation": getattr(getattr(self, "agent", None), "plan_generation", None)})
            except ProjectConflict as exc:
                if exc.code == "PROJECT_CONTEXT_CHANGED":
                    self.close_connection = True
                return self._send_error(409, exc.code, str(exc))
            except RuntimeError as exc:
                return self._send_error(409, "PROJECT_BUSY", str(exc))
            except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
                return
            except (OSError, KeyError, TypeError):
                return self._send_error(500, "PROJECT_IO_ERROR", "读写工程失败")
            return self._send(status, result)
        if not handler:
            return self._send(404, {"error": "not found"})
        # Acquire active agent under short manager.lock so long requests (e.g. POST /api/start)
        # never block concurrent /api/health, /api/progress, or /api/projects requests.
        try:
            with manager.request_agent(self.headers) as (agent, conflict):
                if conflict:
                    self.close_connection = True
                    return self._send(409, conflict)
                self.agent = agent
                return handler()
        except CLIError as exc:
            if path == "/api/llm/config" and method == "POST":
                if self.headers.get("Origin"):
                    return self._send(403, {"error": "ORIGIN_DENIED"})
                try:
                    data, _ = self._body()
                except (ValueError, json.JSONDecodeError) as parse_exc:
                    return self._send(400, {"error": str(parse_exc)})
                if isinstance(data, dict) and "backend" not in data:
                    configure_models(data)
                    return self._send(200, {"ok": True})
            if path == "/api/health" and method == "GET":
                return self._send(200, {
                    "status": "degraded",
                    "backend": manager.options.get("backend", "cli"),
                    "started": False,
                    "instance_status": "error",
                    "error": exc.code,
                    "message": str(exc),
                })
            return self._send(422, {"error": exc.code, "role": exc.role, "message": str(exc)})
        except RuntimeError as exc:
            return self._send_error(409, "PROJECT_BUSY", str(exc))
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            return
        except (OSError, KeyError, TypeError, ValueError) as exc:
            return self._send_error(500, "PROJECT_IO_ERROR", str(exc) or "打开工程失败")

    do_GET = do_POST = do_PATCH = do_DELETE = _dispatch

    def _legacy_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path in {"/", "/index.html"}:
            self._send_page()
        elif parsed.path == "/favicon.ico":
            self._send_empty(204)
        elif parsed.path == '/api/project':
            with self.agent.lock:
                self._send(200, change_control.inspect_project(self.agent.out_dir))
        elif parsed.path == "/api/feedback":
            self._send(200, self.agent.list_feedback())
        elif re.fullmatch(r"/api/feedback/([^/]+)", parsed.path):
            fb_id = re.fullmatch(r"/api/feedback/([^/]+)", parsed.path).group(1)
            try:
                self._send(200, self.agent.get_feedback_detail(fb_id))
            except (FileNotFoundError, ValueError):
                self._send_error(404, "FEEDBACK_NOT_FOUND", "反馈记录不存在")
        elif re.fullmatch(r"/api/iterations/([^/]+)", parsed.path):
            it_id = re.fullmatch(r"/api/iterations/([^/]+)", parsed.path).group(1)
            try:
                self._send(200, self.agent.get_iteration_detail(it_id))
            except (FileNotFoundError, ValueError):
                self._send_error(404, "ITERATION_NOT_FOUND", "迭代记录不存在")
        elif parsed.path == "/api/saves":
            self._send(200, {"saves": self.agent.list_saves()})
        elif parsed.path == "/api/tacc/report":
            self._send(200, self.agent.tacc_report())
        elif parsed.path == "/api/health":
            self._send(200, {"status": "ok", "backend": self.agent.backend, "started": self.agent.started,
                             "instance_status": self.agent.status})
        elif parsed.path == "/api/import":
            query = parse_qs(parsed.query)
            target = (query.get("path", [""])[0] or "").strip()
            if not target:
                self._send(400, {"error": "缺少 path 参数"})
                return
            source = Path(target).expanduser()
            if not source.is_file():
                self._send(404, {"error": f"文件不存在：{source}"})
                return
            if source.suffix.lower() not in {".md", ".markdown", ".txt", ".json"}:
                self._send(400, {"error": "只支持 md / markdown / txt / json 文件"})
                return
            if source.stat().st_size > 512 * 1024:
                self._send(400, {"error": "文件超过 512KB，请精简后再导入"})
                return
            try:
                content = source.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                self._send(400, {"error": "文件不是 UTF-8 编码"})
                return
            self._send(200, {"path": str(source), "suffix": source.suffix.lower(),
                             "content": content})
        elif parsed.path == "/api/progress":
            query = parse_qs(parsed.query)
            paged = "since" in query or "limit" in query
            since, limit = 0, 200
            if paged:
                try:
                    since = int(query.get("since", ["0"])[0] or 0)
                    limit = int(query.get("limit", ["200"])[0] or 200)
                except ValueError:
                    self._send(400, {"error": "since 和 limit 必须是整数"})
                    return
                if since < 0 or limit <= 0:
                    self._send(400, {"error": "since 不能为负数，limit 必须是大于 0 的整数"})
                    return
                limit = min(limit, 1000)
            manager = getattr(self.server, "manager", None)
            if manager:
                manager.refresh_pause()
            with self.agent.lock:
                payload = self.agent.enrich_progress(
                    {**self.agent.snapshot(), "edges": self.agent.edges})
                if manager:
                    payload.update(manager.progress_fields())
                if paged:
                    stream = self.agent.event_stream()
                    remaining = [e for e in stream["event_log"] if e["seq"] > since]
                    events = remaining[:limit]
                    payload.update({
                        "schema_version": stream["schema_version"],
                        "note": "实时编排事件流：event_log 为本批事件，since=0 从头拉取",
                        "event_log": events,
                        "next_since": events[-1]["seq"] if events else since,
                        "has_more": len(remaining) > limit,
                    })
            self._send(200, payload)
        elif parsed.path == "/api/replay":
            query = parse_qs(parsed.query)
            raw = (query.get("seq", [""])[0] or "").strip()
            try:
                seq = int(raw)
            except ValueError:
                self._send_error(400, "SEQ_OUT_OF_RANGE", "seq 必须是整数",
                                 {"seq": raw})
                return
            try:
                with self.agent.lock:
                    result = self.agent.replay(seq)
            except ReplayError as exc:
                self._send_error(400, exc.code, exc.message, exc.details)
                return
            self._send(200, result)
        elif parsed.path == "/api/workspace/download":
            try:
                with self.agent.lock:
                    filename, body = self.agent.export_workspace_zip()
            except FileNotFoundError:
                self._send(404, {"error": "NO_DELIVERY_FILES", "message": "当前工作区暂无可下载的成品文件"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/workspace":
            with self.agent.lock:
                payload = self.agent.workspace_files()
            self._send(200, payload)
        elif parsed.path == "/api/file":
            relative = (parse_qs(parsed.query).get("path") or [""])[0]
            try:
                with self.agent.lock:
                    payload = self.agent.read_workspace_file(relative)
            except ValueError as exc:
                self._send_error(404, "FILE_NOT_FOUND", str(exc))
                return
            self._send(200, payload)
        elif parsed.path == "/api/summary":
            try:
                with self.agent.lock:
                    summary = self.agent.summary()
            except SummaryError as exc:
                self._send_error(409, exc.code, exc.message, exc.details)
                return
            self._send(200, summary)
        else:
            self._send(404, {"error": "not found"})

    def _legacy_POST(self) -> None:
        parsed = urlsplit(self.path)
        try:
            data, raw = self._body()
            if parsed.path == '/api/project/run':
                with self.agent.lock:
                    self._send(200, self.agent.run_project_preview(data))
            elif parsed.path == '/api/project/stop':
                with self.agent.lock:
                    self._send(200, self.agent.stop_project_preview())
            elif match := re.fullmatch(r'/api/iterations/([^/]+)/approve-baseline', parsed.path):
                manager = getattr(self.server, 'manager', None)
                if not manager:
                    return self._send_error(409, 'PROJECT_CONTEXT_CHANGED', '需要活动工程上下文')
                manager.require_project_context(self.headers)
                import hmac
                token = os.environ.get("IDEAFLOW_APPROVER_TOKEN", "")
                supplied = self.headers.get("X-IdeaFlow-Approver-Token", "")
                if (not token or not hmac.compare_digest(token.encode(), supplied.encode())
                        or not isinstance(data, dict) or data.get("approved_by") != "human:成员6"):
                    return self._send_error(403, "APPROVER_FORBIDDEN", "需要成员 6 凭据")
                self._send(200, self.agent.approve_baseline(match[1], data if isinstance(data, dict) else {}))
            elif parsed.path == '/api/feedback/plan':
                manager = getattr(self.server, "manager", None)
                epoch = None
                if manager is not None:
                    ctx = manager.require_project_context(self.headers)
                    epoch = ctx.get("active_epoch")
                res = self.agent.start_feedback_plan(data, active_epoch=epoch)
                self._send(202, res)
            elif re.fullmatch(r"/api/feedback/([^/]+)/confirm", parsed.path):
                fb_id = re.fullmatch(r"/api/feedback/([^/]+)/confirm", parsed.path).group(1)
                manager = getattr(self.server, "manager", None)
                epoch = None
                if manager is not None:
                    ctx = manager.require_project_context(self.headers)
                    epoch = ctx.get("active_epoch")
                res = self.agent.confirm_feedback(fb_id, data, manager=manager, active_epoch=epoch)
                self._send(202, res)
            elif re.fullmatch(r"/api/feedback/([^/]+)/discard", parsed.path):
                fb_id = re.fullmatch(r"/api/feedback/([^/]+)/discard", parsed.path).group(1)
                manager = getattr(self.server, "manager", None)
                if manager is not None:
                    manager.require_project_context(self.headers)
                res = self.agent.discard_feedback(fb_id)
                self._send(200, res)
            elif parsed.path == '/api/change/preview':
                self._send(200, self.agent.preview_change(data))
            elif parsed.path == '/api/change/confirm':
                self._send(200, {'progress': self.agent.confirm_change(data)})
            elif parsed.path == '/api/delivery/check':
                with self.agent.lock:
                    self.agent._refresh_pending_baseline_candidate()
                    self.agent.require_baseline_approval()
                    if self.agent._active_tasks or any(t['status'] not in {'done', 'skipped'} for t in self.agent.tasks.values()):
                        raise ValueError('请先完成任务再重新验收')
                    if any(not row['gate_type'].startswith('t_acc_') for row in self.agent.pending_gates):
                        raise ValueError('仍有未处理的人工决定')
                    while self.agent.pending_gates:
                        self.agent._gate_pop('human:web')
                    self.agent._archive_terminal_repair_tasks(self.agent.iteration_id)
                    self.agent._final_review_round = 0
                    self.agent._prepare_rework(save_checkpoint=False)
                    self.agent._run_delivery_checks()
                    if not self.agent.pending_gates:
                        self.agent._create_delivery()
                        self.agent.status = 'delivery_pending'
                    self.agent.save()
                    self.agent.require_baseline_approval()
                    self._send(200, {'progress': self.agent.snapshot()})
            elif parsed.path == '/api/delivery/confirm':
                with self.agent.lock:
                    if not isinstance(data, dict) or data.get('action') not in {'approve', 'reject'}:
                        raise ValueError('需要 approve 或 reject 操作')
                    current = self.agent.delivery or {}
                    if current.get('status') != 'draft' or data.get('delivery_id') != current.get('delivery_id'):
                        raise ValueError('DELIVERY_VERSION_STALE: 请刷新交付记录')
                    if data['action'] == 'reject' and not str(data.get('reason', '')).strip():
                        raise ValueError('退回必须填写原因')
                    self.agent._decide_delivery(data['action'], str(data.get('reason', '')),
                                                str(data.get('operator') or 'web'),
                                                expected_evidence=data.get('evidence_hash'))
                    self.agent.save()
                    self._send(200, {'progress': self.agent.snapshot()})
            elif parsed.path in {"/api/saves", "/api/saves/load"}:
                if not isinstance(data, dict):
                    raise ValueError("需要 JSON 对象")
                if parsed.path.endswith("/load"):
                    self._send(200, self.agent.load_save(data.get("save_id")))
                else:
                    self._send(201, {"meta": self.agent.create_save(data)})
            elif parsed.path == "/api/llm/config":
                if self.headers.get("Origin"):
                    self._send(403, {"error": "ORIGIN_DENIED"})
                    return
                if isinstance(data, dict) and "backend" in data:
                    if set(data) != {"backend"}:
                        raise ValueError("后端切换只接受 backend")
                    self.agent.switch_backend(data["backend"])
                    self._send(200, {"ok": True, "backend": self.agent.backend})
                else:
                    configure_models(data)
                    if self.agent.backend == "cli":
                        try:
                            with self.agent.lock:
                                self.agent._cli = json_provider()
                        except Exception:
                            pass
                    self._send(200, {"ok": True})
            elif parsed.path == "/api/validate-spec":
                spec = validate_imported_spec(data)
                self._send(200, {"valid": True, "spec_ref": {
                    key: spec[key] for key in ("spec_id", "version", "hash")}})
            elif parsed.path == "/api/start":
                flag = (self.headers.get("X-IdeFlow-Codegen") or "").strip().lower()
                if flag in {"0", "false", "off", "no"}:
                    self.agent.codegen = False
                deps = (self.headers.get("X-IdeFlow-Deps") or "").strip().lower()
                if deps in {"0", "false", "off", "no"}:
                    self.agent.auto_deps = False
                request_meta = {}
                for header, key in (
                        ("X-IdeaFlow-Project", "project_id"),
                        ("X-IdeaFlow-Run-Id", "run_id"),
                        ("X-IdeaFlow-Spec-Id", "spec_id"),
                        ("X-IdeaFlow-Spec-Version", "spec_version"),
                        ("X-IdeaFlow-Spec-Hash", "spec_hash"),
                        ("X-IdeaFlow-Plan-Attempt", "attempt")):
                    value = (self.headers.get(header) or "").strip()
                    if value:
                        request_meta[key] = (unquote(value)
                                             if key == "run_id" else value)
                progress = self.agent.start(data, raw, request_meta=request_meta)
                self._send(200, {"accepted": True, "progress": progress})
            elif parsed.path == "/api/reset":
                self._send(200, self.agent.reset())
            elif parsed.path == "/api/graph/edit":
                result = self.agent.edit_graph(data if isinstance(data, dict) else {})
                self._send(200, result)
            elif parsed.path == "/api/events":
                packets = data.get("events") if isinstance(data, dict) and "events" in data else [data]
                for packet in packets:
                    if (isinstance(packet, dict) and packet.get("type") == "human_op"
                            and packet.get("action") == "pause_all"):
                        with self.agent.lock:
                            self.agent.process(packet)
                            self.agent.save()
                    else:
                        self.agent.enqueue(packet)
                # 不在这里回传 snapshot：变更/批准会触发派发，持锁取快照会把响应拖到几十秒
                self._send(202, {"accepted": len(packets),
                                 "queue_size": self.agent.queue.qsize()})
            else:
                self._send(404, {"error": "not found"})
        except CLIError as exc:
            self._send(422, {"error": exc.code, "role": exc.role, "message": str(exc),
                             "plan_generation": getattr(self.agent, "plan_generation", None)})
        except feedback_planner.PlannerError as exc:
            self._send_error(exc.status, exc.code, str(exc))
        except ProjectConflict as exc:
            if exc.code == "PROJECT_CONTEXT_CHANGED":
                self.close_connection = True
            self._send_error(409, exc.code, str(exc))
        except SpecGateError as exc:
            self._send(exc.status, {"error": exc.code, "message": str(exc), "details": exc.details})
        except GraphEditError as exc:
            self._send(exc.status, {"error": exc.code, "message": exc.message,
                                    "details": exc.details})
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            return
        except FileNotFoundError:
            self._send_error(404, "SAVE_NOT_FOUND", "存档不存在")
        except (OSError, KeyError):
            self._send_error(500, "SAVE_IO_ERROR", "读取或写入存档失败")
        except RequirementsUnavailable as exc:
            self._send(503, {"error": str(exc)})
        except SystemExit as exc:
            self._send(503, {"error": "LLM_NOT_CONFIGURED", "message": str(exc)})
        except RuntimeError as exc:
            self._send(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send(400, {"error": str(exc)})

    def _legacy_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != "/api/saves":
            self._send(404, {"error": "not found"})
            return
        try:
            save_id = (parse_qs(parsed.query).get("id") or [""])[0]
            self.agent.delete_save(save_id)
            self._send(200, {"deleted": save_id})
        except ValueError as exc:
            self._send_error(400, "INVALID_SAVE_ID", str(exc))
        except FileNotFoundError:
            self._send_error(404, "SAVE_NOT_FOUND", "存档不存在")
        except OSError:
            self._send_error(500, "SAVE_IO_ERROR", "删除存档失败")

    def log_message(self, fmt: str, *args) -> None:
        return

    def handle_one_request(self) -> None:
        """浏览器预连接被重置时不打印回溯，避免终端刷屏。"""
        try:
            super().handle_one_request()
        except ConnectionResetError:
            self.close_connection = True


class AgentServer(ThreadingHTTPServer):
    """扩大监听队列，避免浏览器并发和 keep-alive 连接挤爆默认 backlog。"""
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


def serve_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent.py serve", description="实时编排运行时")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--out", type=Path, default=ROOT.parents[1] / "output")
    parser.add_argument("--backend", choices=("api", "cli"))
    parser.add_argument("--mock", action="store_true", help="不调模型")
    parser.add_argument("--auto-exec", dest="auto_exec", action="store_true",
                        help="演示模式：计划批准后自动回报 AI 任务完成（默认关闭）")
    args = parser.parse_args(argv)

    try:
        manager = ProjectManager(args.out, agent_class=RealtimeAgent, mock=args.mock,
                                 auto_exec=args.auto_exec, backend=args.backend)
    except CLIError as exc:
        parser.error(str(exc))
    try:
        server = AgentServer((args.host, args.port), AgentHandler)
    except OSError:
        manager.close()
        raise
    server.manager = manager
    print(f"编排器已启动：http://{args.host}:{args.port}")
    print(f"网页原型：http://{args.host}:{args.port}/")
    print("POST /api/start | POST /api/events | GET /api/progress[?since=N&limit=200] | GET /api/health")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        manager.close()
    return 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] != "serve":
        raise SystemExit("用法：py -3 python/agent.py serve [--host HOST] [--port PORT] [--out DIR] [--mock] [--auto-exec]")
    return serve_cli(sys.argv[2:])


if __name__ == "__main__":
    sys.exit(main())
