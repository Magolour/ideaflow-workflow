"""Independent full-project LLM semantic review before delivery.

Deterministic acceptance (tests, T-ACC, functional gates) stays authoritative.
This layer asks an independent reviewer model to read the confirmed spec,
acceptance criteria, generated files and test evidence, then returns structured
findings whose file/line/reference citations are validated by code. It never
edits project files and never overrides deterministic failures.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from delivery_files import excluded as delivery_excluded

REVIEW_VERSION = "final-review-v1"
MAX_FILE_CHARS = 4500
MAX_SHARD_FILE_CHARS = 20000
MAX_SMALL_PROJECT_FILE_CHARS = 40000
MAX_TOTAL_FILE_CHARS = 85000
MAX_FILES = 160
SHARD_PROMPT_THRESHOLD = 60000
SHARD_MULTI_MODULE_THRESHOLD = 36000
SHARD_FILE_CHAR_BUDGET = 60000
TEXT_SUFFIXES = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".java", ".kt", ".kts", ".go", ".rs", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".scala", ".sql", ".sh", ".bash", ".ps1", ".bat",
    ".cmd", ".html", ".htm", ".css", ".scss", ".less", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".md", ".txt", ".lock", ".gradle",
    ".dockerfile", ".env.example", ".tf", ".proto",
}
LANGUAGE_BY_SUFFIX = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".vue": "vue",
    ".java": "java", ".kt": "kotlin", ".go": "go", ".rs": "rust", ".c": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".cs": "csharp", ".rb": "ruby",
    ".php": "php", ".swift": "swift", ".scala": "scala", ".sql": "sql",
    ".sh": "shell", ".ps1": "powershell", ".html": "html", ".css": "css",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".md": "markdown", ".xml": "xml",
}
SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".next", ".nuxt", "coverage",
    "artifacts", "replay", "saves", "archive", "requirements", "attempts", "changes",
    "change-packets", "reviews", "output", ".idea", ".vscode",
}
REQUIRED_REVIEW_DIMENSIONS = (
    "需求/ACC 覆盖：逐条检查规格里的验收标准是否有实现与测试证据",
    "功能语义正确性：行为、输出格式、错误语义、退出码/状态码是否与规格和决策一致",
    "边界与异常：空值、非法输入、极值、失败路径、并发/状态等是否按约定处理",
    "范围与约束：是否违反非目标、首选项或已确认约束，是否有明显缺失功能",
    "接口与装配一致性：导出/签名/入口/模块协作/清单/构建与运行说明是否一致",
    "质量与安全：明显的逻辑缺陷、重复/死代码、危险调用、密钥或路径泄漏",
    "测试与证据：测试是否真实覆盖正常/边界/异常，结果是否对应当前工程版本",
    "交付可用性：构建、启动、运行示例与实际产物一致，用户能按说明复现",
)
SYSTEM_PROMPT = (
    "你是独立软件工程最终评审员（final_review）。你的任务是通读已确认规格、验收标准、"
    "生成工程源码、测试与现有证据，对整个项目做全面语义评审；你不修改任何文件，也不执行命令。"
    "评审必须覆盖以下通用维度，不假设语言、框架、入口文件名或产品类型："
    + "；".join(REQUIRED_REVIEW_DIMENSIONS) + "。"
    "确定性测试、T-ACC 与人工签收仍是独立事实：你既不能凭空认可它们，也不能用自己的判断覆盖明确的确定性失败。"
    "所有 finding 必须引用上下文中真实存在的相对文件路径与 1-based 正整数 line（禁止为 null），并写清可核对的 evidence；"
    "requirement_refs 只能填需求 ID（如 R-01，禁止把 ACC-xx 放进 requirement_refs），acceptance_refs 只能填验收 ID（如 ACC-01）；"
    "不得以“如果/假设/可能”等未经源码证实的推测作为 blocking finding 或 mismatch；只有在源码中确认存在真实逻辑缺陷、签名不符或功能缺失时才报 blocking/mismatch；"
    "不要为了凑数编造问题，也不要因为已有测试通过就跳过语义核对。"
    "必须对 spec.acceptance 中每一个验收 ID 在 checked_acceptance 中给出 covered/missing/mismatch 和 evidence。"
    "只输出一个 JSON 对象，不要 Markdown 围栏或额外解释。输出形状："
    '{"schema_version":"1.0","verdict":"passed|issues_found|manual_required",'
    '"summary":"整体结论","stack":{"languages":["..."],"project_type":"..."},'
    '"checked_acceptance":[{"acceptance_id":"ACC-01",'
    '"status":"covered|missing|mismatch","evidence":"..."}],'
    '"findings":[{"severity":"blocking|advisory","rule":"检查规则编号",'
    '"requirement_refs":["R-01"],"acceptance_refs":["ACC-01"],"file":"相对路径","line":1,'
    '"evidence":"具体依据","suggestion":"修改建议"}]}。'
    "只要有 severity=blocking 的 finding 或任何 ACC 不是 covered，verdict 必须是 issues_found，"
    "不能是 passed；信息不足无法判断时使用 manual_required。"
    "已知契约语义：tests/t_acc_cases.json 的 source_hash 绑定的是 spec.acceptance 集合哈希，"
    "不等于 spec.json 正文 hash，二者不同是正常的，不要判为证据不一致；"
    "snapshot_ref/review_ref 为占位 hash 只说明历史来源未经上游验证，不要要求改成规格正文 hash；"
    "升版规格（spec.version > 1）新增的需求与模块优先于旧版残留的 non_goals 或历史决策中的排除性描述，"
    "严禁将已正式纳入本版 spec.requirements/spec.modules 的新增功能判为 SCOPE-01 越界；"
    "scaffold 条目 contract_source=legacy_compat_pending 或参数/返回类型为 pending 表示历史规格缺类型、"
    "应以补全契约的方式处理，不要要求实现迁就任意推断类型。"
)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > 512 * 1024 or b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("utf-8", "replace")


def _is_product_file(relative: Path, path: Path) -> bool:
    if any(part in SKIP_DIRS for part in relative.parts):
        return False
    if delivery_excluded(relative):
        return False
    name = path.name.lower()
    if name.startswith(".env") or name == ".llm_config.json" or path.is_symlink():
        return False
    if name.endswith((".pyc", ".pyo", ".tmp", ".png", ".jpg", ".jpeg", ".gif",
                      ".zip", ".pdf", ".exe", ".dll", ".so", ".dylib", ".jar", ".class")):
        return False
    return True


def _numbered(text: str, limit: int) -> tuple[str, bool]:
    lines = text.splitlines()
    clipped = len(text) > limit
    if clipped:
        rows = []
        budget = limit
        for index, line in enumerate(lines, 1):
            row = f"{index:4d}| {line}"
            if budget <= 0:
                break
            rows.append(row[:budget])
            budget -= len(row) + 1
        text = "\n".join(rows)
        return text, True
    return "\n".join(f"{index:4d}| {line}" for index, line in enumerate(lines, 1)), False


# 已在 context.spec / context.project.manifest / context.project.modules / t_acc 中结构化提供的
# 平台元数据或自动生成清单文件，仅登记路径与字节数，不重复内联正文以防上下文膨胀。
_REDUNDANT_METADATA_FILES = {
    "spec.json", "manifest.json", "app_manifest.json",
    "scaffold_contract.json", "tests/t_acc_cases.json",
}


def _is_redundant_metadata_file(relative: Path) -> bool:
    posix = relative.as_posix()
    if posix in _REDUNDANT_METADATA_FILES:
        return True
    return bool(re.fullmatch(r"spec\.v\d+\.json", posix))


def _path_priority(relative: Path) -> tuple[int, str]:
    """核心入口与业务源码优先于前端与测试，避免大工程测试代码挤占源码配额。"""
    posix = relative.as_posix()
    if posix in {"app.py", "main.py", "web_backend.py", "README.md"}:
        return (0, posix)
    if posix.startswith("src/"):
        return (1, posix)
    if posix.startswith("web/"):
        return (2, posix)
    if posix.startswith("tests/"):
        return (4, posix)
    return (3, posix)


def project_files(root) -> tuple[list[dict], dict]:
    root = Path(root).resolve()
    entries: list[dict] = []
    languages: dict[str, int] = {}
    total_chars = 0
    candidates = [
        path for path in root.rglob("*")
        if path.is_file() and _is_product_file(path.relative_to(root), path)
    ]
    candidates.sort(key=lambda p: _path_priority(p.relative_to(root)))
    text_candidate_count = sum(
        1 for p in candidates
        if not _is_redundant_metadata_file(p.relative_to(root))
        and (p.suffix.lower() in TEXT_SUFFIXES or p.name in {"Dockerfile", "Makefile", "README"})
    )
    per_file_limit = (
        min(MAX_SMALL_PROJECT_FILE_CHARS,
            max(MAX_SHARD_FILE_CHARS, MAX_TOTAL_FILE_CHARS // max(1, text_candidate_count)))
        if text_candidate_count <= 6 else MAX_SHARD_FILE_CHARS
    )
    for path in candidates:
        relative = path.relative_to(root)
        suffix = path.suffix.lower()
        language = LANGUAGE_BY_SUFFIX.get(suffix)
        if language:
            languages[language] = languages.get(language, 0) + 1
        try:
            raw = path.stat().st_size
        except OSError:
            continue
        if len(entries) < MAX_FILES:
            entries.append({"path": relative.as_posix(), "bytes": raw,
                            "language": language or "other", "content": None,
                            "truncated": False})
        if _is_redundant_metadata_file(relative):
            continue
        if suffix in TEXT_SUFFIXES or path.name in {"Dockerfile", "Makefile", "README"}:
            text = _read_text(path)
            if text is not None and total_chars < MAX_TOTAL_FILE_CHARS and entries:
                allowance = min(per_file_limit, MAX_TOTAL_FILE_CHARS - total_chars)
                numbered, clipped = _numbered(text, allowance)
                entries[-1]["content"] = numbered
                entries[-1]["truncated"] = clipped
                total_chars += len(numbered)
    summary = {"languages": sorted(languages, key=lambda k: (-languages[k], k)),
               "counts": languages,
               "file_count": len(entries),
               "content_chars": total_chars,
               "truncated": len(entries) >= MAX_FILES or total_chars >= MAX_TOTAL_FILE_CHARS}
    return entries, summary


def _known_ids(spec: dict) -> tuple[set[str], set[str]]:
    acceptance = {str(row.get("id")) for row in spec.get("acceptance") or []
                  if isinstance(row, dict) and row.get("id")}
    requirements: set[str] = set()
    for row in spec.get("decisions") or []:
        if isinstance(row, dict):
            requirements.update(str(item) for item in row.get("requirement_ids") or [])
    for row in spec.get("mapping") or []:
        if isinstance(row, dict) and row.get("requirement_id"):
            requirements.add(str(row["requirement_id"]))
    for module in spec.get("modules") or []:
        if isinstance(module, dict):
            requirements.update(str(item) for item in module.get("requirement_ids") or [])
    for row in spec.get("acceptance") or []:
        if isinstance(row, dict) and row.get("requirement_id"):
            requirements.add(str(row["requirement_id"]))
    for row in spec.get("requirements") or []:
        if isinstance(row, dict) and row.get("id"):
            requirements.add(str(row["id"]))
    return requirements, acceptance


def _clip_str(value, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _spec_summary(spec: dict) -> dict:
    """面向最终语义评审的紧凑规格摘要：保留全部 ID 与核心语义，防止超大 spec 挤爆上下文。"""
    out: dict = {}
    for key in ("spec_id", "version", "hash", "status", "app_type", "architecture",
                "delivery_contract", "constraints", "non_goals", "open_items",
                "product", "escalation"):
        if key in spec and spec.get(key) is not None:
            out[key] = spec.get(key)
    reqs = spec.get("requirements")
    if isinstance(reqs, list):
        out["requirements"] = [
            {k: _clip_str(r.get(k), 160) for k in ("id", "title", "name", "summary", "text", "priority")
             if r.get(k)}
            if isinstance(r, dict) else r
            for r in reqs
        ]
    decs = spec.get("decisions")
    if isinstance(decs, list):
        out["decisions"] = [
            {
                **({k: d.get(k) for k in ("id", "requirement_ids", "scope") if d.get(k)}),
                **({"choice": _clip_str(d.get("choice"), 160)} if d.get("choice") else {}),
            }
            if isinstance(d, dict) else d
            for d in decs
        ]
    mods = spec.get("modules")
    if isinstance(mods, list):
        out["modules"] = [
            {
                **({k: m.get(k) for k in ("id", "name", "requirement_ids", "file_path") if m.get(k)}),
                **({"responsibility": _clip_str(m.get("responsibility") or m.get("summary"), 160)}
                   if (m.get("responsibility") or m.get("summary")) else {}),
                **({"interfaces": [
                    (i.get("name") or _clip_str(i, 80)) if isinstance(i, dict) else _clip_str(i, 80)
                    for i in (m.get("interfaces") or [])[:12]
                ]} if m.get("interfaces") else {}),
            }
            if isinstance(m, dict) else m
            for m in mods
        ]
    if isinstance(spec.get("mapping"), list):
        out["mapping"] = spec["mapping"]
    acc = spec.get("acceptance")
    if isinstance(acc, list):
        out["acceptance"] = [
            {
                **({k: a.get(k) for k in ("id", "requirement_id", "module_ids") if a.get(k)}),
                **({"criterion": _clip_str(a.get("criterion"), 160)} if a.get("criterion") else {}),
                **({"input": _clip_str(a.get("input"), 100)} if a.get("input") else {}),
                **({"expected": _clip_str(a.get("expected"), 120)} if a.get("expected") else {}),
            }
            if isinstance(a, dict) else a
            for a in acc
        ]
    return out


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _manifest_summary(root: Path) -> dict:
    for name in ("app_manifest.json", "manifest.json"):
        data = _read_json(root / name)
        if data:
            return {key: data.get(key) for key in (
                "app_name", "app_type", "summary", "dependencies", "entrypoint",
                "health_check", "usage_examples", "user_journeys",
                "delivery_contract", "required_artifacts") if key in data}
    return {}


def _existing_reviews(root: Path) -> list[dict]:
    rows = []
    folder = root / "reviews"
    if not folder.is_dir():
        return rows
    for path in sorted(folder.glob("*.json")):
        if path.name == "final-review.json":
            continue
        data = _read_json(path)
        if data:
            rows.append({"file": path.relative_to(root).as_posix(),
                         "status": data.get("status"),
                         "counts": data.get("counts"),
                         "issues": (data.get("issues") or [])[:20]})
    return rows[:20]


def _tacc_report_summary(t_acc: dict) -> dict:
    """从 acceptance_report.json 提取紧凑的确定性验收摘要（不读取巨大明细）。"""
    summary = {key: t_acc.get(key)
               for key in ("status", "exit_code", "category", "attempt",
                           "detail", "failures") if key in t_acc}
    report_path = t_acc.get("report_path")
    if isinstance(report_path, str) and report_path.strip():
        report = _read_json(Path(report_path))
        if report:
            cov = report.get("coverage") if isinstance(report.get("coverage"), dict) else {}
            if cov:
                summary["coverage"] = {
                    k: cov.get(k)
                    for k in ("covered_acceptance_ids", "missing_acceptance_ids",
                              "executed_cases", "required_cases")
                    if k in cov
                }
            checks = [
                {"id": row.get("id"), "status": row.get("status"),
                 "message": str(row.get("message") or "")[:120]}
                for row in (report.get("checks") or []) if isinstance(row, dict)
            ]
            if checks:
                summary["checks"] = checks[:12]
    return summary


def _quality_summary(checks):
    from web_quality_probes import redact_data
    quality = (checks.get("web_quality") or (checks.get("t_acc") or {}).get("web_quality")
               or (checks.get("agentic") or {}).get("web_quality") or {})
    clean = redact_data(quality)
    text = json.dumps(clean, ensure_ascii=False)
    if len(text) <= 3000:
        return clean
    return {"status": clean.get("status"), "detail": text[:2500], "truncated": True}


def build_context(root, spec: dict, *, plan: dict | None = None,
                  scaffold: dict | None = None, tasks=None,
                  delivery_checks: dict | None = None) -> dict:
    root = Path(root).resolve()
    files, stack = project_files(root)
    manifest = _manifest_summary(root)
    project_type = (manifest.get("app_type") or (spec or {}).get("app_type")
                    or (scaffold or {}).get("app_type")
                    or (scaffold or {}).get("product_type") or "unknown")
    if scaffold is None:
        scaffold = _read_json(root / "scaffold_contract.json") or {}
    task_rows = []
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        task_rows.append({
            "task_id": task.get("task_id"), "name": task.get("name"),
            "kind": task.get("kind"), "status": task.get("status"),
            "acceptance": task.get("acceptance"),
            "evidence": [{key: row.get(key) for key in
                          ("artifact_id", "command", "exit_code", "check_kind")}
                         for row in (task.get("evidence") or []) if isinstance(row, dict)],
        })
    t_acc = (delivery_checks or {}).get("t_acc") or {}
    t_acc_summary = _tacc_report_summary(t_acc)
    manifest_scaffold = {key: scaffold.get(key) for key in
                         ("modules", "assembly", "testing", "shared_exceptions") if key in scaffold}
    compact_modules = [
        {k: m.get(k) for k in ("module_id", "file_path", "test_file", "language",
                               "requirement_ids", "exports", "responsibility") if m.get(k)}
        if isinstance(m, dict) else m
        for m in (manifest_scaffold.get("modules") or [])
    ]
    compact_tasks = [
        {k: row.get(k) for k in ("task_id", "name", "kind", "status") if row.get(k)}
        for row in task_rows
    ]
    # 关键证据与精简规格置前，庞大源码置后，防止 CLI 尾部截断挤掉 T-ACC 证据与验收列表。
    return {
        "review_version": REVIEW_VERSION,
        "deterministic_evidence": {
            "web_quality": _quality_summary(delivery_checks or {}),
            "t_acc": t_acc_summary,
            "accepted_task_count": sum(1 for row in task_rows if row.get("status") == "done"),
            "reviews": _existing_reviews(root),
            "checks": {key: {k: value.get(k) for k in ("status", "issues")}
                       for key, value in (delivery_checks or {}).items()
                       if isinstance(value, dict) and key != "final_review"},
        },
        "delivery_contract": ((spec or {}).get("delivery_contract")
                              if isinstance((spec or {}).get("delivery_contract"), dict)
                              else (manifest.get("delivery_contract")
                                    if isinstance(manifest.get("delivery_contract"), dict) else {})),
        "spec": _spec_summary(spec or {}),
        "plan": {"plan_id": (plan or {}).get("plan_id"),
                 "version": (plan or {}).get("version"),
                 "tasks": compact_tasks},
        "project": {
            "name": root.name,
            "project_type": project_type,
            "stack": stack,
            "manifest": manifest,
            "modules": compact_modules,
            "assembly": manifest_scaffold.get("assembly") or {},
            "testing": manifest_scaffold.get("testing") or {},
            "files": files,
        },
    }


def build_prompt(context: dict) -> tuple[str, str]:
    return SYSTEM_PROMPT, json.dumps(context, ensure_ascii=False, sort_keys=False)


def _check_file_line(root: Path, relative: str, line, line_cache: dict) -> str | None:
    raw = str(relative or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ".." in raw.split("/") or re.match(r"^[A-Za-z]:", raw):
        return f"文件路径不安全：{relative!r}"
    path = root / raw
    if not path.is_file():
        return f"引用了不存在的文件：{raw}"
    if type(line) is not int or line < 1:
        return f"finding 行号必须是正整数：{line!r}"
    if raw not in line_cache:
        text = _read_text(path) or ""
        line_cache[raw] = max(1, len(text.splitlines()))
    if line > line_cache[raw]:
        return f"行号超出文件范围：{raw}:{line}（共 {line_cache[raw]} 行）"
    return None


def validate(raw, *, root, spec: dict,
             allowed_requirements: set[str] | None = None,
             allowed_acceptance: set[str] | None = None) -> tuple[dict | None, list[str]]:
    errors: list[str] = []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            return None, [f"评审输出不是合法 JSON：{exc}"]
    if not isinstance(raw, dict):
        return None, ["评审输出必须是 JSON 对象"]
    verdict = raw.get("verdict")
    if verdict not in {"passed", "issues_found", "manual_required"}:
        errors.append("verdict 必须是 passed / issues_found / manual_required")
    known_requirements, known_acceptance = _known_ids(spec or {})
    valid_req_refs = known_requirements | (allowed_requirements or set())
    valid_acc_refs = known_acceptance | (allowed_acceptance or set())
    checked = raw.get("checked_acceptance")
    checked_rows = []
    if not isinstance(checked, list):
        errors.append("checked_acceptance 必须是数组")
        checked = []
    seen_acceptance = set()
    for index, row in enumerate(checked):
        if not isinstance(row, dict):
            errors.append(f"checked_acceptance[{index}] 必须是对象")
            continue
        identifier = str(row.get("acceptance_id") or "")
        status = row.get("status")
        if identifier not in known_acceptance:
            errors.append(f"checked_acceptance 引用了规格外验收项：{identifier!r}")
        if identifier in seen_acceptance:
            errors.append(f"checked_acceptance 重复验收项：{identifier}")
        seen_acceptance.add(identifier)
        if status not in {"covered", "missing", "mismatch"}:
            errors.append(f"checked_acceptance[{identifier}] 状态非法：{status!r}")
        evidence = row.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            errors.append(f"checked_acceptance[{identifier}] 缺少 evidence")
        checked_rows.append({"acceptance_id": identifier, "status": status,
                             "evidence": str(evidence or "")})
    missing_checked = sorted(known_acceptance - seen_acceptance)
    if missing_checked:
        errors.append("checked_acceptance 未覆盖验收项：" + "、".join(missing_checked))
    findings_raw = raw.get("findings")
    findings = []
    line_cache: dict[str, int] = {}
    if not isinstance(findings_raw, list):
        errors.append("findings 必须是数组")
        findings_raw = []
    for index, row in enumerate(findings_raw):
        if not isinstance(row, dict):
            errors.append(f"findings[{index}] 必须是对象")
            continue
        severity = row.get("severity")
        if severity not in {"blocking", "advisory"}:
            errors.append(f"findings[{index}] severity 非法：{severity!r}")
        rule = str(row.get("rule") or "").strip()
        if not rule:
            errors.append(f"findings[{index}] 缺少 rule")
        evidence = str(row.get("evidence") or "").strip()
        if not evidence:
            errors.append(f"findings[{index}] 缺少 evidence")
        file_value = row.get("file")
        if not isinstance(file_value, str) or not file_value.strip():
            errors.append(f"findings[{index}] 缺少 file")
        else:
            problem = _check_file_line(Path(root), file_value, row.get("line"), line_cache)
            if problem:
                errors.append(f"findings[{index}] {problem}")
        req_refs = row.get("requirement_refs", [])
        acc_refs = row.get("acceptance_refs", [])
        if not isinstance(req_refs, list) or not all(isinstance(x, str) for x in req_refs):
            errors.append(f"findings[{index}] requirement_refs 必须是字符串数组")
            req_refs = []
        if not isinstance(acc_refs, list) or not all(isinstance(x, str) for x in acc_refs):
            errors.append(f"findings[{index}] acceptance_refs 必须是字符串数组")
            acc_refs = []
        unknown_req = sorted(set(req_refs) - valid_req_refs)
        unknown_acc = sorted(set(acc_refs) - valid_acc_refs)
        if unknown_req:
            errors.append(f"findings[{index}] 引用了规格外需求：{', '.join(unknown_req)}")
        if unknown_acc:
            errors.append(f"findings[{index}] 引用了规格外验收项：{', '.join(unknown_acc)}")
        findings.append({
            "severity": severity, "rule": rule, "file": str(file_value or ""),
            "line": row.get("line"), "evidence": evidence,
            "requirement_refs": req_refs, "acceptance_refs": acc_refs,
            "suggestion": str(row.get("suggestion") or ""),
        })
    blocking = [row for row in findings if row.get("severity") == "blocking"]
    uncovered = [row["acceptance_id"] for row in checked_rows if row.get("status") != "covered"]
    if verdict == "passed" and (blocking or uncovered):
        errors.append("存在 blocking finding 或未覆盖 ACC 时 verdict 不能是 passed")
    if verdict == "issues_found" and not blocking and not uncovered:
        errors.append("verdict 为 issues_found 时至少要有一条 blocking finding 或未通过 ACC")
    if errors:
        return None, errors
    normalized = {
        "schema_version": "1.0",
        "review_version": REVIEW_VERSION,
        "reviewer": raw.get("reviewer") if isinstance(raw.get("reviewer"), dict) else {},
        "verdict": verdict,
        "status": ("manual_required" if verdict == "manual_required"
                   else "issues_found" if blocking or uncovered else "passed"),
        "summary": str(raw.get("summary") or ""),
        "stack": raw.get("stack") if isinstance(raw.get("stack"), dict) else {},
        "checked_acceptance": checked_rows,
        "findings": findings,
        "counts": {"blocking": len(blocking), "advisory": len(findings) - len(blocking),
                   "total": len(findings)},
        "created_at": _now(),
    }
    return normalized, []


def report_markdown(report: dict) -> str:
    lines = [
        "# 最终语义评审",
        "",
        f"- 状态：{report.get('status')}",
        f"- 评审版本：{report.get('review_version')}",
        f"- 评审器：{json.dumps(report.get('reviewer') or {}, ensure_ascii=False)}",
        f"- 摘要：{report.get('summary') or '（无）'}",
        f"- 问题统计：{json.dumps(report.get('counts') or {}, ensure_ascii=False)}",
        "",
        "## ACC 覆盖",
        "",
    ]
    for row in report.get("checked_acceptance") or []:
        lines.append(f"- {row.get('acceptance_id')}: {row.get('status')} — {row.get('evidence')}")
    lines.extend(["", "## Findings", ""])
    if not report.get("findings"):
        lines.append("（无）")
    for row in report.get("findings") or []:
        lines.append(
            f"- [{row.get('severity')}] {row.get('rule')} "
            f"{row.get('file')}:{row.get('line')} — {row.get('evidence')}"
            + (f"（建议：{row.get('suggestion')}）" if row.get("suggestion") else ""))
    return "\n".join(lines) + "\n"


def write_report(root, report: dict) -> tuple[str, str, str]:
    folder = Path(root) / "reviews"
    folder.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    json_path = folder / "final-review.json"
    md_path = folder / "final-review.md"
    json_path.write_text(payload, encoding="utf-8", newline="\n")
    md_path.write_text(report_markdown(report), encoding="utf-8", newline="\n")
    return (json_path.relative_to(root).as_posix(), md_path.relative_to(root).as_posix(),
            hashlib.sha256(payload.encode("utf-8")).hexdigest())


_CONTEXT_LIMIT_HINTS = (
    "context length",
    "context_length",
    "maximum context",
    "prompt is longer than",
    "too many tokens",
    "token limit",
    "prompt too long",
    "input is too long",
    "finish_reason=length",
)


def _is_context_length_error(exc: BaseException) -> bool:
    text = str(exc or "").lower()
    return any(hint in text for hint in _CONTEXT_LIMIT_HINTS)


def _file_priority(entry: dict) -> tuple[int, str]:
    path = str(entry.get("path") or "").lower()
    if path.startswith("src/") or path in {"main.py", "app.py", "server.py", "index.html"}:
        return (0, path)
    if path.endswith((".py", ".js", ".ts", ".html", ".css")) and not path.startswith("tests/"):
        return (1, path)
    if path.startswith("tests/"):
        return (2, path)
    if path == "readme.md":
        return (3, path)
    return (4, path)


def _summarize_test_file(numbered_text: str) -> dict | None:
    """提取被压缩省略的 Python 测试文件的真实测试方法名与断言数，不编造内容。"""
    raw = "\n".join(re.sub(r"^\s*\d+\|\s?", "", line) for line in numbered_text.splitlines())
    try:
        tree = ast.parse(raw)
    except SyntaxError:
        return None
    methods: list[str] = []
    assert_count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            methods.append(node.name)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert"):
            assert_count += 1
        elif isinstance(node, ast.Assert):
            assert_count += 1
    if not methods:
        return None
    return {"methods": methods[:20], "assert_count": assert_count}


def _compact_context(context: dict, *, file_char_budget: int, per_file_cap: int) -> dict:
    """在模型触发上下文长度超限时压缩冗余字段，优先保留源码、入口、规格验收与确定性证据。"""
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    raw_files = [item for item in (project.get("files") or []) if isinstance(item, dict)]
    ordered = sorted(raw_files, key=_file_priority)
    remaining = max(500, int(file_char_budget))
    compact_files: list[dict] = []
    other_files: list[str] = []
    test_summaries: list[dict] = []
    for entry in ordered:
        content = entry.get("content")
        path = str(entry.get("path") or "")
        priority = _file_priority(entry)[0]
        if isinstance(content, str) and content and remaining > 0:
            cap = min(per_file_cap, remaining)
            # 核心源码与入口优先完整保留；测试/文档若剩余额度不足以展示有效内容则放回摘要，避免截断在文件头引发误报。
            if priority >= 2 and len(content) > cap and cap < 600:
                if path.lower().endswith(".py") and path.lower().startswith("tests/"):
                    summary = _summarize_test_file(content)
                    if summary:
                        test_summaries.append({"path": path, **summary})
                if path:
                    other_files.append(path)
                continue
            text = content[:cap] if len(content) > cap else content
            compact_files.append({
                "path": path,
                "content": text,
                "truncated": bool(entry.get("truncated") or len(content) > cap),
            })
            remaining -= len(text)
        else:
            if isinstance(content, str) and content and path.lower().endswith(".py") and path.lower().startswith("tests/"):
                summary = _summarize_test_file(content)
                if summary:
                    test_summaries.append({"path": path, **summary})
            if path:
                other_files.append(path)
    spec = context.get("spec") if isinstance(context.get("spec"), dict) else {}
    compact_spec = {
        key: spec.get(key)
        for key in ("spec_id", "version", "app_type", "architecture", "mapping", "acceptance", "non_goals")
        if key in spec and spec.get(key) is not None
    }
    if isinstance(spec.get("modules"), list):
        compact_spec["modules"] = [
            {k: m.get(k) for k in ("id", "name", "deliverable", "interfaces", "requirement_ids") if k in m}
            for m in spec["modules"] if isinstance(m, dict)
        ]
    manifest = project.get("manifest") if isinstance(project.get("manifest"), dict) else {}
    compact_manifest = {
        key: manifest.get(key)
        for key in ("app_name", "app_type", "entrypoint")
        if key in manifest
    }
    evidence = context.get("deterministic_evidence") if isinstance(context.get("deterministic_evidence"), dict) else {}
    t_acc = evidence.get("t_acc") if isinstance(evidence.get("t_acc"), dict) else {}
    checks = evidence.get("checks") if isinstance(evidence.get("checks"), dict) else {}
    plan = context.get("plan") if isinstance(context.get("plan"), dict) else {}
    test_tasks = []
    for row in plan.get("tasks") or []:
        if not isinstance(row, dict) or row.get("kind") != "test":
            continue
        ev_list = [e for e in (row.get("evidence") or []) if isinstance(e, dict)]
        last_ev = ev_list[-1] if ev_list else {}
        test_tasks.append({
            "task_id": row.get("task_id"),
            "status": row.get("status"),
            "acceptance": row.get("acceptance"),
            "exit_code": last_ev.get("exit_code"),
        })
    return {
        "review_version": context.get("review_version", REVIEW_VERSION),
        "compact_mode": True,
        "compact_note": (
            "当前为受限上下文压缩视图：已优先内联核心源码与入口文件；"
            "未内联的测试文件已在 test_summaries 中列出真实测试方法名与断言数，"
            "且 deterministic_evidence.test_tasks 与 t_acc 记录了真实单测与验收执行结果，"
            "请结合核心源码与上述真实证据判断各 ACC 是否 covered，不要仅因测试正文未完整内联就判 missing。"
        ),
        "project": {
            "name": project.get("name"),
            "project_type": project.get("project_type"),
            "manifest": compact_manifest,
            "files": compact_files,
            "test_summaries": test_summaries,
            "other_files": other_files,
        },
        "spec": compact_spec,
        "deterministic_evidence": {
            "web_quality": evidence.get("web_quality", {}),
            "t_acc": {k: t_acc.get(k) for k in ("status", "exit_code", "detail", "coverage", "checks") if k in t_acc},
            "checks": {k: v.get("status") for k, v in checks.items() if isinstance(v, dict)},
            "test_tasks": test_tasks,
            "accepted_task_count": evidence.get("accepted_task_count", 0),
        },
    }


def _trim_text(value, limit: int = 400) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _slim_spec_for_shard(spec: dict, *, acceptance_ids: set[str] | None = None,
                         module_ids: set[str] | None = None) -> dict:
    """面向大规格/分片评审的精简规格视图：绝不截断分片内任何 ACC 与核心契约字段。"""
    acc_rows = [row for row in (spec.get("acceptance") or []) if isinstance(row, dict)]
    if acceptance_ids is not None:
        selected_acc = [row for row in acc_rows if str(row.get("id") or "") in acceptance_ids]
    else:
        selected_acc = acc_rows
    slim_acc = []
    req_ids_needed: set[str] = set()
    for row in selected_acc:
        entry = {
            k: row.get(k)
            for k in ("id", "requirement_id", "requirement_ids", "module_ids",
                      "criterion", "input", "expected", "verify", "errors")
            if k in row and row.get(k) not in (None, "", [])
        }
        if row.get("requirement_id"):
            req_ids_needed.add(str(row["requirement_id"]))
        for rid in row.get("requirement_ids") or []:
            if rid:
                req_ids_needed.add(str(rid))
        slim_acc.append(entry)

    mod_rows = [row for row in (spec.get("modules") or []) if isinstance(row, dict)]
    if module_ids is not None:
        selected_mods = [row for row in mod_rows if str(row.get("id") or "") in module_ids]
    else:
        selected_mods = mod_rows
    slim_mods = []
    for mod in selected_mods:
        for rid in mod.get("requirement_ids") or []:
            if rid:
                req_ids_needed.add(str(rid))
        slim_mods.append({
            k: mod.get(k)
            for k in ("id", "name", "responsibility", "deliverable", "write_paths",
                      "interfaces", "requirement_ids", "acceptance_ids", "depends_on")
            if k in mod and mod.get(k) not in (None, "", [])
        })

    req_rows = [row for row in (spec.get("requirements") or []) if isinstance(row, dict)]
    slim_reqs = []
    for req in req_rows:
        rid = str(req.get("id") or "")
        if req_ids_needed and rid and rid not in req_ids_needed:
            continue
        item = {"id": rid}
        for key in ("title", "name", "summary", "text", "description"):
            if req.get(key):
                item[key] = _trim_text(req[key], 360)
        slim_reqs.append(item)

    dec_rows = [row for row in (spec.get("decisions") or []) if isinstance(row, dict)]
    slim_decs = [
        {k: _trim_text(row.get(k), 240) if k in ("choice", "reason") else row.get(k)
         for k in ("id", "scope", "choice", "requirement_ids")
         if k in row and row.get(k) not in (None, "", [])}
        for row in dec_rows[:40]
    ]

    result = {
        "spec_id": spec.get("spec_id"),
        "version": spec.get("version"),
        "app_type": spec.get("app_type"),
        "architecture": _trim_text(spec.get("architecture"), 800),
        "delivery_contract": spec.get("delivery_contract") if isinstance(spec.get("delivery_contract"), dict) else {},
        "requirements": slim_reqs,
        "decisions": slim_decs,
        "modules": slim_mods,
        "acceptance": slim_acc,
        "non_goals": spec.get("non_goals") or [],
        "constraints": spec.get("constraints") or [],
    }
    return {k: v for k, v in result.items() if v not in (None, "", [], {})}


def _load_full_file_map(root: Path) -> dict[str, dict]:
    """按文件独立读取全部工程文本文件（不受 140KB 总量截断），供分片评审按需加载。"""
    file_map: dict[str, dict] = {}
    all_paths = [
        path for path in sorted(root.rglob("*"))
        if path.is_file() and _is_product_file(path.relative_to(root), path)
    ]
    text_candidate_count = sum(
        1 for p in all_paths
        if not _is_redundant_metadata_file(p.relative_to(root))
        and (p.suffix.lower() in TEXT_SUFFIXES or p.name in {"Dockerfile", "Makefile", "README"})
    )
    per_file_limit = (
        min(MAX_SMALL_PROJECT_FILE_CHARS,
            max(MAX_SHARD_FILE_CHARS, MAX_TOTAL_FILE_CHARS // max(1, text_candidate_count)))
        if text_candidate_count <= 6 else MAX_SHARD_FILE_CHARS
    )
    for path in all_paths:
        relative = path.relative_to(root)
        posix = relative.as_posix()
        suffix = path.suffix.lower()
        language = LANGUAGE_BY_SUFFIX.get(suffix) or "other"
        try:
            raw_bytes = path.stat().st_size
        except OSError:
            continue
        entry = {"path": posix, "bytes": raw_bytes, "language": language, "content": None, "truncated": False}
        if not _is_redundant_metadata_file(relative) and (
            suffix in TEXT_SUFFIXES or path.name in {"Dockerfile", "Makefile", "README"}
        ):
            text = _read_text(path)
            if text is not None:
                numbered, clipped = _numbered(text, per_file_limit)
                entry["content"] = numbered
                entry["truncated"] = clipped
        file_map[posix] = entry
    return file_map


def _module_acceptance_map(spec: dict, scaffold_modules: list[dict]) -> tuple[dict[str, set[str]], set[str]]:
    """建立 spec 模块 ID -> 关联 ACC 集合的映射，并返回未明确归属模块的全局 ACC 集合。"""
    acc_rows = [row for row in (spec.get("acceptance") or []) if isinstance(row, dict) and row.get("id")]
    spec_modules = [row for row in (spec.get("modules") or []) if isinstance(row, dict) and row.get("id")]
    mod_ids = [str(m["id"]) for m in spec_modules]
    req_to_mods: dict[str, list[str]] = {}
    for row in spec.get("mapping") or []:
        if isinstance(row, dict) and row.get("requirement_id"):
            req_to_mods.setdefault(str(row["requirement_id"]), []).extend(
                str(mid) for mid in (row.get("module_ids") or []) if mid
            )
    for mod in spec_modules:
        mid = str(mod["id"])
        for rid in mod.get("requirement_ids") or []:
            if rid and mid not in req_to_mods.setdefault(str(rid), []):
                req_to_mods[str(rid)].append(mid)

    mod_to_accs: dict[str, set[str]] = {mid: set() for mid in mod_ids}
    # 1. 模块显式声明的 acceptance_ids / acceptance_items
    for mod in spec_modules:
        mid = str(mod["id"])
        for aid in mod.get("acceptance_ids") or []:
            if aid:
                mod_to_accs[mid].add(str(aid))
        for item in mod.get("acceptance_items") or []:
            for aid in re.findall(r"\bACC-[A-Za-z0-9_-]+", str(item)):
                mod_to_accs[mid].add(aid)
    for smod in scaffold_modules:
        mid = str(smod.get("module_id") or "").removeprefix("MOD-")
        if mid in mod_to_accs:
            for aid in smod.get("acceptance_ids") or []:
                if aid:
                    mod_to_accs[mid].add(str(aid))

    # 2. acceptance 行显式声明 module_ids 或按 requirement_id 映射
    assigned: set[str] = set()
    for mid, aids in mod_to_accs.items():
        assigned.update(aids)
    unassigned: set[str] = set()
    for acc in acc_rows:
        aid = str(acc["id"])
        explicit_mods = [str(m).removeprefix("MOD-") for m in (acc.get("module_ids") or []) if m]
        matched = [m for m in explicit_mods if m in mod_to_accs]
        if matched:
            for m in matched:
                mod_to_accs[m].add(aid)
            assigned.add(aid)
            continue
        if aid in assigned:
            continue
        rids = [str(r) for r in (acc.get("requirement_ids") or ([acc["requirement_id"]] if acc.get("requirement_id") else [])) if r]
        req_mods = []
        for rid in rids:
            for m in req_to_mods.get(rid, []):
                if m in mod_to_accs and m not in req_mods:
                    req_mods.append(m)
        if req_mods:
            # 归属第一个主模块即可覆盖；多模块共享需求的 ACC 优先绑定主责模块，避免重复分片膨胀。
            mod_to_accs[req_mods[0]].add(aid)
            assigned.add(aid)
        else:
            unassigned.add(aid)
    # 过滤掉 spec.acceptance 中不存在的 ACC ID
    all_acc_ids = {str(acc["id"]) for acc in acc_rows}
    for mid in list(mod_to_accs):
        mod_to_accs[mid] &= all_acc_ids
    # 保证所有 ACC 都被分配
    still_missing = all_acc_ids - set().union(*mod_to_accs.values(), unassigned)
    unassigned |= still_missing
    return mod_to_accs, unassigned


def _build_review_shards(root: Path, context: dict, spec: dict,
                         *, char_budget: int = SHARD_FILE_CHAR_BUDGET) -> list[dict]:
    """按模块与验收项把大工程切分为多个上下文均衡、无截断的评审分片。"""
    project = context.get("project") if isinstance(context.get("project"), dict) else {}
    scaffold_modules = [m for m in (project.get("modules") or []) if isinstance(m, dict)]
    file_map = _load_full_file_map(root)
    entry_file = str((project.get("assembly") or {}).get("entry_file") or "")
    if not entry_file:
        entry_file = str(((project.get("manifest") or {}).get("entrypoint") or {}).get("path") or "")
    entry_file = entry_file.replace("\\", "/").lstrip("./")

    # 识别基础共享模块（如 M-01 数据层），在依赖它的分片里一并提供参考，避免误判缺表结构
    scaffold_by_spec_id = {
        str(m.get("module_id") or "").removeprefix("MOD-"): m for m in scaffold_modules
    }
    mod_to_accs, unassigned_accs = _module_acceptance_map(spec, scaffold_modules)
    spec_modules = [m for m in (spec.get("modules") or []) if isinstance(m, dict) and m.get("id")]

    def _files_for_module(spec_mod: dict) -> list[str]:
        mid = str(spec_mod["id"])
        paths: list[str] = []
        smod = scaffold_by_spec_id.get(mid) or {}
        for p in (smod.get("file_path"), smod.get("test_file"), spec_mod.get("deliverable"),
                  *(spec_mod.get("write_paths") or [])):
            if isinstance(p, str) and p.strip():
                norm = p.strip().replace("\\", "/").lstrip("./")
                if norm in file_map and norm not in paths:
                    paths.append(norm)
        return paths

    # 按顺序打包模块，控制每个分片的源码/测试字符量在 char_budget 内
    shards: list[dict] = []
    cur_mods: list[str] = []
    cur_accs: set[str] = set()
    cur_files: list[str] = []
    cur_chars = 0
    covered_accs: set[str] = set()

    def _flush_shard(label: str, mods: list[str], accs: set[str], files: list[str]) -> None:
        if not accs:
            return
        shards.append({
            "label": label,
            "module_ids": list(mods),
            "acceptance_ids": sorted(accs),
            "file_paths": list(dict.fromkeys(files)),
        })

    for spec_mod in spec_modules:
        mid = str(spec_mod["id"])
        m_accs = mod_to_accs.get(mid, set()) - covered_accs
        m_files = _files_for_module(spec_mod)
        m_chars = sum(len((file_map[p].get("content") or "")) for p in m_files if p in file_map)
        if cur_mods and cur_accs and (cur_chars + m_chars > char_budget or len(cur_accs | m_accs) > 10):
            _flush_shard(f"modules:{cur_mods[0]}..{cur_mods[-1]}", cur_mods, cur_accs, cur_files)
            cur_mods, cur_accs, cur_files, cur_chars = [], set(), [], 0
        cur_mods.append(mid)
        cur_accs |= m_accs
        covered_accs |= m_accs
        for p in m_files:
            if p not in cur_files:
                cur_files.append(p)
                cur_chars += len((file_map[p].get("content") or ""))
    if cur_mods and cur_accs:
        _flush_shard(f"modules:{cur_mods[0]}..{cur_mods[-1]}", cur_mods, cur_accs, cur_files)
    elif cur_files and shards:
        for p in cur_files:
            if p not in shards[-1]["file_paths"]:
                shards[-1]["file_paths"].append(p)
        for m in cur_mods:
            if m not in shards[-1]["module_ids"]:
                shards[-1]["module_ids"].append(m)

    # 未映射模块的全局/集成/前端 ACC 归入入口与前端集成片
    if unassigned_accs:
        extra_files: list[str] = []
        if entry_file and entry_file in file_map:
            extra_files.append(entry_file)
        for p in sorted(file_map):
            low = p.lower()
            if low.startswith(("web/", "static/", "templates/")) or low in {"index.html", "tests/test_integration.py"}:
                if p not in extra_files:
                    extra_files.append(p)
        _flush_shard("integration-and-entry", [], unassigned_accs, extra_files)

    # 若入口文件未出现在任何分片中，将其附到最后一个分片（或仅在有预算时附带）供接口装配核对
    if shards and entry_file and entry_file in file_map:
        if not any(entry_file in sh["file_paths"] for sh in shards):
            shards[-1]["file_paths"].append(entry_file)

    # 为每个分片附带所依赖的共享模块源码（若体积较小）与全局其他文件清单
    spec_mod_by_id = {str(m["id"]): m for m in spec_modules}
    all_paths = sorted(file_map.keys())
    built: list[dict] = []
    evidence = context.get("deterministic_evidence") if isinstance(context.get("deterministic_evidence"), dict) else {}
    manifest = project.get("manifest") if isinstance(project.get("manifest"), dict) else {}
    for idx, sh in enumerate(shards, 1):
        shard_paths = list(sh["file_paths"])
        # 补充本分片模块直接依赖的上游共享模块源码（如 M-01 数据库 schema）
        for mid in sh["module_ids"]:
            deps = [str(d).removeprefix("MOD-") for d in (spec_mod_by_id.get(mid, {}).get("depends_on") or [])]
            for dep in deps:
                dep_smod = scaffold_by_spec_id.get(dep)
                dep_path = str((dep_smod or {}).get("file_path") or "").replace("\\", "/").lstrip("./")
                if dep_path and dep_path in file_map and dep_path not in shard_paths:
                    shard_paths.append(dep_path)
        included_files = [file_map[p] for p in shard_paths if p in file_map]
        included_set = set(shard_paths)
        other_paths = [p for p in all_paths if p not in included_set]
        shard_spec = _slim_spec_for_shard(
            spec,
            acceptance_ids=set(sh["acceptance_ids"]),
            module_ids=set(sh["module_ids"]) if sh["module_ids"] else None,
        )
        shard_ctx = {
            "review_version": context.get("review_version", REVIEW_VERSION),
            "shard": {
                "index": idx,
                "total": len(shards),
                "label": sh["label"],
                "assigned_acceptance_ids": sh["acceptance_ids"],
                "note": (
                    "当前为大工程分片语义评审：请仅针对本分片 spec.acceptance 中列出的验收项输出 checked_acceptance，"
                    "并结合本分片完整源码、测试与 deterministic_evidence 给出真实 findings（勿将其他分片负责的 ACC 列入 checked_acceptance）。"
                ),
            },
            "project": {
                "name": project.get("name"),
                "project_type": project.get("project_type"),
                "stack": project.get("stack"),
                "manifest": {k: manifest.get(k) for k in ("app_name", "app_type", "entrypoint", "health_check") if k in manifest},
                "files": included_files,
                "other_files": other_paths,
            },
            "spec": shard_spec,
            "deterministic_evidence": evidence,
        }
        built.append({
            "index": idx,
            "total": len(shards),
            "label": sh["label"],
            "acceptance_ids": sh["acceptance_ids"],
            "shard_spec": shard_spec,
            "context": shard_ctx,
        })
    return built


def _should_shard_review(context: dict, spec: dict, user_prompt_len: int) -> bool:
    acc_rows = [row for row in (spec.get("acceptance") or []) if isinstance(row, dict) and row.get("id")]
    mod_rows = [row for row in (spec.get("modules") or []) if isinstance(row, dict) and row.get("id")]
    if len(acc_rows) < 4 or len(mod_rows) < 2:
        return False
    stack = ((context.get("project") or {}).get("stack") or {})
    if stack.get("truncated"):
        return True
    if user_prompt_len > SHARD_PROMPT_THRESHOLD:
        return True
    if len(mod_rows) >= 6 and user_prompt_len > SHARD_MULTI_MODULE_THRESHOLD:
        return True
    return False


def _run_single_review_pass(provider, root: Path, target_spec: dict, context: dict, *,
                            request_id: str, max_attempts: int,
                            allowed_requirements: set[str] | None = None,
                            allowed_acceptance: set[str] | None = None) -> tuple[dict | None, list[str], int, bool]:
    """执行单次（整体或分片）评审：含上下文自适应压缩与 schema 校验重试。"""
    system, user = build_prompt(context)
    known_req, known_acc = _known_ids(target_spec or {})
    hint_reqs = sorted(known_req | (allowed_requirements or set()))
    hint_accs = sorted(known_acc)
    compact_budgets = [(16000, 3200), (6500, 1800), (3400, 1400), (2200, 800)]
    compact_index = 0
    errors: list[str] = []
    attempt = 0
    total_attempts = 0
    hit_context_error = False
    max_validation_attempts = max(1, max_attempts)
    while attempt < max_validation_attempts:
        total_attempts += 1
        if errors:
            hints = [
                f"允许的 requirement_refs: {hint_reqs}",
                f"本轮 checked_acceptance 必须且仅需覆盖: {hint_accs}",
                "每条 finding 的 line 必须是 >= 1 的整数（不能为 null），file 必须存在于项目中。",
            ]
            call_user = (
                user + "\n\n上次输出校验失败，请逐条修正后重新返回完整 JSON：\n"
                + "\n".join(errors) + "\n提示：\n" + "\n".join(hints)
            )
        else:
            call_user = user
        call_req_id = (
            request_id if total_attempts == 1
            else (f"{request_id}:compact" if compact_index > 0 and not errors else f"{request_id}:retry")
        )
        try:
            raw = provider(system, call_user, request_id=call_req_id)
        except (Exception, SystemExit) as exc:
            if _is_context_length_error(exc):
                hit_context_error = True
                if compact_index < len(compact_budgets):
                    file_budget, per_file_cap = compact_budgets[compact_index]
                    compact_index += 1
                    compact_ctx = _compact_context(
                        context, file_char_budget=file_budget, per_file_cap=per_file_cap)
                    system = SYSTEM_PROMPT
                    user = json.dumps(compact_ctx, ensure_ascii=False, separators=(",", ":"))
                    continue
            errors = [f"评审模型调用失败：{type(exc).__name__}: {exc}"]
            break
        attempt += 1
        report, errors = validate(
            raw, root=root, spec=target_spec,
            allowed_requirements=allowed_requirements,
            allowed_acceptance=allowed_acceptance,
        )
        if report is not None:
            return report, [], total_attempts, hit_context_error
    return None, errors, total_attempts, hit_context_error


def _merge_shard_reports(shard_results: list[dict], spec: dict, *, provider_name: str) -> dict:
    """确定性汇总多分片评审结果：保留全部 ACC 覆盖与去重 findings，绝不掩盖任何失败分片。"""
    _, known_acc = _known_ids(spec or {})
    status_rank = {"covered": 0, "missing": 1, "mismatch": 2}
    checked_by_id: dict[str, dict] = {}
    findings: list[dict] = []
    seen_findings: set[tuple] = set()
    summaries: list[str] = []
    shard_meta: list[dict] = []
    errors: list[str] = []
    any_failed = False
    any_manual = False
    merged_stack: dict = {}

    for item in shard_results:
        rep = item.get("report")
        shard_entry = {
            "index": item["index"],
            "label": item["label"],
            "acceptance_ids": item["acceptance_ids"],
            "attempts": item["attempts"],
        }
        if rep is None:
            any_failed = True
            shard_entry["status"] = "failed"
            shard_entry["errors"] = item.get("errors") or []
            errors.extend(f"[分片 {item['index']}/{item['total']}] {e}" for e in (item.get("errors") or []))
            shard_meta.append(shard_entry)
            continue
        shard_entry["status"] = rep["status"]
        shard_entry["counts"] = rep["counts"]
        shard_meta.append(shard_entry)
        if rep["status"] == "manual_required":
            any_manual = True
        if rep.get("summary"):
            summaries.append(f"[分片 {item['index']}] {rep['summary']}")
        if not merged_stack and isinstance(rep.get("stack"), dict):
            merged_stack = rep["stack"]
        for row in rep.get("checked_acceptance") or []:
            aid = str(row.get("acceptance_id") or "")
            if not aid:
                continue
            prev = checked_by_id.get(aid)
            if prev is None or status_rank.get(row.get("status"), 1) > status_rank.get(prev.get("status"), 1):
                checked_by_id[aid] = dict(row)
        for finding in rep.get("findings") or []:
            sig = (
                finding.get("severity"),
                finding.get("rule"),
                finding.get("file"),
                finding.get("line"),
                str(finding.get("evidence") or "")[:80],
            )
            if sig not in seen_findings:
                seen_findings.add(sig)
                findings.append(finding)

    ordered_acc_ids = [
        str(row["id"]) for row in (spec.get("acceptance") or [])
        if isinstance(row, dict) and row.get("id")
    ]
    for aid in sorted(known_acc):
        if aid not in ordered_acc_ids:
            ordered_acc_ids.append(aid)
    checked_rows = [checked_by_id[aid] for aid in ordered_acc_ids if aid in checked_by_id]
    missing_from_merge = sorted(known_acc - set(checked_by_id))
    if missing_from_merge:
        any_failed = True
        errors.append("分片评审未能覆盖验收项：" + "、".join(missing_from_merge))

    blocking = [row for row in findings if row.get("severity") == "blocking"]
    uncovered = [row["acceptance_id"] for row in checked_rows if row.get("status") != "covered"]
    if any_failed:
        verdict = "manual_required"
        status = "manual_required"
    elif blocking or uncovered:
        verdict = "issues_found"
        status = "issues_found"
    elif any_manual:
        verdict = "manual_required"
        status = "manual_required"
    else:
        verdict = "passed"
        status = "passed"

    return {
        "schema_version": "1.0",
        "review_version": REVIEW_VERSION,
        "reviewer": {"provider": provider_name, "role": "final_review", "sharded": True},
        "verdict": verdict,
        "status": status,
        "summary": "；".join(summaries) if summaries else ("分片最终语义评审未完成" if any_failed else "分片最终语义评审通过"),
        "stack": merged_stack,
        "checked_acceptance": checked_rows,
        "findings": findings,
        "counts": {"blocking": len(blocking), "advisory": len(findings) - len(blocking),
                   "total": len(findings)},
        "sharded": {"enabled": True, "shard_count": len(shard_results), "shards": shard_meta},
        "errors": errors,
        "created_at": _now(),
    }


def run_review(provider, root, spec: dict, *, context: dict | None = None,
               request_id: str = "final_review", max_attempts: int = 2) -> tuple[dict, dict]:
    """Call the reviewer model, validate citations/shape, return a report summary."""
    root = Path(root).resolve()
    context = context or build_context(root, spec)
    known_req, known_acc = _known_ids(spec or {})
    provider_name = getattr(provider, "name", "model")
    quality = (context.get("deterministic_evidence") or {}).get("web_quality") or {}

    def persist(report):
        if quality:
            report["deterministic_evidence"] = {"web_quality": quality}
            if quality.get("status") != "passed" and report.get("status") == "passed":
                report.update(status="manual_required", verdict="manual_required",
                              summary="Web 质量门禁未通过，禁止语义评审放行")
        return write_report(root, report)

    _, full_user = build_prompt(context)

    if _should_shard_review(context, spec or {}, len(full_user)):
        shards = _build_review_shards(root, context, spec or {})
        if len(shards) > 1:
            shard_results: list[dict] = []
            total_attempts = 0
            for sh in shards:
                rep, errs, attempts, _ = _run_single_review_pass(
                    provider, root, sh["shard_spec"], sh["context"],
                    request_id=f"{request_id}:shard-{sh['index']}",
                    max_attempts=max_attempts,
                    allowed_requirements=known_req,
                    allowed_acceptance=known_acc,
                )
                total_attempts += attempts
                shard_results.append({
                    "index": sh["index"], "total": sh["total"], "label": sh["label"],
                    "acceptance_ids": sh["acceptance_ids"], "report": rep,
                    "errors": errs, "attempts": attempts,
                })
            report = _merge_shard_reports(shard_results, spec or {}, provider_name=provider_name)
            json_rel, md_rel, report_hash = persist(report)
            summary = {
                "status": report["status"], "verdict": report["verdict"],
                "report_path": str(root / json_rel), "report_json": json_rel,
                "report_md": md_rel, "report_hash": report_hash,
                "counts": report["counts"], "summary": report["summary"],
                "reviewer": report["reviewer"], "attempts": total_attempts,
                "checked_acceptance": report["checked_acceptance"],
                "findings": report["findings"][:20], "errors": report.get("errors") or [],
                "sharded": report["sharded"],
            }
            summary["web_quality"] = quality
            return summary, report

    report, errors, total_attempts, _ = _run_single_review_pass(
        provider, root, spec or {}, context,
        request_id=request_id, max_attempts=max_attempts,
    )
    if report is not None:
        report["reviewer"] = {**(report.get("reviewer") or {}),
                              "provider": provider_name,
                              "role": "final_review"}
        json_rel, md_rel, report_hash = persist(report)
        summary = {
            "status": report["status"], "verdict": report["verdict"],
            "report_path": str(root / json_rel), "report_json": json_rel,
            "report_md": md_rel, "report_hash": report_hash,
            "counts": report["counts"], "summary": report["summary"],
            "reviewer": report["reviewer"], "attempts": total_attempts,
            "checked_acceptance": report["checked_acceptance"],
            "findings": report["findings"][:20], "errors": [],
        }
        summary["web_quality"] = quality
        return summary, report

    # Reviewer failed or output could not be validated: never mark passed.
    report = {
        "schema_version": "1.0", "review_version": REVIEW_VERSION,
        "reviewer": {"provider": provider_name, "role": "final_review"},
        "verdict": "manual_required", "status": "manual_required",
        "summary": "最终语义评审未完成", "stack": {}, "checked_acceptance": [],
        "findings": [], "counts": {"blocking": 0, "advisory": 0, "total": 0},
        "errors": errors, "created_at": _now(),
    }
    json_rel, md_rel, report_hash = persist(report)
    summary = {
        "status": "manual_required", "verdict": "manual_required",
        "report_path": str(root / json_rel), "report_json": json_rel,
        "report_md": md_rel, "report_hash": report_hash,
        "counts": report["counts"], "summary": report["summary"],
        "reviewer": report["reviewer"], "attempts": total_attempts,
        "checked_acceptance": [], "findings": [], "errors": errors, "web_quality": quality,
    }
    return summary, report
