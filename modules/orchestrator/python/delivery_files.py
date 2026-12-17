"""File boundaries shared by assembly, G1 and T-ACC snapshots."""
from pathlib import Path

CACHE_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__",
              ".pytest_cache", ".mypy_cache", ".ruff_cache"}
ROOT_RUNTIME = {"events.jsonl", "event_stream_example.json", "runtime_state.json",
                "decisions.jsonl", "delivery.json", "replay", "artifacts", "attempts",
                "changes", "change-packets", "reviews", "saves", "archive", "requirements"}


def excluded(relative: Path) -> bool:
    if CACHE_DIRS.intersection(relative.parts) or relative.suffix in {".pyc", ".pyo"}:
        return True
    if relative.parts[0] in ROOT_RUNTIME:
        return True
    return (len(relative.parts) == 1 and relative.name.startswith("plan")
            and relative.suffix in {".md", ".json"})


def snapshot_ignore(root: Path):
    def ignore(directory, names):
        parent = Path(directory).relative_to(root)
        return {name for name in names if excluded(parent / name)}
    return ignore
