"""Small 8011 control client. Once a live job is observed, fail closed."""
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ACTIVE = {"queued", "running", "awaiting_human"}


class RequirementsClient:
    def __init__(self, url=None):
        if url is None:
            url = os.getenv("IDEAFLOW_REQ_URL", "http://127.0.0.1:8011")
        self.url = url.rstrip("/")

    def _request(self, path, payload=None, method=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(self.url + path, data, {"Content-Type": "application/json"}, method=method)
        try:
            with urlopen(req, timeout=15 if path.startswith("/api/req/") else 3) as response:
                return json.load(response)
        except HTTPError as exc:
            if ((exc.code == 404 and path.startswith(("/api/job?", "/api/req/checkpoints")))
                    or (path in ("/api/job/pause", "/api/job/resume") and exc.code in (404, 409))):
                return None
            raise RuntimeError("需求服务请求失败") from exc
        except URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                raise ConnectionRefusedError from exc
            raise RuntimeError("需求服务不可达") from exc
        except (OSError, ValueError) as exc:
            raise RuntimeError("无法确认需求任务状态") from exc

    def status(self, job_id):
        if not self.url:
            return None
        result = self._request("/api/job?" + urlencode({"id": job_id}))
        return result["job"] if result else None

    def pause(self, job_id):
        return self._request("/api/job/pause", {"job_id": job_id})

    def resume(self, job_id):
        return self._request("/api/job/resume", {"job_id": job_id})

    def list_checkpoints(self, run_id):
        if not self.url:
            return None
        try:
            return self._request("/api/req/checkpoints?" + urlencode({"run_id": run_id}))
        except ConnectionRefusedError:
            return None

    def create_checkpoint(self, run_id, stage="manual", name=None):
        if not self.url:
            return None
        try:
            result = self._request("/api/req/checkpoints", dict(run_id=run_id, stage=stage, name=name))
        except ConnectionRefusedError:
            return None
        return result["checkpoint"] if result else None

    def rollback(self, run_id, checkpoint_id):
        try:
            result = self._request("/api/req/rollback", dict(run_id=run_id, checkpoint_id=checkpoint_id))
        except ConnectionRefusedError as exc:
            raise RuntimeError("需求服务不可达，无法回退") from exc
        if not result or not result.get("ok") or result.get("checkpoint", {}).get("checkpoint_id") != checkpoint_id:
            raise RuntimeError("需求服务未确认回退")
        return result

    def resume_run(self, run_id, **options):
        return self._request("/api/job/resume_run", dict(run_id=run_id, **options))

    def wait_quiescent(self, job_id, timeout):
        deadline = time.monotonic() + timeout
        while True:
            job = self.status(job_id)
            if not job or job["state"] not in ACTIVE:
                return True
            if job.get("pause_requested") and job.get("quiescent"):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.1, remaining))
