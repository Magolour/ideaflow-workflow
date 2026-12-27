"""A3 独立两角色增量规格修订与复审器：禁止规划器自写自审，强制通过 spec_gate 连续性门禁。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re

import file_scope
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

    existing_req_ids.extend(row["requirement_id"] for row in old_spec.get("mapping", []))
    mod_id = _next_id(existing_mod_ids, "m_feature", pad=2)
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
    production: bool | None = None,
    mock_compat: bool = False,
) -> tuple[dict, dict]:
    """两角色独立链路：
    1) 修订角色（reviser_provider）仅生成增量追加部分，原样保留全部既有 modules 与 acceptance；
    2) 独立复审角色（reviewer_provider）审查修订稿并产出独立 audit；
    3) 封装合法 spec vN+1 并强制执行 spec_gate.validate_spec_upgrade_continuity。
    """
    if not isinstance(old_spec, dict) or not old_spec.get("spec_id"):
        raise spec_gate.SpecGateError("SPEC_APPROVAL_REQUIRED", "当前工程缺少可升版的有效规格", status=422)

    def reject(message):
        raise spec_gate.SpecGateError("SPEC_APPROVAL_REQUIRED", message, status=422)

    if production is None:
        production = reviewer_provider is not None and reviser_provider is not None
    if production and (not callable(reviewer_provider) or not callable(reviser_provider)
                       or reviewer_provider == reviser_provider):
        reject("生产升版需要独立的修订和复审调用")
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
            '"added_modules":[{"id":"m_auth","name":"...","summary":"...","estimate_days":1,"requirement_ids":["R-99"],'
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
        if production:
            reject("修订器未返回增量验收")
        addition = _build_heuristic_addition(old_spec, items)

    # 严格增量合并：原样保留所有既有 modules / acceptance / requirements，只追加新项
    candidate = deepcopy(old_spec)
    old_version = int(old_spec.get("version") or 1)
    candidate["version"] = old_version + 1
    candidate["created_at"] = _now_iso()

    old_mod_ids = {str(m.get("id")) for m in candidate.get("modules") or [] if isinstance(m, dict)}
    old_acc_ids = {str(a.get("id")) for a in candidate.get("acceptance") or [] if isinstance(a, dict)}
    old_req_ids = {str(r.get("id")) for r in candidate.get("requirements") or [] if isinstance(r, dict)}

    # Legacy specifications may expose requirement IDs only through mapping.
    if not old_spec.get("requirements"):
        old_req_ids.update(row["requirement_id"] for row in old_spec["mapping"])
    addition = deepcopy(addition)
    for key, identifiers in (("added_requirements", old_req_ids), ("added_modules", old_mod_ids),
                             ("added_acceptance", old_acc_ids)):
        rows = addition.get(key)
        if not isinstance(rows, list) or not rows:
            reject(f"缺少 {key}")
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identifier, str) or not identifier.strip() or identifier in identifiers:
                reject(f"{key} 标识缺失或重复")
            identifiers.add(identifier)

    for request in addition["added_requirements"]:
        text = request.get("text") or request.get("description") or request.get("title")
        if not isinstance(text, str) or not text.strip():
            reject("新增需求缺少正文")
        request["text"] = text.strip()
    candidate.setdefault("requirements", []).extend(addition["added_requirements"])
    modules = {m["id"]: m for m in candidate["modules"]}
    occupied = [path for mod in modules.values() for path in mod["write_paths"]]
    added_ids = {m["id"] for m in addition["added_modules"]}
    for index, raw in enumerate(addition["added_modules"], 1):
        mod = _normalize_added_module_interfaces(raw, index)
        refs = mod.get("requirement_ids")
        if not isinstance(refs, list) or not refs or not set(refs) <= old_req_ids:
            reject("模块需求引用无效")
        summary = mod.pop("summary", None) or mod.get("name")
        paths = mod.get("write_paths") or [mod.get("deliverable") or f"src/{_slug_ident(mod['id'])}.py"]
        if (not isinstance(paths, list) or len(paths) != 1 or not isinstance(paths[0], str)
                or not paths[0].endswith(".py")):
            reject("新增模块必须绑定单个 Python 文件")
        try:
            path = file_scope.normalize(paths[0])
            if (len(path) > 240 or path.split("/")[0].casefold() in {"tests", "scripts"}
                    or (occupied and file_scope.overlaps([path], occupied))):
                reject("新增模块路径冲突")
        except ValueError as exc:
            reject(str(exc))
        occupied.append(path)
        mod.update(write_paths=[path], deliverable=path)
        for key, value in dict(responsibility=summary, decision_ids=[], estimate_days=None,
                               acceptance_items=[], depends_on=[], suggested_role="ai",
                               shared_upgrade_module=True).items():
            mod.setdefault(key, value)
        if mod["estimate_days"] is None:
            candidate["open_items"].append({"module_id": mod["id"], "field": "estimate_days"})
        modules[mod["id"]] = mod
        candidate["modules"].append(mod)
    for req in addition["added_requirements"]:
        mids = [m["id"] for m in addition["added_modules"] if req["id"] in m["requirement_ids"]]
        if not mids:
            reject("新增需求未映射到模块")
        candidate["mapping"].append(dict(requirement_id=req["id"], module_ids=mids, decision_ids=[]))

    for raw in addition["added_acceptance"]:
        mids = raw.get("module_ids")
        if not isinstance(mids, list) or not mids or not set(mids) <= old_mod_ids:
            reject("验收模块引用无效")
        linked = {rid for mid in mids for rid in modules[mid]["requirement_ids"]}
        refs = set(raw.get("requirement_ids", []))
        refs.update(raw[key] for key in ("source_req", "requirement_id") if key in raw)
        if mock_compat and not production and len(linked) == 1 and refs - old_req_ids:
            refs = linked
        if len(refs) != 1 or not refs <= old_req_ids or not refs <= linked:
            reject("验收需求引用无效")
        criterion = raw.get("criterion") or raw.get("then") or "；".join(raw.get("criteria", []))
        verify = raw.get("verify") or raw.get("when")
        if not criterion or not verify:
            reject("新增验收缺少判定标准或验证动作")
        acc = {k: v for k, v in raw.items() if k not in
               ("source_req", "requirement_ids", "title", "given", "when", "then", "criteria")}
        acc.update(requirement_id=next(iter(refs)), criterion=criterion, verify=verify)
        if raw.get("given"):
            acc.setdefault("preconditions", [raw["given"]])
        if raw.get("criteria"):
            acc.setdefault("raw", "；".join(raw["criteria"]))
        candidate["acceptance"].append(acc)
        for mid in mids:
            if mid in added_ids:
                modules[mid]["acceptance_items"].append(f"{acc['id']}：{criterion}")

    if any(not modules[mid]["acceptance_items"] for mid in added_ids):
        reject("新增模块没有关联验收")
    # 快照引用连续链（满足 R09）
    old_snap = deepcopy(old_spec.get("snapshot_ref"))
    if isinstance(old_snap, dict) and old_snap.get("snapshot_id"):
        candidate["parent_snapshot_ref"] = old_snap
        snap_payload = {
            "parent": old_snap,
            "feedback_id": feedback_id,
            "addition": addition,
        }
        candidate["snapshot_ref"] = {
            "snapshot_id": old_snap["snapshot_id"],
            "version": int(old_snap.get("version") or 1) + 1,
            "hash": "sha256:" + _sha256_json(snap_payload),
        }

    # 角色 2：独立复审（绝不由修订器自审）
    required = ("existing_acceptance_preserved", "snapshot_chain_continuous", "independent_reviewer")
    issues = []
    checks = dict.fromkeys(required, True)
    checks["independent_reviewer"] = reviewer_provider is not None
    for field in ("review", "hash", "escalation"):
        candidate.pop(field, None)
    candidate["status"] = "draft"
    if reviewer_provider is not None:
        if budget_hook is not None:
            budget_hook("independent_spec_reviewer")
        prompt = ("你是独立规格复审官。比较父规格摘要与本次增量候选稿，核查：新增需求是否来自用户反馈、快照链是否连续、"
                  "既有模块与既有验收是否完整保留（无删改）、新增模块接口与新增验收是否清晰可测。"
                  "返回严格 JSON，逐项据实判断，仅在存在真正阻断问题时拒绝。通过格式为 " +
                  json.dumps(dict(verdict="approved", checks=checks, issues=[], blocking=0,
                                  removed_modules=[], production_eligible=True)))
        old_mod_list = [m.get("id") for m in old_spec.get("modules") or [] if isinstance(m, dict)]
        old_acc_list = [a.get("id") for a in old_spec.get("acceptance") or [] if isinstance(a, dict)]
        old_req_list = [r.get("id") for r in old_spec.get("requirements") or [] if isinstance(r, dict)]
        cand_mod_list = [m.get("id") for m in candidate.get("modules") or [] if isinstance(m, dict)]
        cand_acc_list = [a.get("id") for a in candidate.get("acceptance") or [] if isinstance(a, dict)]
        cand_req_list = [r.get("id") for r in candidate.get("requirements") or [] if isinstance(r, dict)]
        removed_mods = [mid for mid in old_mod_list if mid not in set(cand_mod_list)]
        review_payload = {
            "previous": {
                "spec_id": old_spec.get("spec_id"),
                "version": old_spec.get("version"),
                "app_type": old_spec.get("app_type"),
                "snapshot_ref": old_spec.get("snapshot_ref"),
                "module_ids": old_mod_list,
                "requirement_ids": old_req_list,
                "acceptance_count": len(old_acc_list),
            },
            "candidate": {
                "spec_id": candidate.get("spec_id"),
                "version": candidate.get("version"),
                "parent_snapshot_ref": candidate.get("parent_snapshot_ref"),
                "snapshot_ref": candidate.get("snapshot_ref"),
                "module_ids": cand_mod_list,
                "requirement_ids": cand_req_list,
                "acceptance_count": len(cand_acc_list),
                "open_items": candidate.get("open_items") or [],
                "added_requirements": addition["added_requirements"],
                "added_modules": [modules[mid] for mid in added_ids if mid in modules],
                "added_acceptance": addition["added_acceptance"],
            },
            "deterministic_diff": {
                "existing_modules_preserved": not removed_mods,
                "removed_modules": removed_mods,
                "existing_acceptance_preserved": set(old_acc_list) <= set(cand_acc_list),
                "snapshot_chain_continuous": (
                    candidate.get("parent_snapshot_ref") == old_spec.get("snapshot_ref")
                    if isinstance(old_spec.get("snapshot_ref"), dict) else True
                ),
            },
            "feedback": items,
        }
        reply = reviewer_provider(prompt, json.dumps(review_payload, ensure_ascii=False))
        if audit_hook is not None:
            audit_hook("independent_spec_review_call", {"feedback_id": feedback_id,
                       "reviewer_role": "independent_spec_reviewer", "ok": isinstance(reply, dict)})
        if not isinstance(reply, dict) or not isinstance(reply.get("checks"), dict):
            reject("复审结果无效")
        issues = reply.get("issues")
        if not isinstance(issues, list) or any(not isinstance(row, dict) or
                row.get("severity") not in ("blocking", "major", "minor") for row in issues):
            reject("复审问题列表无效")
        if any(value is not True for value in reply["checks"].values()):
            reject("复审检查未通过")
        if production and (reply.get("verdict") != "approved"
                           or any(reply["checks"].get(k) is not True for k in required)
                           or type(reply.get("blocking")) is not int or reply["blocking"] != 0
                           or reply.get("removed_modules") != []
                           or reply.get("production_eligible") is not True):
            diag = (
                f"verdict={reply.get('verdict')!r}, blocking={reply.get('blocking')!r}, "
                f"removed_modules={reply.get('removed_modules')!r}, "
                f"production_eligible={reply.get('production_eligible')!r}"
            )
            if issues:
                diag += ", issues=" + json.dumps(issues[:2], ensure_ascii=False)[:240]
            reject(f"生产复审未明确通过（{diag}）")
        checks.update(reply["checks"])
    checks["production_eligible"] = production is True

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
        "reviewer_role": "independent_spec_reviewer" if production else "offline",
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
        detail = "；".join(str(i.get("message", "")) for i in issues if i["severity"] == "blocking")
        raise spec_gate.SpecGateError(
            "SPEC_APPROVAL_REQUIRED",
            f"独立规格复审发现阻断项：{detail}",
            status=422,
            details={"issues": issues},
        )

    # 最终强制通过真实 A2 连续性门禁（零绕过）
    delta = spec_gate.validate_spec_upgrade_continuity(old_spec, candidate)
    if delta["removed_modules"] or not delta["added_acceptance_ids"]:
        reject("增量规格连续性检查失败")
    delta["production_eligible"] = production is True
    errors = scaffold_contract.validate_contract(candidate, "spec.schema.json")
    if errors:
        reject(errors[0])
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
