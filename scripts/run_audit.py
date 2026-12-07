"""Independently check a saved IdeaFlow run for false completion."""
import argparse
import json
import re
import sys
from pathlib import Path, PureWindowsPath
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from modules.orchestrator.python.codegen import CodegenError, target_path
from scripts.functional_check import sha256_file, sha256_tree


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected JSON object")
    return value


def local_file(root, name):
    if not isinstance(name, str) or PureWindowsPath(name).anchor or ".." in PureWindowsPath(name).parts:
        raise ValueError(f"expected relative path: {name!r}")
    path = (root / name).resolve()
    if root.resolve() not in path.parents:
        raise ValueError(f"path outside evidence directory: {name!r}")
    return path


def latest_evidence(root, task):
    rows = task.get("evidence")
    if not isinstance(rows, list) or not rows or not isinstance(rows[-1], dict):
        raise ValueError("latest evidence reference missing")
    row = rows[-1]
    artifact = row.get("artifact_id")
    if not isinstance(artifact, str) or not re.fullmatch(r"ART-[A-Za-z0-9-]+", artifact):
        raise ValueError("invalid artifact_id")
    evidence = read_object(local_file(root, f"artifacts/{artifact}/evidence.json"))
    for key, expected in (("task_id", task["task_id"]), ("kind", task["kind"]),
                          ("artifact_id", artifact), ("exit_code", row.get("exit_code"))):
        if evidence.get(key) != expected:
            raise ValueError(f"{artifact}: inconsistent {key}")
    cmd = evidence.get("command")
    if not isinstance(cmd, str) or not cmd.strip() or type(evidence.get("exit_code")) is not int:
        raise ValueError(f"{artifact}: missing command or exit code")
    if "command" in row and row["command"] != cmd:
        raise ValueError(f"{artifact}: inconsistent command")
    return evidence


def audit(root, project=None):
    snapshot_path = local_file(root, "runtime_state.json")
    snapshot_hash = sha256_file(snapshot_path)
    state = read_object(snapshot_path).get("state")
    if not isinstance(state, dict) or not isinstance(state.get("tasks"), list):
        raise ValueError("runtime_state.json: missing state.tasks")
    issues = []
    files = {}
    ids = set()
    manual = []
    core = []

    def issue(code, detail, task_id=None):
        issues.append(dict(code=code, detail=str(detail), task_id=task_id))

    for key in ("instance_id", "spec_version", "plan_id"):
        if not state.get(key):
            issue("MISSING_CONTEXT", key)
    if state.get("status") != "completed" or state.get("mode") != "live":
        issue("RUN_INCOMPLETE", f"{state.get('mode')} / {state.get('status')}")
    gates = state.get("pending_gates", [])
    if not isinstance(gates, list):
        raise ValueError("pending_gates must be an array")
    gates = list(gates)
    if state.get("waiting_on") is not None:
        gates.append(state["waiting_on"])
    if gates:
        issue("OPEN_GATES", "unresolved human gate")
    if any(not isinstance(g, dict) for g in gates):
        raise ValueError("invalid gate record")
    handled = [g.get("object_id") for g in gates if g.get("gate_type") == "task_failed"]

    for task in state["tasks"]:
        if not isinstance(task, dict) or not isinstance(task.get("task_id"), str):
            raise ValueError("invalid task record")
        tid = task["task_id"]
        if not tid or tid in ids:
            raise ValueError(f"empty or duplicate task_id: {tid!r}")
        ids.add(tid)
        kind = task.get("kind")
        if kind not in ("code", "test", "review", "doc"):
            issue("INVALID_KIND", "task.kind", tid)
            continue
        if kind == "code":
            core.append(tid)
        status = task.get("status")
        if status == "failed":
            issue("AWAITING_GATE" if tid in handled else "ORPHAN_FAILED", "failed", tid)
        elif status != "done" and not (status == "skipped" and kind != "code"):
            issue("TASK_INCOMPLETE", status, tid)
        if status not in ("done", "failed"):
            continue
        try:
            evidence = latest_evidence(root, task)
        except (OSError, ValueError) as exc:
            issue("EVIDENCE_MISSING", exc, tid)
            continue
        cmd = evidence["command"]
        if cmd == "manual":
            manual.append(tid)
            if kind == "code":
                issue("MANUAL_CODE", "core code task has only manual evidence", tid)
            continue
        if evidence["exit_code"] != 0:
            issue("EXECUTION_FAILED", evidence.get("stdout_tail", cmd), tid)
            continue
        if not cmd.startswith("codegen:"):
            continue
        try:
            paths = task.get("write_paths", [])
            if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
                raise ValueError("write_paths must be an array of strings")
            path = local_file(root, target_path(task))
            name = path.relative_to(root.resolve()).as_posix()
            digest = sha256_file(path)
            if digest != evidence.get("content_hash"):
                raise ValueError(f"{name}: SHA-256 differs from codegen evidence")
            if path in files:
                issue("SHARED_SOURCE", f"{name} also claimed by {files[path]['task_id']}", tid)
            files[path] = dict(path=name, sha256=digest, task_id=tid, artifact_id=evidence["artifact_id"])
            if project and sha256_file(local_file(project, name)) != digest:
                raise ValueError(f"{name}: assembled source differs")
        except (OSError, ValueError, CodegenError) as exc:
            issue("SOURCE_MISMATCH", exc, tid)
    if not core:
        issue("NO_CODE_TASKS", "no identified code tasks")
    elif set(core).issubset(manual):
        issue("ALL_CODE_MANUAL", ", ".join(core))
    if not files:
        issue("NO_GENERATED_SOURCE", "no file verified against successful codegen evidence")
    elif not any(row["task_id"] in core for row in files.values()):
        issue("NO_CORE_SOURCE", "generated files cannot be traced to a code task")
    summaries = {"state": state}
    summary_path = local_file(root, "summary.json")
    if summary_path.exists():
        summary = read_object(summary_path)
        if summary.get("run_id") != state.get("instance_id") or summary.get("status") != state.get("status"):
            issue("SUMMARY_MISMATCH", "summary.json and runtime_state.json disagree")
        summaries["summary"] = summary
    observed = {"generated_file_count": len(files), "manual_placeholder_count": len(manual)}
    delivery = state.get("delivery")
    if isinstance(delivery, dict) and isinstance(delivery.get("items"), list):
        items = delivery["items"]
        if any(not isinstance(row, dict) or not row.get("acceptance") for row in items):
            issue("INVALID_DELIVERY", "delivery item lacks acceptance status")
        else:
            observed["unverified_count"] = sum(row["acceptance"] == "unverified" for row in items)
            if any(row["acceptance"] != "passed" for row in items):
                issue("DELIVERY_NOT_VERIFIED", "delivery contains items without passed acceptance")
    for location, data in summaries.items():
        if "unverified_count" in data and "unverified_count" not in observed:
            issue("MISSING_DELIVERY", f"{location}.unverified_count lacks delivery items")
        for key, actual in observed.items():
            if key in data and (type(data[key]) is not int or data[key] != actual):
                issue("COUNT_MISMATCH", f"{location}.{key}: reported {data[key]!r}, observed {actual}")
        if data.get("pending_gate_count"):
            issue("PENDING_GATE_COUNT", f"{location}: {data['pending_gate_count']}")
    if sha256_file(snapshot_path) != snapshot_hash:
        issue("RUN_CHANGED", "runtime snapshot changed during audit")
    return dict(schema_version="1.0", status="failed" if issues else "passed",
                checked_at=datetime.now(timezone.utc).isoformat(),
                snapshot_sha256=snapshot_hash,
                checker_sha256=sha256_file(Path(__file__)),
                run_id=state.get("instance_id"), spec_version=state.get("spec_version"),
                plan_id=state.get("plan_id"), run_dir=str(root.resolve()),
                project=str(project.resolve()) if project else None,
                project_sha256=sha256_tree(project) if project and project.is_dir() else None,
                **observed, generated_files=list(files.values()),
                manual_task_ids=manual, issues=issues)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--project", type=Path, help="compare generated files at the same relative paths")
    parser.add_argument("--revision", required=True, help="commit of the run under review")
    parser.add_argument("--json", type=Path, help="write report to a new file")
    args = parser.parse_args(argv)
    try:
        report = audit(args.run_dir, args.project)
    except (OSError, ValueError) as exc:
        report = dict(status="failed", run_dir=str(args.run_dir), issues=[dict(code="INVALID_INPUT", detail=str(exc))])
    report["revision"] = args.revision
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json:
        try:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            with args.json.open("x", encoding="utf-8") as stream:
                stream.write(output + "\n")
        except OSError as exc:
            parser.exit(2, f"report: {exc}\n")
    print(output)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
