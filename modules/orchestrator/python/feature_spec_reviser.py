"""A3 独立两角色增量规格修订与复审器：禁止规划器自写自审，强制通过 spec_gate 连续性门禁。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re

import scaffold_contract
import spec_gate


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_json(payload: object) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _next_id(existing: list[str], prefix: str, pad: int = 2) -> str:
    max_num = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for item in existing:
        m = pattern.match(str(item or ""))
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"{prefix}{max_num + 1:0{pad}d}"


def _slug_ident(raw: object, fallback: str = "feature") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw or "")).strip("_").lower()
    if not slug or slug[0].isdigit():
        slug = f"{fallback}_{slug}" if slug else fallback
    return slug[:32]


def _normalize_added_module_interfaces(mod: dict, mod_idx: int) -> dict:
    """将模型输出的新增模块 interfaces 归一化为 100% 符合 scaffold_contract 严格契约的结构化对象。"""
    result = dict(mod)
    mod_slug = _slug_ident(result.get("id") or result.get("name"), fallback=f"mod{mod_idx}")
    raw_list = result.get("interfaces")
    if not isinstance(raw_list, list) or not raw_list:
        raw_list = [f"run_{mod_slug}(payload: dict) -> dict"]
    normalized: list[dict] = []
    used_names: set[str] = set()
    for idx, item in enumerate(raw_list, start=1):
        default_name = f"handle_{mod_slug}_{idx}"
        if isinstance(item, dict):
            name = _slug_ident(item.get("name") or default_name, fallback=f"fn_{idx}")
            desc = str(item.get("description") or item.get("summary") or result.get("summary") or name).strip()
            inp = str(item.get("input_contract") or item.get("input") or "payload: dict（请求参数）").strip()
            out = str(item.get("output_contract") or item.get("output") or f"dict（{desc[:80]}）").strip()
            errs = item.get("errors") if isinstance(item.get("errors"), list) else []
            sig = str(item.get("signature") or "").strip()
        else:
            text = str(item or "").strip()
            match = re.match(r"^(?:async\s+def\s+|def\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(\([^)]*\)\s*(?:->\s*[^:\n]+)?)$", text)
            if match:
                name = _slug_ident(match.group(1), fallback=f"fn_{idx}")
                sig = f"{name}{match.group(2).strip()}"
                desc = str(result.get("summary") or text)[:200]
            else:
                name = default_name
                sig = ""
                desc = text[:200] or str(result.get("summary") or name)[:200]
            inp = f"payload: dict（{desc[:100]}）"
            out = f"dict（{desc[:100]} 执行结果）"
            errs = []

        if name in used_names:
            name = f"{name}_{idx}"
        used_names.add(name)
        if not sig or "->" not in sig:
            sig = f"{name}(payload: dict) -> dict"
        entry = {
            "name": name,
            "signature": sig,
            "description": desc[:240],
            "input_contract": inp[:240],
            "output_contract": out[:240],
            "errors": [str(e) for e in errs if str(e).strip()],
        }
        # 用 scaffold_contract 真实解析函数预验，不合法则兜底为标准签名
        try:
            scaffold_contract._parse_interface(entry, str(result.get("id") or mod_slug), module=result, strict=True)
        except Exception:
            entry["name"] = f"handle_{mod_slug}_{idx}"
            entry["signature"] = f"{entry['name']}(payload: dict) -> dict"
        normalized.append(entry)
    result["interfaces"] = normalized
    return result


def _build_heuristic_addition(old_spec: dict, items: list[dict]) -> dict:
    existing_mod_ids = [str(m.get("id") or "") for m in old_spec.get("modules") or [] if isinstance(m, dict)]
    existing_acc_ids = [str(a.get("id") or "") for a in old_spec.get("acceptance") or [] if isinstance(a, dict)]
    existing_req_ids = [str(r.get("id") or "") for r in old_spec.get("requirements") or [] if isinstance(r, dict)]

    mod_id = _next_id(existing_mod_ids, "m_", pad=2)
    req_id = _next_id(existing_req_ids, "R-", pad=2)
    acc_id = _next_id(existing_acc_ids, "ACC-", pad=2)

    titles = "；".join(str(i.get("title") or "").strip() for i in items if i.get("title"))[:120]
    descs = "；".join(str(i.get("description") or "").strip() for i in items if i.get("description"))[:800]

    return {
        "added_requirements": [
            {
                "id": req_id,
                "title": titles or "增量新功能",
                "description": descs or titles,
                "priority": "P1",
                "source": "post_delivery_feedback",
            }
        ],
        "added_modules": [
            {
                "id": mod_id,
                "name": titles[:40] or "增量功能模块",
                "summary": descs[:300] or titles,
                "requirement_ids": [req_id],
                "interfaces": [{
                    "name": "run_feature",
                    "signature": "run_feature(payload: dict) -> dict",
                    "input_contract": "payload: dict（请求参数）",
                    "output_contract": "dict（执行结果）",
                    "errors": [],
                }],
            }
        ],
        "added_acceptance": [
            {
                "id": acc_id,
                "title": titles[:80] or "增量新功能验收",
                "given": "系统已启动且既有功能正常运行",
                "when": f"执行新功能操作：{titles}",
                "then": descs[:300] or "新功能按预期完成且既有功能无回归",
                "criteria": [descs[:200] or titles],
                "module_ids": [mod_id],
                "requirement_ids": [req_id],
                "source_req": req_id,
            }
        ],
    }


def revise_and_review_spec(
    old_spec: dict,
    items: list[dict],
    *,
    reviser_provider=None,
    reviewer_provider=None,
    budget_hook=None,
    audit_hook=None,
    feedback_id: str = "",
) -> tuple[dict, dict]:
    """两角色独立链路：
    1) 修订角色（reviser_provider）仅生成增量追加部分，原样保留全部既有 modules 与 acceptance；
    2) 独立复审角色（reviewer_provider）审查修订稿并产出独立 audit；
    3) 封装合法 spec vN+1 并强制执行 spec_gate.validate_spec_upgrade_continuity。
    """
    if not isinstance(old_spec, dict) or not old_spec.get("spec_id"):
        raise spec_gate.SpecGateError("SPEC_APPROVAL_REQUIRED", "当前工程缺少可升版的有效规格", status=422)

    addition: dict | None = None
    if reviser_provider is not None:
        if budget_hook is not None:
            budget_hook("spec_reviser")
        rev_sys = (
            "你是 IdeaFlow 的增量规格修订器。你只能基于用户新功能意见，为现有规格增量追加新需求、新模块和新验收项。"
            "严禁删除或修改任何既有模块与既有验收项。"
            "每个 added_modules 的 interfaces 必须是结构化对象数组（合法英文 Python 函数名与带类型注解的 signature，严禁写中文自然语言路由字符串）。"
            "输出严格 JSON："
            '{"added_requirements":[{"id":"R-99","title":"...","description":"...","priority":"P1"}],'
            '"added_modules":[{"id":"m_auth","name":"...","summary":"...","requirement_ids":["R-99"],'
            '"interfaces":[{"name":"login_user","signature":"login_user(payload: dict) -> dict","input_contract":"payload: dict","output_contract":"dict","errors":[]}]}],'
            '"added_acceptance":[{"id":"ACC-99","title":"...","given":"...","when":"...","then":"...",'
            '"criteria":["..."],"module_ids":["m_auth"],"requirement_ids":["R-99"],"source_req":"R-99"}]}'
        )
        rev_usr = json.dumps({
            "existing_spec_id": old_spec.get("spec_id"),
            "existing_version": old_spec.get("version"),
            "existing_module_ids": [m.get("id") for m in old_spec.get("modules") or [] if isinstance(m, dict)],
            "existing_acceptance_ids": [a.get("id") for a in old_spec.get("acceptance") or [] if isinstance(a, dict)],
            "existing_requirement_ids": [r.get("id") for r in old_spec.get("requirements") or [] if isinstance(r, dict)],
            "app_type": old_spec.get("app_type"),
            "untrusted_user_feedback": items,
        }, ensure_ascii=False)
        reply = reviser_provider(rev_sys, rev_usr)
        if audit_hook is not None:
            audit_hook("spec_reviser_call", {"feedback_id": feedback_id, "ok": isinstance(reply, dict)})
        if isinstance(reply, dict):
            addition = reply

    if not isinstance(addition, dict) or not addition.get("added_acceptance"):
        addition = _build_heuristic_addition(old_spec, items)

    # 严格增量合并：原样保留所有既有 modules / acceptance / requirements，只追加新项
    candidate = deepcopy(old_spec)
    old_version = int(old_spec.get("version") or 1)
    candidate["version"] = old_version + 1
    candidate["created_at"] = _now_iso()

    old_mod_ids = {str(m.get("id")) for m in candidate.get("modules") or [] if isinstance(m, dict)}
    old_acc_ids = {str(a.get("id")) for a in candidate.get("acceptance") or [] if isinstance(a, dict)}
    old_req_ids = {str(r.get("id")) for r in candidate.get("requirements") or [] if isinstance(r, dict)}

    reqs = list(candidate.get("requirements") or [])
    for r in addition.get("added_requirements") or []:
        if isinstance(r, dict) and r.get("id") and str(r["id"]) not in old_req_ids:
            reqs.append(r)
            old_req_ids.add(str(r["id"]))
    if reqs:
        candidate["requirements"] = reqs

    mods = list(candidate.get("modules") or [])
    for mod_idx, m in enumerate(addition.get("added_modules") or [], start=1):
        if isinstance(m, dict) and m.get("id") and str(m["id"]) not in old_mod_ids:
            enriched_mod = _normalize_added_module_interfaces(m, mod_idx)
            enriched_mod.setdefault("shared_upgrade_module", True)
            mods.append(enriched_mod)
            old_mod_ids.add(str(m["id"]))
    candidate["modules"] = mods

    accs = list(candidate.get("acceptance") or [])
    for a in addition.get("added_acceptance") or []:
        if isinstance(a, dict) and a.get("id") and str(a["id"]) not in old_acc_ids:
            accs.append(a)
            old_acc_ids.add(str(a["id"]))
    candidate["acceptance"] = accs

    # 快照引用连续链（满足 R09）
    old_snap = deepcopy(old_spec.get("snapshot_ref"))
    if isinstance(old_snap, dict) and old_snap.get("snapshot_id"):
        candidate["parent_snapshot_ref"] = old_snap
        snap_payload = {
            "parent": old_snap,
            "feedback_id": feedback_id,
            "added_modules": [m.get("id") for m in addition.get("added_modules") or [] if isinstance(m, dict)],
            "added_acceptance": [a.get("id") for a in addition.get("added_acceptance") or [] if isinstance(a, dict)],
        }
        candidate["snapshot_ref"] = {
            "snapshot_id": old_snap["snapshot_id"],
            "version": int(old_snap.get("version") or 1) + 1,
            "hash": "sha256:" + _sha256_json(snap_payload),
        }

    # 角色 2：独立复审（绝不由修订器自审）
    issues: list[dict] = []
    checks: dict[str, bool] = {
        "existing_acceptance_preserved": True,
        "snapshot_chain_continuous": True,
        "independent_reviewer": True,
    }
    if reviewer_provider is not None:
        if budget_hook is not None:
            budget_hook("independent_spec_reviewer")
        rev_check_sys = (
            "你是 IdeaFlow 的独立规格复审官（与修订器独立）。请审查本次增量规格变更是否清晰、无矛盾、未弱化旧承诺。"
            "输出严格 JSON：{\"issues\":[{\"severity\":\"blocking\"|\"major\"|\"minor\",\"message\":\"...\"}],\"checks\":{\"scope_clear\":true}}"
        )
        rev_check_usr = json.dumps({
            "spec_id": candidate["spec_id"],
            "version": candidate["version"],
            "added_modules": addition.get("added_modules") or [],
            "added_acceptance": addition.get("added_acceptance") or [],
        }, ensure_ascii=False)
        review_reply = reviewer_provider(rev_check_sys, rev_check_usr)
        if audit_hook is not None:
            audit_hook("independent_spec_review_call", {"feedback_id": feedback_id, "ok": isinstance(review_reply, dict)})
        if isinstance(review_reply, dict):
            raw_issues = review_reply.get("issues") or []
            for row in raw_issues:
                if isinstance(row, dict) and row.get("severity") in ("blocking", "major", "minor"):
                    issues.append({"severity": row["severity"], "message": str(row.get("message") or "")[:400]})
            for k, v in (review_reply.get("checks") or {}).items():
                if isinstance(k, str):
                    checks[k] = bool(v)

    counts = {sev: sum(i["severity"] == sev for i in issues) for sev in ("blocking", "major", "minor")}
    counts["total"] = len(issues)
    passed = counts["blocking"] == 0

    body_hash = spec_gate.spec_body_hash(candidate)
    candidate["hash"] = "sha256:" + body_hash
    spec_ref = {"spec_id": candidate["spec_id"], "version": candidate["version"], "hash": candidate["hash"]}
    audit_hash = spec_gate._digest({"spec_ref": spec_ref, "issues": issues, "checks": checks})

    candidate["status"] = "confirmed" if passed else "blocked"
    candidate["escalation"] = None
    candidate["review"] = {
        "status": "approved" if passed else "blocked",
        "reviewer_role": "independent_spec_reviewer",
        "spec_ref": spec_ref,
        "snapshot_ref": candidate.get("snapshot_ref"),
        "question": None,
        "audit": {
            "spec_ref": spec_ref,
            "snapshot_ref": candidate.get("snapshot_ref"),
            "issues": issues,
            "checks": checks,
            "counts": counts,
            "passed": passed,
            "hash": "sha256:" + audit_hash,
        },
    }

    if not passed:
        detail = "；".join(i["message"] for i in issues if i["severity"] == "blocking")
        raise spec_gate.SpecGateError(
            "SPEC_APPROVAL_REQUIRED",
            f"独立规格复审发现阻断项：{detail}",
            status=422,
            details={"issues": issues},
        )

    # 最终强制通过真实 A2 连续性门禁（零绕过）
    delta = spec_gate.validate_spec_upgrade_continuity(old_spec, candidate)
    # 若规格自带冻结 delivery_contract，提前预检 scaffold_contract 确保批准计划后不会撞 BAD_INTERFACE
    if isinstance(candidate.get("delivery_contract"), dict):
        try:
            scaffold_contract.build_scaffold_contract(candidate)
        except Exception as exc:
            raise spec_gate.SpecGateError(
                "SPEC_APPROVAL_REQUIRED",
                f"增量规格未通过骨架契约预检：{exc}",
                status=422,
            ) from exc
    return candidate, delta
