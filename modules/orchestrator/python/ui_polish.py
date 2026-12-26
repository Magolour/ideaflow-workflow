"""Standalone, detachable post-assembly frontend UI polish pass.

Runs strictly AFTER all functional tasks and assembly succeed, and BEFORE T-ACC
freezes the baseline and runs acceptance. Designed for zero coupling and zero
regression risk:

- Controlled by ``IDEAFLOW_UI_POLISH`` (default enabled in live Agentic runs;
  ``0`` / ``false`` / ``off`` / ``no`` disables immediately with zero side effects).
- For ``web_service`` with standalone ``*.css`` files: ONLY modifies ``*.css``
  (never touches Python backend, JS logic, HTML DOM structure, or ``tests/**``).
- For ``static_web`` without standalone ``*.css``: modifies ``index.html`` while
  strictly preserving every existing element ``id`` attribute.
- Takes an in-memory byte snapshot before execution and automatically rolls back
  on any timeout, CLI failure, path violation, unbalanced CSS, or missing DOM ID.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Callable

import agentic_executor
import design_guide
import execution_contract
import file_scope

DEFAULT_POLISH_TIMEOUT = 180

_CSS_POLISH_PROMPT = """【独立前端视觉美化阶段（Post-Assembly UI Polish）】
当前工程的功能代码、接口与单测已全部开发完成。你现在的唯一职责是对前端样式进行专业级视觉精修，使界面达到现代、干净、高可读、可直接交付演示的质感。

【严格安全边界（违反将自动回滚）】
1. 仅允许修改 `write_paths` 列表中的样式/页面文件；严禁修改任何 `.py` 后端文件、`.js` 脚本文件、测试文件（`tests/**`）或冻结契约文件。
2. 严禁删除、重命名或破坏任何已有 DOM 元素的 `id`、`name`、`data-*`、`aria-*` 属性或交互控件；严禁隐藏任何业务按钮、表单或表格列。
3. 严禁引入任何外链字体、CDN、远程图片、第三方 CSS 框架或构建步骤；仅使用本地系统字体栈与纯原生 CSS。
4. 严禁启动任何后台 Web 服务器或浏览器进程；修改并自检样式语法后立即退出。

【具体视觉精修要求（务必先完整阅读目标 CSS 与对应的 HTML/JS 结构，再做全量精修）】
1. **设计系统变量（`:root`）**：建立完整且语义化的 CSS 变量体系，包括：
   - 表面与背景阶梯：`--bg`（柔和浅灰蓝/米白底色，如 `#f4f6f9`）、`--surface`（纯白卡片 `#ffffff`）、`--surface-subtle`（次级表面 `#f8fafc`）
   - 文字对比度阶梯：`--text`（深色正文 `#0f172a` / `#1e293b`，对比度 ≥ 7:1）、`--text-muted`（辅助说明 `#475569` / `#64748b`，对比度 ≥ 4.5:1）
   - 品牌主色与语义色：`--primary`、`--primary-hover`、`--primary-soft`、`--success`、`--success-soft`、`--warning`、`--danger`、`--danger-soft`、`--border`
   - 圆角与阴影阶梯：`--radius-sm: 6px`、`--radius-md: 10px`、`--radius-lg: 14px`、`--shadow-sm`、`--shadow-md`
2. **顶部导航与页头对比度铁律**：
   - 若页头使用深色背景（如深蓝/藏青 `#0f2942` 或 `#16374a`），其内部标题、副标题、标签文字必须显式设为高对比度浅色（`#ffffff` / `#e2e8f0`），下拉框与状态胶囊在深色背景上清晰可读；
   - 仅对顶部 `<header>` 自身设置 `position: sticky; top: 0; z-index: 30;` 与轻微底边框/投影，绝不把 `main > :first-child` 设为 `top: 0` 导致与页头重叠遮挡；
   - 页头内部元素左右留白充裕、垂直居中、窄屏自动折行不挤压。
3. **信息层级与卡片容器**：
   - 主内容区限制合理最大宽度（如 `min(1280px, 94vw)`）并居中，区块之间留白舒适（`20px–28px`）；
   - 内容卡片（`article` / `section` / `.card`）采用柔和 1px 边框 + 轻微层次阴影 + 合理内边距（`20px–28px`）；
   - 导航页签（`nav button`）采用清晰的胶囊或下划线激活态，主操作按钮、次操作按钮、危险按钮（删除/退课/重置）视觉权重分明。
4. **数据表格与表单精修**：
   - 表格表头采用浅底色、适当字重与清晰底边框，单元格内边距舒适（`12px 14px`），行悬停有柔和反馈，支持横向滚动防溢出，操作列按钮紧凑整齐不换行挤压；
   - 表单区采用清晰分组背景、合理控件间距、统一输入框/下拉框高度与圆角、明确 `:focus-visible` 焦点环与 `:disabled` 禁用态。
5. **状态反馈与细节打磨**：
   - 状态胶囊（开放/关闭、已选/满额、已录/未录）、提示横幅（成功/失败消息）具备语义浅底色 + 深色文字 + 圆角边框，信息一目了然；
   - 保持轻量过渡动效（`transition: background-color .15s, border-color .15s, color .15s`），克制不使用花哨渐变或无意义玻璃拟态。
"""


def is_enabled() -> bool:
    raw = os.getenv("IDEAFLOW_UI_POLISH", "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def select_polish_targets(out_dir: Path, build: dict) -> list[str]:
    """Select frontend visual files eligible for post-assembly polish."""
    root = Path(out_dir).resolve()
    profile = (build or {}).get("profile") or {}
    capability = str(profile.get("capability") or "").strip().lower()
    if capability not in {"web_service", "static_web"}:
        return []
    scaffold = (build or {}).get("scaffold") or {}
    declared: list[str] = []
    seen: set[str] = set()
    for mod in scaffold.get("modules") or []:
        if not isinstance(mod, dict):
            continue
        for rel in agentic_executor._asset_paths(mod):
            norm = str(rel).strip().replace("\\", "/").lstrip("./")
            if norm and norm not in seen:
                seen.add(norm)
                declared.append(norm)
    entry = str((scaffold.get("assembly") or {}).get("entry_file") or "").strip().replace("\\", "/")
    if entry and entry not in seen:
        seen.add(entry)
        declared.append(entry)

    # Also include existing web/*.css files on disk if declared under web/
    css_files = [
        p for p in declared
        if p.lower().endswith(".css") and (root / p).is_file()
    ]
    if not css_files and (root / "web").is_dir():
        for candidate in sorted((root / "web").glob("*.css")):
            rel = candidate.relative_to(root).as_posix()
            if rel not in css_files:
                css_files.append(rel)

    if capability == "web_service":
        # For web_service, strictly restrict to standalone CSS files to guarantee zero JS/DOM regression.
        return css_files

    # For static_web: prefer standalone CSS files; fall back to HTML entry if CSS is inline.
    if css_files:
        return css_files
    html_files = [
        p for p in declared
        if p.lower().endswith((".html", ".htm")) and (root / p).is_file()
    ]
    return html_files[:1]


def _extract_html_ids(text: str) -> set[str]:
    return set(re.findall(r'\bid\s*=\s*["\']([^"\']+)["\']', text, flags=re.IGNORECASE))


def _css_braces_balanced(text: str) -> bool:
    """Lexical brace balance check skipping CSS strings, comments, and escapes."""
    n = len(text)
    i = 0
    depth = 0
    while i < n:
        ch = text[i]
        # Skip CSS block comments /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                return False
            i = end + 2
            continue
        # Skip quoted strings "..." or '...' honoring backslash escapes
        if ch in ('"', "'"):
            quote = ch
            i += 1
            closed = False
            while i < n:
                c = text[i]
                if c == "\\":
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return False
            continue
        # Skip CSS backslash escapes outside strings (e.g. \{ or \})
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0


def _validate_polished_files(root: Path, targets: list[str],
                             before_bytes: dict[str, bytes]) -> str | None:
    """Return an error reason string if any polished file is invalid, else None."""
    for rel in targets:
        path = root / rel
        if not path.is_file():
            return f"目标文件缺失：{rel}"
        raw = path.read_bytes()
        if not raw.strip():
            return f"目标文件为空：{rel}"
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return f"目标文件编码非法：{rel}"
        if rel.lower().endswith(".css"):
            if not _css_braces_balanced(text):
                return f"CSS 花括号不匹配：{rel}"
        elif rel.lower().endswith((".html", ".htm")):
            old_text = before_bytes.get(rel, b"").decode("utf-8-sig", errors="replace")
            missing_ids = _extract_html_ids(old_text) - _extract_html_ids(text)
            if missing_ids:
                return f"HTML 丢失已有元素 ID：{', '.join(sorted(missing_ids)[:6])}"
    return None


def _restore_snapshot(root: Path, before_all_bytes: dict[str, bytes],
                      before_workspace: dict[str, str]) -> None:
    """Restore exact pre-polish state and remove any stray files created during polish."""
    after_workspace = execution_contract.workspace_files(root)
    for rel in sorted(set(after_workspace) - set(before_workspace)):
        stray = root / rel
        if stray.is_file():
            try:
                stray.unlink()
            except OSError:
                pass
    for rel, data in before_all_bytes.items():
        target = root / rel
        if not target.is_file() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def _build_polish_prompt(root: Path, spec: dict, targets: list[str],
                         capability: str) -> str:
    app_name = str(spec.get("project_name") or spec.get("title") or spec.get("spec_id") or "Web 应用")
    # Provide sibling HTML/JS file paths as read-only context so the agent sees actual DOM structure
    readonly_refs: list[str] = []
    web_dir = root / "web"
    if web_dir.is_dir():
        for child in sorted(web_dir.iterdir()):
            if child.is_file() and child.suffix.lower() in {".html", ".htm", ".js"}:
                readonly_refs.append(child.relative_to(root).as_posix())
    parts = [
        f"仅允许写入 write_paths={targets}",
        f"当前应用：{app_name}（capability={capability}）",
    ]
    if readonly_refs:
        parts.append(
            "只读参考文件（请先阅读以了解真实 DOM 结构、标签与类名，严禁修改这些文件）："
            + ", ".join(readonly_refs[:12])
        )
    parts.append(_CSS_POLISH_PROMPT)
    custom = design_guide.build_design_prompt(
        workspace_root=root,
        paths=targets,
        capability=capability,
        failure=None,
        feedback_repair=False,
        test_repair=False,
        diagnosis_repair=False,
    )
    if custom:
        parts.append(custom)
    return "\n\n".join(parts)


def run_ui_polish(out_dir: str | Path, spec: dict, build: dict, *,
                  runner: Callable | None = None,
                  timeout: int | None = None) -> dict:
    """Run an isolated, rollback-safe frontend visual polish pass.

    Never raises into the caller on polish failure: on any error or violation it
    rolls back cleanly to the pre-polish snapshot and returns a structured status.
    """
    if not is_enabled():
        return {"status": "skipped", "reason": "disabled_by_env", "changed_files": []}
    root = Path(out_dir).resolve()
    targets = select_polish_targets(root, build)
    if not targets:
        return {"status": "skipped", "reason": "no_ui_targets", "changed_files": []}

    profile = (build or {}).get("profile") or {}
    capability = str(profile.get("capability") or "")
    effective_timeout = min(
        DEFAULT_POLISH_TIMEOUT,
        agentic_executor._default_timeout() if timeout is None else timeout,
    )
    target_paths = [file_scope.resolve_inside(root, rel) for rel in targets]
    before_workspace = execution_contract.workspace_files(root)
    before_all_bytes = {
        rel: (root / rel).read_bytes()
        for rel in before_workspace
        if (root / rel).is_file()
    }
    before_bytes = {rel: before_all_bytes[rel] for rel in targets if rel in before_all_bytes}
    prompt = _build_polish_prompt(root, spec or {}, targets, capability)

    try:
        with agentic_executor._workspace_lock(root):
            with agentic_executor.protect_files(root, tests=True):
                result = (runner or agentic_executor._run_cli)(
                    out_dir=root, prompt=prompt, timeout=effective_timeout)
            after_workspace = execution_contract.workspace_files(root)
            violations = sorted(
                rel for rel in (before_workspace.keys() | after_workspace.keys())
                if before_workspace.get(rel) != after_workspace.get(rel)
                and (root / rel) not in target_paths
            )
            if violations:
                _restore_snapshot(root, before_all_bytes, before_workspace)
                return {
                    "status": "rolled_back",
                    "reason": "PATH_VIOLATION: " + ", ".join(violations[:10]),
                    "changed_files": [],
                }
            exit_code = (
                result.returncode if hasattr(result, "returncode")
                else int((result or {}).get("exit_code", 0))
            )
            if exit_code != 0:
                _restore_snapshot(root, before_all_bytes, before_workspace)
                return {
                    "status": "rolled_back",
                    "reason": f"CLI_FAILED: exit_code={exit_code}",
                    "changed_files": [],
                }
            invalid_reason = _validate_polished_files(root, targets, before_bytes)
            if invalid_reason:
                _restore_snapshot(root, before_all_bytes, before_workspace)
                return {
                    "status": "rolled_back",
                    "reason": invalid_reason,
                    "changed_files": [],
                }
            changed = [
                rel for rel in targets
                if (root / rel).is_file() and (root / rel).read_bytes() != before_bytes.get(rel)
            ]
            if changed:
                agentic_executor.refresh_agentic_g1(root)
            return {
                "status": "passed" if changed else "unchanged",
                "reason": "",
                "changed_files": changed,
                "hashes": {
                    rel: hashlib.sha256((root / rel).read_bytes()).hexdigest()[:12]
                    for rel in changed
                },
            }
    except Exception as exc:  # noqa: BLE001 - polish must never break a passing build
        _restore_snapshot(root, before_all_bytes, before_workspace)
        return {
            "status": "rolled_back",
            "reason": f"{type(exc).__name__}: {exc}",
            "changed_files": [],
        }
