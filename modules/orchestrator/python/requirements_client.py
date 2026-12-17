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

    def _request(self, path, job_id=None):
        data = json.dumps({"job_id": job_id}).encode() if job_id else None
        req = Request(self.url + path, data, {"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=3) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 404 or (job_id and exc.code == 409):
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
        return self._request("/api/job/pause", job_id)

    def resume(self, job_id):
        return self._request("/api/job/resume", job_id)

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
