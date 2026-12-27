"""Immutable project snapshots and journalled replacement on the same volume."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import os
import re
import shutil
import stat
from uuid import uuid4

from project_store import _child, _read, _write, atomic_write


TREES = ("workspace", "inputs", "workspace-tacc-control")
KINDS = {"spec_confirmed": "auto", "plan_ready": "auto", "pre_delivery": "auto",
         "pre_repair": "auto", "manual": "manual", "pre_rollback": "pre_rollback"}
EXCLUDE = {".git", "__pycache__", ".llm_config.json", "cli-config.local.json",
           ".ssh", ".aws", ".npmrc", ".netrc", "credentials.json", "secrets.json",
           "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "saves", "archive"}


def _local(name):
    lower = name.lower()
    return (lower in EXCLUDE or lower.startswith(".env")
            or lower.endswith((".pem", ".key", ".p12", ".pfx")))


def _ignore(folder, names):
    ignored = []
    for name in names:
        lower = name.lower()
        path = Path(folder) / name
        if (_local(name) or lower.endswith((".pyc", "-wal", "-shm"))
                or path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            ignored.append(name)
    return ignored


def _cleanup(path):
    def retry(func, name, info):
        if func not in (os.unlink, os.remove, os.rmdir) or not isinstance(info[1], PermissionError):
            raise info[1]
        os.chmod(name, os.stat(name).st_mode | stat.S_IWRITE)
        func(name)

    if path.exists():
        try:
            shutil.rmtree(path, onerror=retry)
        except OSError:
            # Never undo a committed transaction because Windows still holds a handle.
            pass


def _copy(source, target, *, unfrozen=False, preserve_baselines=False):
    for name in TREES:
        src = _child(source, name)
        if unfrozen and name == "workspace-tacc-control":
            (target / name).mkdir()
            if preserve_baselines and (src / "baseline").is_dir():
                shutil.copytree(src / "baseline", target / name / "baseline", ignore=_ignore)
        else:
            shutil.copytree(src, target / name, ignore=_ignore)


class CheckpointStore:
    def __init__(self, store):
        self.store = store

    def root(self, pid):
        return _child(self.store.directory(pid), "checkpoints")

    def listing(self, pid):
        index = _child(self.root(pid), "index.json")
        if index.exists():
            return _read(index)
        return dict(project_id=pid, active_checkpoint_id=None, checkpoints=[])

    def find(self, pid, cid):
        if not isinstance(cid, str) or not re.fullmatch("cp_[0-9a-f]{32}", cid):
            raise ValueError("非法检查点 ID")
        folder = _child(self.root(pid), cid)
        meta = _read(_child(folder, "meta.json"))
        if (meta.get("project_id") != pid or meta.get("checkpoint_id") != cid
                or meta not in self.listing(pid)["checkpoints"]):
            raise ValueError("检查点与工程不匹配")
        return meta

    def find_by_txn(self, pid, txn_id) -> dict | None:
        if txn_id:
            for row in self.listing(pid)['checkpoints']:
                if row.get('txn_id') == txn_id:
                    return self.find(pid, row['checkpoint_id'])
        return None

    def create(self, pid, state, stage, name=None, *, req_checkpoint_id=None, scope=None,
               txn_id: str | None = None):
        root = self.root(pid)
        root.mkdir(exist_ok=True)
        cid = "cp_" + uuid4().hex
        folder = _child(root, cid)
        folder.mkdir()
        meta = dict(project_id=pid, checkpoint_id=cid, name=name or stage,
                    stage=stage, kind=KINDS[stage], txn_id=txn_id, req_checkpoint_id=req_checkpoint_id,
                    scope=scope or "orchestrator", source="orchestrator",
                    created_at=datetime.now(timezone.utc).isoformat(),
                    req_run_id=state["request_context"].get("req_run_id"))
        try:
            _copy(self.store.directory(pid), folder / "files")
            _write(folder / "state.json", state)
            _write(folder / "tacc_ref.json", {
                "baseline": state["_tacc_baseline"], "round": state["_t_acc_round"],
                "baseline_scope": (state["_build"] or {}).get("baseline_scope"),
                "delivery_checks": state["delivery_checks"]})
            _write(folder / "meta.json", meta)
            index = self.listing(pid)
            index["checkpoints"].append(meta)
            if stage != "pre_rollback":
                index["active_checkpoint_id"] = cid
            _write(_child(root, "index.json"), index)
        except Exception:
            _cleanup(folder)
            raise
        return meta

    def _metadata(self, pid):
        base = self.store.directory(pid)
        return {"session": _child(base, "session.json"), "project": _child(base, "project.json"),
                "projects": _child(self.store.root, "index.json"),
                "checkpoints": _child(self.root(pid), "index.json")}

    def recover(self, pid):
        base = self.store.directory(pid)
        marker = _child(base, "rollback.json")
        if not marker.exists():
            return
        token = _read(marker)["transaction"]
        if not re.fullmatch("txn_[0-9a-f]{32}", token):
            raise ValueError("回退事务标记损坏")
        txn = _child(base, token)
        old = _child(txn, "old")
        workspace = self.store.workspace(pid)
        previous = _child(old, "workspace")
        if previous.exists() and workspace.exists():
            self._move_local(workspace, previous)
        for name in reversed(TREES):
            backup = _child(old, name)
            if backup.exists():
                live = _child(base, name)
                if live.exists():
                    live.rename(txn / ("discard-" + name))
                backup.rename(live)
        for key, dest in self._metadata(pid).items():
            atomic_write(dest, _child(old, key + ".json").read_bytes())
        marker.unlink()
        _cleanup(txn)

    @staticmethod
    def _move_local(source, destination):
        # Keep local configuration and independent save history out of snapshots.
        for path in source.iterdir():
            if _local(path.name) and path.name.lower() != "__pycache__":
                path.rename(destination / path.name)

    @contextmanager
    def restore(self, pid, cid):
        self.find(pid, cid)
        folder = _child(self.root(pid), cid)
        state = _read(_child(folder, "state.json"))
        ref = _read(_child(folder, "tacc_ref.json"))
        frozen = (ref["baseline"] or {}).get("status") == "frozen"
        preserve_baselines = bool((state.get("_upgrade") or {}).get("parent"))
        state.update(global_paused=True, _tacc_baseline=ref["baseline"] if frozen else None,
                     _t_acc_round=ref["round"] if frozen else 0,
                     delivery_checks=ref["delivery_checks"] if frozen else None)
        if not frozen:
            state["_verification_pin"] = None
            state["delivery_checkpointed"] = False
        if not frozen or ref["baseline_scope"]:
            state["_build"] = dict(state["_build"] or {},
                                   baseline_scope=ref["baseline_scope"] if (frozen or preserve_baselines) else uuid4().hex)
        with self._replace(pid, cid, state, _child(folder, "files"), not frozen,
                           preserve_baselines=preserve_baselines):
            yield state

    def reset_project_runtime(self, pid, state, cid=None):
        return self._replace(pid, cid, state)

    @contextmanager
    def _replace(self, pid, cid, state, source=None, unfrozen=False, *, preserve_baselines=False):
        base = self.store.directory(pid)
        marker = _child(base, "rollback.json")
        if marker.exists():
            raise RuntimeError("检测到未完成的回退事务，请重启恢复")
        txn = _child(base, "txn_" + uuid4().hex)
        old, new = txn / "old", txn / "new"
        txn.mkdir()
        try:
            old.mkdir()
            if source is None:
                for name in TREES:
                    (new / name).mkdir(parents=True)
            else:
                _copy(source, new, unfrozen=unfrozen, preserve_baselines=preserve_baselines)
            for key, dest in self._metadata(pid).items():
                shutil.copyfile(dest, old / (key + ".json"))
            _write(marker, {"transaction": txn.name, "checkpoint_id": cid})
            for name in TREES:
                live = _child(base, name)
                live.rename(old / name)
                (new / name).rename(live)
            self._move_local(old / "workspace", base / "workspace")
            self.store.write_session(pid, state)
            index = self.listing(pid)
            index["active_checkpoint_id"] = cid
            _write(_child(self.root(pid), "index.json"), index)
            yield state
            marker.unlink()
        except Exception:
            self.recover(pid)
            raise
        finally:
            if not marker.exists():
                _cleanup(txn)
