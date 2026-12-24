"""放行与当前正文、快照和审查一致的规格。"""

import hashlib
import json
import re


class SpecGateError(RuntimeError):
    def __init__(self, code, message, *, status=409, details=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}


_MISMATCH_TEXT = {
    "spec_ref_invalid": "规格缺少 spec_id/version/hash 或格式不合法",
    "audit_missing": "审查记录缺少 audit 字段",
    "review_spec_ref": "review.spec_ref 与规格自身的 spec_id/version/hash 不一致",
    "review_snapshot_ref": "review.snapshot_ref 与规格的快照引用不一致",
    "body_hash": "正文与 hash 字段不一致：粘贴或编辑过正文，需要重新出品规格",
    "audit": "审查记录的引用、问题列表或 audit.hash 与正文不匹配",
}


def _digest(payload):
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def spec_body_hash(spec):
    metadata = {"hash", "status", "created_at", "revisions", "escalation", "review"}
    return _digest({key: value for key, value in spec.items() if key not in metadata})


def _spec_ref(spec):
    return {key: spec.get(key) for key in ("spec_id", "version", "hash")}


def _valid_ref(ref, id_key):
    return (
        isinstance(ref, dict)
        and set(ref) == {id_key, "version", "hash"}
        and isinstance(ref[id_key], str) and bool(ref[id_key])
        and type(ref["version"]) is int and ref["version"] > 0
        and isinstance(ref["hash"], str) and re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", ref["hash"]) is not None
    )


def validate_spec_review(spec):
    review = spec.get("review")
    if not isinstance(review, dict) or review.get("status") == "draft":
        raise SpecGateError("SPEC_APPROVAL_REQUIRED", "请提交已完成审查的规格")
    expected = _spec_ref(spec)
    snapshot = spec.get("snapshot_ref")
    audit = review.get("audit")
    computed = spec_body_hash(spec)
    details = {"expected": expected, "actual": review.get("spec_ref"),
               "computed_hash": computed}
    reason = None
    if not _valid_ref(expected, "spec_id") or not _valid_ref(snapshot, "snapshot_id"):
        reason = "spec_ref_invalid"
    elif not isinstance(audit, dict):
        reason = "audit_missing"
    elif review.get("spec_ref") != expected:
        reason = "review_spec_ref"
    elif review.get("snapshot_ref") != snapshot:
        reason = "review_snapshot_ref"
    elif expected["hash"].removeprefix("sha256:") != computed:
        reason = "body_hash"
    if reason:
        raise SpecGateError("SPEC_AUDIT_MISMATCH", _MISMATCH_TEXT.get(reason, "规格与审查记录不匹配"),
                            details={**details, "reason": reason})

    issues, checks = audit.get("issues"), audit.get("checks")
    audit_hash = audit.get("hash")
    audit_computed = _digest({"spec_ref": expected, "issues": issues, "checks": checks}) \
        if isinstance(issues, list) and isinstance(checks, dict) else None
    audit_reason = None
    if audit.get("spec_ref") != expected:
        audit_reason = "audit_spec_ref"
    elif audit.get("snapshot_ref") != snapshot:
        audit_reason = "audit_snapshot_ref"
    elif not isinstance(issues, list) or any(
            not isinstance(issue, dict) or issue.get("severity")
            not in ("blocking", "major", "minor") for issue in issues):
        audit_reason = "audit_issues"
    elif not isinstance(checks, dict):
        audit_reason = "audit_checks"
    elif not isinstance(audit_hash, str) or (
            audit_hash.removeprefix("sha256:") != (audit_computed or "")):
        audit_reason = "audit_hash"
    if audit_reason:
        raise SpecGateError("SPEC_AUDIT_MISMATCH", _MISMATCH_TEXT["audit"],
                            details={**details, "reason": audit_reason,
                                     "audit_hash": audit_hash,
                                     "audit_computed": audit_computed})

    counts = {severity: sum(issue["severity"] == severity for issue in issues)
              for severity in ("blocking", "major", "minor")}
    counts["total"] = len(issues)
    passed = counts["blocking"] == 0
    if audit.get("counts") != counts or audit.get("passed") is not passed:
        raise SpecGateError("SPEC_AUDIT_MISMATCH", "审查计数或结论与问题列表不匹配",
                            details=details)

    question = review.get("question")
    status = review.get("status")
    if question is not None and (
            not isinstance(question, dict) or not question.get("id")
            or not question.get("question") or question.get("spec_ref") != expected
            or question.get("snapshot_ref") != snapshot):
        raise SpecGateError("SPEC_AUDIT_MISMATCH", "人工问题与当前规格或快照不匹配",
                            details=details)

    if (passed and question is None and spec.get("escalation") is None
            and (status, spec.get("status")) == ("approved", "confirmed")):
        return
    if (not passed and question
            and (status, spec.get("status")) == ("awaiting_human", "awaiting_human")
            and spec.get("escalation") == question):
        raise SpecGateError("SPEC_HUMAN_REQUIRED", "规格需要人工决策，复审通过后请重新提交",
                            details={"question": question, "audit": audit})
    if (not passed and question is None and spec.get("escalation") is None
            and (status, spec.get("status")) == ("blocked", "blocked")):
        raise SpecGateError("SPEC_BLOCKED_NO_QUESTION", "规格审查有阻断，暂无可提交的人工问题",
                            status=422, details={"audit": audit})
    raise SpecGateError("SPEC_STATE_MISMATCH", "规格状态与审查结论不一致",
                        details={"audit": audit})


def validate_spec_upgrade_continuity(old_spec: dict, new_spec: dict, *,
                                     allow_approved_amendment: bool = False) -> dict:
    def reject(message):
        raise SpecGateError('SPEC_APPROVAL_REQUIRED', message, status=422)

    def index(spec, key):
        result = {}
        for row in spec.get(key, []):
            identifier = row.get('id') if isinstance(row, dict) else None
            if not isinstance(identifier, str) or not identifier.strip() or identifier in result:
                reject(f'{key} 标识缺失或重复')
            result[identifier] = row
        return result

    if (not isinstance(new_spec, dict) or new_spec.get('spec_id') != old_spec.get('spec_id')
            or new_spec.get('version') != old_spec['version'] + 1):
        reject('必须提交同一规格的下一版本')
    validate_spec_review(new_spec)
    parent, current = old_spec.get('snapshot_ref'), new_spec['snapshot_ref']
    if not _valid_ref(parent, 'snapshot_id') or (current != parent and (
            new_spec.get('parent_snapshot_ref') != parent or
            (current['snapshot_id'] == parent['snapshot_id'] and current['version'] <= parent['version']))):
        reject('需求快照未连续引用上一版本及其哈希')
    before, after = index(old_spec, 'acceptance'), index(new_spec, 'acceptance')
    old, new = index(old_spec, 'modules'), index(new_spec, 'modules')
    if before.keys() - after.keys():
        reject('不可移除已有验收承诺')
    amended = {key for key in before if _digest(before[key]) != _digest(after[key])}
    approval = new_spec.get('amendment_approval')
    authorized = (allow_approved_amendment and isinstance(approval, dict)
                  and isinstance(approval.get('approved_by'), str) and approval['approved_by'].strip()
                  and approval.get('approved', True) is True)
    marked = new_spec.get('amended_acceptance_ids', [])
    if amended and not (authorized and isinstance(marked, list) and amended.issubset(marked)):
        reject(f'验收承诺或来源变更未经上游审批：{sorted(amended)}')
    source_keys = ('source_req', 'requirement_id', 'requirement_ids', 'source_hash',
                   'source_ref', 'snapshot_ref', 'requirement_refs', 'source_requirement_ids')
    for key in old.keys() & new.keys():
        if any(old[key].get(field) != new[key].get(field) for field in source_keys):
            if not authorized or key not in approval.get('amended_module_ids', []):
                reject(f'模块 {key} 的需求来源变更未经审批')
    return dict(added_modules=sorted(new.keys() - old.keys()),
                modified_modules=sorted(key for key in old.keys() & new.keys() if old[key] != new[key]),
                removed_modules=sorted(old.keys() - new.keys()),
                added_acceptance_ids=sorted(after.keys() - before.keys()),
                preserved_acceptance_ids=sorted(before.keys() - amended),
                amended_acceptance_ids=sorted(amended))



def attach_local_review(spec, audit, run_id):
    """从本次需求模块写出的审查文件补齐旧版输出，外部导入不走此路径。"""
    expected = _spec_ref(spec)
    snapshot = spec.get("snapshot_ref")
    question = spec.get("escalation")
    if question:
        question = {**question, "spec_ref": expected, "snapshot_ref": snapshot, "run_id": run_id}
    review_status, spec_status = ("approved", "confirmed") if audit.get("passed") is True else (
        ("awaiting_human", "awaiting_human") if question else ("blocked", "blocked"))
    review = {"status": review_status, "spec_ref": expected, "snapshot_ref": snapshot,
              "audit": audit, "question": question}
    return {**spec, "status": spec_status, "escalation": question, "review": review}
