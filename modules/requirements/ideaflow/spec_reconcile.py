"""用已确认的讨论答复更新审查，保留原有规格决策。"""

import re
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

from .audit import audit_spec
from .blackboard import Blackboard
from .contracts import ContractError
from .prd import prd_ref, save_prd
from .resolutions import _answer_lock
from .snapshot import (_human_resolutions, discussion_answer_coverage, load, save,
                       supersede_provisional_constraints)
from .spec import load_spec
from .spec_review import finalize_review, save_reviewed_spec
from .storage import content_hash, now_iso, read_json, write_json


def _saved_board(root: Path) -> Blackboard | None:
    for pattern in ("discussion/*/blackboard.json", "discussion/*/checkpoint.json"):
        for path in sorted(root.glob(pattern), reverse=True):
            data = read_json(path)
            board = data.get("board", data)
            if isinstance(board, dict) and "idea" in board:
                return Blackboard.from_snapshot(board)
    return None


def _issue_key(issue: dict) -> tuple:
    return (issue["type"], issue["message"], tuple(issue.get("requirement_ids", [])),
            tuple(issue.get("constraint_ids", [])))


def reconcile_spec(directory: str | Path, *, actor: str = "",
                   expected_version: int | None = None, expected_hash: str = "",
                   expected_preview: str = "") -> dict:
    """无操作者时只预览。应用时要求规格引用和预览结果仍对应当前运行。"""
    root = Path(directory)
    if not (root / "spec.json").is_file():
        raise ContractError("UNKNOWN_RUN", "找不到规格运行", "run_id")
    applying = bool(actor)
    with _answer_lock(root) if applying else nullcontext():
        spec = load_spec(root)
        if applying and (expected_version != spec.version or expected_hash != spec.hash):
            raise ContractError("STALE_VERSION", "规格已变化，请重新预览", "expected_version")
        snapshot = load(root / f"snapshot.v{spec.snapshot_version}.json")
        if snapshot.hash != spec.snapshot_hash:
            raise ContractError("STALE_VERSION", "规格绑定的快照已变化，请重新预览", "snapshot")
        revised = deepcopy(spec)
        board = _saved_board(root)
        answers = _human_resolutions(board) if board else []
        coverage = discussion_answer_coverage(board) if board else {}
        closed = []
        for item in revised.blocking_open_items:
            if item.get("origin") != "discussion":
                continue
            match = re.match(r"^讨论未决[（(]((?:Q|OBJ)-\d+)[）)]", item["question"])
            if match and (answer_ids := sorted(coverage.get(match[1], ()))):
                item["resolution"] = f"已由人工答复覆盖（{'、'.join(answer_ids)}）"
                closed.append({"id": match[1], "text": item["question"], "answer_ids": answer_ids})
        superseded = supersede_provisional_constraints(snapshot.items, answers)
        if superseded:
            snapshot.parent_version = snapshot.version
            snapshot.version += 1
            revised.snapshot_version = snapshot.version
            revised.snapshot_hash = snapshot.hash

        audit = audit_spec(revised, snapshot)
        remaining = [issue for issue in audit["issues"] if issue["severity"] == "blocking"]
        old_audit = (spec.review or {}).get("audit")
        audit_file = root / f"audit.v{spec.version}.json"
        if old_audit is None and audit_file.is_file():
            old_audit = read_json(audit_file)
        old_blockers = [issue for issue in (old_audit or {}).get("issues", [])
                        if issue["severity"] == "blocking"]
        pending = Counter(_issue_key(issue) for issue in remaining)
        cleared = []
        for issue in old_blockers:
            key = _issue_key(issue)
            if pending[key]:
                pending[key] -= 1
            else:
                cleared.append(issue)
        preview = {
            "version": spec.version, "hash": spec.hash,
            "can_apply": bool(closed or superseded or (answers and cleared)),
            "closed_discussion": closed, "superseded_constraints": superseded,
            "cleared_audit": cleared, "remaining_blockers": remaining,
        }
        preview["preview_hash"] = content_hash(preview)
        if not applying:
            return preview
        if expected_preview != preview["preview_hash"]:
            raise ContractError("STALE_VERSION", "答复或预览结果已变化，请重新预览", "expected_preview")
        if not preview["can_apply"]:
            raise ContractError("NO_CHANGES", "没有可应用的已有答复", "run_id")

        now = now_iso()
        revision = {"action": "apply_discussion_answers", "actor": actor, "at": now,
                    "discussion": closed, "constraints": superseded}
        if superseded:
            snapshot.created_at = now
            if snapshot.status == "confirmed":
                snapshot.confirmed_by, snapshot.confirmed_at = actor, now
            snapshot.history.append({**revision, "version": snapshot.version, "hash": snapshot.hash})
        revised.version += 1
        revised.created_at = now
        revised.revisions.append({**revision, "version": revised.version})
        audit = audit_spec(revised, snapshot)
        audit["spec_version"] = revised.version
        revised = finalize_review(revised, snapshot, audit, root.name)
        prepared = save_reviewed_spec(revised, snapshot, root, publish=False)
        if superseded:
            save(snapshot, root)
        new_files = [prepared["json"], prepared["markdown"], f"audit.v{revised.version}.json"]
        if superseded:
            new_files.append(f"snapshot.v{snapshot.version}.json")
        if revised.escalation:
            new_files.extend(["human_question.json", f"human_question.v{revised.version}.json"])
        flow_path = root / "flow.json"
        if flow_path.is_file():
            flow = read_json(flow_path)
            flow.update(status=revised.status, question=revised.escalation["id"] if revised.escalation else None,
                        spec={"id": revised.spec_id, "version": revised.version, "hash": revised.hash})
            if superseded and (root / "prd.md").is_file():
                save_prd(snapshot, root)
                flow["prd"] = prd_ref(snapshot)
                new_files.append(flow["prd"]["file"])
            flow["files"] = list(dict.fromkeys([*(flow.get("files") or []), *new_files]))
            if not revised.escalation:
                flow["files"] = [name for name in flow["files"] if name != "human_question.json"]
            write_json(flow_path, flow)
        save_reviewed_spec(revised, snapshot, root)
        if not revised.escalation:
            (root / "human_question.json").unlink(missing_ok=True)
        _refresh_manifest(root, new_files)
        return {"version": revised.version, "hash": revised.hash, "status": revised.status,
                "audit": revised.review["audit"]}


def _refresh_manifest(root: Path, new_files: list[str]) -> None:
    path = root / "manifest.json"
    if not path.is_file():
        return
    manifest = read_json(path)
    hashes = {row["file"]: row["hash"] for row in manifest.get("extras", [])}
    for name in (*new_files, "spec.md", "prd.md", "flow.json", "human_question.json"):
        artifact = root / name
        if artifact.is_file():
            payload = artifact.read_text(encoding="utf-8") if name.endswith(".md") else read_json(artifact)
            hashes[name] = content_hash(payload)
        else:
            hashes.pop(name, None)
    manifest["extras"] = [{"file": name, "hash": digest} for name, digest in sorted(hashes.items())]
    manifest["files"] = [name for name in dict.fromkeys([*manifest["files"], *new_files])
                         if name != "human_question.json" or (root / name).is_file()]
    write_json(path, manifest)
