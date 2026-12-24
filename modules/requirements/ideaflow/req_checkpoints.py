"""Requirements snapshots live beside runs, never inside their artifact trees."""
import os
import re
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .storage import read_json, replace_with_retry, write_json


STAGES = {"req_discussion_gate": "讨论待答复", "req_change_preview": "等待确认修改预览",
          "req_discussion_done": "讨论完成",
          "req_snapshot_ready": "需求快照已生成",
          "req_snapshot_confirm": "等待确认需求快照",
          "req_drafts_ready": "草案评审完成",
          "req_spec_ready": "规格已生成", "manual": "手动存档", "pre_rollback": "回退前存档"}
JOB_FIELDS = ("idea", "constraints", "answers", "answered_questions", "max_rounds", "threshold",
              "flow", "case", "confirmed_by", "live", "backend", "await_answers", "answer_timeout",
              "confirm_inputs", "require_snapshot_confirmation", "state", "live_progress",
              "waiting_type", "waiting_message")


def _fs_path(path):
    """Windows 下为接近 MAX_PATH 的路径加扩展前缀，避免深层检查点复制失败。"""
    text = os.path.abspath(str(path))
    if os.name == "nt" and not text.startswith(("\\\\?\\", "\\\\.\\")):
        return "\\\\?\\" + text
    return text


def _linked(path):
    probe = Path(_fs_path(path))
    return probe.is_symlink() or (probe.exists() and getattr(probe.lstat(), "st_file_attributes", 0)
                                 & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _safe(path):
    if _linked(path):
        raise ValueError("不能使用链接目录")
    return path


def _ignore(folder, names):
    return [name for name in names if name.lower() in {
        ".git", "__pycache__", "cli-config.local.json", ".llm_config.json"}
        or name.lower().startswith(".env") or name.lower().endswith((".tmp", ".lock"))
        or _linked(Path(folder) / name)]


def _unlock_tree(root):
    root = Path(_fs_path(root))
    if not root.exists():
        return
    try:
        root.chmod(root.stat().st_mode | stat.S_IRWXU)
    except OSError:
        pass
    for folder, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current = Path(folder)
        for name in dirs:
            path = current / name
            if path.is_symlink():
                continue
            try:
                path.chmod(path.stat().st_mode | stat.S_IRWXU)
            except OSError:
                pass
        for name in files:
            path = current / name
            if path.is_symlink():
                continue
            try:
                path.chmod(path.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass


def _cleanup(path):
    def retry(func, name, info):
        if not isinstance(info[1], PermissionError) or func not in (os.unlink, os.remove, os.rmdir):
            raise info[1]
        os.chmod(name, os.stat(name).st_mode | stat.S_IWRITE)
        func(name)

    path = Path(path)
    path_text = _fs_path(path)
    if not os.path.exists(path_text):
        return
    try:
        shutil.rmtree(path_text, onerror=retry)
    except PermissionError:
        _unlock_tree(path_text)
        shutil.rmtree(path_text, onerror=retry)


def _copytree(source, destination):
    source_text = _fs_path(source)
    destination_text = _fs_path(destination)
    try:
        shutil.copytree(source_text, destination_text, ignore=_ignore)
    except (PermissionError, shutil.Error):
        _cleanup(destination)
        _unlock_tree(source)
        shutil.copytree(source_text, destination_text, ignore=_ignore)


def _now():
    return datetime.now(timezone.utc).isoformat()


class ReqCheckpointStore:
    def __init__(self, runs_dir):
        self.base = Path(runs_dir).resolve()
        self.root = _safe(self.base / ".req_checkpoints")
        self.lock = RLock()

    def target(self, run_id):
        if (not isinstance(run_id, str) or not re.fullmatch(r"[\w-]{1,128}", run_id)
                or re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", run_id, re.I)):
            raise ValueError("非法运行 ID")
        return _safe(self.base / run_id)

    def directory(self, run_id):
        self.target(run_id)
        return _safe(_safe(self.root) / run_id)

    def listing(self, run_id):
        with self.lock:
            index = _safe(self.directory(run_id) / "index.json")
            return read_json(index) if index.exists() else dict(
                run_id=run_id, active_checkpoint_id=None, checkpoints=[])

    def write_job_meta(self, run_id, job):
        with self.lock:
            data = {key: getattr(job, key) for key in JOB_FIELDS}
            data.update(schema_version=1, job_id=job.id, run_id=run_id, updated_at=_now(),
                        state="paused" if job.pause_requested else job.state)
            write_json(self.directory(run_id) / "job_meta.json", data)

    def read_job_meta(self, run_id):
        with self.lock:
            path = _safe(self.directory(run_id) / "job_meta.json")
            return read_json(path) if path.exists() else None

    def find(self, run_id, cid):
        if not isinstance(cid, str) or not re.fullmatch(r"rcp_[0-9a-f]{32}", cid):
            raise ValueError("非法检查点 ID")
        folder = _safe(self.directory(run_id) / cid)
        meta = read_json(_safe(folder / "meta.json"))
        if (meta.get("run_id") != run_id or meta.get("checkpoint_id") != cid
                or meta not in self.listing(run_id)["checkpoints"] or not _safe(folder / "files").is_dir()):
            raise ValueError("检查点与运行目录不匹配")
        return meta

    def create(self, run_id, stage="manual", name=None):
        if not isinstance(stage, str) or stage not in STAGES or (name is not None and not isinstance(name, str)):
            raise ValueError("非法存档阶段或名称")
        with self.lock:
            target = self.target(run_id)
            if not target.is_dir():
                raise FileNotFoundError(run_id)
            root = self.directory(run_id)
            cid = "rcp_" + uuid4().hex
            folder = root / cid
            files = folder / "files"
            folder.mkdir(parents=True)
            try:
                _copytree(target, files)
                job = self.read_job_meta(run_id) or {}
                if job:
                    write_json(folder / "job_meta.json", job)
                progress = job.get("live_progress", {})
                spec = read_json(files / "spec.json") if (files / "spec.json").exists() else {}
                summary = dict(phase=progress.get("phase"), round=progress.get("round", 0),
                               has_discussion=(files / "discussion").is_dir() or (files / "blackboard.json").exists(),
                               has_snapshot=(files / "snapshot.json").is_file(),
                               has_drafts=any(files.glob("drafts/*.json")), has_spec=bool(spec),
                               spec_version=spec.get("version"), answered_count=len(job.get("answers", {})))
                meta = dict(checkpoint_id=cid, run_id=run_id, stage=stage, scope="requirements",
                            kind=stage if stage in ("manual", "pre_rollback") else "auto",
                            name=name or STAGES[stage], created_at=_now(), summary=summary)
                write_json(folder / "meta.json", meta)
                index = self.listing(run_id)
                index["checkpoints"].append(meta)
                if stage != "pre_rollback":
                    index["active_checkpoint_id"] = cid
                write_json(root / "index.json", index)
                return meta
            except Exception:
                _cleanup(folder)
                raise

    def recover_all(self):
        with self.lock:
            for marker in self.root.glob("*/rollback.json"):
                self._recover(marker.parent.name)
            # 服务重启后，旧进程中仍在 running 的任务已不再执行，必须标为中断并把
            # 恢复入口留给现有 resume 流程，不能继续向前端显示为运行中。
            for meta_path in self.root.glob("*/job_meta.json"):
                try:
                    meta = read_json(meta_path)
                except (OSError, ValueError):
                    continue
                if not isinstance(meta, dict):
                    continue
                if meta.get("state") not in {"queued", "running", "awaiting_human"}:
                    continue
                meta["state"] = "interrupted"
                meta["interrupted_at"] = _now()
                meta["error"] = {
                    "code": "JOB_INTERRUPTED",
                    "message": "服务重启，上次活动请求已中断，可从现有检查点恢复",
                    "recoverable": True,
                }
                progress = meta.get("live_progress")
                if isinstance(progress, dict):
                    progress["active_roles"] = []
                    progress["current_action"] = "执行中断，等待从检查点恢复"
                try:
                    write_json(meta_path, meta)
                except OSError:
                    pass

    def _recover(self, run_id):
        root = self.directory(run_id)
        marker = _safe(root / "rollback.json")
        token = read_json(marker)["transaction"]
        if not re.fullmatch(r"txn_[0-9a-f]{32}", token):
            raise ValueError("非法回退事务")
        txn = _safe(root / token)
        target = self.target(run_id)
        old = _safe(txn / "old")
        if old.exists():
            if target.exists():
                replace_with_retry(target, txn / "discard")
            replace_with_retry(old, target)
        write_json(root / "index.json", read_json(txn / "index.json"))
        self._restore_job(root, txn)
        marker.unlink()
        _cleanup(txn)

    @staticmethod
    def _restore_job(root, source):
        path = _safe(source / "job_meta.json")
        if path.exists():
            write_json(root / path.name, read_json(path))
        else:
            (root / path.name).unlink(missing_ok=True)

    def restore(self, run_id, cid):
        with self.lock:
            root = self.directory(run_id)
            marker = root / "rollback.json"
            if marker.exists():
                self._recover(run_id)
            meta = self.find(run_id, cid)
            target = self.target(run_id)
            protection = self.create(run_id, "pre_rollback")
            txn = root / ("txn_" + uuid4().hex)
            txn.mkdir()
            try:
                _copytree(root / cid / "files", txn / "new")
                index = self.listing(run_id)
                write_json(txn / "index.json", index)
                self._restore_job(txn, root)
                write_json(marker, {"transaction": txn.name})
                replace_with_retry(target, txn / "old")
                replace_with_retry(txn / "new", target)
                self._restore_job(root, root / cid)
                index["active_checkpoint_id"] = cid
                write_json(root / "index.json", index)
                marker.unlink()
            except Exception:
                if marker.exists():
                    self._recover(run_id)
                raise
            finally:
                if not marker.exists():
                    _cleanup(txn)
            return dict(ok=True, run_id=run_id, checkpoint=meta, job_meta=self.read_job_meta(run_id),
                        pre_rollback_checkpoint_id=protection["checkpoint_id"])
