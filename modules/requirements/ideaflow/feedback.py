"""Version-bound human suggestions and isolated repair of their affected stages."""

from copy import deepcopy
import os
from pathlib import Path
import re
from shutil import copyfile
from threading import RLock, Thread

from .baseline import Baseline, acceptance_item_ids
from .contracts import ContractError
from .replay import append as append_replay
from .req_checkpoints import _cleanup, _copytree, _safe
from .resolutions import _answer_lock
from .revisions import upstream_compliance_problems
from .snapshot import load as load_snapshot
from .spec import build_spec, effort_for, load_spec, spec_binding_problems
from .storage import content_hash, now_iso, read_json, replace_with_retry, write_json


def _required(payload, key, limit):
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ContractError("INVALID_FIELD", f"{key} 必须填写且不能超过 {limit} 字", key)
    return value.strip()


def _ref(obj):
    return {"version": obj.version, "hash": obj.hash}


def _short_windows_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    try:
        import ctypes
        current = Path(path)
        missing: list[str] = []
        while not current.exists() and current != current.parent:
            missing.append(current.name)
            current = current.parent
        buffer = ctypes.create_unicode_buffer(1024)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(current), buffer, 1024)
        base = Path(buffer.value) if length and buffer.value else current
        for part in reversed(missing):
            base = base / part
        return base
    except Exception:  # noqa: BLE001 - 无短名支持时退回原路径
        return path


def next_version(root, artifact, current):
    versions = (int(path.stem.split(".v", 1)[1]) for path in root.glob(f"{artifact}.v*.json")
                if re.fullmatch(rf"{artifact}\.v\d+", path.stem))
    return max(current, max(versions, default=0)) + 1


def _baseline_checkpoint(root, snapshot):
    digest = (snapshot.publication or {}).get("baseline_hash")
    for path in sorted(root.glob("discussion/*/checkpoint.json")):
        state = read_json(_safe(path))
        data = state.get("board", {}).get("baseline") or {}
        if digest and data.get("hash") == digest and data.get("status") == "published":
            baseline = Baseline.from_json(data)
            gate = data.get("gate") or {}
            if (baseline.hash == digest and gate.get("passed")
                    and (gate.get("baseline_version"), gate.get("baseline_hash"))
                    == (baseline.version, digest)):
                return path, state, baseline
    raise ContractError("BASELINE_UNAVAILABLE", "快照缺少对应的已发布需求基线检查点", "snapshot")


def _analyze(root, payload):
    snapshot = load_snapshot(root / "snapshot.json")
    spec = load_spec(root) if (root / "spec.json").is_file() else None
    target = payload.get("target")
    if not isinstance(target, dict):
        raise ContractError("INVALID_FIELD", "请选择建议涉及的条目和字段", "target")
    artifact, field = target.get("artifact"), target.get("field")
    item_id = _required(target, "id", 80)
    text = _required(payload, "text", 3000)
    reason = _required(payload, "reason", 1000)
    actor = _required(payload, "actor", 80)
    expected = payload.get("expected")
    compare = snapshot if artifact == "snapshot" else spec
    if compare is None or not isinstance(expected, dict) or (
            type(expected.get("version")) is not int or expected != _ref(compare)):
        raise ContractError("STALE_VERSION", "目标产物版本已变化或不可用，请刷新后重新分析", "expected")
    if spec and (spec.snapshot_id, spec.snapshot_version, spec.snapshot_hash) != (
            snapshot.snapshot_id, snapshot.version, snapshot.hash):
        raise ContractError("STALE_VERSION", "当前规格与快照未对齐，请先完成该运行的修复", "snapshot")

    modules = spec.modules if spec else []
    if artifact == "snapshot" and field in ("text", "acceptance"):
        if snapshot.status != "confirmed":
            raise ContractError("BASELINE_UNAVAILABLE", "需求快照尚未通过发布门禁", "snapshot")
        _, _, baseline = _baseline_checkpoint(root, snapshot)
        row = baseline.requirement(item_id)
        requirements = {item_id}
        stage = "baseline"
        if field == "acceptance":
            accept_id = _required(target, "acceptance_id", 80)
            ids = acceptance_item_ids(row)
            if accept_id not in ids:
                raise ContractError("UNKNOWN_ITEM", "该需求没有选中的验收项", "target.acceptance_id")
            before = row[field][ids.index(accept_id)]
            target = {"artifact": artifact, "id": item_id, "field": field, "acceptance_id": accept_id}
        else:
            before = row[field]
            target = {"artifact": artifact, "id": item_id, "field": field}
        linked = [module["id"] for module in modules
                  if item_id in module.get("requirement_ids", [])]
        recheck = ["baseline", "snapshot", "features", "drafts", "review", "spec", "audit"]
        reused = ["clarification", "divergence"]
    elif artifact == "spec" and field in ("name", "responsibility"):
        if not all((root / name).is_file() for name in (
                "race.json", "review.json", "drafts/DRAFT-A.json", "drafts/DRAFT-B.json")):
            raise ContractError("DRAFTS_UNAVAILABLE", "规格缺少可复用的草案与评审记录", "spec")
        row = next((row for row in modules if row["id"] == item_id), None)
        if row is None:
            raise ContractError("UNKNOWN_ITEM", "找不到规格模块", "target.id")
        before = row.get(field) or ""
        target = {"artifact": artifact, "id": item_id, "field": field}
        requirements = set(row.get("requirement_ids") or [])
        linked = [item_id]
        stage = "spec"
        recheck = ["spec", "audit"]
        reused = ["discussion", "snapshot", "features", "drafts", "review"]
    else:
        raise ContractError("INVALID_FIELD", "请使用需求正文、验收条目或设计模块字段提交建议", "target.field")
    if before == text:
        raise ContractError("NO_CHANGE", "建议内容与当前字段相同", "text")
    if spec:
        for mapping in spec.mapping:
            if stage == "baseline" and mapping["requirement_id"] in requirements:
                linked.extend(mapping["module_ids"])
            elif stage == "spec" and item_id in mapping["module_ids"]:
                requirements.add(mapping["requirement_id"])
    acceptance = [row["id"] for row in spec.acceptance
                  if row.get("requirement_id") in requirements and row.get("id")] if spec else []
    if target.get("acceptance_id"):
        acceptance = [target["acceptance_id"]]
    return {
        "run_id": root.name, "snapshot": _ref(snapshot), "spec": _ref(spec) if spec else None,
        "target": target, "before": before, "text": text, "reason": reason, "actor": actor,
        "impact": {"stage": stage, "recheck": recheck, "reuse": reused,
                   "requirements": sorted(requirements), "modules": sorted(set(linked)),
                   "acceptance": acceptance},
    }


def _revise_checkpoint(source, work, suggestion):
    snapshot = load_snapshot(source / "snapshot.json")
    path, state, baseline = _baseline_checkpoint(source, snapshot)
    target = suggestion["target"]
    field, req_id = target["field"], target["id"]
    source_version = baseline.version
    issues = baseline._ensure_issue(
        role_id="human", round_no=1, requirement_id=req_id, field_name=field,
        kind="human_feedback", text=f"核对人工确认的 {req_id}.{field} 修订",
        consequence="需要核对新内容与现行约束、规则及验收是否一致",
        suggestion=suggestion["text"], severity="blocking",
        extra={"feedback_id": suggestion["id"], "reported_by": suggestion["actor"],
               "counterexample": f"原条目内容：{suggestion['before']}"})
    if not issues:
        raise ContractError("BASELINE_BUSY", "基线仍有该字段的待处理问题", "snapshot")
    patch = {"issue_id": issues[0]["id"], "requirement_id": req_id, "action": "accept",
             "reason": suggestion["reason"], "policy": "human_feedback"}
    if field == "acceptance":
        patch["acceptance_changes"] = [{"action": "update", "id": target["acceptance_id"],
                                        "text": suggestion["text"]}]
    else:
        patch["changes"] = {field: suggestion["text"]}
    result = baseline.apply_revisions([patch], round_no=1)
    if not result["applied"]:
        detail = (result["rejected"] or [{}])[0]
        raise ContractError(detail.get("code", "PATCH_REJECTED"),
                            detail.get("reason", "建议未能应用到需求基线"), "snapshot")
    baseline.status = "draft"
    baseline.stop_reason = ""
    baseline.gate = baseline.published_at = baseline.published_by = None
    baseline.budget = {key: deepcopy(baseline.budget[key]) for key in (
        "limit", "max_seconds", "max_total_calls", "discussion_mode", "skipped_substages")
        if key in baseline.budget}
    baseline.budget["human_feedback_scope"] = {
        "target_ref": f"{req_id}.{field}", "acceptance_id": target.get("acceptance_id", ""),
        "before": suggestion["before"], "after": suggestion["text"],
        "source_version": source_version, "issue_id": issues[0]["id"],
    }
    state["board"]["baseline"] = baseline.to_json()
    state["cache_path"] = str(work / "model_cache.json")
    checkpoint = work / path.relative_to(source)
    write_json(checkpoint, state)
    return checkpoint


def validate_baseline_feedback(target, published, suggestion):
    previous = load_snapshot(target / f"snapshot.v{suggestion['snapshot']['version']}.json")
    source_version = previous.publication["baseline_version"]
    source = read_json(target / f"baseline.v{source_version}.json")
    if source.get("hash") != previous.publication["baseline_hash"]:
        raise ContractError("SOURCE_BINDING_MISMATCH", "快照与历史基线的哈希不一致", "snapshot")
    patch = suggestion["target"]
    req_id, field = patch["id"], patch["field"]
    updated = Baseline.from_json(published)
    if (updated.constraints != source["constraints"] or
            [row for row in updated.requirements if row["id"] != req_id] !=
            [row for row in source["requirements"] if row["id"] != req_id]):
        raise ContractError("FEEDBACK_SCOPE_CHANGED", "复核认定需要修改关联范围外的需求或硬约束，请另提交建议", "baseline")
    row = updated.requirement(req_id)
    value = row[field]
    if field == "acceptance":
        ids = acceptance_item_ids(row)
        value = value[ids.index(patch["acceptance_id"])] if patch["acceptance_id"] in ids else None
        previous_req = next(item for item in source["requirements"] if item["id"] == req_id)
        old_acceptance = dict(zip(acceptance_item_ids(previous_req), previous_req["acceptance"]))
        new_acceptance = dict(zip(ids, row[field]))
        old_acceptance.pop(patch["acceptance_id"], None)
        new_acceptance.pop(patch["acceptance_id"], None)
        if (old_acceptance != new_acceptance or
                {k: v for k, v in row.items() if k != field} !=
                {k: v for k, v in previous_req.items() if k != field}):
            raise ContractError("FEEDBACK_SCOPE_CHANGED", "复核需要修改所选验收项之外的内容，请查看审查问题", "baseline")
    if value != suggestion["text"]:
        raise ContractError("FEEDBACK_NOT_RETAINED", "复核后的基线与确认的建议内容不同", "baseline")


def apply_spec_feedback(target, snapshot, drafts, reviews, features, claim_refs, suggestion):
    source_ref = suggestion["spec"]
    previous = load_spec(target / f"spec.v{source_ref['version']}.json") if source_ref else None
    if previous and _ref(previous) != source_ref:
        raise ContractError("SOURCE_BINDING_MISMATCH", "历史规格与建议绑定的版本不一致", "spec")
    field, row_id = suggestion["target"]["field"], suggestion["target"]["id"]
    design_only = suggestion["impact"]["stage"] == "spec"
    if design_only:
        spec = deepcopy(previous)
        binding_problems = spec_binding_problems(
            spec, snapshot, features=features, drafts=drafts)
        if binding_problems:
            raise ContractError("SOURCE_BINDING_MISMATCH",
                                "；".join(binding_problems), "spec")
        row = next(row for row in spec.modules if row["id"] == row_id)
        row[field] = suggestion["text"]
        if field == "name":
            spec.effort = effort_for(spec.modules)
        problems = upstream_compliance_problems(spec, snapshot, before=previous)
        if problems:
            raise ContractError("SPEC_SCOPE_CHANGED", "；".join(problems), "spec")
    else:
        spec = build_spec(snapshot, drafts, reviews, features=features, claim_refs=claim_refs)
    spec.version = next_version(target, "spec", previous.version if previous else 0)
    spec.created_at = now_iso()
    spec.status, spec.review, spec.escalation = "draft", None, None
    spec.revisions = [*(previous.revisions if previous else []), {
        "id": suggestion["id"], "version": spec.version, "action": "human_feedback",
        "actor": suggestion["actor"], "reason": suggestion["reason"], "at": now_iso(),
        "target": suggestion["target"], "old_text": suggestion["before"], "text": suggestion["text"],
        "source_run_id": suggestion["run_id"], "before": source_ref or {}, "after": _ref(spec),
    }]
    return spec


def _discussion_for_feedback(feed, feedback_id, source_version, source_event_seq):
    """Only expose records created or revisited by this repair."""
    reviews = [row for row in feed.get("reviews", []) if (row.get("baseline_version") or 0) > source_version]
    revisions = [row for row in feed.get("revisions", []) if (row.get("baseline_version") or 0) > source_version]
    issue_ids = {row.get("issue_id") for row in revisions}
    issue_ids.update(issue_id for row in reviews for issue_id in row.get("issue_ids") or [])
    issues = [row for row in feed.get("issues", []) if row.get("feedback_id") == feedback_id
              or row.get("id") in issue_ids or (row.get("opened_version") or 0) > source_version]

    def project(rows, fields):
        return [deepcopy({key: row[key] for key in fields if key in row}) for row in rows[-80:]]

    projected_issues = project(issues, ("id", "role", "text", "severity", "status", "requirement_id", "round"))
    for original, visible in zip(issues[-80:], projected_issues):
        verification = original.get("resolution") or original.get("last_verification") or {}
        if verification.get("note"):
            visible["verification_note"] = verification["note"]
            visible["verification_role"] = verification.get("verified_by") or verification.get("role")
    return {
        "stage": feed.get("stage"), "round": feed.get("round"),
        "stages": [row for row in feed.get("stages", []) if row.get("key") in {"critique", "respond", "gate"}],
        "reviews": project(reviews, ("role", "task_id", "baseline_version", "issue_ids", "reviewed_at", "round")),
        "issues": projected_issues,
        "revisions": project(revisions, ("id", "issue_id", "requirement_id", "action", "changed_fields",
                                        "reason", "created_at", "round", "verified")),
        "events": [row for row in feed.get("events", []) if (row.get("seq") or 0) > source_event_seq][-50:],
    }


class FeedbackStore:
    def __init__(self, checkpoints):
        self.checkpoints = checkpoints
        self.root = _safe(checkpoints.base / ".req_feedback")
        self.lock = RLock()
        self.running = set()

    def _directory(self, run_id):
        self.checkpoints.target(run_id)
        return _safe(_safe(self.root) / run_id)

    def _record(self, run_id, feedback_id):
        if not isinstance(feedback_id, str) or not re.fullmatch(r"FB-[0-9a-f]{16}", feedback_id):
            raise ContractError("UNKNOWN_FEEDBACK", "建议编号无效", "feedback_id")
        return _safe(_safe(self._directory(run_id) / feedback_id) / "suggestion.json")

    def _work_dir(self, result_run_id):
        target = self.checkpoints.target(result_run_id)
        # 临时工作目录保持短路径：结果运行名直接放在 .fbwork 下，避免长路径复制和归档失败。
        base = _short_windows_path(self.checkpoints.base)
        if len(str(base)) > len(str(self.checkpoints.base)):
            base = self.checkpoints.base
        work = _safe(base / ".fbwork" / target.name)
        return target, work

    def _read(self, path):
        result = read_json(path)
        if result["status"] == "running" and result["id"] not in self.running:
            published = self.checkpoints.target(result["result_run_id"])
            flow = published / "flow.json"
            if flow.is_file():
                self._finish(path, result, read_json(flow))
            else:
                result.update(status="interrupted", error="上次修复被中断，可使用同一建议重新开始")
                if "live_progress" in result:
                    result["live_progress"]["active_roles"] = []
                write_json(path, result)
        if ("discussion" not in result and result["impact"]["stage"] == "baseline"
                and result.get("started_at") and result["status"] != "running"):
            discussion = self._saved_discussion(path, result)
            if discussion is not None:
                result["discussion"] = discussion
                write_json(path, result)
        return result

    def _saved_discussion(self, path, result):
        target, work = self._work_dir(result["result_run_id"])
        roots = [target, work, *path.parent.glob(f"*/{target.name}")]
        for root in roots:
            for checkpoint in _safe(root).glob("discussion/*/checkpoint.json"):
                try:
                    state = read_json(_safe(checkpoint))
                except (OSError, ValueError):
                    continue
                baseline = (state.get("board") or {}).get("baseline") or {}
                origin = next((issue for issue in baseline.get("issues", [])
                               if issue.get("feedback_id") == result["id"]), None)
                if origin:
                    events = [event for event in state.get("events", [])
                              if event.get("ts", "") >= result["started_at"]]
                    return _discussion_for_feedback({**baseline, "events": events}, result["id"],
                                                    origin.get("opened_version") or 0, 0)
        return None

    def list(self, run_id):
        with self.lock:
            rows = [self._read(_safe(path)) for path in self._directory(run_id).glob("FB-*/suggestion.json")
                    if _safe(path.parent).is_dir()]
            current = self.checkpoints.target(run_id)
            seen = {current.name}
            while (flow_path := _safe(current / "flow.json")).is_file():
                try:
                    flow = read_json(flow_path)
                    origin = flow.get("feedback") if isinstance(flow, dict) else None
                    if not isinstance(origin, dict):
                        break
                    source = self.checkpoints.target(origin.get("source_run_id"))
                    if source.name in seen:
                        break
                    record_path = self._record(source.name, origin.get("id"))
                    if not record_path.is_file():
                        break
                    record = self._read(record_path)
                except (OSError, ValueError, ContractError):
                    break
                if (record.get("run_id") != source.name or record.get("id") != origin.get("id")
                        or record.get("result_run_id") != current.name
                        or record.get("status") not in {"passed", "blocked"}):
                    break
                rows.append(record)
                seen.add(source.name)
                current = source
            return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def analyze(self, source, payload):
        with self.lock, _answer_lock(source):
            result = _analyze(source, payload)
            token = content_hash(result)[:16]
            path = self._record(source.name, "FB-" + token)
            if path.is_file():
                return self._read(path)
            result.update(id="FB-" + token, status="analyzed", created_at=now_iso(),
                          result_run_id=f"{source.name[:105]}-fb-{token}")
            write_json(path, result)
            return result

    def start(self, source, feedback_id, get_agent):
        with self.lock, _answer_lock(source):
            path = self._record(source.name, feedback_id)
            record = self._read(path)
            if record["status"] not in {"analyzed", "failed", "interrupted"}:
                return record
            snapshot = load_snapshot(source / "snapshot.json")
            spec = load_spec(source) if (source / "spec.json").is_file() else None
            if (_ref(snapshot) != record["snapshot"] or (_ref(spec) if spec else None) != record["spec"]):
                raise ContractError("STALE_VERSION", "建议所依据的原版本已变化，请重新提交影响分析", "feedback_id")
            agent = get_agent()
            design_only = record["impact"]["stage"] == "spec"
            target, work = self._work_dir(record["result_run_id"])
            if work.exists():
                _cleanup(work)
            work.mkdir(parents=True)
            self._stage(source, work, design_only)
            checkpoint = None if design_only else _revise_checkpoint(source, work, record)
            record.pop("finished_at", None)
            record.update(status="running", started_at=now_iso(), error="", discussion=None, activity=[],
                          progress="", live_progress={"active_roles": [], "done_roles": [], "failed_roles": []})
            write_json(path, record)
            self.running.add(record["id"])
            try:
                Thread(target=self._execute, args=(path, deepcopy(record), work, target, checkpoint,
                                                   snapshot.raw_text, agent), daemon=True).start()
            except RuntimeError as error:
                self.running.discard(record["id"])
                record.update(status="failed", error="无法启动后台修复任务", finished_at=now_iso())
                write_json(path, record)
                raise ContractError("FEEDBACK_WORKER_FAILED", record["error"], "feedback_id") from error
            return record

    @staticmethod
    def _stage(source, work, design_only):
        if (source / "discussion").is_dir():
            _copytree(_safe(source / "discussion"), work / "discussion")
        names = {"replay.jsonl", "model_cache.json", "answers.json", "answers.v1.json", "proposal.md"}
        for pattern in ("snapshot.v*.json", "spec.v*.*", "baseline.v*.json", "prd.v*.md",
                        "audit.v*.json", "revision.v*.json", "human_question.v*.json"):
            names.update(path.name for path in source.glob(pattern))
        if design_only:
            _copytree(_safe(source / "drafts"), work / "drafts")
            names.update({"snapshot.json", "features.json", "features_state.json",
                          "race.json", "review.json", "baseline.json", "prd.md"})
        for name in sorted(names):
            path = _safe(source / name)
            if path.is_file():
                copyfile(path, work / name)

    def _execute(self, path, record, work, target, checkpoint, raw_text, agent):
        from .specflow import run

        def progress(message):
            with self.lock:
                record["progress"] = message
                record["activity"] = [*record["activity"][-39:], {"text": message, "ts": now_iso()}]
                write_json(path, record)

        try:
            state = read_json(checkpoint) if checkpoint else {}
            baseline = (state.get("board") or {}).get("baseline") or {}
            scope = (baseline.get("budget") or {}).get("human_feedback_scope") or {}
            source_version = scope.get("source_version", 0)
            source_event_seq = max((event.get("seq", 0) for event in state.get("events", [])), default=0)

            def on_progress(event):
                with self.lock:
                    live = record["live_progress"]
                    kind = event["type"]
                    if kind == "discussion_updated":
                        record["discussion"] = _discussion_for_feedback(
                            event["discussion"], record["id"], source_version, source_event_seq)
                    elif kind == "spec_step_start":
                        live["spec_step"] = event["spec_step"]
                        live["active_roles"] = []
                    elif kind == "spec_step_end":
                        live.setdefault("completed_spec_steps", []).append(event["spec_step"])
                    elif kind in {"substage_start", "substage_end", "role_start", "role_done", "role_failed"}:
                        live.update(substage=event["substage"], round=event.get("round"))
                        if kind == "substage_start":
                            live.update(active_roles=[], done_roles=[], failed_roles=[])
                            live["completed_substages"] = [stage for stage in live.get("completed_substages", [])
                                                           if stage != event["substage"]]
                        elif kind == "substage_end":
                            live["active_roles"] = []
                            live.setdefault("completed_substages", []).append(event["substage"])
                        else:
                            role = event["role"]
                            for key in ("active_roles", "done_roles", "failed_roles"):
                                live[key] = [item for item in live[key] if item != role]
                            role_status = {"role_start": "active_roles", "role_done": "done_roles", "role_failed": "failed_roles"}
                            live[role_status[kind]].append(role)
                    else:
                        return
                    write_json(path, record)

            append_replay(work, "discussion" if checkpoint else "spec", "human_feedback",
                          record["reason"], feedback_id=record["id"], source_run_id=record["run_id"])
            run(raw_text, target_dir=work, agent=agent, discuss=bool(checkpoint or (work / "features.json").is_file()),
                checkpoint=checkpoint, resume_artifacts=checkpoint is None, progress=progress,
                on_progress_event=on_progress, feedback=record)
            with self.lock:
                if target.exists():
                    raise ContractError("FEEDBACK_RESULT_EXISTS", "建议的结果运行已经存在", "feedback_id")
                replace_with_retry(work, target)
                self._finish(path, record, read_json(target / "flow.json"))
        except Exception as error:
            with self.lock:
                if (target / "flow.json").is_file() and not work.exists():
                    self._finish(path, record, read_json(target / "flow.json"))
                else:
                    record.update(status="failed", error=getattr(error, "message", str(error)), finished_at=now_iso())
                    record["live_progress"]["active_roles"] = []
                    write_json(path, record)
        finally:
            with self.lock:
                self.running.discard(record["id"])

    @staticmethod
    def _finish(path, record, flow):
        record.update(status="passed" if flow["status"] == "confirmed" else "blocked",
                      result=flow["spec"], finished_at=now_iso())
        if "live_progress" in record:
            record["live_progress"]["active_roles"] = []
        write_json(path, record)
