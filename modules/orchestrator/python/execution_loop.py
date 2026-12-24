"""One isolated repair attempt. Scheduling and provider budgets belong to the agent."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading

from delivery_files import ROOT_RUNTIME
import file_scope
from model_failure import permanent
from process_capture import run_command


_IGNORED = {".git", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"}
_COMMIT_LOCK = threading.Lock()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _check_path(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))):
        raise ValueError(f"UNSAFE_PATH: {path}")
    return info


def _canonical_safe_root(workspace):
    """校验工作区及其祖先链不含符号链接/重解析点，同时兼容 Windows 8.3 短路径（如 RUNNER~1）。"""
    current = Path(workspace).absolute()
    _check_path(current)
    resolved = current.resolve()
    if resolved != current:
        for ancestor in (current, *current.parents):
            if ancestor == ancestor.parent:
                break
            info = ancestor.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError(f"UNSAFE_PATH: {current}")
        if not os.path.samefile(current, resolved):
            raise ValueError(f"UNSAFE_PATH: {current}")
    return resolved


def _snapshot(root, copy_to=None):
    """Skip caches only on input. Newly created files in the copy count as writes."""
    hashes = {}

    def visit(folder):
        _check_path(folder)
        for path in folder.iterdir():
            if (copy_to and folder == root and path.name in ROOT_RUNTIME
                    and path.name != "import_provenance.json"):
                continue
            info = _check_path(path)
            if copy_to and path.name.casefold() in _IGNORED:
                continue
            name = path.relative_to(root).as_posix()
            if file_scope.normalize(name) != name:
                raise ValueError(f"UNSAFE_PATH: {name}")
            if stat.S_ISDIR(info.st_mode):
                if copy_to:
                    (copy_to / name).mkdir()
                visit(path)
            else:
                hashes[name] = _digest(path.read_bytes())
                if copy_to:
                    shutil.copyfile(path, copy_to / name, follow_symlinks=False)

    visit(root)
    return hashes


def _decode(data):
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", "replace")


def run_unit_test(workspace, test_file, timeout):
    test = Path(test_file)
    command = [sys.executable, "-B", "-m", "unittest", "discover",
               "-s", str(test.parent), "-p", test.name, "-v"]
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
               PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(map(str, (workspace / "src", workspace))))
    try:
        proc = run_command(command, env=env, cwd=workspace, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return -1, f"TIMEOUT after {timeout}s\n{_decode(exc.stdout)}\n{_decode(exc.stderr)}"
    code = proc.returncode
    output = (_decode(proc.stdout) + "\n" + _decode(proc.stderr)).strip()
    # Python 3.13 makes unittest return 5 when no tests ran; 0 测试仍由 unittest_passed 判失败。
    if code == 5 and "NO TESTS RAN" in output:
        code = 0
    return code, output


def unittest_passed(code, output):
    summary = output.strip()
    counts = re.findall(r"(?m)^Ran (\d+) tests? in [\d.]+s\s*$", summary)
    return (code == 0 and len(counts) == 1 and int(counts[0]) > 0
            and not re.search(r"skipped\s*=", summary) and summary.endswith("\nOK"))


def _normalized_unittest_path(raw: str, workspace=None) -> str:
    text = str(raw or "").replace("\\", "/")
    if workspace is not None:
        try:
            root = Path(workspace).resolve().as_posix().rstrip("/")
            if text.casefold().startswith(root.casefold() + "/"):
                return text[len(root) + 1:]
        except OSError:
            pass
    if "<candidate>/" in text:
        return text.split("<candidate>/", 1)[1]
    return text


def parse_unittest_output(output: str, *, workspace=None, log_path: str = "") -> dict:
    """把 unittest 原始输出拆成逐用例、逐异常的结构化记录。"""
    text = str(output or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()
    tests: dict[str, dict] = {}
    for line in lines:
        match = re.match(r"^(?P<name>\S+) \((?P<qual>[^)]+)\) \.\.\. (?P<status>.+)$", line.strip())
        if not match:
            continue
        raw_status = match.group("status").strip().lower()
        status = "passed" if raw_status == "ok" else (
            "failed" if raw_status == "fail" else
            "error" if raw_status == "error" else
            "skipped" if raw_status.startswith("skipped") else "other")
        qual = match.group("qual")
        tests[qual] = {"test_id": qual, "name": match.group("name"), "status": status}
    failures: list[dict] = []
    index = 0
    while index < len(lines):
        match = re.match(r"^(FAIL|ERROR):\s+(\S+)\s+\(([^)]+)\)\s*$", lines[index])
        if not match:
            index += 1
            continue
        kind, name, qual = match.group(1), match.group(2), match.group(3)
        index += 1
        block: list[str] = []
        while index < len(lines):
            if re.match(r"^(FAIL|ERROR):\s+", lines[index]) or re.match(r"^={20,}$", lines[index]):
                break
            block.append(lines[index])
            index += 1
        frames: list[dict] = []
        frame_re = re.compile(r'^\s*File "([^"]+)", line (\d+), in (.+)$')
        for pos, line in enumerate(block):
            fm = frame_re.match(line)
            if fm:
                frames.append({
                    "file": _normalized_unittest_path(fm.group(1), workspace),
                    "line": int(fm.group(2)),
                    "function": fm.group(3).strip(),
                })
        exception_type = ""
        message = ""
        exception_index = None
        for pos, line in enumerate(block):
            em = re.match(r"^([A-Za-z_][\w.]*(?:Error|Exception))(?::\s*(.*))?$", line.strip())
            if em:
                exception_type = em.group(1).split(".")[-1]
                message = em.group(2) or ""
                exception_index = pos
                break
        assertion = None
        if exception_type == "AssertionError":
            tail = block[exception_index + 1:] if exception_index is not None else []
            assertion = {"message": message, "diff": [item.rstrip() for item in tail if item.strip()]}
        location = frames[-1] if frames else {}
        failures.append({
            "test_id": qual,
            "name": name,
            "status": "failed" if kind == "FAIL" else "error",
            "exception_type": exception_type,
            "message": message[:1000],
            "frames": frames,
            "location": location,
            "assertion": assertion,
        })
    ran = re.findall(r"(?m)^Ran (\d+) tests? in [\d.]+s\s*$", text)
    counts = {"ran": int(ran[-1]) if ran else 0, "failures": 0, "errors": 0, "skipped": 0}
    summary_match = re.search(r"FAILED \(([^)]+)\)", text)
    if summary_match:
        for part in summary_match.group(1).split(","):
            key, _, value = part.strip().partition("=")
            if key in counts and value.isdigit():
                counts[key] = int(value)
    passed = bool(unittest_passed(0 if not re.search(r"FAILED", text) else 1, text))
    return {
        "log_path": log_path,
        "status": "passed" if passed and not failures else "failed",
        "ok": passed and not failures,
        "counts": counts,
        "tests": list(tests.values()),
        "failures": failures,
    }


def unittest_failure_identities(result: dict) -> list[str]:
    identities = []
    for row in (result or {}).get("failures") or []:
        location = row.get("location") or {}
        identities.append("|".join((
            str(row.get("test_id") or ""),
            str(row.get("exception_type") or ""),
            str(location.get("file") or ""),
            str(location.get("line") or ""),
            str(location.get("function") or ""),
        )))
    return sorted(dict.fromkeys(identities))


def unittest_failure_summary(result: dict, limit: int = 4) -> str:
    rows = []
    for row in (result or {}).get("failures") or []:
        location = row.get("location") or {}
        where = ""
        if location.get("file"):
            where = f" @ {location.get('file')}:{location.get('line')}"
        message = str(row.get("message") or "").strip()
        rows.append(f"{row.get('test_id')}: {row.get('exception_type') or 'Error'}{where}"
                    + (f" {message[:160]}" if message else ""))
    return "；".join(rows[:limit]) or ""


def classify_unittest_result(result: dict, module: dict, *, spec: dict | None = None,
                             scaffold: dict | None = None) -> dict:
    """逐失败判责；断言失败证据不足时标 unknown，不自动归罪实现。"""
    source_paths = {str(module.get("file_path") or "").replace("\\", "/")}
    for extra in module.get("additional_files") or []:
        if str(extra).lower().endswith(".py"):
            source_paths.add(str(extra).replace("\\", "/"))
    test_file = str(module.get("test_file") or "").replace("\\", "/")
    source_paths.discard("")
    classified = []
    for failure in (result or {}).get("failures") or []:
        frames = failure.get("frames") or []
        normalized = [(str(frame.get("file") or "").replace("\\", "/"), frame) for frame in frames]
        source_frames = [frame for path, frame in normalized if path in source_paths]
        test_frames = [frame for path, frame in normalized
                       if path == test_file or path.startswith("tests/")]
        exception = str(failure.get("exception_type") or "")
        message = str(failure.get("message") or "")
        if exception in {"PermissionError", "ConnectionRefusedError", "TimeoutError"} or re.search(
                r"permission denied|winerror 10013|address already in use", message, re.I):
            category = "environment_error"
        elif exception in {"ImportError", "ModuleNotFoundError"} or re.search(
                r"\bCONTRACT\b|MISSING_TARGET|冻结契约", message):
            category = "contract_gap"
        elif source_frames:
            category = "implementation_error"
        elif test_frames and exception and exception != "AssertionError":
            category = "test_error"
        else:
            category = "unknown"
        classified.append({**failure, "category": category,
                           "source_frames": source_frames, "test_frames": test_frames})
    categories = {row["category"] for row in classified}
    if "implementation_error" in categories:
        category = "implementation_error"
    elif "contract_gap" in categories:
        category = "contract_gap"
    elif categories == {"test_error"}:
        category = "test_error"
    elif categories == {"environment_error"}:
        category = "environment_error"
    elif not categories:
        category = "unknown"
    else:
        category = "unknown"
    reasons = []
    for row in classified:
        location = row.get("location") or {}
        where = f"{location.get('file')}:{location.get('line')}" if location.get("file") else "未知位置"
        reasons.append(f"{row['test_id']} → {row['category']}（{row.get('exception_type') or 'Error'} @ {where}）")
    return {
        "category": category,
        "failures": classified,
        "reasons": reasons,
        "exception": classified[-1].get("exception_type") if classified else "",
        "assertion_only": bool(classified) and all(
            row.get("exception_type") == "AssertionError" for row in classified),
        "tests": [row.get("test_id") for row in classified],
        "failure_identities": unittest_failure_identities(result),
    }


def _commit(root, target, data, expected, *, display_root=None):
    with _COMMIT_LOCK:
        canonical_root = Path(root).resolve()
        path = file_scope.resolve_inside(canonical_root, target)
        if path.resolve() != (canonical_root / target).resolve():
            raise ValueError(f"UNSAFE_PATH: {target}")
        # Windows 短名工作区：校验使用规范路径，落盘路径保留调用方原始写法。
        shown_root = Path(display_root).absolute() if display_root is not None else canonical_root
        shown_path = shown_root / file_scope.normalize(target)
        if shown_path.resolve() != path.resolve():
            raise ValueError(f"UNSAFE_PATH: {target}")
        stream = tempfile.NamedTemporaryFile(dir=shown_path.parent, delete=False)
        staged = Path(stream.name)
        try:
            with stream:
                stream.write(data)
            for name, digest in expected.items():
                current = file_scope.resolve_inside(canonical_root, name)
                _check_path(current)
                if current.resolve() != (canonical_root / name).resolve() or _digest(current.read_bytes()) != digest:
                    raise ValueError(f"CONFLICT: 正式工作区已变化 {name}")
            os.replace(staged, shown_path)
        finally:
            staged.unlink(missing_ok=True)


def _commit_many(root, files, expected, *, display_root=None):
    with _COMMIT_LOCK:
        canonical_root = Path(root).resolve()
        shown_root = Path(display_root).absolute() if display_root is not None else canonical_root
        staged = {}
        try:
            for target, data in files.items():
                path = file_scope.resolve_inside(canonical_root, target)
                if path.resolve() != (canonical_root / target).resolve():
                    raise ValueError(f"UNSAFE_PATH: {target}")
                shown_path = shown_root / file_scope.normalize(target)
                if shown_path.resolve() != path.resolve():
                    raise ValueError(f"UNSAFE_PATH: {target}")
                stream = tempfile.NamedTemporaryFile(dir=shown_path.parent, delete=False)
                staged[target] = (Path(stream.name), shown_path)
                with stream:
                    stream.write(data)
            for name, digest in expected.items():
                current = file_scope.resolve_inside(canonical_root, name)
                _check_path(current)
                if current.resolve() != (canonical_root / name).resolve() or _digest(current.read_bytes()) != digest:
                    raise ValueError(f"CONFLICT: 正式工作区已变化 {name}")
            for staged_path, shown_path in staged.values():
                os.replace(staged_path, shown_path)
        finally:
            for path, _ in staged.values():
                path.unlink(missing_ok=True)


def _mask_workspace(text, work):
    variants = {str(work), work.as_posix()}
    try:
        resolved = work.resolve()
        variants.update({str(resolved), resolved.as_posix()})
    except OSError:
        pass
    for variant in sorted((item for item in variants if item), key=len, reverse=True):
        text = re.sub(re.escape(variant), "<candidate>", text, flags=re.IGNORECASE)
    return text


def verify_candidate_repair(workspace, module, repair_candidate, *, round_no, timeout=30,
                            test_files=(), test_review=None, can_edit_test=None):
    """Verify a single candidate. Let provider exceptions reach the existing failure gate."""
    result = dict(status="rejected", changed=False, target=module["file_path"], round=round_no,
                  original_hash=None, candidate_hash=None, tests_unchanged=False,
                  unit_test_exit_code=None, committed=False, failure_fingerprint=None,
                  detail="", proposal=None)
    workspace_path = Path(workspace).absolute()
    try:
        root = _canonical_safe_root(workspace)
        target = file_scope.normalize(module["file_path"])
        test = file_scope.normalize(module["test_file"])
        tests = {test, *(file_scope.normalize(p) for p in test_files)}
        if target.casefold() in {p.casefold() for p in tests} or not target.endswith(".py"):
            raise ValueError(f"UNSAFE_PATH: {target}")
        if test_review:
            if not can_edit_test() or not test.startswith("tests/") or not test.endswith(".py"):
                raise ValueError("TEST_EDIT_FORBIDDEN")
            target = test
            result["target"] = target
        with tempfile.TemporaryDirectory(prefix="repair-") as tmp:
            work = _canonical_safe_root(tmp)
            if work.is_relative_to(root):
                raise ValueError("UNSAFE_PATH: temporary directory inside workspace")
            before = _snapshot(root, work)
            # Other tasks may not have generated their tests yet.
            tests = {test} | (tests & before.keys())
            frozen = tests | {"spec.json", "scaffold_contract.json"}
            if test_review:
                frozen.add(module["file_path"])
            missing = (frozen | {target}) - before.keys()
            if missing:
                raise ValueError(f"缺少冻结文件或源码: {sorted(missing)}")
            result.update(original_hash=before[target], frozen_hashes={p: before[p] for p in frozen})
            if _snapshot(work) != before:
                raise ValueError("CONFLICT: 工作区复制期间文件发生变化")

            reply = repair_candidate(work)
            after = _snapshot(work)
            result.update(candidate_hash=after.get(target),
                          tests_unchanged=all(after.get(p) == before[p] for p in tests))
            violations = [p for p in before.keys() | after.keys()
                          if p != target and before.get(p) != after.get(p)]
            if violations or target not in after:
                raise ValueError(f"PATH_VIOLATION: {sorted(violations) or [target]}")
            if reply.get("proposal") is not None:
                return dict(result, status="proposal", proposal=reply["proposal"],
                            detail="需人工批准重新对齐骨架契约：" + str(reply["proposal"].get("reason", "")))

            data = (work / target).read_bytes()
            if _digest(data) != after[target]:
                raise ValueError(f"CONFLICT: {target}")
            if test_review:
                test_review((root / test).read_bytes(), data)
            code, output = run_unit_test(work, test, timeout)
            result["unit_test_exit_code"] = code
            final = _snapshot(work)
            result["tests_unchanged"] = all(final.get(p) == before[p] for p in tests)
            if final != after:
                paths = sorted(p for p in final.keys() | after.keys() if final.get(p) != after.get(p))
                raise ValueError(f"PATH_VIOLATION: 测试期间修改文件 {paths}")
            summary = _mask_workspace(output, work)
            if not unittest_passed(code, summary):
                normalized = re.sub(r" in [\d.]+s\b", "", summary)
                fingerprint = _digest(f"{after[target]}:{code}:{' '.join(normalized.split())}".encode())
                return dict(result, status="failed", failure_fingerprint=fingerprint,
                            detail=summary[-4000:] or "缺少 unittest 结果")
            if after[target] == before[target]:
                return dict(result, status="unchanged", detail="候选源码未改变，单测通过")
        # Dispose of the copy before committing so cleanup errors cannot mask a write.
        if test_review and not can_edit_test():
            raise ValueError("TEST_EDIT_FORBIDDEN")
        _commit(root, target, data, {**result["frozen_hashes"], target: before[target]},
                display_root=workspace_path)
        return dict(result, status="passed", changed=True, committed=True, path=target,
                    content_hash=after[target], detail=summary[-4000:])
    except (ValueError, OSError) as exc:
        if permanent(exc):
            raise
        return dict(result, detail=str(exc))


def verify_joint_repair(workspace, module, source_candidate, test_candidate, *,
                        round_no, timeout=30, test_files=(), test_guard=None):
    """在同一隔离副本里先修源码再独立修测试，全部通过后原子提交。"""
    result = dict(status="rejected", changed=False, target=module["file_path"], round=round_no,
                  original_hash=None, candidate_hash=None, tests_unchanged=False,
                  unit_test_exit_code=None, committed=False, failure_fingerprint=None,
                  detail="", proposal=None, changed_paths=[])
    workspace_path = Path(workspace).absolute()
    try:
        root = _canonical_safe_root(workspace)
        source = file_scope.normalize(module["file_path"])
        test = file_scope.normalize(module["test_file"])
        if source.casefold() == test.casefold() or not source.endswith(".py") or not test.startswith("tests/"):
            raise ValueError("UNSAFE_PATH")
        tests = {test, *(file_scope.normalize(p) for p in test_files)}
        with tempfile.TemporaryDirectory(prefix="repair-") as tmp:
            work = _canonical_safe_root(tmp)
            if work.is_relative_to(root):
                raise ValueError("UNSAFE_PATH: temporary directory inside workspace")
            before = _snapshot(root, work)
            tests = {test} | (tests & before.keys())
            frozen = (tests - {test}) | {"spec.json", "scaffold_contract.json"}
            missing = (frozen | {source, test}) - before.keys()
            if missing:
                raise ValueError(f"缺少冻结文件或源码: {sorted(missing)}")
            result.update(original_hash=before[source],
                          frozen_hashes={p: before[p] for p in frozen})
            if _snapshot(work) != before:
                raise ValueError("CONFLICT: 工作区复制期间文件发生变化")
            source_reply = source_candidate(work)
            if isinstance(source_reply, dict) and source_reply.get("proposal") is not None:
                return dict(result, status="proposal", proposal=source_reply["proposal"],
                            detail="需人工批准重新对齐骨架契约："
                            + str(source_reply["proposal"].get("reason", "")))
            test_reply = test_candidate(work)
            if isinstance(test_reply, dict) and test_reply.get("proposal") is not None:
                return dict(result, status="proposal", proposal=test_reply["proposal"],
                            detail="需人工批准重新对齐骨架契约："
                            + str(test_reply["proposal"].get("reason", "")))
            after = _snapshot(work)
            targets = {source, test}
            violations = [p for p in before.keys() | after.keys()
                          if p not in targets and before.get(p) != after.get(p)]
            if violations:
                raise ValueError(f"PATH_VIOLATION: {sorted(violations)}")
            changed_paths = sorted(p for p in targets if before.get(p) != after.get(p))
            result.update(candidate_hash=after.get(source), tests_unchanged=after.get(test) == before.get(test),
                          changed_paths=changed_paths)
            if test in changed_paths and test_guard is not None:
                test_guard((root / test).read_bytes(), (work / test).read_bytes())
            code, output = run_unit_test(work, test, timeout)
            result["unit_test_exit_code"] = code
            final = _snapshot(work)
            if final != after:
                paths = sorted(p for p in final.keys() | after.keys()
                               if final.get(p) != after.get(p))
                raise ValueError(f"PATH_VIOLATION: 测试期间修改文件 {paths}")
            summary = _mask_workspace(output, work)
            if not unittest_passed(code, summary):
                normalized = re.sub(r" in [\d.]+s\b", "", summary)
                fingerprint = _digest(((after.get(source) or "") + (after.get(test) or "")
                                       + ":" + str(code) + ":" + " ".join(normalized.split())).encode())
                return dict(result, status="failed", failure_fingerprint=fingerprint,
                            detail=summary[-4000:] or "缺少 unittest 结果")
            if not changed_paths:
                return dict(result, status="unchanged", detail="候选源码与测试均未改变，单测通过")
            files = {path: (work / path).read_bytes() for path in changed_paths}
        _commit_many(root, files,
                     {**result["frozen_hashes"], source: before[source], test: before[test]},
                     display_root=workspace_path)
        primary = source if source in files else test
        return dict(result, status="passed", changed=True, committed=True, path=primary,
                    content_hash=after[primary],
                    candidate_hashes={p: after[p] for p in changed_paths},
                    detail=summary[-4000:])
    except (ValueError, OSError) as exc:
        if permanent(exc):
            raise
        return dict(result, detail=str(exc))
