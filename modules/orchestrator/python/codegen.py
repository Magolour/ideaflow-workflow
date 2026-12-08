"""T-19 编码执行器：把 code 任务的验收项交给模型，生成单文件实现并落盘。

设计口径：
- 只生成一个文件，路径由平台按 `write_paths` 决定，模型不参与选址；
- 生成结果记 `codegen:<model>` 证据，"生成成功"不等于"验收通过"；
- 多文件、空代码、路径越界一律抛 CodegenError，不落盘。
"""

import ast
import hashlib
import json
import re
import textwrap
import time
from pathlib import Path

CODEGEN_MAX_CHARS = 40000

SYSTEM_PROMPT = (
    "你是编码执行器。根据任务的名称、交付物与验收项，写出一个完整可运行的 Python 单文件实现。"
    "实现保持精简、模块化，避免冗余演示数据或超长注释。"
    "只输出 JSON 对象，不要解释，不要输出 Markdown。"
    '输出格式：{"code":"完整文件内容","notes":"一句话说明实现要点"}。'
    "要求：只允许一个文件；不得省略为占位符或 TODO；不得引用任务里没有的第三方库；"
    "验收项里出现的函数名、参数名必须原样实现；文件末尾需要 `if __name__ == \"__main__\":` 时自行补全。"
)


class CodegenError(Exception):
    """编码失败原因：MULTI_FILE / EMPTY_CODE / BAD_REPLY / PATH_OUT_OF_SCOPE 等。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _task_brief(task: dict) -> dict:
    return {
        "task_id": task.get("task_id"),
        "name": task.get("name"),
        "deliverable": task.get("deliverable"),
        "acceptance_items": [str(item) for item in task.get("acceptance_items") or []],
        "write_paths": [str(item) for item in task.get("write_paths") or []],
        "requirement_refs": list(task.get("requirement_refs") or []),
        "design_refs": list(task.get("design_refs") or []),
    }


def build_prompt(task: dict) -> tuple[str, str]:
    """拼系统提示与用户提示；只带任务本身的信息，不带规格全文。"""
    brief = json.dumps(_task_brief(task), ensure_ascii=False, indent=2)
    user = (
        "任务信息（JSON）：\n"
        f"{brief}\n\n"
        "请给出这个任务的完整 Python 实现。如果验收项里有函数签名，按签名实现；"
        "如果没有，就按任务名实现一个可被导入调用的小模块。"
    )
    return SYSTEM_PROMPT, user


def _strip_one_fence(code: str) -> str:
    blocks = re.findall(r"```[A-Za-z0-9_+.-]*\r?\n(.*?)```", code, re.S)
    if len(blocks) > 1:
        raise CodegenError("MULTI_FILE", f"回复里出现 {len(blocks)} 个代码块")
    if len(blocks) == 1:
        return blocks[0]
    return code


def parse_reply(reply) -> tuple[str, str]:
    """从模型 JSON 回复里取出唯一一段代码与说明。"""
    if not isinstance(reply, dict):
        raise CodegenError("BAD_REPLY", f"期望 JSON 对象，实际 {type(reply).__name__}")

    files = reply.get("files")
    if isinstance(files, list):
        if len(files) > 1:
            raise CodegenError("MULTI_FILE", f"回复里给出 {len(files)} 个文件")
        if files and isinstance(files[0], dict):
            reply = {**reply, "code": files[0].get("code"), "notes": files[0].get("notes", "")}

    code = reply.get("code")
    if not isinstance(code, str) or not code.strip():
        raise CodegenError("EMPTY_CODE")
    code = textwrap.dedent(_strip_one_fence(code)).rstrip() + "\n"
    if len(code) > CODEGEN_MAX_CHARS:
        raise CodegenError("CODE_TOO_LONG", f"{len(code)} 字符，上限 {CODEGEN_MAX_CHARS}")
    try:
        ast.parse(code)
    except SyntaxError as exc:
        line = exc.lineno or 0
        raise CodegenError("SYNTAX_ERROR",
                           f"第 {line} 行：{exc.msg}") from None
    notes = str(reply.get("notes") or "").strip()
    return code, notes


def _clean_path(raw: str) -> str:
    path = str(raw).replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path


def _is_directory(path: str) -> bool:
    if path.endswith("/"):
        return True
    return "." not in path.rsplit("/", 1)[-1]


def target_path(task: dict) -> str:
    """生成文件的落点：write_paths 唯一的 .py，或唯一的目录下按任务号命名。"""
    paths = [p for p in (_clean_path(item) for item in task.get("write_paths") or []) if p]
    python_paths = [p for p in paths if p.lower().endswith(".py")]
    if len(python_paths) == 1:
        return python_paths[0]
    if len(python_paths) > 1:
        raise CodegenError("MULTI_PATH", "write_paths 里有多个 .py：" + ", ".join(python_paths))
    filename = f"{str(task.get('task_id') or 'task').lower()}.py"
    if not paths:
        return filename
    if len(paths) == 1 and _is_directory(paths[0]):
        # 规格里按模块给目录（src/modules/xxx/）时，落在目录下，文件名用任务号避免冲突
        return f"{paths[0].rstrip('/')}/{filename}"
    raise CodegenError("NO_PYTHON_PATH", "write_paths 里没有可生成的 .py：" + ", ".join(paths))


def generatable(task: dict) -> bool:
    """能不能确定生成落点；不确定就退回人工证据，不要让任务失败卡住整条链。"""
    try:
        target_path(task)
    except CodegenError:
        return False
    return True


def _resolve_in_root(out_dir: Path, relative: str) -> Path:
    target = (out_dir / relative).resolve()
    root = out_dir.resolve()
    if target == root or root not in target.parents:
        raise CodegenError("PATH_OUT_OF_SCOPE", relative)
    return target


def generate(task: dict, out_dir: Path, chat, model: str | None = None) -> dict:
    """调用模型生成单个文件，返回落点、行数、内容哈希与耗时。"""
    started = time.perf_counter()
    system, user = build_prompt(task)
    reply = chat(system, user)
    code, notes = parse_reply(reply)
    relative = target_path(task)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = _resolve_in_root(out_dir, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8", newline="\n")
    return {
        "path": target.relative_to(out_dir.resolve()).as_posix(),
        "lines": len(code.splitlines()),
        "content_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "model": model or "",
        "notes": notes,
        "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
    }
