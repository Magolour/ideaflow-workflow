"""Read-only requirements timeline. Published frames are immutable."""
from pathlib import Path
from threading import RLock

from .storage import now_iso, read_json, write_json

_LOCK = RLock()


def _folder(root: Path) -> Path:
    folder = root / "replay"
    if folder.is_symlink() or folder.resolve().parent != root.resolve():
        raise OSError("Invalid replay directory")
    return folder


def index(root: Path) -> dict:
    path = _folder(root) / "index.json"
    if path.is_file():
        return read_json(path)
    return {"run_id": root.name, "total": 0, "frames": []}


def frame(root: Path, seq: int) -> dict:
    timeline = index(root)
    if not 0 <= seq < timeline["total"]:
        raise IndexError(seq)
    return read_json(_folder(root) / f"seq-{seq:06d}.json")


def append(root: Path, stage: str, action: str, summary: str, **changes) -> None:
    with _LOCK:
        timeline = index(root)
        seq = timeline["total"]
        state = frame(root, seq - 1)["state"] if seq else {
            "id": root.name, "idea": "", "counts": {"claims": 0, "questions": 0, "blocking": 0},
            "pending_questions": [], "answered_questions": [],
        }
        if "answered_questions" in changes:
            answers = {item["question_id"]: item for item in state["answered_questions"]}
            for item in changes["answered_questions"]:
                previous = answers.get(item["question_id"])
                answers[item["question_id"]] = ({**item, **previous} if previous else item)
            changes["answered_questions"] = list(answers.values())
        state.update(changes, stage=stage)
        metadata = {"seq": seq, "ts": now_iso(), "stage": stage,
                    "action": action, "summary": summary}
        output = _folder(root)
        write_json(output / f"seq-{seq:06d}.json", {**metadata, "state": state})
        timeline["frames"].append(metadata)
        timeline["total"] += 1
        if state.get("human_confirmed") and state.get("spec"):
            spec = state["spec"]
            timeline["spec_ref"] = {key: spec[key] for key in ("spec_id", "version", "hash")}
        else:
            timeline.pop("spec_ref", None)
        write_json(output / "index.json", timeline)


def record_spec(root: Path, action: str, *, actor: str = "", reason: str = "") -> None:
    """Record the published edition after generation, revision or human confirmation."""
    root = Path(root)
    with _LOCK:
        timeline = index(root)
        if not timeline["total"]:  # Legacy runs stay readable without writing invented history.
            return
        spec = read_json(root / "spec.json")
        audit = read_json(root / "audit.json")
        confirmed = action == "spec_confirmed"
        reference = {key: spec[key] for key in ("spec_id", "version", "hash")}
        if confirmed and timeline.get("spec_ref") == reference:
            return
        changes = {"spec": spec, "audit": audit, "human_confirmed": confirmed,
                   "spec_confirmation": {"actor": actor, "reason": reason} if confirmed else None}
        if action == "spec_updated" and (root / "snapshot.json").is_file():
            snapshot = read_json(root / "snapshot.json")
            changes["snapshot"] = snapshot
        if confirmed:
            summary = f"人工确认规格 {spec['spec_id']} v{spec['version']}"
        else:
            summary = f"规格 {spec['spec_id']} v{spec['version']} · 自审查{'通过' if audit.get('passed') else '待处理'}"
        append(root, "spec", action, summary, **changes)
