"""Filesystem boundary for the orchestrator's project registry."""
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4


def atomic_write(path: Path, data: bytes):
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        delays = (0.05, 0.10, 0.15, 0.20)
        for attempt in range(len(delays) + 1):
            try:
                temp.replace(path)
                break
            except PermissionError:
                if os.name != "nt" or attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])
    finally:
        temp.unlink(missing_ok=True)


def _child(parent, name):
    path = parent / name
    # resolve also catches Windows junctions, including redirects to siblings.
    if path.is_symlink() or path.resolve() != parent.resolve() / name:
        raise ValueError("工程路径不能重定向")
    return path


def _write(path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


def _read(path):
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("工程数据损坏")
    return obj


class ProjectStore:
    def __init__(self, output):
        self.output = Path(output).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self):
        return _child(self.output, "projects")

    def directory(self, pid):
        if not isinstance(pid, str) or not re.fullmatch(r"prj_[0-9a-f]{32}", pid):
            raise ValueError("非法工程 ID")
        return _child(self.root, pid)

    def workspace(self, pid):
        base = self.directory(pid)
        _child(base, "workspace-tacc-control")
        return _child(base, "workspace")

    def upload(self, pid):
        return _child(_child(self.directory(pid), "inputs"), "uploaded_tasks.json")

    def index(self):
        path = _child(self.root, "index.json")
        if not path.exists():
            return {"active_project_id": None, "active_epoch": 0, "projects": []}
        return _read(path)

    def write_index(self, data):
        _write(_child(self.root, "index.json"), data)

    def initialize(self, meta):
        pid = meta["project_id"]
        base = self.directory(pid)
        base.mkdir()
        for name in ("workspace", "workspace-tacc-control", "inputs"):
            _child(base, name).mkdir()
        self.write_meta(meta)
        self.write_session(pid, {})

    def write_meta(self, meta):
        _write(_child(self.directory(meta["project_id"]), "project.json"), meta)

    def meta(self, pid):
        meta = _read(_child(self.directory(pid), "project.json"))
        if meta.get("project_id") != pid:
            raise ValueError("工程元数据不匹配")
        return meta

    def session(self, pid):
        return _read(_child(self.directory(pid), "session.json"))

    def write_session(self, pid, data):
        _write(_child(self.directory(pid), "session.json"), data)
