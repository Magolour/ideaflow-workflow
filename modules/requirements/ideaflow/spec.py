"""设计规格：把两份评审后的草案整合成可追溯、可审查的规格对象。

整合不是平均：以加权得分高的草案为基线，只采纳“不违反约束且在剩余预算内”
的差异项；每一条采纳或不采纳都写明理由，未满足的需求转为待决项。
"""

from __future__ import annotations

import builtins
import json
import keyword
import re

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .constraints import assess_constraint, deadline_days, forbidden_subjects, introduces_subject, shares_topic
from .contracts import ContractError
from .drafts import Draft
from .estimate import pert
from .snapshot import Snapshot
from .storage import content_hash, now_iso, read_json, write_json

SPEC_STATUS = ("draft", "awaiting_human", "confirmed", "blocked")
MAX_MODULES = 12

_SHARED_RESOURCE_MODULE_KEYS = (
    "shared_resources", "shared_resource", "resources", "data_contract",
    "shared_data", "shared_contracts", "consumes_resources",
    "depends_on_resources",
)
_SHARED_RESOURCE_OWNER_KEYS = (
    "owner_module", "owner", "maintainer", "maintainer_module", "provider",
    "resource_owner", "provider_module", "owned_by",
)
_SHARED_RESOURCE_CONTRACT_KEYS = (
    "contract", "schema", "definition", "contract_definition", "model",
    "schema_definition",
)
_SHARED_RESOURCE_INTERFACE_KEYS = (
    "access_interface", "interface", "interfaces", "interface_name",
    "access", "api", "access_contract",
)


def _resource_id_of(value: Any, fallback: str = "") -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("id", "resource_id", "name", "resource", "key"):
            text = str(value.get(key) or "").strip()
            if text:
                return text
    return fallback.strip()


def _resource_rows(value: Any) -> list[Any]:
    if isinstance(value, dict):
        if any(key in value for key in ("id", "resource_id", "name", "resource", "key")):
            return [value]
        return [{**deepcopy(item), "id": str(key)} if isinstance(item, dict)
                else {"id": str(key), "name": str(item)}
                for key, item in value.items()]
    if isinstance(value, list):
        return value
    return [value]


def _resource_dict(value: Any, *, default_module: str = "",
                   source: str = "") -> dict[str, Any] | None:
    if isinstance(value, str):
        rid = value.strip()
        return {"id": rid, "name": rid, "declared_by": default_module,
                "source": source} if rid else None
    if not isinstance(value, dict):
        return None
    rid = str(value.get("resource_id") or value.get("id") or value.get("name")
              or value.get("resource") or "").strip()
    name = str(value.get("name") or rid).strip()
    if not rid and not name:
        return None
    kind = str(value.get("kind") or value.get("resource_kind")
               or value.get("type") or "").strip()
    owner = ""
    for key in _SHARED_RESOURCE_OWNER_KEYS:
        raw = value.get(key)
        if isinstance(raw, str) and raw.strip():
            owner = raw.strip()
            break
        if key in {"owner", "owned_by"} and raw is True:
            owner = default_module
            break
    if not owner and default_module and not (
            value.get("uses") or value.get("consumer") or value.get("consumes")
            or value.get("consumer_module") or value.get("uses_resource")
            or str(value.get("role") or "").lower() in {"consumer", "uses", "use", "dependent"}):
        owner = default_module
    if not owner and isinstance(value.get("owner"), dict):
        owner = str(value["owner"].get("module") or value["owner"].get("id") or "").strip()
    version = str(value.get("contract_version") or value.get("version") or "").strip()
    contract_hash = str(value.get("contract_hash") or value.get("schema_hash")
                        or value.get("hash") or "").strip()
    interface_values: list[str] = []
    for key in _SHARED_RESOURCE_INTERFACE_KEYS:
        raw = value.get(key)
        if isinstance(raw, str) and raw.strip():
            interface_values.append(raw.strip())
        elif isinstance(raw, list):
            interface_values.extend(str(item).strip() for item in raw if str(item).strip())
        elif isinstance(raw, dict):
            name_text = str(raw.get("name") or raw.get("id") or raw.get("signature") or "").strip()
            if name_text:
                interface_values.append(name_text)
    contract_definition: Any = None
    for key in _SHARED_RESOURCE_CONTRACT_KEYS:
        if key in value and value.get(key) not in (None, "", [], {}):
            contract_definition = deepcopy(value[key])
            break
    if not contract_hash and contract_definition not in (None, "", [], {}):
        contract_hash = content_hash(contract_definition)
    consumers = value.get("consumers") or value.get("consumer_modules") or []
    if isinstance(consumers, str):
        consumers = [consumers]
    consumer_ids = [str(item).strip() for item in consumers if str(item).strip()]
    if default_module and owner and default_module != owner and default_module not in consumer_ids:
        consumer_ids.append(default_module)
    return {
        "id": rid or name,
        "name": name or rid,
        "kind": kind,
        "owner_module": owner,
        "contract_version": version,
        "contract_hash": contract_hash,
        "contract_definition": contract_definition,
        "interfaces": list(dict.fromkeys(interface_values)),
        "consumers": list(dict.fromkeys(consumer_ids)),
        "declared_by": default_module,
        "source": source,
    }


def collect_shared_resources(payload: Any, *,
                             include_declarations: bool = False) -> list[dict[str, Any]]:
    """汇总规格中显式声明的共享资源契约（不依赖具体数据库或模块编号）。"""
    if isinstance(payload, Spec):
        modules = deepcopy(payload.modules)
        contract = deepcopy(payload.delivery_contract or {})
        top_level = getattr(payload, "shared_resources", None)
    elif isinstance(payload, dict):
        modules = deepcopy(payload.get("modules") or [])
        contract = deepcopy(payload.get("delivery_contract") or {})
        top_level = payload.get("shared_resources")
    else:
        return []
    declarations: list[dict[str, Any]] = []
    raw_contract = contract.get("shared_resources") if isinstance(contract, dict) else None
    for item in _resource_rows(raw_contract) if raw_contract is not None else []:
        parsed = _resource_dict(item, source="delivery_contract")
        if parsed:
            declarations.append(parsed)
    for item in _resource_rows(top_level) if top_level is not None else []:
        parsed = _resource_dict(item, source="spec")
        if parsed:
            declarations.append(parsed)
    known_modules = {
        str(module.get("id") or ""): module for module in modules
        if isinstance(module, dict) and module.get("id")
    }
    for module in modules:
        if not isinstance(module, dict):
            continue
        module_id = str(module.get("id") or "")
        for key in _SHARED_RESOURCE_MODULE_KEYS:
            raw = module.get(key)
            if raw is None:
                continue
            for row in _resource_rows(raw):
                parsed = _resource_dict(row, default_module=module_id,
                                        source=f"module:{module_id}")
                if parsed:
                    declarations.append(parsed)
        for interface in module.get("interfaces") or []:
            if not isinstance(interface, dict):
                continue
            raw = None
            for key in ("shared_resource", "resource_id", "resource",
                        "resource_contract", "consumes_resource",
                        "provides_resource", "uses_resource"):
                value = interface.get(key)
                if value is not None and not isinstance(value, bool):
                    raw = value
                    break
            if raw is None:
                if not any(interface.get(key) for key in (
                        "uses_resource", "consumes_resource", "provides_resource",
                        "uses", "consumes", "provides", "owns")):
                    continue
                raw = str(interface.get("resource_name") or interface.get("name") or "")
            if not raw:
                continue
            if isinstance(raw, dict):
                merged = deepcopy(raw)
                merged.setdefault("name", interface.get("name") or "")
                if interface.get("uses") or interface.get("consumes"):
                    merged.setdefault("uses", True)
                if interface.get("provides") or interface.get("owns"):
                    merged.setdefault("owner", True)
                for key in ("resource_id", "resource_version", "resource_hash",
                            "resource_kind", "resource_owner", "owner_module",
                            "contract", "version", "hash"):
                    if key in interface and key not in merged:
                        merged[key] = interface.get(key)
                parsed = _resource_dict(merged, default_module=module_id,
                                        source=f"interface:{module_id}:{interface.get('name') or ''}")
            else:
                merged = {"id": str(raw)}
                for key in ("resource_version", "resource_hash", "resource_kind",
                            "resource_owner", "owner_module", "contract",
                            "version", "hash"):
                    if key in interface:
                        merged[key] = interface.get(key)
                if interface.get("uses") or interface.get("consumes") or interface.get("uses_resource"):
                    merged["uses"] = True
                if interface.get("provides") or interface.get("owns") or interface.get("provides_resource"):
                    merged["owner"] = True
                parsed = _resource_dict(merged, default_module=module_id,
                                        source=f"interface:{module_id}:{interface.get('name') or ''}")
            if parsed:
                if not parsed.get("interfaces") and interface.get("name"):
                    parsed["interfaces"] = [str(interface["name"])]
                declarations.append(parsed)
    grouped: dict[str, dict[str, Any]] = {}
    for declaration in declarations:
        key = declaration["id"].strip().lower()
        if not key:
            continue
        resource = grouped.setdefault(key, {
            "id": declaration["id"], "name": declaration["name"],
            "kind": declaration["kind"],
            "owner_module": "", "contract_version": "",
            "contract_hash": "", "access_interface": "",
            "contract_definition": None,
            "consumers": [], "declarations": [],
        })
        resource["declarations"].append(declaration)
        if declaration["kind"] and not resource["kind"]:
            resource["kind"] = declaration["kind"]
        if declaration["name"] and resource["name"] == resource["id"]:
            resource["name"] = declaration["name"]
        if declaration["owner_module"] and not resource["owner_module"]:
            resource["owner_module"] = declaration["owner_module"]
        if declaration["contract_version"] and not resource["contract_version"]:
            resource["contract_version"] = declaration["contract_version"]
        if declaration["contract_hash"] and not resource["contract_hash"]:
            resource["contract_hash"] = declaration["contract_hash"]
        if (declaration.get("contract_definition") is not None
                and resource.get("contract_definition") is None):
            resource["contract_definition"] = deepcopy(declaration["contract_definition"])
        if declaration["interfaces"] and not resource["access_interface"]:
            resource["access_interface"] = declaration["interfaces"][0]
        for consumer in declaration["consumers"]:
            if consumer and consumer != resource["owner_module"] and consumer not in resource["consumers"]:
                resource["consumers"].append(consumer)
    result = list(grouped.values())
    for resource in result:
        resource["interfaces"] = list(dict.fromkeys(
            iface for decl in resource["declarations"] for iface in decl.get("interfaces") or []))
        resource["consumer_modules"] = list(resource["consumers"])
        resource["required"] = True
        if not resource.get("owner_module"):
            owners = [decl.get("owner_module") for decl in resource["declarations"]
                      if decl.get("owner_module")]
            resource["owner_module"] = owners[0] if owners else ""
        if include_declarations:
            resource["declarations"] = [
                {key: decl.get(key) for key in (
                    "id", "name", "kind", "owner_module", "contract_version",
                    "contract_hash", "contract_definition", "interfaces",
                    "consumers", "declared_by", "source")}
                for decl in resource["declarations"]
            ]
        else:
            del resource["declarations"]
    return result


def validate_shared_resource_contracts(payload: Any) -> list[dict[str, Any]]:
    """校验共享资源维护方唯一、访问接口存在、引用版本/契约一致。"""
    if isinstance(payload, Spec):
        module_ids = {str(row.get("id") or "") for row in payload.modules
                      if isinstance(row, dict) and row.get("id")}
        modules = deepcopy(payload.modules)
    elif isinstance(payload, dict):
        modules = deepcopy(payload.get("modules") or [])
        module_ids = {str(row.get("id") or "") for row in modules
                      if isinstance(row, dict) and row.get("id")}
    else:
        return []
    issues: list[dict[str, Any]] = []
    resources = collect_shared_resources(payload, include_declarations=True)
    module_by_id = {str(row.get("id") or ""): row for row in modules
                    if isinstance(row, dict) and row.get("id")}
    for resource in resources:
        rid = str(resource.get("id") or "")
        declarations = resource.get("declarations") or []
        owners = sorted({str(decl.get("owner_module") or "").strip()
                         for decl in declarations
                         if str(decl.get("owner_module") or "").strip()})
        if len(owners) > 1:
            issues.append({
                "type": "SHARED_RESOURCE_CONFLICT", "resource_id": rid,
                "module_ids": owners,
                "message": f"共享资源 {rid} 存在多个维护方：{'、'.join(owners)}",
                "evidence": {"resource": rid, "owners": owners,
                             "declarations": declarations},
            })
        if not owners:
            issues.append({
                "type": "SHARED_RESOURCE_OWNER_MISSING", "resource_id": rid,
                "module_ids": [],
                "message": f"共享资源 {rid} 没有明确维护方",
                "evidence": {"resource": rid, "declarations": declarations},
            })
            continue
        missing_owners = [owner for owner in owners if owner not in module_ids]
        if missing_owners:
            issues.append({
                "type": "SHARED_RESOURCE_OWNER_MISSING", "resource_id": rid,
                "module_ids": missing_owners,
                "message": f"共享资源 {rid} 的维护方不存在：{'、'.join(missing_owners)}",
                "evidence": {"resource": rid, "owners": missing_owners},
            })
        interfaces = [str(item) for item in resource.get("interfaces") or [] if str(item)]
        if not interfaces:
            owner_row = module_by_id.get(owners[0]) or {}
            owner_interfaces = [
                str(item.get("name") or "") for item in owner_row.get("interfaces") or []
                if isinstance(item, dict) and item.get("name")
            ]
            if not owner_interfaces:
                issues.append({
                    "type": "SHARED_RESOURCE_INTERFACE_MISSING", "resource_id": rid,
                    "module_ids": owners[:1],
                    "message": f"共享资源 {rid} 没有说明访问接口",
                    "evidence": {"resource": rid, "owners": owners[:1]},
                })
        signatures: dict[str, list[str]] = {}
        versions: dict[str, list[str]] = {}
        hashes: dict[str, list[str]] = {}
        for decl in declarations:
            version = str(decl.get("contract_version") or "").strip()
            digest = str(decl.get("contract_hash") or "").strip()
            declared_by = str(decl.get("declared_by") or decl.get("owner_module") or "?")
            if version:
                versions.setdefault(version, []).append(declared_by)
                signatures.setdefault(version, []).append(declared_by)
            if digest:
                hashes.setdefault(digest, []).append(declared_by)
                signatures.setdefault(digest, []).append(declared_by)
        if len(versions) > 1 or len(hashes) > 1:
            issues.append({
                "type": "SHARED_RESOURCE_CONTRACT_CONFLICT", "resource_id": rid,
                "module_ids": owners,
                "message": (f"共享资源 {rid} 的契约/版本不一致："
                            + "；".join(f"{label}（{', '.join(sorted(set(mods)))}）"
                                       for label, mods in signatures.items())),
                "evidence": {"resource": rid, "versions": versions,
                             "hashes": hashes, "declarations": declarations},
            })
        for consumer in resource.get("consumers") or []:
            if consumer and consumer not in module_ids:
                issues.append({
                    "type": "SHARED_RESOURCE_CONTRACT_CONFLICT", "resource_id": rid,
                    "module_ids": [consumer],
                    "message": f"共享资源 {rid} 的引用模块不存在：{consumer}",
                    "evidence": {"resource": rid, "consumer": consumer},
                })
    return issues


def attach_shared_resources(contract: dict[str, Any], modules: list[dict[str, Any]],
                            *, declared: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """把显式共享资源契约放进交付契约；没有声明时不强制新增资源。"""
    payload = {"modules": modules, "delivery_contract": contract}
    resources = collect_shared_resources(payload)
    if declared:
        canonical = collect_shared_resources(
            {"delivery_contract": {"shared_resources": declared}})
        by_id = {str(row.get("id") or ""): row for row in resources}
        merged: list[dict[str, Any]] = []
        for resource in canonical:
            base = by_id.pop(str(resource.get("id") or ""), {})
            combined = {**base, **resource}
            for key in ("name", "kind", "owner_module", "contract_version", "contract_hash",
                        "contract_definition", "access_interface", "interfaces",
                        "consumers", "consumer_modules"):
                if not combined.get(key) and base.get(key):
                    combined[key] = deepcopy(base.get(key))
            merged.append(combined)
        merged.extend(by_id.values())
        resources = merged
    if not resources and not (contract or {}).get("shared_resources"):
        return contract
    result = deepcopy(contract)
    result["shared_resources"] = resources
    return result


def _norm_ref(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip().lower()


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if isinstance(value, dict):
        value = list(value.keys())
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _path_like(value: Any) -> bool:
    text = str(value or "").strip().replace("\\", "/")
    if not text or any(ch in text for ch in " \t\r\n<>*?|"):
        return False
    if re.match(r"^(?:[A-Za-z]:|/|~|https?://)", text):
        return False
    if ".." in text.split("/"):
        return False
    return bool("/" in text or re.search(r"\.[A-Za-z0-9]{1,8}$", text)
                or re.fullmatch(r"[A-Za-z0-9_.-]+/?", text))


def _clean_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _normalize_parameters(raw: dict[str, Any]) -> list[dict[str, Any]]:
    params = raw.get("parameters", raw.get("params", raw.get("inputs")))
    rows: list[dict[str, Any]] = []
    if isinstance(params, dict):
        for name, value in params.items():
            if isinstance(value, dict):
                rows.append({"name": str(name), **deepcopy(value)})
            else:
                rows.append({"name": str(name), "type": str(value or "")})
        return rows
    if isinstance(params, list):
        for item in params:
            if isinstance(item, dict):
                row = deepcopy(item)
                row["name"] = str(row.get("name") or row.get("key") or "").strip()
                row.setdefault("type", str(row.get("datatype") or ""))
                rows.append(row)
            elif str(item).strip():
                text = str(item).strip()
                if ":" in text:
                    name, _, kind = text.partition(":")
                    rows.append({"name": name.strip(), "type": kind.strip()})
                else:
                    rows.append({"name": text, "type": ""})
        return rows
    input_text = str(raw.get("input") or raw.get("input_contract") or "").strip()
    if input_text:
        for part in [item.strip() for item in input_text.split(",") if item.strip()]:
            name, sep, kind = part.partition(":")
            rows.append({"name": name.strip(), "type": kind.strip() if sep else ""})
    return rows


def _normalize_returns(raw: dict[str, Any]) -> dict[str, Any] | None:
    value = (raw.get("returns") if "returns" in raw else
             raw.get("return") if "return" in raw else
             raw.get("return_structure") if "return_structure" in raw else
             raw.get("returns_structure") if "returns_structure" in raw else
             raw.get("output_structure") if "output_structure" in raw else None)
    if isinstance(value, dict):
        return deepcopy(value) if value else None
    if isinstance(value, str) and value.strip():
        return {"type": value.strip(), "description": value.strip()}
    if value is not None and not isinstance(value, (list, tuple)):
        return {"type": str(value)}
    output_text = str(raw.get("output") or raw.get("output_contract") or "").strip()
    if output_text:
        return {"description": output_text}
    return None


def _normalize_errors(raw: dict[str, Any]) -> tuple[list[str], Any, bool]:
    defined = "errors" in raw or "error_semantics" in raw or "errors_semantics" in raw
    value = raw.get("errors") if "errors" in raw else (
        raw.get("error_semantics") if "error_semantics" in raw else raw.get("errors_semantics"))
    semantics = deepcopy(value)
    messages: list[str] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                bits = [str(item.get(key) or "").strip() for key in
                        ("condition", "when", "case", "message", "result", "code")]
                bits = [bit for bit in bits if bit]
                if bits:
                    messages.append("：".join(bits[:2]))
            elif str(item).strip():
                messages.append(str(item).strip())
    elif isinstance(value, str) and value.strip():
        messages.append(value.strip())
    elif isinstance(value, dict) and value:
        semantics = [value]
        for key, item in value.items():
            messages.append(f"{key}：{item}")
    return messages, semantics, defined


def normalize_design_interface(raw: Any, *, module: dict[str, Any],
                               acceptance_by_req: dict[str, list[str]] | None = None,
                               operation_hint: str = "") -> dict[str, Any] | None:
    """把方案设计中的接口归一化为执行兼容字段，同时保留业务/参数/返回/错误语义。"""
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or raw.get("function") or raw.get("interface_name") or "").strip()
    operation = str(raw.get("operation") or raw.get("business_operation")
                    or raw.get("purpose") or raw.get("description") or operation_hint).strip()
    if not name and operation:
        name = operation
    if not name and not operation:
        return None
    parameters = _normalize_parameters(raw)
    parameters_declared = any(key in raw for key in ("parameters", "params", "inputs"))
    returns = _normalize_returns(raw)
    errors, semantics, errors_defined = _normalize_errors(raw)
    caller = str(raw.get("caller") or raw.get("called_by") or raw.get("consumer")
                 or raw.get("invoked_by") or "").strip()
    refs = _str_list(raw.get("requirement_ids") or raw.get("requirement_refs"))
    if not refs:
        refs = _str_list(module.get("requirement_ids"))
    constraint_refs = _str_list(raw.get("constraint_refs") or raw.get("constraint_ids"))
    acceptance_ids = _str_list(raw.get("acceptance_ids") or raw.get("acc_ids")
                               or raw.get("acceptance_refs"))
    if not acceptance_ids and acceptance_by_req:
        for ref in refs:
            for acc_id in acceptance_by_req.get(ref, []):
                if acc_id not in acceptance_ids:
                    acceptance_ids.append(acc_id)
    if not caller:
        caller = "调用方"
    input_text = str(raw.get("input") or "").strip()
    output_text = str(raw.get("output") or "").strip()
    if not input_text and parameters:
        input_text = ", ".join(
            f"{str(item.get('name') or '')}: {str(item.get('type') or '')}".strip(": ")
            for item in parameters)
    elif not input_text and parameters_declared and not parameters:
        input_text = "无参数"
    if not output_text and returns:
        output_text = str(returns.get("type") or returns.get("description")
                          or returns.get("structure") or returns)
    input_contract = str(raw.get("input_contract") or "").strip() or input_text
    output_contract = str(raw.get("output_contract") or "").strip() or str(
        (returns or {}).get("description") or output_text)
    signature = str(raw.get("signature") or "").strip()
    if not signature and (parameters or parameters_declared):
        args = ", ".join(
            f"{str(item.get('name') or '')}: {str(item.get('type') or 'Any')}"
            if item.get("type") else str(item.get("name") or "")
            for item in parameters)
        ret_type = str((returns or {}).get("type") or "Any")
        signature = f"{name}({args}) -> {ret_type}"
    if signature and parameters:
        typed = {}
        for match in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([^,)\n]+)", signature):
            typed[match.group(1).strip()] = match.group(2).strip()
        for item in parameters:
            if isinstance(item, dict) and not str(item.get("type") or "").strip():
                item["type"] = typed.get(str(item.get("name") or ""), "")
    result = {
        "name": name,
        "operation": operation,
        "caller": caller,
        "signature": signature,
        "input": input_text,
        "output": output_text,
        "input_contract": input_contract,
        "output_contract": output_contract,
        "errors": errors,
        "error_semantics": semantics,
        "parameters": parameters,
        "parameters_declared": parameters_declared,
        "returns": returns,
        "requirement_ids": refs,
        "constraint_refs": constraint_refs,
        "acceptance_ids": acceptance_ids,
        "error_defined": errors_defined,
    }
    for key in ("called_by", "invoked_by", "notes", "description"):
        if raw.get(key) not in (None, "", [], {}):
            result[key] = deepcopy(raw.get(key))
    return result


_PLACEHOLDER_INTERFACE = re.compile(r"^handle\d+$", re.I)
_PLACEHOLDER_SIGNATURE = re.compile(r"handle\d+\s*\(\s*payload\s*:\s*str\s*\)\s*->\s*str", re.I)


def interface_is_placeholder(row: Any) -> bool:
    if not isinstance(row, dict):
        return True
    name = str(row.get("name") or "").strip()
    signature = str(row.get("signature") or "").strip()
    if _PLACEHOLDER_INTERFACE.match(name) or _PLACEHOLDER_SIGNATURE.search(signature):
        return True
    if (str(row.get("input") or "").strip().lower() == "payload: str"
            and str(row.get("output") or "").strip() in {"str", "字符串", "文本"}
            and not row.get("operation")):
        return True
    return False


def _design_module_refs(row: dict[str, Any]) -> list[str]:
    return _str_list(row.get("requirement_ids") or row.get("requirement_refs"))


def _design_dependency_refs(row: dict[str, Any]) -> list[str]:
    refs: list[str] = []
    for field in ("depends_on", "calls", "callers", "uses", "uses_resources",
                  "depends_on_resources"):
        for item in _str_list(row.get(field)):
            if item not in refs:
                refs.append(item)
    return refs


def _normalize_delivery_rows(raw: Any, *, kind: str = "artifact",
                             default_required: bool = True) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, dict):
        if any(key in raw for key in ("path", "target", "file", "dir", "directory", "location")):
            raw = [raw]
        else:
            rows = []
            for key, value in raw.items():
                if isinstance(value, dict):
                    rows.append({"kind": key or kind, **deepcopy(value)})
                elif isinstance(value, list):
                    rows.extend({"kind": key or kind, "path": str(item)}
                                for item in value if str(item).strip())
                elif value:
                    rows.append({"kind": key or kind, "path": str(value)})
            raw = rows
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            path = _clean_path(item)
            if path:
                rows.append({"kind": kind, "path": path, "required": default_required,
                             "runtime_generated": False})
            continue
        if not isinstance(item, dict):
            continue
        row = deepcopy(item)
        path = (row.get("path") or row.get("target") or row.get("file")
                or row.get("dir") or row.get("directory") or row.get("location"))
        if path not in (None, ""):
            row["path"] = _clean_path(path)
        if not row.get("kind"):
            row["kind"] = row.get("type") or row.get("category") or row.get("label") or kind
        if "required" not in row:
            row["required"] = bool(default_required and not row.get("optional"))
        row["required"] = bool(row["required"])
        runtime = (row.get("runtime_generated") is True or row.get("generated_at_runtime") is True
                   or row.get("generated") is True)
        row["runtime_generated"] = runtime
        covers = row.get("covers") or row.get("categories") or row.get("required_artifacts")
        if isinstance(covers, list) and covers and not str(row.get("category") or "").strip():
            for category in covers:
                if str(category).strip():
                    rows.append({**deepcopy(row), "category": str(category).strip()})
        else:
            rows.append(row)
    return rows


def normalize_deliverables(design: dict[str, Any],
                           modules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """归一化实际工程路径清单，区分必需文件与运行时生成文件。"""
    raw = design.get("deliverables")
    if raw is None:
        raw = {}
    result: dict[str, Any] = {
        "entry": "", "required": [], "pages": [], "static_assets": [],
        "seed_data": [], "runtime_generated": [],
    }
    if isinstance(raw, dict):
        result["entry"] = _clean_path(raw.get("entry") or raw.get("launch_entry")
                                      or raw.get("start_entry") or raw.get("entry_path") or "")
        for field in ("required", "paths", "deliverables", "artifacts", "files",
                      "path_list", "targets"):
            result["required"].extend(_normalize_delivery_rows(raw.get(field), kind="artifact"))
        pages = raw.get("pages") or raw.get("routes") or raw.get("page_routes")
        result["pages"].extend(_normalize_delivery_rows(pages, kind="page"))
        static = (raw.get("static_assets") or raw.get("assets") or raw.get("resources")
                  or raw.get("static"))
        result["static_assets"].extend(_normalize_delivery_rows(static, kind="static_asset"))
        seed = raw.get("seed_data") or raw.get("initial_data") or raw.get("seed")
        result["seed_data"].extend(_normalize_delivery_rows(seed, kind="seed_data"))
        runtime = (raw.get("runtime_generated") or raw.get("generated_at_runtime")
                   or raw.get("runtime_files"))
        result["runtime_generated"].extend(
            _normalize_delivery_rows(runtime, kind="runtime_generated",
                                     default_required=False))
        for row in result["runtime_generated"]:
            row["runtime_generated"] = True
            row["required"] = False
        if not result["required"] and raw.get("entry") and _path_like(raw.get("entry")):
            result["required"].append({
                "kind": "entry", "category": "用户启动入口",
                "path": result["entry"], "required": True, "runtime_generated": False,
            })
        for key in ("notes", "source", "layout", "startup", "wiring",
                    "entry_module", "backend_module", "connection"):
            if raw.get(key) not in (None, "", [], {}):
                result[key] = deepcopy(raw[key])
    elif isinstance(raw, list):
        result["required"].extend(_normalize_delivery_rows(raw, kind="artifact"))
    for module in modules or []:
        if isinstance(module, dict) and module.get("deliverables"):
            result["required"].extend(_normalize_delivery_rows(module.get("deliverables"),
                                                              kind="artifact"))
    # 去重并保留顺序。
    def dedupe(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[tuple] = set()
        kept = []
        for row in rows:
            key = (str(row.get("path") or ""), str(row.get("route") or ""),
                   str(row.get("category") or ""))
            if key in seen or not str(row.get("path") or "").strip():
                continue
            seen.add(key)
            kept.append(row)
        return kept
    for key in ("required", "pages", "static_assets", "seed_data", "runtime_generated"):
        result[key] = dedupe(result[key])
    return result


def _deliverables_complete(payload: dict[str, Any]) -> bool:
    entry = str((payload or {}).get("entry") or "").strip()
    if entry and not _path_like(entry):
        return False
    required = (payload or {}).get("required") or []
    if required and not all(_path_like(row.get("path")) for row in required
                            if isinstance(row, dict)):
        return False
    pages = (payload or {}).get("pages") or []
    if pages and not all(_path_like(row.get("path")) for row in pages if isinstance(row, dict)):
        return False
    return bool(entry or required or pages)


def design_gap_rows(design: dict[str, Any]) -> list[dict[str, Any]]:
    raw = design.get("design_gaps")
    if raw is None:
        raw = design.get("open_items") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in raw:
        was_text = isinstance(item, str)
        if was_text:
            item = {"question": item}
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or item.get("text")
                       or item.get("description") or "").strip()
        if not question:
            continue
        blocking = item.get("blocking")
        if blocking is None:
            if was_text:
                blocking = False
            else:
                category = str(item.get("category") or item.get("kind") or "").strip().lower()
                blocking = category not in {"optional_enhancement", "suggestion", "optional"}
        row = {
            "question": question,
            "impact": _str_list(item.get("impact") or item.get("requirement_ids")
                                or item.get("requirement_refs")),
            "blocking": bool(blocking),
            "candidates": deepcopy(item.get("candidates") or []),
            "origin": "design",
            "resolution": item.get("resolution"),
        }
        for key in ("id", "scope", "severity", "category", "target_refs", "verification"):
            if item.get(key) not in (None, "", [], {}):
                row[key] = deepcopy(item[key])
        rows.append(row)
    return rows


def _link_interface_acceptance(modules: list[dict[str, Any]],
                               acceptance: list[dict[str, Any]]) -> None:
    acceptance_ids = [str(row.get("id") or "") for row in acceptance if row.get("id")]
    by_req: dict[str, list[str]] = {}
    by_module: dict[str, list[str]] = {}
    for row in acceptance:
        rid = str(row.get("id") or "")
        if not rid:
            continue
        by_req.setdefault(str(row.get("requirement_id") or ""), []).append(rid)
        for module_id in row.get("module_ids") or []:
            by_module.setdefault(str(module_id), []).append(rid)
    for module in modules:
        module_acc = list(dict.fromkeys(by_module.get(str(module.get("id") or ""), [])))
        for interface in module.get("interfaces") or []:
            if not isinstance(interface, dict):
                continue
            if not interface.get("requirement_ids"):
                interface["requirement_ids"] = list(module.get("requirement_ids") or [])
            acc = _str_list(interface.get("acceptance_ids"))
            for req_id in interface.get("requirement_ids") or []:
                for acc_id in by_req.get(str(req_id), []):
                    if acc_id in acceptance_ids and acc_id not in acc:
                        acc.append(acc_id)
            if not acc:
                acc = list(module_acc)
            interface["acceptance_ids"] = [acc_id for acc_id in acc if acc_id in acceptance_ids]


def _build_design_contract(base_draft: Draft, design: dict[str, Any], *,
                           module_bindings: dict[str, dict[str, Any]],
                           unresolved: list[dict[str, Any]],
                           contract: dict[str, Any],
                           canonical: dict[str, Any] | None = None,
                           conversion_errors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    canonical = canonical if isinstance(canonical, dict) else {}
    resources = (canonical.get("shared_resources")
                 if canonical else design.get("shared_resources")) or []
    errors = list(conversion_errors or canonical.get("conversion_errors") or [])
    return {
        "schema_version": 2,
        "source": str(design.get("source") or ("draft_design" if design else "missing")),
        "has_design": bool(design),
        "conversion_protocol_version": DESIGN_CONVERSION_VERSION,
        "conversion": {
            "protocol_version": DESIGN_CONVERSION_VERSION,
            "status": "failed" if errors else "ok",
            "errors": deepcopy(errors),
        },
        "design": deepcopy(canonical),
        "module_bindings": deepcopy(module_bindings),
        "unresolved_calls": deepcopy(unresolved),
        "deliverables": deepcopy(contract.get("deliverables") or {}),
        "shared_resources": deepcopy(resources),
        "design_gaps": deepcopy(design_gaps_for_contract(design)),
    }


def design_gaps_for_contract(design: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "question": row.get("question"),
        "blocking": bool(row.get("blocking")),
        "requirement_ids": list(row.get("impact") or []),
    } for row in design_gap_rows(design)]

VALUE_ORDER = ("搜索", "支付", "发布", "收藏", "评价", "自提")
FEATURE_ALIASES = {"支付": ("支付", "付款", "结算"), "搜索": ("搜索", "检索"),
                   "发布": ("发布", "上传"), "收藏": ("收藏", "关注")}
FEATURE_KEYWORD_GROUPS: tuple[tuple[str, ...], ...] = (
    ("录入", "发布", "新建", "创建", "登记", "上传"),
    ("检索", "搜索", "查找", "查询", "筛选", "列表"),
    ("详情", "查看", "浏览", "预览"),
    ("提交", "审批", "审核", "通过", "驳回"),
    ("通知", "提醒", "消息", "推送"),
    ("统计", "导出", "报表", "汇总", "记录"),
    ("支付", "付款", "结算", "成交"),
    ("收藏", "关注", "订阅"),
    ("自提", "约见", "线下", "面交"),
    ("签到", "扫码"),
    ("报名", "组队", "团队", "协作"),
    ("时长", "认定"),
    ("活动",),
)

INTERFACES: dict[str, list[dict[str, str]]] = {
    "发布": [{"name": "publishBook", "caller": "发布页",
              "input": "{title, price, contact}", "output": "bookId"}],
    "搜索": [{"name": "searchBooks", "caller": "列表页",
              "input": "{keyword, sort}", "output": "Book[]"}],
    "支付": [{"name": "createTrade", "caller": "成交页",
              "input": "{bookId, method}", "output": "tradeId"}],
    "收藏": [{"name": "toggleFavorite", "caller": "列表页 / 详情页",
              "input": "{bookId}", "output": "{favorited}"}],
    "评价": [{"name": "submitReview", "caller": "成交完成页",
              "input": "{tradeId, score}", "output": "reviewId"}],
    "自提": [{"name": "reservePickup", "caller": "成交页",
              "input": "{tradeId, slot}", "output": "reservationId"}],
}


def feature_of(text: str) -> str | None:
    for key in VALUE_ORDER:
        words = FEATURE_ALIASES.get(key, (key,))
        if any(word in text for word in words):
            return key
    return None


def _module_name(text: str, index: int) -> str:
    """按需求正文生成模块名，不再依赖固定教材词表。"""
    clean = re.sub(r"^(支持|可以|能够|实现|提供|需要)", "", str(text)).strip(" 。；，,.")
    clean = re.sub(r"[，,。；;].*$", "", clean).strip()
    return clean[:12] or f"模块 {index}"


_SIGNATURE = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<name>[A-Za-z_][A-Za-z0-9_]*)\((?P<args>[^()\n。；;]{0,120})\)"
    r"|(?:CLI\s*(?:命令)?|命令行命令|命令)\s*[:：]?\s*`?"
    r"(?P<command>[A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_(-])"
    r"(?P<options>(?:[ \t]+(?!->)[A-Za-z0-9_./=<>{}\[\]-]+)*)"
)
_RETURN = re.compile(r"[ \t`，,]*(?:->|→|返回|输出)\s*[:：]?\s*`?([^\n，,。；;`]+)")


def _interfaces(text: str, index: int, *, choice: str = "",
                legacy: bool = True) -> list[dict[str, str]]:
    for source, override in ((choice, ""), (text, choice)):
        for match in _SIGNATURE.finditer(source):
            name = match["name"] or match["command"]
            if (keyword.iskeyword(name) or name in vars(builtins)
                    or name.startswith("__") or name.endswith("__")):
                continue
            # 单独判断本次签名，避免同名的其他提及覆盖这里的否定。
            mention = source[:match.start()] + " interfaceToken " + source[match.end():]
            if not introduces_subject("interfaceToken", mention):
                continue
            if shares_topic(name, override) and not introduces_subject(name, override):
                continue
            result = _RETURN.match(source, match.end())
            args = (match["args"] if match["name"] else match["options"]).strip()
            output = (result[1].strip() if result else "") or f"{text[:60]}的处理结果；失败时报告错误"
            is_command = not match["name"]
            if is_command:
                return [{
                    "name": name, "caller": "命令行",
                    "signature": f"{name}(argv: str) -> str",
                    "input": "argv: str", "input_contract": f"命令行参数：{args or '无参数'}",
                    "output": output, "output_contract": output,
                    "errors": ["ValueError"],
                }]
            raw_parts = [part.strip() for part in args.split(",") if part.strip()]
            parts = [part if ":" in part else f"{part}: str" for part in raw_parts]
            return_type = output if re.match(r"^[A-Za-z_][\w\[\], ]*$", output or "") else "str"
            signature = f"{name}({', '.join(parts)})" + (f" -> {return_type}" if return_type else "")
            return_type = return_type or "str"
            return [{
                "name": name, "caller": "应用层",
                "signature": signature,
                "input": args or "无参数",
                "input_contract": f"参数：{args or '无参数'}",
                "output": output, "output_contract": output,
                "errors": ["ValueError"] if any(word in output for word in ("失败", "错误", "异常", "非法")) else [],
            }]
    key = feature_of(text) if legacy else None
    if key and key in INTERFACES:
        rows = []
        for row in INTERFACES[key]:
            item = dict(row)
            item.setdefault("signature", f"{item['name']}(payload: str) -> str")
            item.setdefault("input_contract", f"输入：{item.get('input') or 'payload: str'}")
            item.setdefault("output_contract", f"返回：{item.get('output') or '处理结果'}")
            item.setdefault("errors", ["ValueError"])
            rows.append(item)
        return rows
    expression = "表达式" in text + choice
    name = f"handle{index:02d}"
    output = ("str：表达式原文输入对应的显示文本，不额外添加首尾空白" if expression
              else f"{text[:60]}的处理结果；payload 为单个业务输入，失败时报告错误")
    return [{
        "name": name, "caller": "应用层",
        "signature": f"{name}(payload: str) -> str",
        "input": "payload: str",
        "input_contract": f"业务输入文本；验收输入：{text[:80]}",
        "output": output, "output_contract": f"返回业务文本结果；预期：{output[:80]}",
        "errors": ["ValueError"],
    }]


def _conflict_constraint(choice: str, snapshot: Snapshot) -> dict[str, Any] | None:
    for item in snapshot.constraints:
        if assess_constraint(item["text"], choice)["status"] == "conflict":
            return item
    return None



_COMMAND_RE = re.compile(
    r"(?:^|[\s，。；;：:`])("
    r"(?:python3?|pytest|node|npm|pnpm|yarn|bash|sh|go\s+test)"
    r"\s+(?:\"[^\"]*\"|'[^']*'|[A-Za-z0-9_./:=${}<>~+-]+)"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'|[A-Za-z0-9_./:=${}<>~+-]+))*"
    r")")
_PLACEHOLDER_RE = re.compile(r"[<{]")
_CODE_FILE_RE = re.compile(
    r"(?<![\w:])\.?/?((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|java|go|rs|sh|sql))")


def command_for(text: str) -> tuple[str, list[str]]:
    """从需求原文提取可执行命令与代码文件；没有就返回空，不猜。"""
    value = str(text or "")
    match = _COMMAND_RE.search(value)
    command = ""
    if match:
        command = match.group(1).strip().strip("`").strip()
    paths = []
    source = command or value
    for path in _CODE_FILE_RE.findall(source):
        path = path.lstrip("./")
        if path and path not in paths:
            paths.append(path)
    if not command and paths and paths[0].endswith(".py"):
        command = f"python {paths[0]}"
    return command.rstrip(), paths


def command_is_runnable(command: str) -> bool:
    """只有不含占位符、且没有悬空参数的命令，才写进验收项。"""
    if not command or _PLACEHOLDER_RE.search(command):
        return False
    tokens = command.split()
    if len(tokens) > 1 and tokens[-1].startswith("-"):
        return False
    return True

def module_acceptance(decision: dict[str, Any], criterion: str) -> list[str]:
    """命令单独成项，计划生成按以 cmd: 开头的验收项识别。"""
    items = [criterion]
    command, _ = command_for(decision.get("scope", ""))
    if command_is_runnable(command):
        items.append(f"cmd: {command}")
    return items


def acceptance_for(decision: dict[str, Any], index: int) -> dict[str, Any]:
    scope = str(decision.get("scope") or "").strip()
    if decision["satisfies"] == "full":
        criterion = (f"「{scope}」：前置条件满足时输入样例执行用户操作 → "
                     f"预期输出：结果与规则一致的可观察变化；失败路径返回明确错误信息")
        verify = "自动化用例 + 人工抽检"
    elif decision["satisfies"] == "declined":
        criterion = (f"「{scope}」按人工裁决的替代范围执行：输入样例 → "
                     f"预期输出与替代范围一致")
        verify = "人工核对 + 样例记录"
    else:
        criterion = (f"「{scope}」：前置条件满足时输入样例执行已确认范围 → "
                     f"预期输出一致；缺失能力登记为待决项")
        verify = "自动化用例 + 样例记录"
    return {"id": f"AC-{index:02d}", "requirement_id": decision["requirement_ids"][0],
            "criterion": criterion, "verify": verify}


def _parse_acceptance_text(text: Any) -> dict[str, str]:
    """统一委托给 acceptance.py；保留旧函数名供现有调用方使用。"""
    from .acceptance import parse_acceptance

    return parse_acceptance(text)


_ACCEPTANCE_ERROR_HINTS = re.compile(
    r"stderr|标准错误|错误|报错|异常|非法|拒绝|失败|无效|无法|不合法|除零|除以零|"
    r"退出码\s*非|退出码\s*[:：]?\s*[1-9]|invalid|error", re.I)
_ACCEPTANCE_BOUNDARY_HINTS = re.compile(
    r"边界|空白|空字符串|空输入|空文本|无参数|缺少参数|多于|最多|最少|上限|下限|"
    r"超出|溢出|极值|最大|最小|边界值|空列表|空数组", re.I)


def _acceptance_category_metadata(text: str) -> dict[str, Any] | None:
    """Infer the single applicable scenario category from frozen acceptance wording.

    New baseline acceptance rows are concrete scenarios (e.g. "2+3*4 -> 14" or
    "1/0 -> stderr ... exit 1").  Requiring normal/boundary/error for each such
    row forces duplicate fixtures; record the inferred category and an explicit
    reason for the excluded ones instead.  Explicit metadata from the input is
    always preserved by the caller.
    """
    body = str(text or "").strip()
    if not body:
        return None
    if _ACCEPTANCE_ERROR_HINTS.search(body):
        chosen, label = "error", "错误/异常处理"
    elif _ACCEPTANCE_BOUNDARY_HINTS.search(body):
        chosen, label = "boundary", "边界输入"
    else:
        chosen, label = "normal", "正常流程"
    applicability = {category: ("required" if category == chosen else "not_applicable")
                     for category in ("normal", "boundary", "error")}
    reasons = {category: f"冻结验收默认按{label}场景归类，未规定其他类别的行为"
               for category in ("normal", "boundary", "error") if category != chosen}
    return {"category_applicability": applicability,
            "category_reasons": reasons}


def _merged_preconditions(item: dict[str, Any], parsed: dict[str, Any]) -> list[str]:
    values = [str(x).strip() for x in item.get("preconditions") or [] if str(x).strip()]
    inline = str(parsed.get("preconditions") or "").strip()
    if inline and inline not in values:
        values.insert(0, inline)
    return values


def acceptance_contract_rows(item: dict[str, Any], module_ids: list[str],
                             snapshot: Any) -> list[dict[str, Any]]:
    """把冻结需求上的验收原样转为稳定验收契约；下游只能执行/映射，不能改写含义。"""
    requirement_id = str(item.get("id") or "")
    values = [str(value).strip() for value in item.get("acceptance") or []
              if str(value).strip()]
    if not values:
        from .baseline import default_acceptance
        values = [default_acceptance(item.get("text") or item.get("name") or requirement_id)]
    source = item.get("source") or {}
    rows: list[dict[str, Any]] = []
    stored_ids = [str(item_id) for item_id in (item.get("acceptance_ids") or [])
                  if str(item_id).strip()]
    frozen_semantics = item.get("acceptance_semantics") or []
    for index, value in enumerate(values, 1):
        frozen = (frozen_semantics[index - 1]
                  if index - 1 < len(frozen_semantics)
                  and isinstance(frozen_semantics[index - 1], dict) else None)
        frozen_raw = str((frozen or {}).get("raw") or (frozen or {}).get("body") or "").strip()
        if (frozen and frozen_raw == str(value).strip()
                and str(frozen.get("parse_status") or "") in {
                    "structured", "needs_normalization", "ambiguous", "conversion_failed"}):
            parsed = deepcopy(frozen)
            parsed["raw"] = str(frozen.get("raw") or value)
            parsed["body"] = str(frozen.get("body") or parsed["raw"])
            parsed["input"] = str(frozen.get("input") or frozen.get("action") or "")
            parsed["expected"] = str(frozen.get("expected") or "")
        else:
            parsed = _parse_acceptance_text(value)
        source_id = str(parsed.get("source_id") or "")
        body, input_text, expected = parsed["body"], parsed["input"], parsed["expected"]
        if source_id:
            acceptance_id = (source_id if source_id.startswith("ACC-")
                             else "ACC-" + source_id[3:])
        elif index - 1 < len(stored_ids):
            source_id = stored_ids[index - 1]
            acceptance_id = (source_id if source_id.startswith("ACC-")
                             else "ACC-" + source_id[3:] if source_id.startswith("AC-")
                             else source_id)
        else:
            acceptance_id = f"ACC-{requirement_id}-{index:02d}"
            source_id = acceptance_id
        row = {
            "id": acceptance_id,
            "acceptance_id": acceptance_id,
            "requirement_id": requirement_id,
            "criterion": body,
            "raw": value,
            "source_acceptance_id": source_id,
            "input": input_text,
            "expected": expected,
            "action": parsed["action"],
            "steps": list(parsed.get("steps") or []),
            "acceptance_protocol_version": parsed.get("protocol_version"),
            "parse_status": parsed["parse_status"],
            "preconditions": _merged_preconditions(item, parsed),
            "errors": [str(x) for x in (item.get("exceptions") or item.get("errors") or [])
                       if str(x).strip()],
            "state_changes": [str(x) for x in item.get("state_changes") or []
                              if str(x).strip()],
            "verify": "按验收记录逐项执行并比对实际结果",
            "module_ids": list(dict.fromkeys(str(mid) for mid in module_ids if mid)),
            "origin": "frozen_requirement",
            "source": {
                "requirement_id": requirement_id,
                "snapshot_id": getattr(snapshot, "snapshot_id", ""),
                "snapshot_version": getattr(snapshot, "version", None),
                "snapshot_hash": getattr(snapshot, "hash", ""),
                "baseline_id": source.get("baseline_id", ""),
                "baseline_version": source.get("baseline_version"),
                "baseline_hash": source.get("baseline_hash", ""),
                "acceptance_index": index,
            },
        }
        if parsed["ambiguity_reason"]:
            row["ambiguity_reason"] = parsed["ambiguity_reason"]
        for key in ("required_categories", "categories", "category_applicability",
                    "category_reasons", "waived_categories", "not_applicable_categories",
                    "category_waivers"):
            if key in item:
                row[key] = item[key]
        if not any(key in row for key in (
                "required_categories", "categories", "category_applicability",
                "waived_categories", "not_applicable_categories", "category_waivers")):
            inferred = _acceptance_category_metadata(f"{value} {input_text} {expected}")
            if inferred:
                row.update(inferred)
        rows.append(row)
    return rows


def _fallback_acceptance(module: dict[str, Any], snapshot: Any) -> dict[str, Any]:
    criterion = _feature_criterion(module.get("name", ""), module.get("responsibility", ""))
    requirement_id = str((module.get("requirement_ids") or [""])[0])
    acceptance_id = f"ACC-{module['id']}-01"
    return {
        "id": acceptance_id,
        "acceptance_id": acceptance_id,
        "requirement_id": requirement_id,
        "criterion": criterion,
        "raw": criterion,
        "source_acceptance_id": "",
        "input": "",
        "expected": "",
        "verify": "自动化用例 + 人工抽检",
        "module_ids": [module["id"]],
        "origin": "feature_fallback",
        "source": {
            "requirement_id": requirement_id,
            "snapshot_id": getattr(snapshot, "snapshot_id", ""),
            "snapshot_version": getattr(snapshot, "version", None),
            "snapshot_hash": getattr(snapshot, "hash", ""),
            "baseline_id": "", "baseline_version": None, "baseline_hash": "",
        },
    }


def frozen_delivery_contract(snapshot: Snapshot) -> dict[str, Any]:
    """Return the delivery contract frozen on the snapshot product.

    Legacy snapshots produced directly from raw text (no baseline product) keep
    a clearly labelled compatibility contract.  A frozen baseline snapshot
    missing its delivery contract must go back to the requirement coordinator
    instead of guessing from keywords.
    """
    from .baseline import normalize_delivery_contract, validate_frozen_delivery_contract

    product = snapshot.product if isinstance(getattr(snapshot, "product", None), dict) else None
    if product is None:
        # 仅用于明确标记的历史快照夹具（快照直接由原始文本构造，没有需求基线产物）；
        # 新运行必须由需求阶段显式产生并审查交付契约，不能走此兼容路径。
        text = str(getattr(snapshot, "raw_text", "") or "")
        lowered = text.lower()
        web = any(token in lowered for token in ("web", "网页", "浏览器", "html", "页面", "前端"))
        cli_tokens = any(token in lowered for token in ("命令行", "终端", "cli", "命令"))
        app_type = "web" if web and not (cli_tokens and not any(
            token in lowered for token in ("web", "网页", "浏览器", "html"))) else "cli"
        if app_type == "web":
            single = any(token in lowered for token in ("单文件", "file://", "双击", "无后端", "纯静态"))
            service = not single
            contract = {
                "app_type": "web", "interaction": "web",
                "delivery": "single_file" if single else "service",
                "launch": "file" if single else "http",
                "entry": "index.html" if single else "main.py",
                "allows_backend": service,
                "offline": single,
                "allows_network": service,
                "allows_external_dependencies": False,
                "required_artifacts": ["index.html"] if single else [],
                "capability": "static_web" if single else "web_service",
                "start": f"浏览器打开 index.html（file://）" if single else "",
            }
        else:
            contract = {
                "app_type": "cli", "interaction": "cli", "delivery": "multi_file",
                "launch": "command", "entry": "main.py", "allows_backend": False,
                "offline": True, "allows_network": False,
                "allows_external_dependencies": False, "required_artifacts": [],
                "capability": "cli", "start": "",
            }
        contract.update({
            "supported": True, "user_io": {}, "error_semantics": "", "references": {},
            "source": "legacy_standard", "decisions": [], "reviewed": False,
            "review_status": "legacy_compat", "review": {}, "legacy_snapshot": True,
        })
        return contract
    raw = product.get("delivery_contract")
    if not isinstance(raw, dict) or not raw:
        raise ContractError(
            "MISSING_DELIVERY_CONTRACT",
            "冻结快照缺少交付契约；请返回需求协调者定向补全并完成审查",
            "product.delivery_contract")
    contract = validate_frozen_delivery_contract(raw, context="snapshot.product.delivery_contract")
    review = contract.get("review") or {}
    if contract.get("source") == "reviewed_default":
        publication = getattr(snapshot, "publication", None)
        if isinstance(publication, dict) and publication.get("baseline_hash"):
            if str(review.get("baseline_hash") or "") != str(publication.get("baseline_hash")):
                raise ContractError(
                    "UNREVIEWED_DELIVERY_CONTRACT",
                    "默认交付契约的审查记录与当前基线哈希不一致",
                    "product.delivery_contract.review")
    refs = contract.get("references") if isinstance(contract.get("references"), dict) else {}
    if not refs:
        contract["references"] = {
            "requirements": [str(item["id"]) for item in snapshot.requirements],
            "constraints": [str(item["id"]) for item in snapshot.constraints],
        }
    return contract


def frozen_requirements(snapshot: Snapshot) -> list[dict[str, Any]]:
    rows = []
    for item in snapshot.requirements:
        rows.append({
            "id": str(item["id"]),
            "name": str(item.get("name") or item.get("text", "")[:24]),
            "text": str(item.get("text") or ""),
            "priority": str(item.get("priority") or "should"),
            "user_goal": str(item.get("user_goal") or item.get("text") or ""),
            "actors": [str(value) for value in item.get("actors") or [] if str(value).strip()],
            "preconditions": [str(value) for value in item.get("preconditions") or []
                              if str(value).strip()],
            "trigger": str(item.get("trigger") or ""),
            "normal_flow": [str(value) for value in item.get("normal_flow") or []
                            if str(value).strip()],
            "exceptions": [str(value) for value in item.get("exceptions") or []
                           if str(value).strip()],
            "rules": [str(value) for value in item.get("rules") or [] if str(value).strip()],
            "acceptance": [str(value) for value in item.get("acceptance") or []
                           if str(value).strip()],
            "sources": [str(value) for value in item.get("sources") or [] if str(value).strip()],
        })
    return rows


def frozen_app_type(snapshot: Snapshot) -> str:
    """在规格阶段冻结项目运行类型，下游只读取该字段而不再按文案猜测。"""
    contract = frozen_delivery_contract(snapshot)
    return str(contract.get("app_type") or "")



def _delivery_architecture(contract: dict[str, Any], base: Draft) -> str:
    app_type = str(contract.get("app_type") or "cli")
    capability = str(contract.get("capability") or "")
    design = (base.summary or "").strip()
    suffix = f"；依据已审查草案 {base.draft_id}：{design[:160]}" if design else ""
    if app_type == "cli":
        return ("分层：交互层 / 应用层 / 领域层 / 基础层；每个需求对应一个领域模块，"
                "跨模块只经应用层接口调用" + suffix + "。")
    if capability == "static_web":
        if str(contract.get("delivery") or "") == "single_file":
            return ("单文件静态 HTML 页面（内嵌样式与脚本，可直接以 file:// 打开；"
                    "无后端服务、无外网依赖）" + suffix + "。")
        return ("多文件静态 HTML/CSS/JavaScript 页面（可直接以 file:// 打开；"
                "无后端服务、无外网依赖）" + suffix + "。")
    return ("Python 标准库本机 HTTP 后端 + 原生 HTML/CSS/JavaScript 前端"
            + suffix + "。")


def _baseline_non_goals(snapshot: Snapshot) -> list[dict[str, Any]]:
    product = snapshot.product if isinstance(snapshot.product, dict) else {}
    rows: list[dict[str, Any]] = []
    for row in product.get("non_goals") or []:
        if isinstance(row, str):
            item, reason = row.strip(), "明确移出本版范围"
        elif isinstance(row, dict):
            item = str(row.get("item") or row.get("text") or "").strip()
            reason = str(row.get("reason") or "明确移出本版范围").strip()
        else:
            continue
        if item:
            entry = {"item": item, "choice": reason, "reason": reason,
                     "requirement_ids": list(row.get("requirement_ids") or [])
                     if isinstance(row, dict) else []}
            if isinstance(row, dict) and row.get("condition"):
                entry["condition"] = str(row["condition"])
            if entry not in rows:
                rows.append(entry)
    return rows


def _draft_not_adopted(snapshot: Snapshot, base: Draft, other: Draft | None,
                       selected_choices: dict[str, str] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if other is None:
        return rows
    selected = selected_choices or {}
    for item in snapshot.requirements:
        left = base.decision_for(item["id"])
        right = other.decision_for(item["id"])
        if right is None:
            continue
        chosen = selected.get(item["id"], left.get("choice") if left else "")
        if right["choice"] == chosen:
            continue
        rows.append({
            "draft": other.draft_id, "decision": right["id"],
            "requirement_ids": [item["id"]], "scope": item["text"],
            "choice": right["choice"],
            "reason": (f"未被选定设计 {base.draft_id} 采纳；"
                       f"草案理由：{right.get('reason') or '未说明'}"),
        })
    product = snapshot.product if isinstance(snapshot.product, dict) else {}
    for row in product.get("history_suggestions") or []:
        if not isinstance(row, dict) or row.get("outcome") != "not_adopted":
            continue
        scope = str(row.get("text") or "").strip()
        if not scope:
            continue
        rows.append({
            "draft": "baseline", "decision": "", "requirement_ids": [],
            "scope": scope, "choice": scope,
            "reason": str(row.get("reason") or "基线讨论未采纳"),
        })
    return rows


def _req_digest(snapshot: Snapshot, limit: int = 4) -> str:
    names = []
    for item in snapshot.requirements[:limit]:
        names.append(str(item.get("name") or item.get("text") or "")[:32])
    return "、".join(name for name in names if name) or "已审查需求"


def _support_interface(name: str, input_text: str, output_text: str,
                       caller: str = "浏览器") -> dict[str, Any]:
    return {
        "name": name, "operation": f"{name}：{input_text}", "caller": caller,
        "signature": f"{name}(payload: dict) -> dict",
        "input": input_text, "output": output_text,
        "input_contract": input_text, "output_contract": output_text,
        "parameters": [{"name": "payload", "type": "dict", "description": input_text}],
        "returns": {"type": "dict", "description": output_text},
        "errors": [], "error_semantics": [], "error_defined": True,
        "requirement_ids": [], "acceptance_ids": [],
    }


DESIGN_CONVERSION_VERSION = 2

_SUPPORT_KIND_VALUES = {
    "support", "technical_support", "tech_support", "infrastructure",
    "technical", "support_module", "支撑", "技术支撑", "技术支撑模块",
}
_BUSINESS_KIND_VALUES = {
    "business", "feature", "domain", "business_module", "业务", "业务模块",
}


def design_module_key(row: dict[str, Any], index: int = 1) -> str:
    for field in ("module_key", "module_id", "group_key", "component_key", "key"):
        value = row.get(field)
        if isinstance(value, dict):
            value = value.get("key") or value.get("id") or value.get("name")
        if str(value or "").strip():
            return str(value).strip()
    for field in ("name", "module_name"):
        value = str(row.get(field) or "").strip()
        if value:
            return value
    return f"__design_module_{index}"


def _design_module_kind(row: dict[str, Any]) -> str:
    for field in ("kind", "module_kind", "type", "role"):
        value = str(row.get(field) or "").strip()
        if value:
            lowered = value.casefold()
            if lowered in _SUPPORT_KIND_VALUES:
                return "support"
            if lowered in _BUSINESS_KIND_VALUES:
                return "business"
            return value
    if row.get("support") is True or row.get("is_support") is True:
        return "support"
    if row.get("support") is False or row.get("is_support") is False:
        return "business"
    return "business" if _design_module_refs(row) else ""


def _design_necessity(row: dict[str, Any]) -> str:
    for field in ("necessity", "support_necessity", "necessity_reason",
                  "justification", "why", "rationale"):
        value = str(row.get(field) or "").strip()
        if value:
            return value
    return ""


def _design_support_source(row: dict[str, Any]) -> str:
    for field in ("source", "source_ref", "origin", "source_feature",
                  "derived_from", "support_source"):
        value = row.get(field)
        if isinstance(value, (list, tuple)):
            text = "、".join(str(item).strip() for item in value if str(item).strip())
        elif isinstance(value, dict):
            text = str(value.get("ref") or value.get("id") or value.get("text") or "").strip()
        else:
            text = str(value or "").strip()
        if text:
            return text
    return ""


def _feature_requirement_refs(payload: Any) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    rows = payload.get("features") if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        return mapping
    for row in rows:
        if not isinstance(row, dict):
            continue
        refs = _str_list(row.get("requirement_refs") or row.get("source_refs")
                         or row.get("requirement_ids"))
        for key in (row.get("module_key"), row.get("module_name"), row.get("id"),
                    row.get("name")):
            text = str(key or "").strip()
            if text:
                bucket = mapping.setdefault(text.casefold(), [])
                for ref in refs:
                    if ref not in bucket:
                        bucket.append(ref)
    return mapping


def normalize_design_structure(design: dict[str, Any],
                               features: Any = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """归一化 Draft.design 为唯一结构；只做字段规范化，不生成第二套架构。"""
    errors: list[dict[str, Any]] = []
    design = design if isinstance(design, dict) else {}
    raw_modules = design.get("modules") if isinstance(design.get("modules"), list) else []
    feature_refs = _feature_requirement_refs(features)
    modules: list[dict[str, Any]] = []
    seen_keys: dict[str, str] = {}
    aliases: dict[str, list[str]] = {}
    for index, row in enumerate(raw_modules, 1):
        if not isinstance(row, dict):
            errors.append({"code": "DESIGN_MODULE_INVALID",
                           "message": f"设计第 {index} 个模块不是对象",
                           "index": index})
            continue
        key = design_module_key(row, index)
        folded = key.casefold()
        if folded in seen_keys:
            errors.append({
                "code": "DESIGN_DUPLICATE_MODULE_KEY",
                "message": f"设计模块键重复：{key}（同时被第 {index} 个模块使用）",
                "module_key": key,
            })
            continue
        seen_keys[folded] = key
        name = str(row.get("name") or row.get("module_name") or key).strip() or key
        refs = _str_list(row.get("requirement_ids") or row.get("requirement_refs"))
        if not refs:
            for lookup in (key, name):
                if lookup.casefold() in feature_refs:
                    for ref in feature_refs[lookup.casefold()]:
                        if ref not in refs:
                            refs.append(ref)
        kind = _design_module_kind(row)
        normalized = {
            "module_key": key,
            "name": name,
            "responsibility": str(row.get("responsibility") or "").strip(),
            "kind": kind,
            "necessity": _design_necessity(row),
            "source": _design_support_source(row),
            "requirement_ids": refs,
            "constraint_refs_raw": _str_list(row.get("constraint_refs")
                                             or row.get("constraint_ids") or row.get("constraints")),
            "depends_on_raw": _design_dependency_refs(row),
            "write_paths": [_clean_path(path) for path in _str_list(
                row.get("write_paths") or row.get("paths") or row.get("files"))
                if _clean_path(path)],
            "interfaces_raw": row.get("interfaces"),
            "shared_resources_raw": row.get("shared_resources"),
            "deliverables_raw": row.get("deliverables"),
            "pages_raw": row.get("pages") or row.get("routes"),
            "raw": deepcopy(row),
        }
        modules.append(normalized)
        for alias in (key, name):
            if alias:
                bucket = aliases.setdefault(alias.casefold(), [])
                if key.casefold() not in bucket:
                    bucket.append(key.casefold())
    return {"modules": modules, "aliases": aliases, "errors": errors,
            "feature_refs": feature_refs}, errors


def _resolve_design_module_ref(ref: str, aliases: dict[str, list[str]],
                               module_keys: set[str]) -> tuple[str | None, str]:
    text = str(ref or "").strip()
    if not text:
        return None, ""
    folded = text.casefold()
    if folded in module_keys:
        return folded, ""
    candidates = aliases.get(folded) or []
    if len(candidates) == 1:
        return candidates[0], ""
    if len(candidates) > 1:
        return None, f"引用 {text} 同时匹配多个模块：{'、'.join(candidates)}"
    return None, ""


def convert_design_to_spec(
    snapshot: Snapshot,
    design: dict[str, Any],
    *,
    decisions: list[dict[str, Any]] | None = None,
    acceptance: list[dict[str, Any]] | None = None,
    features: Any = None,
    base: Draft | None = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """两遍转换：先为全部设计模块分配 M-ID，再转换引用/依赖/资源/交付/启动。"""
    normalized, errors = normalize_design_structure(design, features)
    modules_raw = normalized["modules"]
    aliases = normalized["aliases"]
    module_keys = {row["module_key"].casefold() for row in modules_raw}
    known_requirements = set(snapshot.ids("requirement")) if snapshot is not None else set()
    known_constraints = set(snapshot.ids("constraint")) if snapshot is not None else set()
    reference_migrations: list[dict[str, Any]] = []
    decisions = list(decisions or [])
    next_decision_index = 1 + max(
        [int(m.group(1)) for row in decisions
         for m in [re.search(r"(\d+)$", str(row.get("id") or ""))] if m] or [0])

    # 第一遍：全量分配 M-ID，建立 module_key -> M-ID 的完整映射。
    module_id_by_key: dict[str, str] = {}
    module_key_by_id: dict[str, str] = {}
    module_by_key: dict[str, dict[str, Any]] = {}
    modules: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for index, row in enumerate(modules_raw, 1):
        m_id = f"M-{index:02d}"
        key_folded = row["module_key"].casefold()
        module_id_by_key[key_folded] = m_id
        module_key_by_id[m_id] = row["module_key"]
        refs: list[str] = []
        constraint_refs = list(row.get("constraint_refs_raw") or [])
        for ref in row["requirement_ids"]:
            if ref in known_requirements or not known_requirements:
                if ref not in refs:
                    refs.append(ref)
            elif ref in known_constraints:
                if ref not in constraint_refs:
                    constraint_refs.append(ref)
                reference_migrations.append({
                    "scope": "module", "module_key": row["module_key"],
                    "from": "requirement_ids", "to": "constraint_refs", "ref": ref,
                })
            else:
                errors.append({
                    "code": "DESIGN_UNRESOLVED_REQUIREMENT_REF",
                    "message": f"设计模块 {row['module_key']} 引用了不存在的需求 {ref}",
                    "module_key": row["module_key"], "ref": ref,
                })
        for ref in constraint_refs:
            if known_constraints and ref not in known_constraints:
                errors.append({
                    "code": "DESIGN_UNRESOLVED_CONSTRAINT_REF",
                    "message": f"设计模块 {row['module_key']} 引用了不存在的约束 {ref}",
                    "module_key": row["module_key"], "ref": ref,
                })
        row["resolved_requirement_ids"] = refs
        row["resolved_constraint_refs"] = list(dict.fromkeys(constraint_refs))
        name = _unique_module_name(row["name"], used_names)
        row["spec_id"] = m_id
        row["spec_name"] = name
        row["interfaces"] = []
        module_by_key[key_folded] = row

    acceptance_by_req: dict[str, list[str]] = {}
    for item in acceptance or []:
        acceptance_by_req.setdefault(str(item.get("requirement_id") or ""), []).append(
            str(item.get("id") or ""))

    for row in modules_raw:
        m_id = row["spec_id"]
        refs = row["resolved_requirement_ids"]
        raw_interfaces = row.get("interfaces_raw")
        if isinstance(raw_interfaces, dict):
            raw_interfaces = list(raw_interfaces.values())
        interfaces: list[dict[str, Any]] = []
        seen_interfaces: dict[str, int] = {}
        for position, raw in enumerate(raw_interfaces or [], 1):
            normalized_interface = normalize_design_interface(
                raw, module={"requirement_ids": refs},
                acceptance_by_req=acceptance_by_req,
                operation_hint=row["responsibility"])
            if normalized_interface is None:
                errors.append({
                    "code": "DESIGN_INTERFACE_INVALID",
                    "message": f"设计模块 {row['module_key']} 第 {position} 个接口无法归一化",
                    "module_key": row["module_key"], "index": position,
                })
                continue
            name_key = str(normalized_interface.get("name") or "").casefold()
            if name_key in seen_interfaces:
                errors.append({
                    "code": "DESIGN_DUPLICATE_INTERFACE",
                    "message": f"设计模块 {row['module_key']} 接口名重复："
                               f"{normalized_interface.get('name')}",
                    "module_key": row["module_key"],
                    "interface": normalized_interface.get("name"),
                })
                continue
            seen_interfaces[name_key] = position
            normalized_interface["interface_id"] = f"{m_id}:{normalized_interface.get('name')}"
            normalized_interface["module_key"] = row["module_key"]
            normalized_interface["module_id"] = m_id
            normalized_interface["caller_modules"] = []
            clean_refs: list[str] = []
            clean_constraints = list(_str_list(normalized_interface.get("constraint_refs")))
            for ref in _str_list(normalized_interface.get("requirement_ids")):
                if ref in known_requirements or not known_requirements:
                    if ref not in clean_refs:
                        clean_refs.append(ref)
                elif ref in known_constraints:
                    if ref not in clean_constraints:
                        clean_constraints.append(ref)
                    reference_migrations.append({
                        "scope": "interface", "module_key": row["module_key"],
                        "interface": normalized_interface.get("name"),
                        "from": "requirement_ids", "to": "constraint_refs", "ref": ref,
                    })
                else:
                    errors.append({
                        "code": "DESIGN_UNRESOLVED_REQUIREMENT_REF",
                        "message": (f"设计接口 {row['module_key']}.{normalized_interface.get('name')} "
                                    f"引用了不存在的需求 {ref}"),
                        "module_key": row["module_key"], "ref": ref,
                    })
            for ref in clean_constraints:
                if known_constraints and ref not in known_constraints:
                    errors.append({
                        "code": "DESIGN_UNRESOLVED_CONSTRAINT_REF",
                        "message": (f"设计接口 {row['module_key']}.{normalized_interface.get('name')} "
                                    f"引用了不存在的约束 {ref}"),
                        "module_key": row["module_key"], "interface": normalized_interface.get("name"),
                        "ref": ref,
                    })
            normalized_interface["requirement_ids"] = clean_refs
            normalized_interface["constraint_refs"] = list(dict.fromkeys(clean_constraints))
            interfaces.append(normalized_interface)
        row["interfaces"] = interfaces
        by_feature_name = [
            item for item in decisions
            if row["name"] in [str(name) for name in item.get("feature_names") or []]
            or row["module_key"] in [str(name) for name in item.get("feature_names") or []]
        ]
        matched_decisions = by_feature_name or [
            item for item in decisions
            if set(str(ref) for ref in item.get("requirement_ids") or []) & set(refs)
        ]
        support = row["kind"] == "support"
        if not matched_decisions:
            estimate = float(row.get("raw", {}).get("estimate_days") or
                             (1.0 if support else max(0.5, 0.5 * max(1, len(refs)))))
            decision = {
                "id": f"DEC-{next_decision_index:02d}",
                "scope": row["responsibility"] or row["name"],
                "choice": f"实现{row['name']}：{row['responsibility'] or row['name']}",
                "reason": (row["necessity"] or row["source"]
                           or f"来自已审查草案 {base.draft_id if base else ''} 的工程模块设计"),
                "requirement_ids": list(refs),
                "draft_ids": [base.draft_id] if base else [],
                "claim_ids": [], "origin": "design", "satisfies": "full",
                "cost_days": estimate, "needs_human": False,
            }
            next_decision_index += 1
            decisions.append(decision)
            matched_decisions = [decision]
        estimate_days = row.get("raw", {}).get("estimate_days")
        if not isinstance(estimate_days, (int, float)):
            estimate_days = round(sum(float(item.get("cost_days") or 0)
                                      for item in matched_decisions), 2) or (
                1.0 if support else 0.5)
        module = {
            "id": m_id,
            "name": row["spec_name"],
            "responsibility": row["responsibility"],
            "requirement_ids": list(refs),
            "constraint_refs": list(row.get("resolved_constraint_refs") or []),
            "decision_ids": [str(item.get("id")) for item in matched_decisions if item.get("id")],
            "interfaces": interfaces,
            "estimate_days": float(estimate_days),
            "deliverable": (interfaces[0]["name"] if interfaces else row["name"]),
            "acceptance_items": [],
            "depends_on": [],
            "write_paths": list(dict.fromkeys(row["write_paths"])),
            "suggested_role": "ai",
            "module_key": row["module_key"],
            "module_kind": row["kind"] or "business",
        }
        if row["kind"] == "support":
            module["support_necessity"] = row["necessity"]
            module["design_source"] = row["source"]
        if row.get("raw", {}).get("deliverables"):
            module["deliverables"] = _normalize_delivery_rows(
                row["raw"].get("deliverables"), kind="artifact")
        row["module"] = module
        modules.append(module)

    def resolve_ref(ref: str, *, context: str, module_key: str = "") -> str | None:
        folded, reason = _resolve_design_module_ref(ref, aliases, module_keys)
        if folded is not None and folded in module_id_by_key:
            return module_id_by_key[folded]
        detail = reason or f"无法解析到设计模块：{ref}"
        errors.append({
            "code": "DESIGN_AMBIGUOUS_REF" if reason else "DESIGN_UNRESOLVED_REF",
            "message": f"{context} {detail}",
            "module_key": module_key, "ref": ref,
        })
        return None

    # 第二遍：接口调用方、依赖、共享资源、交付物和启动关系。
    unresolved: list[dict[str, Any]] = []
    dependencies: list[dict[str, Any]] = []
    for row in modules_raw:
        module = row["module"]
        for interface in row["interfaces"]:
            caller = str(interface.get("caller") or "")
            caller_ids: list[str] = []
            for token in re.split(r"[,，、;；/\s]+", caller):
                token = token.strip()
                if not token:
                    continue
                target_id = None
                folded, _ = _resolve_design_module_ref(token, aliases, module_keys)
                if folded is not None:
                    target_id = module_id_by_key.get(folded)
                if not target_id:
                    for candidate in modules_raw:
                        if any(str(path) == token.replace("\\", "/")
                               for path in candidate["write_paths"]):
                            target_id = candidate["spec_id"]
                            break
                if target_id and target_id not in caller_ids:
                    caller_ids.append(target_id)
            interface["caller_modules"] = caller_ids
        resolved_deps: list[str] = []
        for ref in row["depends_on_raw"]:
            target = resolve_ref(ref, context=f"模块 {row['module_key']} 的调用/依赖",
                                 module_key=row["module_key"])
            if target is None:
                unresolved.append({"module_id": module["id"], "ref": ref})
                continue
            if target == module["id"]:
                errors.append({
                    "code": "DESIGN_SELF_DEPENDENCY",
                    "message": f"模块 {row['module_key']} 依赖了自身",
                    "module_key": row["module_key"], "ref": ref,
                })
                continue
            if target not in resolved_deps:
                resolved_deps.append(target)
                dependencies.append({
                    "from": module["id"], "to": target,
                    "from_key": row["module_key"],
                    "to_key": module_key_by_id.get(target, target),
                })
        module["depends_on"] = list(resolved_deps)

    # 共享资源：唯一维护方、消费者、访问接口、统一契约。
    resources: list[dict[str, Any]] = []
    resource_index: dict[str, dict[str, Any]] = {}
    raw_resources = design.get("shared_resources")
    if isinstance(raw_resources, dict):
        raw_resources = [{"id": key, **(value if isinstance(value, dict) else {"contract": value})}
                         for key, value in raw_resources.items()]
    if not isinstance(raw_resources, list):
        raw_resources = []
    for item in raw_resources:
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict):
            continue
        row = deepcopy(item)
        rid = str(row.get("id") or row.get("resource_id") or row.get("name") or "").strip()
        if not rid:
            continue
        row["id"] = rid
        owner_ref = (row.get("owner_module") or row.get("owner") or row.get("maintainer")
                     or row.get("provider"))
        owner_id = None
        if isinstance(owner_ref, str) and owner_ref.strip():
            owner_id = resolve_ref(owner_ref, context=f"共享资源 {rid} 的维护方")
            if owner_id:
                row["owner_module"] = owner_id
                row["owner_module_key"] = module_key_by_id.get(owner_id, owner_ref)
            elif owner_ref.strip().casefold() in module_keys:
                owner_id = module_id_by_key.get(owner_ref.strip().casefold())
        consumers = _str_list(row.get("consumers") or row.get("consumer_modules")
                              or row.get("used_by"))
        consumer_ids: list[str] = []
        for ref in consumers:
            consumer_id = resolve_ref(ref, context=f"共享资源 {rid} 的消费者")
            if consumer_id and consumer_id not in consumer_ids:
                consumer_ids.append(consumer_id)
        row["consumers"] = consumer_ids
        row["consumer_modules"] = list(consumer_ids)
        if "access_interface" not in row and "interface" in row:
            row["access_interface"] = row.get("interface")
        resources.append(row)
        resource_index[rid.casefold()] = row
        if owner_id:
            owner_module = next((m for m in modules if m["id"] == owner_id), None)
            if owner_module is not None:
                declared = owner_module.setdefault("shared_resources", [])
                declaration = {"id": rid, "role": "owner", "owner_module": owner_id}
                if "contract_version" in row:
                    declaration["contract_version"] = row["contract_version"]
                if "access_interface" in row:
                    declaration["access_interface"] = row["access_interface"]
                if declaration not in declared:
                    declared.append(declaration)
                owner_module.setdefault("shared_resource_ids", [])
                if rid not in owner_module["shared_resource_ids"]:
                    owner_module["shared_resource_ids"].append(rid)
        for consumer_id in consumer_ids:
            consumer_module = next((m for m in modules if m["id"] == consumer_id), None)
            if consumer_module is None:
                continue
            declared = consumer_module.setdefault("shared_resources", [])
            declaration = {"id": rid, "role": "consumer", "owner_module": owner_id or ""}
            if "contract_version" in row:
                declaration["contract_version"] = row["contract_version"]
            if "access_interface" in row:
                declaration["access_interface"] = row["access_interface"]
            if declaration not in declared:
                declared.append(declaration)
            if owner_id and owner_id != consumer_id:
                deps = consumer_module.setdefault("depends_on", [])
                if owner_id not in deps:
                    deps.append(owner_id)
                    dependencies.append({
                        "from": consumer_id, "to": owner_id,
                        "from_key": next(r["module_key"] for r in modules_raw
                                         if r["spec_id"] == consumer_id),
                        "to_key": next(r["module_key"] for r in modules_raw
                                       if r["spec_id"] == owner_id),
                        "via_resource": rid,
                    })
    # 模块级共享资源声明（消费者或维护方）。
    for row in modules_raw:
        declared_rows = row.get("shared_resources_raw")
        if isinstance(declared_rows, dict):
            declared_rows = list(declared_rows.values())
        if not isinstance(declared_rows, list):
            continue
        for item in declared_rows:
            if isinstance(item, str):
                item = {"id": item}
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or item.get("resource_id")
                      or item.get("name") or "").strip()
            if not rid:
                continue
            existing = resource_index.get(rid.casefold())
            role = str(item.get("role") or "").strip().lower()
            consumer = role in {"consumer", "uses", "use", "dependent"} or bool(
                item.get("uses") or item.get("consumer") or item.get("consumes"))
            owner_ref = str(item.get("owner_module") or item.get("maintainer")
                            or item.get("owner") or "").strip()
            if existing:
                if owner_ref:
                    owner_id = resolve_ref(owner_ref, context=f"共享资源 {rid} 的维护方")
                    if owner_id:
                        existing["owner_module"] = owner_id
                if consumer or role in {"owner", "maintainer", "provider"}:
                    consumers = existing.setdefault("consumer_modules", [])
                    module_id = row["module"]["id"]
                    if module_id not in consumers and (
                            consumer or existing.get("owner_module") != module_id):
                        consumers.append(module_id)
                        existing["consumers"] = list(consumers)
            else:
                resource = deepcopy(item)
                resource["id"] = rid
                owner_id = None
                if owner_ref:
                    owner_id = resolve_ref(owner_ref, context=f"共享资源 {rid} 的维护方")
                if not owner_id and not consumer:
                    owner_id = row["module"]["id"]
                if owner_id:
                    resource["owner_module"] = owner_id
                resource["consumers"] = ([] if owner_id == row["module"]["id"]
                                         else [row["module"]["id"]])
                resource["consumer_modules"] = list(resource["consumers"])
                resources.append(resource)
                resource_index[rid.casefold()] = resource
            module = row["module"]
            declaration = deepcopy(item)
            declaration["id"] = rid
            if owner_ref:
                owner_id = resolve_ref(owner_ref, context=f"共享资源 {rid} 的维护方")
                if owner_id:
                    declaration["owner_module"] = owner_id
            if consumer:
                declaration["uses"] = True
            declared = module.setdefault("shared_resources", [])
            if declaration not in declared:
                declared.append(declaration)

    # 共享资源：规范化 contract_definition 与稳定接口引用。
    def resource_interface_names(value: Any) -> list[str]:
        text = str(value or "").strip()
        if not text:
            return []
        if "(" in text or "/" in text or "、" in text or "；" in text or ":" in text or "：" in text:
            names = re.findall(
                r"([A-Za-z_][A-Za-z0-9_]*(?:(?:\.|:)[A-Za-z_][A-Za-z0-9_]*)*)\s*\(",
                text)
            return list(dict.fromkeys(names))
        return [text] if re.match(
            r"^[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|:)[A-Za-z_][A-Za-z0-9_]*)*$", text) else []

    module_interfaces: dict[str, dict[str, str]] = {}
    module_ids_by_alias: dict[str, set[str]] = {}
    catalog = design.get("reference_catalog") if isinstance(design, dict) else None
    catalog_by_key: dict[str, list[dict[str, Any]]] = {}
    if isinstance(catalog, dict):
        for row in catalog.get("modules") or []:
            if isinstance(row, dict):
                key = str(row.get("module_key") or "").casefold()
                if key:
                    catalog_by_key[key] = [
                        item for item in (row.get("public_interfaces") or [])
                        if isinstance(item, dict)]
    for module in modules:
        lookup: dict[str, str] = {}
        module_id = str(module.get("id") or "")
        module_key = str(module.get("module_key") or "")
        for alias in (module_id, module_key, str(module.get("name") or "")):
            if alias.strip():
                module_ids_by_alias.setdefault(alias.strip().casefold(), set()).add(module_id)
        interface_by_name = {}
        for interface in module.get("interfaces") or []:
            if not isinstance(interface, dict):
                continue
            iface_id = str(interface.get("interface_id") or interface.get("name") or "")
            name = str(interface.get("name") or "").strip()
            if name:
                interface_by_name[name.casefold()] = iface_id
            for key in (name, iface_id,
                        f"{module_key}:{name}" if module_key and name else "",
                        f"{module_id}:{name}" if module_id and name else ""):
                if str(key or "").strip():
                    lookup[str(key).strip().casefold()] = iface_id
        for public in catalog_by_key.get(module_key.casefold(), []):
            name = str(public.get("name") or "").strip()
            catalog_id = str(public.get("interface_id") or "").strip()
            iface_id = interface_by_name.get(name.casefold())
            if not iface_id and catalog_id:
                iface_id = catalog_id
            if iface_id:
                for alias in (catalog_id, f"{module_key}:{name}" if name else "",
                              f"{module_key}.{name}" if name else ""):
                    if alias.strip():
                        lookup[alias.strip().casefold()] = iface_id
        module_interfaces[module_id] = lookup

    def resolve_resource_interface(raw_ref: str, owner_id: str) -> str | None:
        lookup = module_interfaces.get(owner_id) or {}
        text = str(raw_ref or "").strip()
        if not text:
            return None
        direct = lookup.get(text.casefold())
        if direct:
            return direct
        if "." not in text and ":" not in text:
            return lookup.get(text.casefold())
        sep = "." if "." in text else ":"
        prefix, _, rest = text.partition(sep)
        if not prefix or not rest:
            return None
        candidate_ids = module_ids_by_alias.get(prefix.casefold()) or set()
        if len(candidate_ids) != 1:
            return None
        target_id = next(iter(candidate_ids))
        if owner_id and target_id != owner_id:
            return None
        owner_key = str(module_key_by_id.get(owner_id) or "")
        for qualified in (rest, f"{owner_key}:{rest}", f"{owner_id}:{rest}"):
            found = lookup.get(str(qualified).strip().casefold())
            if found:
                return found
        return None

    for resource in resources:
        definition = (resource.get("contract_definition")
                      if resource.get("contract_definition") not in (None, "", [], {})
                      else next((resource.get(key) for key in
                                 ("contract", "schema", "definition", "model")
                                 if resource.get(key) not in (None, "", [], {})), None))
        if definition is not None:
            resource["contract_definition"] = deepcopy(definition)
            if not str(resource.get("contract_hash") or "").strip():
                resource["contract_hash"] = content_hash(definition)
        elif not str(resource.get("contract_hash") or "").strip():
            resource["contract_hash"] = ""
        owner_id = str(resource.get("owner_module") or "")
        access_text = (resource.get("access_interface") or resource.get("interfaces")
                       or resource.get("access"))
        refs: list[str] = []
        if isinstance(access_text, list):
            for item in access_text:
                refs.extend(resource_interface_names(item))
        else:
            refs.extend(resource_interface_names(access_text))
        refs = list(dict.fromkeys(refs))
        lookup = module_interfaces.get(owner_id) or {}
        if refs and ("(" in str(access_text) or "/" in str(access_text)
                     or "、" in str(access_text) or "；" in str(access_text)
                     or ":" in str(access_text) or "：" in str(access_text)
                     or "." in str(access_text)):
            resolved_interfaces: list[str] = []
            unresolved_interfaces: list[str] = []
            lookup = module_interfaces.get(owner_id) or {}
            for ref in refs:
                if not lookup and "." not in ref and ":" not in ref:
                    continue
                iface_id = resolve_resource_interface(ref, owner_id)
                if iface_id:
                    if iface_id not in resolved_interfaces:
                        resolved_interfaces.append(iface_id)
                else:
                    unresolved_interfaces.append(ref)
            resource["interface_ids"] = resolved_interfaces
            resource["unresolved_interfaces"] = unresolved_interfaces
            if unresolved_interfaces:
                errors.append({
                    "code": "SHARED_RESOURCE_INTERFACE_INVALID",
                    "message": (f"共享资源 {resource.get('id')} 的访问接口引用无法解析到维护方 "
                                f"{owner_id} 的公开接口：{'、'.join(unresolved_interfaces)}"),
                    "resource_id": resource.get("id"),
                })
        elif refs:
            resolved = [resolve_resource_interface(ref, owner_id) for ref in refs
                        if "." in ref or ":" in ref]
            resource["interface_ids"] = list(dict.fromkeys(
                iface_id for iface_id in resolved if iface_id))
            resource["unresolved_interfaces"] = []

    # 交付物：类别、实际路径、产出模块、页面与启动关系。
    deliverables = normalize_deliverables(design, modules)
    module_by_id = {m["id"]: m for m in modules}

    def owner_of_path(path: str) -> str:
        for module in modules:
            if _path_covered(module.get("write_paths") or [], path):
                return module["id"]
        return ""

    def _bind_owner(row: dict[str, Any], *, label: str) -> None:
        ref = ""
        for field in ("module_id", "owner_module", "producer_module", "module",
                      "produced_by", "created_by"):
            value = row.get(field)
            if isinstance(value, str) and value.strip():
                ref = value.strip()
                break
        if ref:
            resolved = resolve_ref(ref, context=f"交付物 {row.get('path') or label} 的产出模块")
            if resolved:
                row["module_id"] = resolved
            else:
                row["module_id"] = ref
        else:
            path = str(row.get("path") or row.get("route") or "").strip()
            if path:
                owner = owner_of_path(path.replace("\\", "/"))
                if owner:
                    row["module_id"] = owner

    for section, label in (("required", "必需交付物"), ("pages", "页面"),
                           ("static_assets", "静态资源"), ("seed_data", "初始数据"),
                           ("runtime_generated", "运行时生成文件")):
        for row in deliverables.get(section) or []:
            if isinstance(row, dict):
                _bind_owner(row, label=label)
    pages = []
    for index, row in enumerate(deliverables.get("pages") or [], 1):
        if not isinstance(row, dict):
            continue
        page = deepcopy(row)
        page_id = str(page.get("id") or page.get("page_id") or page.get("route")
                      or page.get("path") or f"page-{index}").strip()
        page["id"] = page_id
        page["page_id"] = page_id
        page.setdefault("route", str(page.get("path") or ""))
        page.setdefault("path", str(page.get("route") or ""))
        nav = page.get("navigation") or page.get("nav") or page.get("links_to") or page.get("nav_to")
        if isinstance(nav, str):
            nav = [nav]
        page["navigation"] = _str_list(nav)
        if "direct_access" not in page:
            page["direct_access"] = bool(page.get("route") and page.get("path"))
        pages.append(page)
    deliverables["pages"] = pages
    raw_navigation = design.get("navigation") or design.get("page_navigation") or {}
    page_lookup: dict[str, str] = {}
    page_by_id = {page["id"]: page for page in pages}
    for page in pages:
        for key in (page.get("id"), page.get("route"), page.get("path")):
            text = str(key or "").strip()
            if text:
                page_lookup[text.casefold()] = page["id"]

    def resolve_page_ref(ref: Any) -> str:
        text = str(ref or "").strip()
        return page_lookup.get(text.casefold(), "")

    def add_nav_edge(from_ref: Any, to_ref: Any, access: Any = "") -> None:
        from_id = resolve_page_ref(from_ref)
        to_id = resolve_page_ref(to_ref)
        entry = str(access or "").strip()
        if not entry and (from_id or str(from_ref or "").strip()):
            source = page_by_id.get(from_id) or next(
                (page for page in pages if page["id"] == str(from_ref or "").strip()), None)
            if source is not None:
                entry = str(source.get("route") or source.get("path") or "").strip()
        nav_edges.append({
            "from": from_id or str(from_ref or "").strip(),
            "to": to_id or str(to_ref or "").strip(),
            "access": entry,
            "resolved": bool(from_id and to_id and entry),
        })

    nav_edges: list[dict[str, Any]] = []
    for page in pages:
        for target in page.get("navigation") or []:
            add_nav_edge(page["id"], target,
                         page.get("access") or page.get("route") or page.get("path"))
    if isinstance(raw_navigation, dict):
        for source_ref, targets in raw_navigation.items():
            if isinstance(targets, dict):
                targets = targets.get("targets") or targets.get("to") or targets.get("links") or []
            if isinstance(targets, str):
                targets = [targets]
            for target in targets or []:
                add_nav_edge(source_ref, target)
    elif isinstance(raw_navigation, list):
        for row in raw_navigation:
            if isinstance(row, dict):
                add_nav_edge(row.get("from") or row.get("source"),
                             row.get("to") or row.get("target"),
                             row.get("access") or row.get("entry") or row.get("url"))
            elif isinstance(row, str):
                add_nav_edge(row, row)
    navigation = {"edges": nav_edges}
    startup = deliverables.get("startup") or deliverables.get("wiring") or {}
    if isinstance(design.get("startup"), dict):
        startup = {**deepcopy(design["startup"]), **startup}
    if not isinstance(startup, dict):
        startup = {}
    startup = deepcopy(startup)
    for key in ("auto_open", "auto_open_home", "open_browser", "open_home",
                "auto_open_browser"):
        if key in deliverables and key not in startup:
            startup[key] = deliverables[key]
        if key in design and key not in startup:
            startup[key] = design[key]
    for field in ("entry_module", "backend_module"):
        ref = startup.get(field) or deliverables.get(field)
        if isinstance(ref, str) and ref.strip():
            resolved = resolve_ref(ref, context=f"启动关系 {field}")
            startup[field] = resolved or ref.strip()
    if not startup.get("entry_module"):
        entry_path = str(deliverables.get("entry") or "")
        owner = owner_of_path(entry_path) if entry_path else ""
        if owner:
            startup["entry_module"] = owner
    deliverables["startup"] = startup

    # 验收映射：冻结 ACC 对应模块、页面与接口。
    for row in acceptance or []:
        req_id = str(row.get("requirement_id") or "")
        mids = [m["id"] for m in modules if req_id in (m.get("requirement_ids") or [])]
        row["module_ids"] = mids
    for module in modules:
        rows = [row for row in acceptance or []
                if module["id"] in (row.get("module_ids") or [])]
        module["acceptance_items"] = [str(row.get("raw") or row.get("criterion") or "")
                                      for row in rows]
        for requirement_id in module.get("requirement_ids") or []:
            item = snapshot.by_id(requirement_id) if snapshot is not None else None
            if item is None:
                continue
            command, paths = command_for(item.get("text", ""))
            for path in paths:
                if path not in module["write_paths"]:
                    module["write_paths"].append(path)
            if command_is_runnable(command):
                line = f"cmd: {command}"
                if line not in module["acceptance_items"]:
                    module["acceptance_items"].append(line)
    _link_interface_acceptance(modules, acceptance or [])
    acceptance_map: dict[str, dict[str, Any]] = {}
    for row in acceptance or []:
        acc_id = str(row.get("id") or "")
        if not acc_id:
            continue
        mids = list(row.get("module_ids") or [])
        interfaces = []
        for module in modules:
            if module["id"] not in mids:
                continue
            for interface in module.get("interfaces") or []:
                if acc_id in (interface.get("acceptance_ids") or []):
                    interfaces.append({"module_id": module["id"],
                                       "interface_id": interface.get("interface_id"),
                                       "name": interface.get("name")})
        mapped_requirements = set()
        for module in modules:
            if module["id"] in mids:
                mapped_requirements.update(module.get("requirement_ids") or [])
        page_ids = [page["id"] for page in pages
                    if page.get("module_id") in mids or
                    set(page.get("requirement_ids") or []) & mapped_requirements]
        acceptance_map[acc_id] = {"modules": mids, "pages": page_ids,
                                   "interfaces": interfaces}

    # mapping 从同一规范化结构派生。
    mapping: list[dict[str, Any]] = []
    for requirement in getattr(snapshot, "requirements", []) if snapshot is not None else []:
        rid = str(requirement.get("id") or "")
        mids = [m["id"] for m in modules if rid in (m.get("requirement_ids") or [])]
        dids = [str(d.get("id")) for d in decisions
                if rid in [str(r) for r in d.get("requirement_ids") or []]]
        mapping.append({"requirement_id": rid, "module_ids": mids, "decision_ids": dids})
    for module in modules:
        for rid in module.get("requirement_ids") or []:
            if not any(row["requirement_id"] == rid for row in mapping):
                mapping.append({
                    "requirement_id": rid, "module_ids": [module["id"]],
                    "decision_ids": list(module.get("decision_ids") or []),
                })

    canonical_modules = []
    interfaces_view = []
    for row in modules_raw:
        module = row["module"]
        entry = {
            "module_key": row["module_key"],
            "module_id": module["id"],
            "name": module["name"],
            "responsibility": row["responsibility"],
            "kind": row["kind"] or "business",
            "necessity": row["necessity"],
            "source": row["source"],
            "requirement_ids": list(row["resolved_requirement_ids"]),
            "interfaces": [interface.get("interface_id") for interface in row["interfaces"]],
            "depends_on": list(module.get("depends_on") or []),
            "depends_on_keys": [module_key_by_id.get(d, d)
                                for d in module.get("depends_on") or []],
            "write_paths": list(module.get("write_paths") or []),
            "deliverables": _str_list([d.get("path") for d in module.get("deliverables") or []
                                       if isinstance(d, dict)]),
            "shared_resources": [r.get("id") for r in module.get("shared_resources") or []
                                 if isinstance(r, dict)],
        }
        canonical_modules.append(entry)
        for interface in row["interfaces"]:
            interfaces_view.append({
                "interface_id": interface.get("interface_id"),
                "module_id": module["id"],
                "module_key": row["module_key"],
                "name": interface.get("name"),
                "operation": interface.get("operation"),
                "caller": interface.get("caller"),
                "caller_modules": list(interface.get("caller_modules") or []),
                "parameters": deepcopy(interface.get("parameters") or []),
                "returns": deepcopy(interface.get("returns")),
                "errors": deepcopy(interface.get("errors") or []),
                "error_semantics": deepcopy(interface.get("error_semantics")),
                "requirement_ids": list(interface.get("requirement_ids") or []),
                "acceptance_ids": list(interface.get("acceptance_ids") or []),
            })
    canonical = {
        "schema_version": DESIGN_CONVERSION_VERSION,
        "source": str(design.get("source") or "draft_design"),
        "modules": canonical_modules,
        "interfaces": interfaces_view,
        "dependencies": dependencies,
        "shared_resources": deepcopy(resources),
        "pages": deepcopy(pages),
        "navigation": deepcopy(navigation),
        "deliverables": deepcopy(deliverables),
        "startup": deepcopy(startup),
        "acceptance_map": acceptance_map,
        "reference_migrations": deepcopy(reference_migrations),
        "conversion_errors": deepcopy(errors),
    }
    return {
        "design": design,
        "modules": modules,
        "mapping": mapping,
        "decisions": decisions,
        "acceptance": acceptance or [],
        "deliverables": deliverables,
        "shared_resources": resources,
        "startup": startup,
        "pages": pages,
        "aliases": {key: list(value) for key, value in aliases.items()},
        "module_id_by_key": module_id_by_key,
        "errors": errors,
        "reference_migrations": deepcopy(reference_migrations),
        "unresolved_calls": unresolved,
        "canonical": canonical,
    }


def _path_covered(write_paths: list[str], target: str) -> bool:
    target = _clean_path(target)
    if not target:
        return False
    for raw in write_paths:
        write = _clean_path(raw)
        if not write:
            continue
        if write == target:
            return True
        if write.endswith("/") and target.startswith(write):
            return True
        if target.endswith("/") and write.startswith(target):
            return True
        if "/" not in target and write.startswith(target.rstrip("/") + "/"):
            return True
    return False


def _design_contract_for_check(snapshot: Snapshot,
                               contract: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(contract, dict) and contract:
        return contract
    product = snapshot.product if isinstance(getattr(snapshot, "product", None), dict) else {}
    raw = product.get("delivery_contract") if isinstance(product, dict) else None
    if isinstance(raw, dict):
        return raw
    try:
        return frozen_delivery_contract(snapshot)
    except ContractError:
        return {}


def _requires_multipage(snapshot: Snapshot, contract: dict[str, Any]) -> bool:
    parts = [str(contract.get(key) or "") for key in
             ("delivery", "start", "entry", "interaction")]
    parts.extend(str(item) for item in contract.get("required_artifacts") or [])
    parts.extend(str(item.get("text") or "") for item in snapshot.items
                 if item.get("type") in ("requirement", "constraint"))
    text = " ".join(parts).casefold()
    return any(token in text for token in
               ("多页面", "多个页面", "多页面前端", "不是单页", "非单页", "multiple page",
                "multi-page"))


def _is_single_file_contract(contract: dict[str, Any]) -> bool:
    text = " ".join([str(contract.get("delivery") or "")]
                    + [str(item) for item in contract.get("required_artifacts") or []]
                    + [str(contract.get("start") or "")]).casefold()
    return "single_file" in text or "单文件" in text


def _design_issue(code: str, message: str, *, requirement_ids: list[str] | None = None,
                  scope: str = "design", module_ids: list[str] | None = None,
                  blocking: bool = True, **extra: Any) -> dict[str, Any]:
    row = {
        "code": code, "type": code, "issue": message, "message": message,
        "severity": "blocking" if blocking else "major",
        "blocking": blocking, "scope": scope,
        "requirement_ids": list(requirement_ids or []),
        "module_ids": list(module_ids or []),
        "design_issue": True,
    }
    for key, value in extra.items():
        if value not in (None, "", [], {}):
            row[key] = deepcopy(value)
    return row


_TYPE_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*|\d+|[\[\](),|]")


def _parse_type_expr(value: Any) -> tuple[str, list[Any]] | None:
    """安全的类型表达式解析；不执行 eval，只接受 Name/Generic/Tuple 形式。"""
    text = str(value or "").strip()
    if not text:
        return None
    tokens = _TYPE_TOKEN.findall(text)
    if "".join(tokens) != re.sub(r"\s+", "", text):
        return None
    position = 0

    def parse_node() -> tuple[str, list[Any]] | None:
        nonlocal position
        if position >= len(tokens):
            return None
        token = tokens[position]
        if token == "(":
            position += 1
            items: list[Any] = []
            while position < len(tokens) and tokens[position] != ")":
                node = parse_node()
                if node is None:
                    return None
                items.append(node)
                if position < len(tokens) and tokens[position] == ",":
                    position += 1
            if position >= len(tokens) or tokens[position] != ")":
                return None
            position += 1
            return ("tuple", items) if len(items) != 1 else items[0]
        if not re.match(r"[A-Za-z_]", token):
            return None
        position += 1
        base = token.split(".")[-1].lower()
        args: list[Any] = []
        if position < len(tokens) and tokens[position] == "[":
            position += 1
            while position < len(tokens) and tokens[position] != "]":
                node = parse_node()
                if node is None:
                    return None
                args.append(node)
                if position < len(tokens) and tokens[position] == ",":
                    position += 1
            if position >= len(tokens) or tokens[position] != "]":
                return None
            position += 1
        return base, args

    node = parse_node()
    if node is None or position != len(tokens):
        return None
    return node


def _type_base(node: tuple[str, list[Any]] | None) -> str:
    return node[0] if isinstance(node, tuple) and node else ""


def _type_shape(node: Any) -> Any:
    if not isinstance(node, tuple) or len(node) != 2:
        return None
    return (node[0], tuple(_type_shape(child) for child in node[1]))


def _split_signature_params(text: str) -> list[str] | None:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in str(text or ""):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
            if depth < 0:
                return None
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    if depth != 0:
        return None
    return parts


def _parse_signature(signature: str) -> tuple[list[tuple[str, Any]], Any] | None:
    match = re.match(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*\((.*)\)\s*->\s*(.+?)\s*$", str(signature or ""), re.S)
    if not match:
        return None
    raw_params = _split_signature_params(match.group(1))
    if raw_params is None:
        return None
    params: list[tuple[str, Any]] = []
    for item in raw_params:
        if not item:
            continue
        if ":" not in item:
            return None
        name, _, kind = item.partition(":")
        node = _parse_type_expr(kind)
        if node is None:
            return None
        params.append((name.strip(), node))
    ret = _parse_type_expr(match.group(2))
    if ret is None:
        return None
    return params, ret


def required_handle_request_interface() -> dict[str, Any]:
    return {
        "name": "handle_request",
        "operation": "处理 Web HTTP 请求并分发到业务模块",
        "caller": "Web 入口",
        "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
        "parameters": [
            {"name": "method", "type": "str"},
            {"name": "path", "type": "str"},
            {"name": "payload", "type": "dict"},
        ],
        "returns": {"type": "tuple[int, dict]", "description": "状态码与 JSON 响应体"},
        "errors": [{"condition": "请求参数非法", "message": "返回错误响应"}],
        "requirement_ids": [],
        "acceptance_ids": [],
    }


def _handle_request_contract_problems(interface: dict[str, Any]) -> list[str]:
    """按运行适配器类型结构核对 handle_request 参数顺序、类型、可调用性与返回二元组。"""
    problems: list[str] = []
    parameters = interface.get("parameters")
    expected = (("method", "str"), ("path", "str"), ("payload", "dict"))
    parsed_params: list[tuple[str, Any]] = []
    if not isinstance(parameters, list) or len(parameters) < 3:
        problems.append("参数须为 method: str, path: str, payload: dict")
    else:
        for index, item in enumerate(parameters):
            item = item if isinstance(item, dict) else {}
            name = str(item.get("name") or "").strip()
            raw_type = item.get("type") or item.get("datatype") or item.get("structure")
            node = _parse_type_expr(raw_type)
            if node is None:
                problems.append(f"参数 {name or index + 1} 缺少可解析的类型")
                continue
            parsed_params.append((name, node))
            if index < len(expected):
                want_name, want_type = expected[index]
                base = _type_base(node)
                if name != want_name:
                    problems.append(f"第 {index + 1} 个参数应为 {want_name}")
                if want_type == "str" and base != "str":
                    problems.append(f"参数 {want_name} 类型应为 str")
                if want_type == "dict" and base not in {"dict", "mapping", "object"}:
                    problems.append(f"参数 {want_name} 类型应为 dict")
            else:
                optional = (item.get("optional") is True or item.get("required") is False)
                has_default = any(key in item for key in ("default", "default_value")
                                  if item.get(key) is not None)
                if not (optional or has_default):
                    problems.append(f"额外参数 {name or index + 1} 不是可选参数，运行适配器无法提供")

    returns = interface.get("returns") if isinstance(interface.get("returns"), dict) else {}
    return_raw = returns.get("type") if isinstance(returns, dict) else None
    return_node = _parse_type_expr(return_raw)
    if return_node is None:
        problems.append("返回类型必须明确为 (status: int, body: dict) 二元组")
    else:
        ret_base = _type_base(return_node)
        args = return_node[1] if isinstance(return_node, tuple) else []
        if (ret_base != "tuple" or len(args) != 2
                or _type_base(args[0]) != "int"
                or _type_base(args[1]) not in {"dict", "mapping", "object"}):
            problems.append("返回类型须为 (status: int, body: dict) 二元组")

    signature = str(interface.get("signature") or "").strip()
    if signature:
        parsed_signature = _parse_signature(signature)
        if parsed_signature is None:
            problems.append("signature 无法按结构化类型解析")
        else:
            sig_params, sig_ret = parsed_signature
            if len(sig_params) != len(parsed_params):
                problems.append("signature 与 parameters 的参数数量不一致")
            else:
                for (left_name, left_node), (right_name, right_node) in zip(parsed_params, sig_params):
                    if left_name != right_name or _type_shape(left_node) != _type_shape(right_node):
                        problems.append("signature 与 parameters 的参数名或类型不一致")
                        break
            if return_node is not None and _type_shape(return_node) != _type_shape(sig_ret):
                problems.append("signature 与 returns 的返回类型不一致")
    return problems


def _design_state_issues(snapshot: Snapshot, trial: dict[str, Any], *,
                         contract: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """对已转换的规范化设计做统一检查；评审与最终审计都调用这里。"""
    issues: list[dict[str, Any]] = []
    contract = _design_contract_for_check(snapshot, contract)
    modules = trial.get("modules") or []
    canonical = trial.get("canonical") or {}
    module_rows = canonical.get("modules") or []
    module_by_id = {str(row.get("id") or ""): row for row in modules}
    module_label_by_id = {
        str(row.get("module_id") or row.get("id") or ""):
            str(row.get("module_key") or row.get("name") or row.get("module_id") or "")
        for row in module_rows
    }
    for module_id, module in module_by_id.items():
        module_label_by_id.setdefault(module_id, str(module.get("module_key") or module.get("name") or module_id))
    all_ids = set(module_by_id)

    def resolve_module_id(ref: Any) -> str:
        text = str(ref or "").strip()
        if not text:
            return ""
        if text in all_ids:
            return text
        folded = text.casefold()
        for module in modules:
            if folded in {str(module.get("name") or "").casefold(),
                          str(module.get("module_key") or "").casefold()}:
                return str(module.get("id") or "")
        for row in module_rows:
            if folded in {str(row.get("module_key") or "").casefold(),
                          str(row.get("name") or "").casefold()}:
                return str(row.get("module_id") or "")
        return text

    def add(code: str, message: str, **kwargs: Any) -> None:
        issues.append(_design_issue(code, message, **kwargs))

    # 转换程序暴露的结构错误。
    for error in trial.get("errors") or []:
        if not isinstance(error, dict):
            continue
        code = str(error.get("code") or "DESIGN_CONVERSION_ERROR")
        message = str(error.get("message") or "设计转换失败")
        if code in {"DESIGN_UNRESOLVED_REF", "DESIGN_AMBIGUOUS_REF"}:
            if "调用/依赖" in message:
                add("MODULE_DEPENDENCY_INVALID", message,
                    module_ids=[str(error.get("module_key") or "")])
            elif "共享资源" in message:
                add("SHARED_RESOURCE_OWNER_MISSING", message)
            else:
                add("DESIGN_REFERENCE_INVALID", message,
                    module_ids=[str(error.get("module_key") or "")])
        elif code == "DESIGN_UNRESOLVED_REQUIREMENT_REF":
            add("DESIGN_REFERENCE_INVALID", message,
                module_ids=[str(error.get("module_key") or "")])
        elif code == "SHARED_RESOURCE_INTERFACE_INVALID":
            add("SHARED_RESOURCE_INTERFACE_INVALID", message)
        else:
            add("DESIGN_CONVERSION_ERROR", message,
                module_ids=[str(error.get("module_key") or "")])

    if not modules:
        add("DESIGN_CONVERSION_ERROR", "设计方案没有可转换的模块")
    for error_call in trial.get("unresolved_calls") or []:
        add("MODULE_DEPENDENCY_INVALID",
            f"设计模块 {error_call.get('module_id')} 声明的调用/依赖 "
            f"{error_call.get('ref')} 无法解析到规格中的模块",
            module_ids=[str(error_call.get("module_id") or "")])

    # 模块结构、技术支撑类型和来源。
    for row in module_rows:
        module_id = str(row.get("module_id") or "")
        module = module_by_id.get(module_id)
        if module is None:
            continue
        label = str(row.get("module_key") or row.get("name") or module_id)
        responsibility = str(row.get("responsibility") or "").strip()
        refs = [str(ref) for ref in row.get("requirement_ids") or [] if str(ref)]
        kind = str(row.get("kind") or module.get("module_kind") or "").strip().casefold()
        support = kind == "support"
        interfaces = [item for item in module.get("interfaces") or [] if isinstance(item, dict)]
        if not responsibility:
            add("DESIGN_MODULE_INCOMPLETE", f"设计模块 {label} 没有说明职责",
                requirement_ids=refs, module_ids=[module_id])
        if support:
            problems = []
            if not str(row.get("necessity") or "").strip():
                problems.append("缺少必要性说明（necessity）")
            if not str(row.get("source") or "").strip():
                problems.append("缺少来源说明（source）")
            if not interfaces:
                problems.append("缺少接口契约")
            for interface in interfaces:
                parameters = interface.get("parameters")
                returns = interface.get("returns")
                if (not interface.get("parameters_declared")
                        or not isinstance(parameters, list)
                        or not isinstance(returns, dict)
                        or not (str(returns.get("type") or "").strip()
                                or str(returns.get("description") or "").strip()
                                or str(returns.get("structure") or "").strip()
                                or returns.get("fields") or returns.get("properties"))
                        or not (interface.get("error_defined") or "errors" in interface
                                or "error_semantics" in interface)
                        or not str(interface.get("caller") or "").strip()):
                    problems.append("接口缺少结构化的参数/返回/错误/调用方契约")
                    break
            if problems:
                add("SUPPORT_MODULE_INCOMPLETE",
                    f"技术支撑模块 {module_id}「{module.get('name')}」" + "；".join(problems),
                    requirement_ids=refs, module_ids=[module_id])
        elif not refs:
            add("MODULE_UNTRACED",
                f"模块 {module_id}「{module.get('name')}」没有明确类型或需求来源",
                module_ids=[module_id])
        for interface in interfaces:
            interface_problems: list[str] = []
            name = str(interface.get("name") or "未命名接口")
            if not str(interface.get("operation") or "").strip():
                interface_problems.append("缺少业务操作")
            parameters = interface.get("parameters")
            if not interface.get("parameters_declared"):
                interface_problems.append("缺少参数声明（无参请显式写 parameters: []）")
            elif not isinstance(parameters, list):
                interface_problems.append("参数声明必须是数组")
            elif parameters:
                for item in parameters:
                    if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                        interface_problems.append("参数缺少名称")
                        break
                    if not str(item.get("type") or item.get("datatype")
                               or item.get("structure") or "").strip():
                        interface_problems.append("参数缺少类型或结构")
                        break
            returns = interface.get("returns")
            if not isinstance(returns, dict) or not (
                    str(returns.get("type") or "").strip()
                    or str(returns.get("description") or "").strip()
                    or str(returns.get("structure") or "").strip()
                    or returns.get("fields") or returns.get("properties")):
                interface_problems.append("缺少返回结构")
            if not (interface.get("error_defined") or "errors" in interface
                    or "error_semantics" in interface):
                interface_problems.append("缺少错误语义")
            if not str(interface.get("caller") or "").strip():
                interface_problems.append("缺少调用方")
            known_requirements = set(snapshot.ids("requirement")) if snapshot is not None else set()
            known_acceptance = {str(row.get("id") or "") for row in
                                (trial.get("acceptance") or []) if row.get("id")}
            bad_req = [str(ref) for ref in interface.get("requirement_ids") or []
                       if known_requirements and str(ref) not in known_requirements]
            bad_acc = [str(ref) for ref in interface.get("acceptance_ids") or []
                       if known_acceptance and str(ref) not in known_acceptance]
            if bad_req or bad_acc:
                interface_problems.append(
                    "引用了不存在的"
                    + ("需求：" + "、".join(bad_req) if bad_req else "")
                    + ("；" if bad_req and bad_acc else "")
                    + ("ACC：" + "、".join(bad_acc) if bad_acc else ""))
            if interface_problems:
                add("INTERFACE_CONTRACT_INCOMPLETE",
                    f"{module_id} 接口 {name} 缺少：{'、'.join(interface_problems)}",
                    requirement_ids=refs, module_ids=[module_id])
            if interface_is_placeholder(interface):
                add("INTERFACE_PLACEHOLDER",
                    f"{module_id} 接口 {name} 仍是无依据占位契约",
                    requirement_ids=refs, module_ids=[module_id])

    # 依赖可解析且无环。
    raw_deps: dict[str, list[str]] = {mid: list(dict.fromkeys(
        str(dep) for dep in (module.get("depends_on") or []) if str(dep)))
        for mid, module in module_by_id.items()}
    for module_id, deps in raw_deps.items():
        for dep in deps:
            if dep == module_id or dep not in all_ids:
                add("MODULE_DEPENDENCY_INVALID",
                    f"模块 {module_id} 依赖了无效目标 {dep}", module_ids=[module_id])
    visiting: set[str] = set()
    visited: set[str] = set()
    reported: set[tuple[str, ...]] = set()

    def visit(node: str, path: list[str]) -> None:
        if node in visiting:
            start_index = path.index(node) if node in path else 0
            cycle = tuple(sorted(path[start_index:] + [node]))
            if cycle not in reported:
                reported.add(cycle)
                cycle_ids = path[start_index:] + [node]
                cycle_labels = [module_label_by_id.get(item, item) for item in cycle_ids]
                cycle_edges = [f"{cycle_labels[i]}→{cycle_labels[i + 1]}"
                               for i in range(len(cycle_labels) - 1)]
                dependencies = canonical.get("dependencies") or []
                via_resources = []
                for left, right in zip(cycle_ids, cycle_ids[1:]):
                    for edge in dependencies:
                        if (str(edge.get("from")) == str(left)
                                and str(edge.get("to")) == str(right)
                                and edge.get("via_resource")):
                            resource_id = str(edge.get("via_resource"))
                            if resource_id not in via_resources:
                                via_resources.append(resource_id)
                message = "模块依赖成环（存在依赖环）：" + " → ".join(cycle_labels)
                if via_resources:
                    message += "；环路由共享资源消费者关系引入：" + "、".join(via_resources)
                add("MODULE_DEPENDENCY_INVALID",
                    message,
                    module_ids=list(dict.fromkeys(cycle_ids)),
                    cycle=cycle_labels,
                    cycle_edges=cycle_edges,
                    via_resources=via_resources,
                    allowed_resolutions=[
                        "split_data_layer_and_http_dispatch",
                        "explicit_callback_injection_contract",
                    ],
                    fix_hint=(
                        "不得仅删除依赖边或把模块强行串行来绕过检查。必须明确解决依赖方向："
                        "优先将数据访问层与 HTTP 路由/分发拆分为单向依赖模块；"
                        "或完整声明回调注入契约（注入方、被注入接口、参数、注册/调用时机与调用方向），"
                        "并同步修正 calls/depends_on 与 shared_resources.consumers，"
                        "使依赖图无环且与实际调用一致。"))
            return
        if node in visited:
            return
        visiting.add(node)
        for child in raw_deps.get(node) or []:
            if child in raw_deps:
                visit(child, [*path, node])
        visiting.discard(node)
        visited.add(node)

    for node in raw_deps:
        visit(node, [])

    # 共享资源：唯一维护方、访问接口、统一契约版本。
    for resource in canonical.get("shared_resources") or []:
        if not isinstance(resource, dict):
            continue
        rid = str(resource.get("id") or resource.get("resource_id") or "未命名资源")
        owner = str(resource.get("owner_module") or "").strip()
        if not owner or owner not in all_ids:
            add("SHARED_RESOURCE_OWNER_MISSING",
                f"共享资源 {rid} 没有明确且有效的唯一维护方：{owner or '未声明'}")
        if not str(resource.get("access_interface") or resource.get("interface")
                   or resource.get("interfaces") or resource.get("api") or "").strip():
            add("SHARED_RESOURCE_INTERFACE_MISSING",
                f"共享资源 {rid} 没有说明访问接口")
        if resource.get("unresolved_interfaces"):
            add("SHARED_RESOURCE_INTERFACE_INVALID",
                f"共享资源 {rid} 引用了维护方不存在的公开接口："
                + "、".join(str(x) for x in resource.get("unresolved_interfaces") or []))
        if (resource.get("contract_definition") in (None, "", [], {})
                and any(key in resource for key in ("contract", "schema", "definition"))):
            add("SHARED_RESOURCE_CONTRACT_MISSING",
                f"共享资源 {rid} 缺少规范化的 contract_definition 定义")
    version_by_resource: dict[str, set[str]] = {}
    for module in modules:
        for item in module.get("shared_resources") or []:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or item.get("resource_id") or "").strip()
            version = str(item.get("contract_version") or "").strip()
            if rid and version:
                version_by_resource.setdefault(rid, set()).add(version)
    for rid, versions in version_by_resource.items():
        if len(versions) > 1:
            add("SHARED_RESOURCE_CONTRACT_CONFLICT",
                f"共享资源 {rid} 存在不兼容契约版本：{'、'.join(sorted(versions))}")

    # 交付物、页面、启动关系。
    deliverables = trial.get("deliverables") or canonical.get("deliverables") or {}
    if not isinstance(deliverables, dict) or not deliverables:
        add("DELIVERABLE_PATH_MISSING", "设计没有给出实际交付路径清单", scope="deliverables")
    else:
        required_rows = [row for row in deliverables.get("required") or []
                         if isinstance(row, dict)]
        pages = [row for row in deliverables.get("pages") or [] if isinstance(row, dict)]
        existing_pages = [{
            "page_id": page.get("id"), "route": page.get("route"),
            "path": page.get("path"), "module_id": page.get("module_id"),
        } for page in pages]
        all_rows: list[tuple[str, dict[str, Any]]] = []
        for section in ("required", "pages", "static_assets", "seed_data",
                        "runtime_generated"):
            for row in deliverables.get(section) or []:
                if isinstance(row, dict):
                    all_rows.append((section, row))
        for section, row in all_rows:
            path = row.get("path")
            if not _path_like(path) or str(path).strip() in {"启动脚本", "本地后端", "多页面前端"}:
                add("DELIVERABLE_PATH_MISSING",
                    f"交付物 {row.get('category') or row.get('kind') or section} 的路径 "
                    f"{path!r} 不是可检查的相对工程路径", scope="deliverables")
                continue
            clean_path = _clean_path(path)
            ref = ""
            for field in ("module_id", "owner_module", "producer_module", "module",
                          "produced_by", "created_by"):
                if isinstance(row.get(field), str) and row.get(field).strip():
                    ref = row[field].strip()
                    break
            ref = resolve_module_id(ref)
            if section == "runtime_generated":
                if ref not in all_ids:
                    add("DELIVERABLE_RUNTIME_MECHANISM_MISSING",
                        f"运行时生成文件 {clean_path} 没有绑定有效的创建模块",
                        scope="deliverables")
                mechanism = next((str(row.get(key) or "").strip() for key in
                                  ("mechanism", "trigger", "created_when", "generator",
                                   "generated_by_interface", "created_by_interface", "wiring")
                                  if str(row.get(key) or "").strip()), "")
                if not mechanism:
                    add("DELIVERABLE_RUNTIME_MECHANISM_MISSING",
                        f"运行时生成文件 {clean_path} 没有说明创建/触发机制",
                        scope="deliverables")
                continue
            if ref:
                if ref not in all_ids:
                    add("DELIVERABLE_OWNER_MISSING",
                        f"交付物 {clean_path} 声明的产出模块 {ref} 不存在",
                        scope="deliverables")
                elif not _path_covered(module_by_id[ref].get("write_paths") or [], clean_path):
                    add("DELIVERABLE_PATH_MISMATCH",
                        f"交付物 {clean_path} 与产出模块 {ref} 的写路径不一致",
                        scope="deliverables", module_ids=[ref])
            else:
                owners = [m["id"] for m in modules
                          if _path_covered(m.get("write_paths") or [], clean_path)]
                if not owners:
                    add("DELIVERABLE_OWNER_MISSING",
                        f"交付物 {clean_path} 没有模块的 write_paths 覆盖，无法确定产出模块",
                        scope="deliverables")
        entry = str(deliverables.get("entry") or "")
        if not _path_like(entry):
            add("DELIVERABLE_PATH_MISSING",
                "没有给出用户启动入口的实际相对路径", scope="deliverables")
        else:
            entry_owners = [m["id"] for m in modules
                            if _path_covered(m.get("write_paths") or [], _clean_path(entry))]
            if not entry_owners:
                add("DELIVERABLE_OWNER_MISSING",
                    f"用户启动入口 {entry} 没有模块 write_paths 覆盖",
                    scope="deliverables")
            http_modules = [
                str(module["id"]) for module in modules
                if any(isinstance(interface, dict) and interface.get("name") == "handle_request"
                       for interface in module.get("interfaces") or [])
            ]
            if http_modules and entry_owners and not any(
                    owner in http_modules for owner in entry_owners):
                startup = deliverables.get("startup") or deliverables.get("wiring") or {}
                if not isinstance(startup, dict):
                    startup = {}
                entry_ref = resolve_module_id(
                    startup.get("entry_module") or deliverables.get("entry_module") or "")
                backend_ref = resolve_module_id(
                    startup.get("backend_module") or deliverables.get("backend_module") or "")
                connection = startup.get("connection") or startup.get("wiring") or startup.get(
                    "sequence") or deliverables.get("connection") or ""
                problems = []
                if entry_ref not in entry_owners:
                    problems.append("启动入口所属模块")
                if backend_ref not in http_modules:
                    problems.append("HTTP 后端模块")
                if not str(connection).strip():
                    problems.append("启动与路由调用关系")
                if problems:
                    add("DELIVERABLE_ENTRY_MISMATCH",
                        f"启动入口 {entry} 与 HTTP 后端模块 {'、'.join(http_modules)} "
                        "的关系未明确，缺少：" + "、".join(problems), scope="deliverables")
        required_artifacts = [str(item).strip()
                              for item in contract.get("required_artifacts") or []
                              if str(item).strip()]
        categories = {str(row.get("category") or "").strip() for row in required_rows}
        categories |= {str(row.get("kind") or "").strip() for row in required_rows}
        all_paths = {_clean_path(row.get("path")) for _section, row in all_rows
                     if row.get("path")}
        for item in required_artifacts:
            if _path_like(item):
                if _clean_path(item) not in all_paths:
                    add("DELIVERABLE_PATH_MISSING",
                        f"必需交付物路径 {item} 没有出现在交付路径清单中",
                        scope="deliverables")
            elif item not in categories:
                add("DELIVERABLE_UNMAPPED",
                    f"交付类别「{item}」没有映射到实际工程路径", scope="deliverables")
        if _requires_multipage(snapshot, contract):
            distinct_paths = {_clean_path(page.get("path")) for page in pages
                              if _path_like(page.get("path"))}
            distinct_routes = {str(page.get("route") or "").strip() for page in pages
                               if str(page.get("route") or "").strip()}
            if len(distinct_paths) < 2 or len(distinct_routes) < 2:
                add("MULTIPAGE_NOT_DESIGNED",
                    "冻结要求为多页面，但设计给出的页面/路由不足两个，"
                    "不能用单页中的多个视图冒充多页面", scope="deliverables",
                    target="deliverables.pages", existing_pages=existing_pages)
            else:
                for page in pages:
                    if not _path_like(page.get("path")) or not str(page.get("route") or "").strip():
                        add("MULTIPAGE_NOT_DESIGNED",
                            "多页面设计中的每个页面都必须给出路由和直接访问的实际路径",
                            scope="deliverables", target="deliverables.pages",
                            existing_pages=existing_pages)
                        break
                navigation = canonical.get("navigation")
                edges = navigation.get("edges") if isinstance(navigation, dict) else []
                if not isinstance(edges, list) or not edges:
                    add("MULTIPAGE_NOT_DESIGNED",
                        "多页面设计要求提供结构化导航关系（起点、终点、访问入口），"
                        "自然语言描述不能作为导航已落实的依据", scope="deliverables",
                        target="deliverables.pages[*].navigation",
                        existing_pages=existing_pages)
                else:
                    page_refs = set()
                    for page in pages:
                        for key in (page.get("id"), page.get("route"), page.get("path")):
                            if str(key or "").strip():
                                page_refs.add(str(key).strip().casefold())
                    for edge in edges:
                        if not isinstance(edge, dict):
                            continue
                        edge_from = str(edge.get("from") or "").strip()
                        edge_to = str(edge.get("to") or "").strip()
                        access = str(edge.get("access") or "").strip()
                        if not edge_from or not edge_to or not access:
                            add("MULTIPAGE_NOT_DESIGNED",
                                "页面导航边必须同时给出起点、终点与访问入口",
                                scope="deliverables", target="deliverables.pages[*].navigation",
                                existing_pages=existing_pages)
                            break
                        if (edge_from.casefold() not in page_refs
                                or edge_to.casefold() not in page_refs):
                            add("MULTIPAGE_NOT_DESIGNED",
                                f"页面导航目标不存在：{edge_from} → {edge_to}",
                                scope="deliverables", target="deliverables.pages[*].navigation",
                                existing_pages=existing_pages)
                            break
        if _is_single_file_contract(contract):
            page_paths = {_clean_path(page.get("path")) for page in pages
                          if _path_like(page.get("path"))}
            if len(page_paths) > 1:
                add("DESIGN_CAPABILITY_GAP",
                    "冻结交付要求单文件，但设计给出了多个页面文件", scope="deliverables")
        allows_backend = contract.get("allows_backend")
        capability = str(contract.get("capability") or "")
        app_type_value = str(contract.get("app_type") or "cli")
        http_modules: list[str] = []
        handle_candidates = 0
        backend_targets = [
            {"module_key": module.get("module_key"), "module_id": module.get("id"),
             "name": module.get("name"),
             "write_paths": list(module.get("write_paths") or [])}
            for module in modules
            if str(module.get("module_kind") or "").casefold() == "support"
            or any(str(path).endswith(".py") for path in module.get("write_paths") or [])
            or any(token in (str(module.get("name") or "") + str(module.get("responsibility") or ""))
                   for token in ("后端", "HTTP", "http", "接口", "server", "入口"))
        ]
        if not backend_targets:
            backend_targets = [
                {"module_key": module.get("module_key"), "module_id": module.get("id"),
                 "name": module.get("name"),
                 "write_paths": list(module.get("write_paths") or [])}
                for module in modules
            ]
        for module in modules:
            for interface in module.get("interfaces") or []:
                if not isinstance(interface, dict) or interface.get("name") != "handle_request":
                    continue
                handle_candidates += 1
                signature_problems = _handle_request_contract_problems(interface)
                if signature_problems:
                    add("DESIGN_CAPABILITY_GAP",
                        f"模块 {module.get('id')} 的 handle_request 接口不符合运行适配器契约："
                        + "；".join(signature_problems),
                        module_ids=[str(module.get("id") or "")], scope="capability",
                        target_module={"module_key": module.get("module_key"),
                                       "module_id": module.get("id"),
                                       "name": module.get("name")},
                        required_interface=required_handle_request_interface())
                elif str(module.get("id") or "") not in http_modules:
                    http_modules.append(str(module.get("id") or ""))
        if app_type_value == "web":
            binary_exts = (".exe", ".dll", ".msi", ".dmg", ".apk")
            web_static_exts = (".html", ".css", ".js")
            for module in modules:
                wpaths = [str(p or "").strip().lower() for p in (module.get("write_paths") or []) if str(p or "").strip()]
                if not wpaths:
                    continue
                if any(p.endswith(binary_exts) for p in wpaths):
                    add("DESIGN_CAPABILITY_GAP",
                        f"模块 {module.get('id')} 声明了不支持的预编译二进制产物，请改为源码或静态资源文件",
                        module_ids=[str(module.get("id") or "")], scope="capability")
                elif allows_backend is False or capability == "static_web":
                    if not any(p.endswith(web_static_exts) for p in wpaths):
                        add("DESIGN_CAPABILITY_GAP",
                            f"static_web 模块 {module.get('id')} 缺少 .html/.css/.js 前端文件，无法进入纯静态构建",
                            module_ids=[str(module.get("id") or "")], scope="capability")
        if app_type_value == "web" and (allows_backend is False or capability == "static_web"):
            if http_modules:
                add("DESIGN_CAPABILITY_GAP",
                    "冻结交付要求无后端/静态页面，但设计包含 HTTP 后端模块 "
                    + "、".join(http_modules))
        elif app_type_value == "web" and (
                capability == "web_service" or allows_backend is True):
            if not handle_candidates:
                add("DESIGN_CAPABILITY_GAP",
                    "已登记运行能力 web_service 需要 HTTP 接口边界，"
                    "设计中缺少导出 handle_request(method, path, payload) 的后端模块",
                    scope="capability", target_modules=backend_targets,
                    required_interface=required_handle_request_interface())
        if contract.get("allows_external_dependencies") is False:
            for row, module in zip(module_rows, modules):
                declared = " ".join(
                    str(value) for key in ("external_dependencies", "dependencies",
                                           "third_party_dependencies")
                    for value in (row.get("raw", {}).get(key) or [])
                    if str(value).strip())
                if declared:
                    from .constraints import introduces_third_party_dependency
                    if introduces_third_party_dependency(declared):
                        add("CONSTRAINT_VIOLATION",
                            f"模块 {module.get('id')} 声明了外部依赖：{declared}",
                            module_ids=[str(module.get("id") or "")],
                            requirement_ids=list(module.get("requirement_ids") or []))

    # 冻结要求与设计/验收绑定。
    requirements = list(getattr(snapshot, "requirements", []) or [])
    detail_keywords = (
        (("分数段", "分数分布"),
         ("分数段", "score_band", "score_bands", "bands", "distribution", "分数分布")),
    )
    for item in requirements:
        rid = str(item.get("id") or "")
        requirement_text = " ".join([
            str(item.get("text") or ""),
            " ".join(str(x) for x in item.get("normal_flow") or []),
            " ".join(str(x) for x in item.get("rules") or []),
        ])
        for triggers, accepted in detail_keywords:
            if not any(token in requirement_text for token in triggers):
                continue
            covering = [module for module in modules
                        if rid in (module.get("requirement_ids") or [])]
            evidence = json.dumps([
                (module.get("interfaces") or []) for module in covering
            ], ensure_ascii=False)
            if not any(token in evidence for token in accepted):
                add("REQUIREMENT_DETAIL_UNBOUND",
                    f"冻结需求 {rid} 要求“分数段分布”，但覆盖模块的接口与返回结构未体现"
                    "分数段区间、人数统计及空班级/未录成绩处理",
                    requirement_ids=[rid], scope="design",
                    target_modules=[{"module_key": m.get("module_key"),
                                     "module_id": m.get("id"), "name": m.get("name")}
                                    for m in covering],
                    required_detail={"name": "分数段分布",
                                     "fields": ["average", "pass_rate", "bands"],
                                     "rules": ["区间边界明确", "每个有效成绩只进入一个区间",
                                               "未录成绩和空班级单独处理", "退课/改分后按现存记录重算"]})
    if modules:
        covered = {str(ref) for module in modules
                   for ref in module.get("requirement_ids") or []}
        for item in requirements:
            rid = str(item.get("id") or "")
            if rid not in covered:
                add("REQUIREMENT_DESIGN_UNBOUND",
                    f"冻结需求 {rid} 没有对应的设计模块", requirement_ids=[rid])
    acceptance = trial.get("acceptance") or []
    if acceptance:
        by_req: dict[str, list[dict[str, Any]]] = {}
        for row in acceptance:
            by_req.setdefault(str(row.get("requirement_id") or ""), []).append(row)
        for item in requirements:
            rid = str(item.get("id") or "")
            rows = by_req.get(rid) or []
            if not rows:
                add("REQUIREMENT_DESIGN_UNBOUND",
                    f"冻结需求 {rid} 没有对应验收绑定", requirement_ids=[rid])
                continue
            if not any(row.get("module_ids") for row in rows):
                add("REQUIREMENT_DESIGN_UNBOUND",
                    f"冻结需求 {rid} 的验收没有绑定到任何设计模块", requirement_ids=[rid])
    startup_info = trial.get("startup") or deliverables.get("startup") or {}
    if not isinstance(startup_info, dict):
        startup_info = {}
    needs_auto_open = False
    for item in getattr(snapshot, "items", []) or []:
        text = str(item.get("text") or "")
        if "自动打开首页" in text or "自动打开浏览器" in text or "自动打开本地首页" in text:
            needs_auto_open = True
        if item.get("type") == "requirement":
            for value in item.get("acceptance") or []:
                if "自动打开" in str(value):
                    needs_auto_open = True
    if needs_auto_open:
        auto_flags = ("auto_open", "auto_open_home", "open_browser", "open_home",
                      "auto_open_browser")
        auto_enabled = any(startup_info.get(key) is True for key in auto_flags)
        entry_ref = resolve_module_id(startup_info.get("entry_module")
                                      or deliverables.get("entry_module"))
        entry_path = str(deliverables.get("entry") or "")
        entry_mod_paths = module_by_id.get(entry_ref, {}).get("write_paths") or [] if entry_ref else []
        all_mod_paths = [p for m in modules for p in (m.get("write_paths") or [])]
        entry_covered = bool(entry_path and (
            _path_covered(entry_mod_paths, _clean_path(entry_path))
            or (bool(entry_mod_paths) and _path_covered(all_mod_paths, _clean_path(entry_path)))
        ))
        entry_ok = bool(entry_ref and entry_ref in all_ids and entry_covered)
        if not (auto_enabled and entry_ok):
            add("STARTUP_AUTO_OPEN_MISSING",
                "冻结要求启动后自动打开首页，但设计未保存结构化自动打开行为"
                "（startup.auto_open=true）或启动入口模块/首页入口路径未覆盖", scope="deliverables")
    for gap in design_gap_rows(trial.get("design") or {}):
        if gap.get("blocking"):
            add("DESIGN_GAP_UNRESOLVED",
                "草案仍有未解决的关键设计缺口：" + str(gap.get("question") or "未说明"),
                requirement_ids=list(gap.get("impact") or []))
    return issues


def design_problems(snapshot: Snapshot, design: dict[str, Any], *,
                    features: Any = None, contract: dict[str, Any] | None = None,
                    decisions: list[dict[str, Any]] | None = None,
                    acceptance: list[dict[str, Any]] | None = None,
                    base: Draft | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """在内存中按真实转换程序试生成规格，并返回统一检查问题。"""
    if not isinstance(design, dict) or not design:
        return [_design_issue(
            "DESIGN_CONTRACT_MISSING",
            "草案没有给出工程边界设计（模块职责、接口、共享资源、交付路径）")], {}
    check_acceptance = acceptance
    if check_acceptance is None and snapshot is not None:
        check_acceptance = []
        for item in getattr(snapshot, "requirements", []) or []:
            if item.get("acceptance"):
                check_acceptance.extend(acceptance_contract_rows(
                    item, [], snapshot))
    trial = convert_design_to_spec(
        snapshot, design,
        decisions=deepcopy(decisions) if decisions is not None else [],
        acceptance=deepcopy(check_acceptance) if check_acceptance else [],
        features=features, base=base, contract=contract)
    issues = _design_state_issues(snapshot, trial, contract=contract)
    trial["issues"] = issues
    return issues, trial


def _remap_collapsed_shared_resources(resources: Any, old_ids: set[str],
                                      physical_id: str) -> None:
    """单文件折叠后把资源和消费方引用收敛到唯一物理模块，悬空引用保持原样继续阻断。"""
    if not isinstance(resources, list) or not physical_id:
        return
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        original_owner = str(resource.get("owner_module") or "")
        if original_owner in old_ids:
            resource["owner_module"] = physical_id
            if original_owner != physical_id:
                resource.setdefault("owner_logical_unit", original_owner)
        for key in ("consumers", "consumer_modules"):
            values = resource.get(key)
            if not isinstance(values, list):
                continue
            mapped: list[str] = []
            logical: list[str] = []
            for value in values:
                text = str(value)
                if text in old_ids:
                    if text != physical_id:
                        logical.append(text)
                    text = physical_id
                if text and text not in mapped:
                    mapped.append(text)
            resource[key] = mapped
            if logical:
                resource.setdefault("consumer_logical_units", logical)


def _remap_collapsed_single_file_design(converted: dict[str, Any],
                                        modules: list[dict[str, Any]]) -> None:
    if len(modules) != 1:
        return
    physical_id = str(modules[0].get("id") or "")
    units = modules[0].get("logical_units") or []
    old_ids = {str(unit.get("unit_id") or "") for unit in units
               if isinstance(unit, dict) and unit.get("unit_id")}
    if not physical_id or not old_ids:
        return
    _remap_collapsed_shared_resources(converted.get("shared_resources"), old_ids, physical_id)
    canonical = converted.get("canonical")
    if isinstance(canonical, dict):
        _remap_collapsed_shared_resources(canonical.get("shared_resources"),
                                          old_ids, physical_id)


def _legacy_augment_web_spec(snapshot: Snapshot, decisions: list[dict[str, Any]],
                      modules: list[dict[str, Any]], mapping: list[dict[str, Any]],
                      acceptance: list[dict[str, Any]], base: Draft,
                      app_type: str) -> None:
    """按冻结交付契约补齐 Web 模块，不预设表单/列表等业务页面形态。"""
    if app_type != "web":
        return
    contract = frozen_delivery_contract(snapshot)
    static_capability = contract.get("capability") == "static_web" or (
        app_type == "web" and contract.get("allows_backend") is False)
    single_file = contract.get("delivery") == "single_file"
    existing_ids = [str(item.get("id")) for item in modules if item.get("id")]
    existing_paths = {str(path) for item in modules for path in item.get("write_paths") or []}
    design_deliverables = normalize_deliverables(
        base.design if isinstance(base.design, dict) else {}, modules)
    design_page_paths = [
        _clean_path(row.get("path")) for row in design_deliverables.get("pages") or []
        if isinstance(row, dict) and _clean_path(row.get("path"))
    ] or ["web/index.html"]
    design_static = [
        _clean_path(row.get("path")) for row in design_deliverables.get("static_assets") or []
        if isinstance(row, dict) and _clean_path(row.get("path"))
    ]
    design_js = [path for path in design_static if path.lower().endswith((".js", ".mjs"))] or ["web/app.js"]
    design_css = [path for path in design_static if path.lower().endswith(".css")]
    req_ids: list[str] = []
    for item in modules:
        for ref in item.get("requirement_ids") or []:
            if str(ref) not in req_ids:
                req_ids.append(str(ref))
    if not req_ids:
        req_ids = [str(row["id"]) for row in snapshot.requirements[:1]] or ["R-01"]
    next_index = len(modules) + 1

    target_entry = str(contract.get("entry") or ("index.html" if static_capability
                                                 else "web/index.html"))
    if static_capability and single_file:
        # Single-file static delivery encapsulates the reviewed logical units in
        # one HTML file; responsibilities, interfaces, states, acceptance and
        # source mapping are preserved instead of collapsing to a generic page.
        original_modules = deepcopy(modules)
        logical_units = []
        for module in original_modules:
            logical_units.append({
                "unit_id": str(module.get("id") or ""),
                "name": str(module.get("name") or ""),
                "responsibility": str(module.get("responsibility") or ""),
                "requirement_ids": list(module.get("requirement_ids") or []),
                "decision_ids": list(module.get("decision_ids") or []),
                "interfaces": deepcopy(module.get("interfaces") or []),
                "acceptance_items": list(module.get("acceptance_items") or []),
                "state_changes": list(module.get("state_changes") or []),
            })
        if not logical_units:
            logical_units = [{
                "unit_id": "U-01",
                "name": "核心页面逻辑",
                "responsibility": "实现已审查需求：" + _req_digest(snapshot),
                "requirement_ids": list(req_ids), "decision_ids": [],
                "interfaces": [], "acceptance_items": [], "state_changes": [],
            }]
        all_requirement_ids = [str(item["id"]) for item in snapshot.requirements] or list(req_ids)
        all_interfaces: list[dict[str, Any]] = []
        for unit in logical_units:
            for interface in unit.get("interfaces") or []:
                if interface not in all_interfaces:
                    all_interfaces.append(deepcopy(interface))
        unit_text = "；".join(
            f"{unit['name']}：{unit['responsibility']}"
            for unit in logical_units if unit.get("name") or unit.get("responsibility"))
        decision_ids = [str(row.get("id")) for row in decisions if row.get("id")]
        modules.clear()
        mapping.clear()
        acceptance_items: list[str] = []
        for row in acceptance:
            row["module_ids"] = ["M-01"]
            raw = str(row.get("raw") or row.get("criterion") or "").strip()
            if raw and raw not in acceptance_items:
                acceptance_items.append(raw)
        for unit in logical_units:
            for item in unit.get("acceptance_items") or []:
                if item and item not in acceptance_items:
                    acceptance_items.append(item)
        delivery_item = "可在 file:// 离线打开并完成上述逻辑单元，不依赖后端服务或网络请求"
        if delivery_item not in acceptance_items:
            acceptance_items.append(delivery_item)
        module = {
            "id": "M-01", "name": "Web 单页",
            "responsibility": (f"在单个离线 HTML 文件 {target_entry} 中封装实现：{unit_text}；"
                               "内嵌样式与脚本，不依赖后端服务或网络请求"),
            "requirement_ids": all_requirement_ids, "decision_ids": decision_ids,
            "interfaces": all_interfaces,
            "estimate_days": max(1.0, float(len(all_requirement_ids))),
            "deliverable": target_entry,
            "acceptance_items": acceptance_items,
            "depends_on": [], "write_paths": [target_entry],
            "suggested_role": "ai",
            "logical_units": logical_units,
        }
        modules.append(module)
        for requirement_id in all_requirement_ids:
            decision_ids_for_req = [
                str(row.get("id")) for row in decisions
                if requirement_id in [str(item) for item in row.get("requirement_ids") or []]
            ]
            if not decision_ids_for_req and decision_ids:
                decision_ids_for_req = [decision_ids[0]]
            mapping.append({"requirement_id": requirement_id, "module_ids": ["M-01"],
                            "decision_ids": decision_ids_for_req})
        return

    digest = _req_digest(snapshot)

    def add_module(name: str, responsibility: str, interfaces: list[dict[str, Any]],
                   write_paths: list[str], acceptance_items: list[str],
                   depends_on: list[str], estimate: float) -> dict[str, Any] | None:
        nonlocal next_index
        if any(path in existing_paths for path in write_paths):
            return None
        normalized_name = re.sub(r"\s+", "", name).lower()
        if any(re.sub(r"\s+", "", str(item.get("name") or "")).lower() == normalized_name
               for item in modules):
            return None
        if write_paths == ["web_backend.py"] and any(
                "handle_request" in {str(i.get("name")) for i in item.get("interfaces") or []
                                     if isinstance(i, dict)}
                for item in modules):
            return None
        index = next_index
        next_index += 1
        decision_id = f"DEC-{index:02d}"
        decisions.append({
            "id": decision_id, "scope": responsibility,
            "choice": f"实现{name}：{responsibility}",
            "reason": (f"为冻结交付契约（{contract.get('capability')}）提供必要技术支撑，"
                       f"覆盖已审查需求：{digest}；不新增业务行为"),
            "requirement_ids": list(req_ids), "draft_ids": [base.draft_id],
            "claim_ids": [], "origin": "web_contract", "satisfies": "full",
            "cost_days": estimate, "needs_human": False,
        })
        module = {
            "id": f"M-{index:02d}", "name": name, "responsibility": responsibility,
            "requirement_ids": list(req_ids), "decision_ids": [decision_id],
            "interfaces": interfaces, "estimate_days": estimate,
            "deliverable": write_paths[0], "acceptance_items": acceptance_items,
            "depends_on": list(depends_on), "write_paths": write_paths,
            "suggested_role": "ai",
        }
        modules.append(module)
        for req_id in req_ids:
            if not any(row.get("requirement_id") == req_id
                       and module["id"] in (row.get("module_ids") or [])
                       for row in mapping):
                mapping.append({"requirement_id": req_id, "module_ids": [module["id"]],
                                "decision_ids": [decision_id]})
        existing_paths.update(write_paths)
        return module

    backend = None
    if not static_capability:
        backend = next((
            item for item in modules
            if any(isinstance(interface, dict) and interface.get("name") == "handle_request"
                   for interface in item.get("interfaces") or [])
            or "web_backend.py" in (item.get("write_paths") or [])
        ), None)
        if backend is not None:
            existing_paths.update(str(path) for path in backend.get("write_paths") or [])
    if not static_capability and backend is None:
        backend = add_module(
            "Web 接口后端",
            f"技术支撑模块（必要性：为交付契约提供可运行的 HTTP 接口边界；"
            f"职责：解析 HTTP 方法与路径、校验输入并调用领域模块，返回 (status, body)，"
            f"路由与响应语义覆盖已审查需求：{digest}）。",
            [{
                "name": "handle_request",
                "operation": "处理 Web HTTP 请求并分发到领域模块",
                "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
                "input": "method: str, path: str, payload: dict",
                "output": "(status: int, body: dict)",
                "input_contract": "method 为 HTTP 方法，path 为接口路径，payload 为 JSON 对象",
                "output_contract": "返回 (status, body) 二元组，body 为 JSON 对象",
                "parameters": [
                    {"name": "method", "type": "str"},
                    {"name": "path", "type": "str"},
                    {"name": "payload", "type": "dict"},
                ],
                "returns": {"type": "tuple[int, dict]", "description": "状态码与 JSON 响应体"},
                "errors": ["ValueError：请求参数非法时返回错误响应"],
                "error_semantics": ["请求参数非法时返回错误响应"], "error_defined": True,
                "caller": "Web 入口", "requirement_ids": [], "acceptance_ids": [],
            }],
            ["web_backend.py"],
            [f"接口按已审查需求与冻结验收返回状态码和 JSON 结果：{digest}",
             "非法输入返回明确错误状态与错误信息"],
            existing_ids, 1.0)
    page = add_module(
        "Web 页面结构",
        f"技术支撑模块（必要性：为浏览器提供可加载的页面入口；"
        f"职责：承载已审查需求对应的页面展示与交互控件：{digest}；"
        "页面结构由需求与设计决定，不预设特定业务布局）。",
        [_support_interface("pageShell", "已审查页面路由与页面状态",
                            "包含导航、内容区域与前端资源引用的 HTML 结构")],
        design_page_paths, ["页面结构覆盖已审查交互与结果展示，并引用前端资源"],
        [backend["id"]] if backend is not None else [], 0.5)
    script = add_module(
        "Web 前端脚本",
        f"技术支撑模块（必要性：把页面交互连接到契约接口并更新状态；"
        f"职责：实现页面交互、状态更新与后端接口调用，覆盖已审查需求：{digest}；"
        "接口路径由已审查设计决定）。",
        [_support_interface("appRuntime", "页面事件、表单与接口响应",
                            "页面状态更新与错误提示")],
        design_js, ["页面交互调用契约接口并更新页面状态与错误提示"],
        [row["id"] for row in (page, backend) if row is not None], 0.5)
    required_paths = {str(item) for item in contract.get("required_artifacts") or []}
    css_paths = design_css or (["web/style.css"] if any(
        path.lower().endswith(".css") for path in required_paths) else [])
    if css_paths:
        add_module(
            "Web 页面样式",
            f"技术支撑模块（必要性：交付契约或方案设计要求独立样式产物；"
            f"职责：为已审查需求对应的页面提供基础排版与状态/错误提示样式：{digest}；"
            "不新增业务行为）。",
            [_support_interface("pageStyles", "页面结构与状态标记",
                                "排版、状态与错误提示样式")],
            css_paths, ["页面包含基础样式"],
            [row["id"] for row in (page, script) if row is not None], 0.25)
    if backend is not None:
        for row in acceptance:
            if not row.get("module_ids"):
                row["module_ids"] = [backend["id"]]


@dataclass
class Spec:
    spec_id: str
    version: int
    status: str
    snapshot_id: str
    snapshot_version: int
    snapshot_hash: str
    architecture: str
    base_draft: str
    decisions: list[dict[str, Any]]
    modules: list[dict[str, Any]]
    mapping: list[dict[str, Any]]
    acceptance: list[dict[str, Any]]
    non_goals: list[dict[str, Any]]
    open_items: list[dict[str, Any]]
    not_adopted: list[dict[str, Any]]
    effort: dict[str, Any]
    review_ref: dict[str, str]
    created_at: str = field(default_factory=now_iso)
    revisions: list[dict[str, Any]] = field(default_factory=list)
    escalation: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    app_type: str = "cli"
    requirements: list[dict[str, Any]] = field(default_factory=list)
    delivery_contract: dict[str, Any] = field(default_factory=dict)
    constraints: list[str] = field(default_factory=list)
    fact_checks: list[dict[str, Any]] = field(default_factory=list)
    engineering_tasks: list[dict[str, Any]] = field(default_factory=list)
    layout_mode: str | None = None
    design_contract: dict[str, Any] | None = None
    source_binding: dict[str, Any] = field(default_factory=dict)

    @property
    def hash(self) -> str:
        return content_hash(self._content())

    @property
    def content_fingerprint(self) -> str:
        """忽略版本号的正文指纹，用于判断修订是否真的改了内容。"""
        content = self._content()
        content.pop("version", None)
        return content_hash(content)

    def _content(self) -> dict[str, Any]:
        content = {
            "spec_id": self.spec_id,
            "app_type": self.app_type,
            "version": self.version,
            "snapshot_ref": {"snapshot_id": self.snapshot_id,
                             "version": self.snapshot_version,
                             "hash": self.snapshot_hash},
            "review_ref": self.review_ref,
            "architecture": self.architecture,
            "base_draft": self.base_draft,
            "decisions": self.decisions,
            "modules": self.modules,
            "mapping": self.mapping,
            "acceptance": self.acceptance,
            "non_goals": self.non_goals,
            "open_items": self.open_items,
            "not_adopted": self.not_adopted,
            "effort": self.effort,
        }
        if self.requirements:
            content["requirements"] = self.requirements
        if self.delivery_contract:
            content["delivery_contract"] = self.delivery_contract
        if self.constraints:
            content["constraints"] = list(self.constraints)
        if self.fact_checks:
            content["fact_checks"] = deepcopy(self.fact_checks)
        if self.layout_mode is not None:
            content["layout_mode"] = self.layout_mode
        if self.engineering_tasks:
            content["engineering_tasks"] = deepcopy(self.engineering_tasks)
        if self.design_contract is not None:
            content["design_contract"] = deepcopy(self.design_contract)
        if self.source_binding:
            content["source_binding"] = deepcopy(self.source_binding)
        return content

    @property
    def blocking_open_items(self) -> list[dict[str, Any]]:
        return [row for row in self.open_items if row["blocking"] and not row["resolution"]]

    def to_json(self) -> dict[str, Any]:
        payload = {**self._content(), "hash": self.hash, "status": self.status,
                   "created_at": self.created_at, "revisions": self.revisions,
                   "escalation": self.escalation}
        if self.review is not None:
            payload["review"] = self.review
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Spec":
        try:
            spec = cls(
                spec_id=payload["spec_id"], version=int(payload["version"]),
                status=payload["status"],
                snapshot_id=payload["snapshot_ref"]["snapshot_id"],
                snapshot_version=int(payload["snapshot_ref"]["version"]),
                snapshot_hash=payload["snapshot_ref"]["hash"],
                architecture=payload["architecture"],
                base_draft=payload["base_draft"],
                decisions=payload["decisions"], modules=payload["modules"],
                mapping=payload["mapping"], acceptance=payload["acceptance"],
                non_goals=payload.get("non_goals", []),
                open_items=payload.get("open_items", []),
                not_adopted=payload.get("not_adopted", []),
                effort=payload["effort"], review_ref=payload["review_ref"],
                created_at=payload.get("created_at", now_iso()),
                revisions=list(payload.get("revisions", [])),
                escalation=payload.get("escalation"),
                review=payload.get("review"),
                app_type=str(payload.get("app_type") or "cli"),
                requirements=deepcopy(payload.get("requirements") or []),
                delivery_contract=deepcopy(payload.get("delivery_contract") or {}),
                constraints=list(payload.get("constraints") or []),
                fact_checks=deepcopy(payload.get("fact_checks") or []),
                layout_mode=payload.get("layout_mode"),
                engineering_tasks=deepcopy(payload.get("engineering_tasks") or []),
                design_contract=deepcopy(payload.get("design_contract")),
                source_binding=deepcopy(payload.get("source_binding") or {}),
            )
        except KeyError as error:
            raise ContractError("INVALID_SPEC", f"规格缺少字段 {error}", "spec") from None
        if payload.get("hash") and payload["hash"] != spec.hash:
            raise ContractError("HASH_MISMATCH", "规格内容与记录的哈希不一致", "hash")
        return spec


def effort_for(modules: list[dict[str, Any]]) -> dict[str, Any]:
    """按模块估算重算 PERT；修订后必须走这里，避免手改总工期。"""
    packages = []
    missing = 0
    for module in modules:
        estimate = module.get("estimate_days")
        if not isinstance(estimate, (int, float)):
            missing += 1
            continue
        packages.append({"name": module["name"],
                         "optimistic": round(estimate * 0.8, 1),
                         "likely": estimate,
                         "pessimistic": round(estimate * 1.6, 1)})
    if missing:
        packages.append({"name": f"{missing} 个模块估算待补",
                         "optimistic": round(missing * 0.5, 1),
                         "likely": float(missing),
                         "pessimistic": round(missing * 2.0, 1)})
    packages.append({"name": "联调、验收与演示准备", "optimistic": 2.0,
                     "likely": 3.0, "pessimistic": 5.0})
    return pert(packages)


def spec_source_binding(snapshot: Snapshot, base: Draft,
                        reviews: dict[str, Any],
                        features: dict[str, Any] | None = None) -> dict[str, Any]:
    from .features import features_fingerprint

    fingerprint = (features_fingerprint(features) if isinstance(features, dict)
                   else base.features_fingerprint)
    bindings = reviews.get("draft_bindings") if isinstance(reviews, dict) else None
    return {
        "schema_version": 1,
        "snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                         "version": snapshot.version, "hash": snapshot.hash},
        "review_ref": {"hash": content_hash(reviews)},
        "draft_hashes": {
            str(draft_id): str(row.get("hash") or "")
            for draft_id, row in (bindings or {}).items() if isinstance(row, dict)
        },
        "base_draft": base.draft_id,
        "base_draft_hash": base.hash,
        "features_fingerprint": fingerprint,
        "protocol_version": base.protocol_version,
    }


def spec_binding_problems(spec: Spec, snapshot: Snapshot, *,
                          features: dict[str, Any] | None = None,
                          drafts: dict[str, Draft] | None = None) -> list[str]:
    """规格复用时核对来源 ID、版本、内容哈希、功能指纹与设计协议。"""
    problems: list[str] = []
    if int(getattr(snapshot, "hash_version", 2) or 2) < 2:
        problems.append("需求快照使用旧哈希规则，不能静默复用为当前规格来源")
    if (str(spec.snapshot_id) != str(snapshot.snapshot_id)
            or int(spec.snapshot_version) != int(snapshot.version)
            or str(spec.snapshot_hash) != snapshot.hash):
        problems.append("规格绑定的需求快照与当前快照不一致")
    binding = spec.source_binding if isinstance(spec.source_binding, dict) else {}
    if not binding:
        problems.append("规格缺少来源绑定，不能静默当作当前有效结果复用")
        return problems
    ref = binding.get("snapshot_ref") if isinstance(binding.get("snapshot_ref"), dict) else {}
    if (str(ref.get("snapshot_id") or "") != str(snapshot.snapshot_id)
            or int(ref.get("version") or 0) != int(snapshot.version)
            or str(ref.get("hash") or "") != snapshot.hash):
        problems.append("规格来源绑定中的快照已失效")
    review_ref = binding.get("review_ref") if isinstance(binding.get("review_ref"), dict) else {}
    expected_review = str((spec.review_ref or {}).get("hash") or "")
    if expected_review and str(review_ref.get("hash") or "") != expected_review:
        problems.append("规格来源绑定中的评审哈希与规格记录不一致")
    if features is not None:
        from .features import features_fingerprint

        current = features_fingerprint(features)
        if str(binding.get("features_fingerprint") or "") != current:
            problems.append("规格绑定的功能清单指纹已变化")
    if drafts:
        draft_hashes = binding.get("draft_hashes") if isinstance(
            binding.get("draft_hashes"), dict) else {}
        for group, draft in sorted(drafts.items()):
            recorded = draft_hashes.get(draft.draft_id)
            if recorded is None or str(recorded) != draft.hash:
                problems.append(f"规格绑定的 {draft.draft_id} 内容哈希已变化")
            if str(binding.get("protocol_version") or "") != draft.protocol_version:
                problems.append(f"规格绑定的 {draft.draft_id} 协议版本已变化")
    base_draft_id = str(binding.get("base_draft") or "")
    if base_draft_id and drafts and base_draft_id in drafts:
        if str(binding.get("base_draft_hash") or "") != drafts[base_draft_id].hash:
            problems.append("规格绑定的基线草案内容哈希已变化")
    return problems


def build_spec(snapshot: Snapshot, drafts: dict[str, Draft],
               reviews: dict[str, Any],
               features: dict[str, Any] | None = None,
               claim_refs: dict[str, list[str]] | None = None) -> Spec:
    if len(drafts) < 2:
        raise ContractError("NEED_TWO_DRAFTS", "整合规格需要两份草案", "drafts")
    by_id = {draft.draft_id: draft for draft in drafts.values()}
    base_id = reviews.get("verdict", {}).get("base_draft")
    if not base_id or base_id not in by_id:
        raise ContractError("NO_ELIGIBLE_DRAFT",
                            str(reviews.get("verdict", {}).get("reason")
                                or "没有合格方案可作为规格基线"),
                            "reviews")
    base = by_id[base_id]
    other = next(draft for draft in drafts.values() if draft.draft_id != base_id)
    design = base.design if isinstance(base.design, dict) else {}
    if features is not None:
        return _spec_from_features(snapshot, features, reviews, base,
                                   claim_refs or {}, other=other)
    deadline = next((value for value in
                     (deadline_days(item["text"]) for item in snapshot.constraints)
                     if value), None)
    remaining = (deadline - base.commit_days) if deadline else base.commit_days * 0.2

    not_adopted: list[dict[str, Any]] = []
    eligible: list[tuple[int, float, Any, Any, Any]] = []
    for item in snapshot.requirements:
        left = base.decision_for(item["id"])
        right = other.decision_for(item["id"])
        if left is None or right is None or left["choice"] == right["choice"]:
            continue
        if right["satisfies"] != "full":
            continue
        # 文字相关性只保留为复核候选，不在规格整合阶段直接否决草案决定。
        _conflict_constraint(right["choice"], snapshot)
        order = VALUE_ORDER.index(feature_of(item["text"])) if feature_of(item["text"]) else 9
        eligible.append((order, float(right["cost_days"]) - float(left["cost_days"]),
                         item, left, right))

    adopted: dict[str, dict[str, Any]] = {}
    for _, delta, item, left, right in sorted(eligible, key=lambda row: (row[0], row[1])):
        if delta <= remaining:
            adopted[item["id"]] = right
            remaining -= max(0.0, delta)
        else:
            not_adopted.append({
                "draft": other.draft_id, "decision": right["id"],
                "requirement_ids": [item["id"]], "scope": item["text"],
                "choice": right["choice"],
                "reason": (f"超出剩余预算：需要 +{delta:.1f} 天，"
                           f"剩余 {remaining:.1f} 天"),
            })

    decisions = []
    modules = []
    mapping = []
    acceptance = []
    used_names: set[str] = set()
    for index, item in enumerate(snapshot.requirements, 1):
        left = base.decision_for(item["id"])
        right = adopted.get(item["id"])
        if right is not None:
            decision = {
                "id": f"DEC-{index:02d}", "scope": item["text"],
                "choice": right["choice"],
                "reason": (f"采纳 {other.draft_id} 的 {right['id']}：{right['reason']}；"
                           f"差异 +{float(right['cost_days']) - float(left['cost_days']):.1f} 天，"
                           f"在剩余预算内"),
                "requirement_ids": [item["id"]],
                "draft_ids": [other.draft_id], "claim_ids": [
                    claim["id"] for claim in other.claims
                    if item["id"] in claim.get("requirement_ids", [])],
                "origin": "adopted", "satisfies": "full",
                "cost_days": float(right["cost_days"]), "needs_human": False,
            }
        else:
            decision = {
                "id": f"DEC-{index:02d}", "scope": item["text"],
                "choice": left["choice"], "reason": left["reason"],
                "requirement_ids": [item["id"]],
                "draft_ids": [base.draft_id], "claim_ids": [
                    claim["id"] for claim in base.claims
                    if item["id"] in claim.get("requirement_ids", [])],
                "origin": "base", "satisfies": left["satisfies"],
                "cost_days": float(left["cost_days"]),
                "needs_human": left["satisfies"] != "full",
            }
        decisions.append(decision)

        module_name = _unique_module_name(_module_name(item["text"], index), used_names)
        command, module_paths = command_for(item["text"])
        raw_legacy = _interfaces(item["text"], index, choice=decision["choice"])
        legacy_snapshot = not isinstance(snapshot.product, dict)
        if design:
            legacy_interfaces = []
            for row in raw_legacy:
                if interface_is_placeholder(row):
                    continue
                normalized = normalize_design_interface(
                    row, module={"requirement_ids": [item["id"]]},
                    operation_hint=decision["choice"] or item["text"])
                if normalized is not None:
                    if legacy_snapshot:
                        normalized["legacy_compat"] = True
                    legacy_interfaces.append(normalized)
        else:
            legacy_interfaces = raw_legacy
        module = {
            "id": f"M-{index:02d}",
            "name": module_name,
            "responsibility": decision["choice"],
            "requirement_ids": [item["id"]],
            "decision_ids": [decision["id"]],
            "interfaces": legacy_interfaces,
            "estimate_days": decision["cost_days"],
            "deliverable": f"{module_name}交付物",
            "acceptance_items": [],
            "depends_on": [],
            "write_paths": module_paths,
            "suggested_role": "ai+human" if decision["needs_human"] else "ai",
        }
        modules.append(module)
        mapping.append({"requirement_id": item["id"], "module_ids": [module["id"]],
                        "decision_ids": [decision["id"]]})
        rows = acceptance_contract_rows(item, [module["id"]], snapshot)
        acceptance.extend(rows)
        module["acceptance_items"] = [row["raw"] for row in rows]
        if command_is_runnable(command):
            module["acceptance_items"].append(f"cmd: {command}")

    open_items: list[dict[str, Any]] = []
    for decision in decisions:
        if decision["satisfies"] == "full":
            continue
        requirement = snapshot.by_id(decision["requirement_ids"][0])
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": (f"首版是否必须支持「{requirement['text']}」？"
                         f"如果不支持，由谁确认该需求延期？"),
            "impact": [requirement["id"]],
            "blocking": True,
            "candidates": [
                {"draft": base.draft_id, "choice": base.decision_for(requirement["id"])["choice"],
                 "cost_days": float(base.decision_for(requirement["id"])["cost_days"])},
                {"draft": other.draft_id, "choice": other.decision_for(requirement["id"])["choice"],
                 "cost_days": float(other.decision_for(requirement["id"])["cost_days"])},
            ],
            "origin": "merge",
            "resolution": None,
        })
    unmet = {decision["requirement_ids"][0] for decision in decisions
             if decision["satisfies"] != "full"}
    for row in not_adopted:
        if row["requirement_ids"][0] in unmet:
            continue
        requirement = snapshot.by_id(row["requirement_ids"][0])
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": f"「{requirement['text']}」的体验增强是否排到下一版？",
            "impact": [requirement["id"]],
            "blocking": False,
            "candidates": [{"draft": row["draft"], "choice": row["reason"],
                            "cost_days": 0.0}],
            "origin": "merge",
            "resolution": None,
        })

    for task in (snapshot.product.get("engineering_tasks") or []
                 if isinstance(snapshot.product, dict) else []):
        if not isinstance(task, dict) or task.get("status") == "resolved":
            continue
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": (f"工程任务 {task.get('id') or ''}：{task.get('summary') or ''}"
                         f"（关闭需证据：{task.get('verification') or '附可复核验证结果'}）"),
            "impact": list(task.get("requirement_refs") or []),
            "blocking": True,
            "candidates": [],
            "origin": "implementation_risk",
            "task_ref": task.get("id") or "",
            "target_refs": list(task.get("target_refs") or []),
            "verification": task.get("verification") or "",
            "resolution": None,
        })
    effort = effort_for(modules)

    not_adopted_rows = list(not_adopted)
    seen_not_adopted = {
        tuple(row.get("requirement_ids") or []) for row in not_adopted_rows
    }
    for row in _draft_not_adopted(snapshot, base, other):
        key = tuple(row.get("requirement_ids") or [])
        if key and key in seen_not_adopted:
            continue
        seen_not_adopted.add(key)
        not_adopted_rows.append(row)
    non_goals = _baseline_non_goals(snapshot)
    for row in not_adopted_rows:
        entry = {
            "item": row["scope"], "choice": row["choice"], "reason": row["reason"],
            "requirement_ids": list(row["requirement_ids"]),
        }
        if entry not in non_goals:
            non_goals.append(entry)
    contract = deepcopy(frozen_delivery_contract(snapshot))
    app_type = frozen_app_type(snapshot)
    design_contract = None
    if design:
        converted = convert_design_to_spec(
            snapshot, design, decisions=decisions, acceptance=acceptance,
            features=features, base=base, contract=contract)
        decisions = converted["decisions"]
        modules = converted["modules"]
        mapping = converted["mapping"]
        acceptance = converted["acceptance"]
        deliverables = converted["deliverables"]
        if design or any(deliverables.get(key) for key in ("entry", "required", "pages",
                                                           "static_assets", "seed_data",
                                                           "runtime_generated")):
            contract["deliverables"] = deliverables
        for gap in design_gap_rows(design):
            open_items.append({
                "id": f"OPEN-{len(open_items) + 1:02d}",
                **{key: gap.get(key) for key in
                   ("question", "impact", "blocking", "candidates", "origin", "resolution")},
                **({key: gap[key] for key in ("scope", "severity", "category", "target_refs",
                                             "verification") if key in gap}),
            })
        contract = attach_shared_resources(contract, modules,
                                           declared=converted["shared_resources"])
        module_bindings = {
            module["id"]: {
                "design_keys": [str(module.get("module_key") or "").casefold(),
                                str(module.get("name") or "").casefold()],
                "matched": True,
                "declared_depends_on": list(
                    next((row.get("depends_on_raw") or [] for row in
                          converted["canonical"].get("modules") or []
                          if row.get("module_id") == module["id"]), [])),
                "resolved_depends_on": list(module.get("depends_on") or []),
            } for module in modules
        }
        design_contract = _build_design_contract(
            base, design, module_bindings=module_bindings,
            unresolved=converted["unresolved_calls"], contract=contract,
            canonical=converted["canonical"], conversion_errors=converted["errors"])
    else:
        # 旧规格（无 Draft.design）只读兼容：保留历史模板补齐，不用于新草案。
        _legacy_augment_web_spec(snapshot, decisions, modules, mapping, acceptance, base, app_type)
        _link_interface_acceptance(modules, acceptance)
        contract = attach_shared_resources(contract, modules)
    return Spec(
        spec_id="SPEC-001", version=1, status="draft",
        snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
        snapshot_hash=snapshot.hash,
        architecture=_delivery_architecture(contract, base),
        base_draft=base_id,
        decisions=decisions, modules=modules, mapping=mapping, acceptance=acceptance,
        non_goals=non_goals, open_items=open_items,
        not_adopted=not_adopted_rows,
        effort=effort_for(modules),
        review_ref={"file": "review.json", "hash": content_hash(reviews)},
        app_type=app_type,
        requirements=frozen_requirements(snapshot),
        delivery_contract=contract,
        constraints=[str(item.get("text") or "") for item in snapshot.constraints
                     if str(item.get("text") or "").strip()],
        fact_checks=deepcopy((snapshot.product or {}).get("fact_checks") or [])
        if isinstance(snapshot.product, dict) else [],
        engineering_tasks=deepcopy((snapshot.product or {}).get("engineering_tasks") or [])
        if isinstance(snapshot.product, dict) else [],
        design_contract=design_contract,
        source_binding=spec_source_binding(snapshot, base, reviews,
                                           features=features),
    )




def _unique_module_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    index = 2
    while f"{name}（{index}）" in used:
        index += 1
    unique = f"{name}（{index}）"
    used.add(unique)
    return unique


def _feature_keyword_matches(feature: dict[str, Any],
                             snapshot: Snapshot) -> list[str]:
    """按功能名/描述里的动作词匹配快照需求，避免全部落到第一条。"""
    text = f"{feature.get('name') or ''} {feature.get('description') or ''}".strip()
    if not text:
        return []
    scored: list[tuple[int, int, str]] = []
    for item in snapshot.requirements:
        requirement_text = str(item.get("text") or "")
        if not requirement_text:
            continue
        score = 0
        if (shares_topic(text, requirement_text)
                or shares_topic(requirement_text, text)):
            score += 2
        for aliases in FEATURE_KEYWORD_GROUPS:
            if (any(alias in text for alias in aliases)
                    and any(alias in requirement_text for alias in aliases)):
                score += 3
        if score:
            scored.append((score, len(requirement_text), item["id"]))
    scored.sort(key=lambda row: (-row[0], row[1], row[2]))
    return [row[2] for row in scored[:3]]


def _feature_refs(feature: dict[str, Any], snapshot: Snapshot,
                  claim_refs: dict[str, list[str]]) -> list[str]:
    """功能 → 需求编号：复用 features 引用目录口径，只认类型为冻结需求的直接引用。"""
    from .features import feature_requirement_refs
    direct = feature_requirement_refs(feature, snapshot)
    if direct:
        return direct[:5]

    # 旧版兼容：只有旧字段 source_refs 里的主张/方案编号才通过 claim 映射回需求。
    claim_candidates: list[str] = []
    known = snapshot.ids("requirement")
    for source in feature.get("source_refs") or []:
        source = str(source)
        if source not in known:
            claim_candidates.extend(claim_refs.get(source, []))
    claim_candidates = [item for item in dict.fromkeys(claim_candidates)
                        if item in known]
    if claim_candidates:
        return claim_candidates[:5]
    if feature.get("requirement_refs"):
        # 新协议已给出显式需求依据但均不合法时不猜需求。
        return []
    return _feature_keyword_matches(feature, snapshot)[:5]


def _feature_explicit_interface(feature: dict[str, Any]) -> str:
    text = f"{feature.get('name') or ''} {feature.get('description') or ''}".strip()
    for source in (str(feature.get("description") or ""), text):
        for match in _SIGNATURE.finditer(source):
            name = match["name"] or match["command"]
            if (keyword.iskeyword(name) or name in vars(builtins)
                    or name.startswith("__") or name.endswith("__")):
                continue
            mention = source[:match.start()] + " interfaceToken " + source[match.end():]
            if introduces_subject("interfaceToken", mention):
                continue
            return name
    return ""


def _feature_criterion(name: str, description: str) -> str:
    """按功能职责生成最小可判定验收，不靠固定阈值或测试数据数量扩写产品行为。"""
    target = str(description or name).strip() or name
    return (f"{name}：前置条件满足时输入/执行「{target}」→ "
            f"预期输出：产生与功能职责一致的可观察结果；非法输入返回明确错误提示")


def _feature_estimate(feature: dict[str, Any], refs: list[str], base: Draft) -> float | None:
    """只取草案工作包/决策里的真实估算；拿不到就返回 None，不做均摊。"""
    packages = [row for row in (base.packages or []) if isinstance(row, dict)]
    for requirement_id in refs:
        for package in packages:
            if requirement_id in str(package.get("name") or ""):
                value = package.get("likely") or package.get("optimistic")
                if value:
                    return max(0.5, round(float(value), 1))

    for requirement_id in refs:
        decision = base.decision_for(requirement_id)
        if decision and decision.get("cost_days") is not None:
            return max(0.5, round(float(decision["cost_days"]), 1))

    text = f"{feature.get('name') or ''} {feature.get('description') or ''}".strip()
    for package in packages:
        name = str(package.get("name") or "")
        if name and text and (shares_topic(name, text) or shares_topic(text, name)):
            value = package.get("likely") or package.get("optimistic")
            if value:
                return max(0.5, round(float(value), 1))
    return None


DEPENDENCY_RULES: tuple[tuple[tuple[str, ...], tuple[tuple[str, ...], ...]], ...] = (
    (("列表", "检索", "搜索", "查询", "筛选"),
     (("录入", "发布", "新建", "创建", "登记", "上传"),)),
    (("详情", "查看", "浏览", "预览"),
     (("列表", "检索", "搜索"),)),
    (("提交", "审批", "审核"),
     (("详情", "查看"), ("录入", "发布"))),
    (("通知", "提醒", "消息", "推送"),
     (("提交", "审批", "审核"),)),
    (("统计", "导出", "报表", "汇总"),
     (("提交", "审批", "审核"), ("签到", "报名"))),
    (("签到统计",),
     (("签到", "扫码"),)),
    (("扫码", "签到"),
     (("报名", "组队"),)),
    (("时长", "认定"),
     (("签到",),)),
    (("报名管理",),
     (("报名", "组队"),)),
    (("组队", "团队", "协作"),
     (("报名",),)),
    (("报名",),
     (("活动", "发布"),)),
    (("审核", "审批"),
     (("活动", "发布"),)),
)


def _would_cycle(start: str, goal: str,
                 graph: dict[str, list[str]]) -> bool:
    stack = [start]
    seen: set[str] = set()
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, []))
    return False


def _dedupe_module_write_paths(modules: list[dict[str, Any]]) -> None:
    """同一规格内避免多个模块共用同一个 .py 写入路径，防止下游编排触发跨任务写冲突。"""
    claimed: set[str] = set()
    for module in modules:
        kept: list[str] = []
        for raw in module.get("write_paths") or []:
            path = str(raw).strip()
            if not path:
                continue
            if path.lower().endswith(".py"):
                key = path.replace("\\", "/").lstrip("./").casefold()
                if key in claimed:
                    continue
                claimed.add(key)
            if path not in kept:
                kept.append(path)
        module["write_paths"] = kept


def _assign_dependencies(modules: list[dict[str, Any]]) -> None:
    """给功能之间补最小依赖，避免编排器把整张图退化成串行链。"""
    graph: dict[str, list[str]] = {module["id"]: [] for module in modules}
    for module in modules:
        text = f"{module.get('name') or ''} {module.get('responsibility') or ''}"
        chosen = None
        for target_keys, dependency_groups in DEPENDENCY_RULES:
            if not any(key in text for key in target_keys):
                continue
            for group in dependency_groups:
                for other in modules:
                    if other["id"] == module["id"]:
                        continue
                    other_text = f"{other.get('name') or ''} {other.get('responsibility') or ''}"
                    if any(key in other_text for key in group):
                        chosen = other["id"]
                        break
                if chosen:
                    break
            if chosen:
                break
        if not chosen:
            continue
        if _would_cycle(chosen, module["id"], graph):
            continue
        module["depends_on"] = [chosen]
        graph[module["id"]].append(chosen)



def _frozen_requirement_acceptance(snapshot: Snapshot) -> list[dict[str, Any]]:
    """直接从完整冻结需求生成验收契约，不依赖临时功能模块或设计模块。"""
    acceptance: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for item in snapshot.requirements:
        if not item.get("acceptance"):
            if isinstance(snapshot.product, dict):
                raise ContractError(
                    "FROZEN_ACCEPTANCE_MISSING",
                    f"冻结需求 {item['id']} 缺少验收条件；请回到需求阶段补全，不能用泛化验收兜底",
                    "acceptance")
            continue
        rows = acceptance_contract_rows(item, [], snapshot)
        for row in rows:
            base_id = row["id"]
            candidate = base_id
            suffix = 2
            while candidate in used_ids:
                candidate = f"{base_id}-{suffix}"
                suffix += 1
            row["id"] = row["acceptance_id"] = candidate
            used_ids.add(candidate)
            acceptance.append(row)
    return acceptance


def _feature_acceptance_contract(snapshot: Snapshot,
                                 modules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """功能模式也只复用冻结需求上的验收；F-xx 未映射需求时才生成明确标记的兜底验收。"""
    known = snapshot.ids("requirement")
    module_by_req: dict[str, list[str]] = {}
    for module in modules:
        for ref in module.get("requirement_ids") or []:
            if ref in known:
                module_by_req.setdefault(ref, []).append(module["id"])
    module_items: dict[str, list[str]] = {module["id"]: [] for module in modules}
    acceptance: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for item in snapshot.requirements:
        module_ids = module_by_req.get(item["id"]) or []
        if not module_ids:
            continue
        rows = acceptance_contract_rows(item, module_ids, snapshot)
        primary_id = module_ids[0]
        for row in rows:
            base_id = row["id"]
            candidate = base_id
            suffix = 2
            while candidate in used_ids:
                candidate = f"{base_id}-{suffix}"
                suffix += 1
            row["id"] = row["acceptance_id"] = candidate
            used_ids.add(candidate)
            acceptance.append(row)
            module_items[primary_id].append(row["raw"])
            for module_id in module_ids[1:]:
                # 共享需求只在主模块保留完整验收文本，其余模块用稳定 ACC 引用，避免同一验收跨模块重复嵌入。
                if row["id"] not in module_items[module_id]:
                    module_items[module_id].append(row["id"])
    for module in modules:
        if module_items[module["id"]]:
            continue
        frozen_product = isinstance(snapshot.product, dict)
        if frozen_product:
            raise ContractError(
                "FROZEN_ACCEPTANCE_MISSING",
                f"模块 {module['id']}「{module['name']}」找不到冻结需求验收；"
                "请回到需求阶段补全验收，不能用泛化验收兜底",
                "acceptance")
        row = _fallback_acceptance(module, snapshot)
        base_id = row["id"]
        candidate = base_id
        suffix = 2
        while candidate in used_ids:
            candidate = f"{base_id}-{suffix}"
            suffix += 1
        row["id"] = row["acceptance_id"] = candidate
        used_ids.add(candidate)
        acceptance.append(row)
        module_items[module["id"]].append(row["raw"])
    for module in modules:
        module["acceptance_items"] = list(dict.fromkeys(module_items[module["id"]]))
    return acceptance


def _feature_explicit_interfaces(entries: list[dict[str, Any]], index: int,
                                 responsibility: str) -> list[dict[str, Any]]:
    """只接受功能描述中真实给出的显式签名；缺失时不生成 handleNN 占位契约。"""
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in entries:
        feature = item.get("feature") or {}
        text = f"{item.get('name') or ''} {item.get('description') or ''}"
        candidates = _interfaces(text, index, choice=responsibility, legacy=False)
        for row in candidates:
            if interface_is_placeholder(row):
                continue
            if row.get("name") == f"handle{index:02d}":
                continue
            operation = str(item.get("description") or item.get("name") or "").strip()
            normalized = normalize_design_interface(
                row, module={"requirement_ids": item.get("refs") or []},
                operation_hint=operation)
            if normalized is None:
                continue
            key = (normalized.get("name", ""), normalized.get("signature", ""))
            if key in seen:
                continue
            seen.add(key)
            rows.append(normalized)
    return rows


def _spec_from_features(snapshot: Snapshot, payload: dict[str, Any],
                        reviews: dict[str, Any], base: Draft,
                        claim_refs: dict[str, list[str]],
                        other: Draft | None = None) -> Spec:
    rows = [row for row in (payload.get("features") or []) if isinstance(row, dict)]
    if not rows:
        raise ContractError("EMPTY_FEATURES", "功能清单为空，无法生成规格", "features")
    known_requirements = snapshot.ids("requirement")
    design = base.design if isinstance(base.design, dict) else {}

    decisions: list[dict[str, Any]] = []
    modules: list[dict[str, Any]] = []
    mapping: list[dict[str, Any]] = []
    acceptance: list[dict[str, Any]] = []
    open_items: list[dict[str, Any]] = []
    used_names: set[str] = set()
    unresolved: list[dict[str, str]] = []
    inferred: list[dict[str, Any]] = []
    missing_estimates: list[dict[str, str]] = []

    ordered_groups: list[dict[str, Any]] = []
    grouping: dict[str, dict[str, Any]] = {}
    for feature_index, feature in enumerate(rows, 1):
        refs = _feature_refs(feature, snapshot, claim_refs)
        feature_id = str(feature.get("id") or f"F-{feature_index:02d}")
        feature_name = str(feature.get("name") or f"功能 {feature_index}").strip()
        description = str(feature.get("description") or feature_name).strip() or feature_name
        module_boundary = str(feature.get("module_key") or feature.get("module_name") or "").strip()
        if not module_boundary:
            explicit_interface = _feature_explicit_interface(feature)
            if explicit_interface:
                module_boundary = "interface:" + explicit_interface.lower()
        resolved_refs = [ref for ref in refs if ref in known_requirements]
        if not resolved_refs:
            # 未映射需求的功能保留逐项审查，不按文本相似度合并。
            module_boundary = ""
        group_key = module_boundary.lower() if module_boundary else f"__feature__{feature_index}"
        entry = grouping.get(group_key)
        if entry is None:
            entry = {"key": group_key, "features": [], "refs": [], "resources": []}
            grouping[group_key] = entry
            ordered_groups.append(entry)
        for resource in feature.get("shared_resources") or []:
            entry["resources"].append(resource)
        entry["features"].append({
            "feature": feature, "feature_id": feature_id, "name": feature_name,
            "description": description, "refs": refs,
        })
        for ref in refs:
            if ref not in entry["refs"]:
                entry["refs"].append(ref)

    for index, group in enumerate(ordered_groups, 1):
        entries = group["features"]
        first_entry = entries[0]
        feature_names = [item["name"] for item in entries]
        requested_name = next(
            (str(item["feature"].get("module_name") or "").strip()
             for item in entries if str(item["feature"].get("module_name") or "").strip()), "")
        name = _unique_module_name(requested_name or feature_names[0], used_names)
        descriptions = list(dict.fromkeys(item["description"] for item in entries))
        description = "；".join(descriptions) if len(descriptions) > 1 else descriptions[0]
        refs = list(group["refs"])
        for item in entries:
            if not item["refs"]:
                unresolved.append({"feature": item["feature_id"], "name": item["name"]})
            elif item["feature"].get("inferred"):
                inferred.append({"feature": item["feature_id"], "name": item["name"],
                                 "refs": item["refs"]})
        if not refs:
            refs = [first_entry["feature_id"]]

        estimates = [_feature_estimate(item["feature"], item["refs"], base) for item in entries]
        for item, value in zip(entries, estimates):
            if value is None:
                missing_estimates.append({"feature": item["feature_id"], "name": item["name"]})
        known_estimates = [value for value in estimates if value is not None]
        estimate = round(sum(known_estimates), 2) if known_estimates else None
        module_paths: list[str] = []
        for item in entries:
            _, paths = command_for(f"{item['name']} {item['description']}")
            for path in paths:
                if path not in module_paths:
                    module_paths.append(path)

        selected_bases: list[dict[str, Any]] = []
        for item in entries:
            selected = next((base.decision_for(ref) for ref in item["refs"]
                             if base.decision_for(ref) is not None), None)
            if selected is not None and selected not in selected_bases:
                selected_bases.append(selected)
        selected_choices = [str(row.get("choice") or "").strip()
                            for row in selected_bases
                            if str(row.get("choice") or "").strip()]
        if len(entries) == 1:
            selected_base = selected_bases[0] if selected_bases else None
            selected_choice = selected_choices[0] if selected_choices else ""
            responsibility = selected_choice or description
            design_reason = (
                f"采用已审查草案 {base.draft_id} 的设计决定 {selected_base['id']}：{selected_choice}"
                if selected_base else f"功能清单归纳：{name}（{description}）")
            decision_choice = (f"实现{name}：{responsibility}" if selected_choice
                               else f"实现{name}：{description}")
            interfaces = _feature_explicit_interfaces(entries, index, responsibility)
        else:
            responsibility = ("；".join(dict.fromkeys(selected_choices))
                              if selected_choices else description)
            design_reason = ("功能清单归纳同一模块：" + "、".join(feature_names)
                             + (f"；采用已审查草案 {base.draft_id} 的既有设计决定"
                                if selected_bases else ""))
            decision_choice = f"实现{name}：{responsibility}"
            interfaces = _feature_explicit_interfaces(entries, index, responsibility)
        decision = {
            "id": f"DEC-{index:02d}",
            "scope": description,
            "choice": decision_choice,
            "reason": design_reason,
            "feature_names": list(dict.fromkeys(feature_names)),
            "requirement_ids": refs,
            "draft_ids": [base.draft_id], "claim_ids": [],
            "origin": "features", "satisfies": "full",
            "cost_days": estimate, "needs_human": False,
        }
        module = {
            "id": f"M-{index:02d}",
            "name": name,
            "responsibility": responsibility,
            "requirement_ids": refs,
            "decision_ids": [decision["id"]],
            "interfaces": interfaces,
            "estimate_days": estimate,
            "deliverable": f"{name}交付物",
            "acceptance_items": [],
            "depends_on": [],
            "write_paths": module_paths,
            "suggested_role": "ai",
        }
        decisions.append(decision)
        modules.append(module)
        group["module_id"] = module["id"]
        for requirement_id in refs:
            mapping.append({"requirement_id": requirement_id,
                            "module_ids": [module["id"]],
                            "decision_ids": [decision["id"]]})

    boundary_to_module: dict[str, str] = {}
    for group in ordered_groups:
        module_id = group.get("module_id")
        if not module_id:
            continue
        module = next(row for row in modules if row["id"] == module_id)
        boundary_to_module[module_id.lower()] = module_id
        boundary_to_module[module["name"].lower()] = module_id
        for item in group["features"]:
            for key in (item["feature"].get("module_key"),
                        item["feature"].get("module_name"),
                        item["name"]):
                if str(key or "").strip():
                    boundary_to_module[str(key).strip().lower()] = module_id
    for group in ordered_groups:
        module_id = group.get("module_id")
        if not module_id or not group["resources"]:
            continue
        module = next(row for row in modules if row["id"] == module_id)
        declared: list[dict[str, Any]] = []
        for raw in group["resources"]:
            if isinstance(raw, str):
                raw = {"id": raw}
            if not isinstance(raw, dict):
                continue
            resource_id = str(raw.get("id") or raw.get("resource_id")
                              or raw.get("name") or "").strip()
            if not resource_id:
                continue
            declaration = deepcopy(raw)
            declaration["id"] = resource_id
            role = str(raw.get("role") or "").strip().lower()
            consumer = role in {"consumer", "uses", "use", "dependent"} or bool(
                raw.get("uses") or raw.get("consumer") or raw.get("consumes"))
            owner_ref = str(raw.get("owner_module") or raw.get("maintainer")
                            or raw.get("owner") or "").strip()
            if owner_ref:
                declaration["owner_module"] = boundary_to_module.get(
                    owner_ref.lower(), owner_ref)
            elif consumer:
                declaration.pop("owner_module", None)
                declaration["uses"] = True
            else:
                declaration["owner_module"] = module_id
            if consumer:
                declaration["uses"] = True
            if declaration not in declared:
                declared.append(declaration)
        if declared:
            module["shared_resources"] = declared

    acceptance = _frozen_requirement_acceptance(snapshot)

    # 功能清单模式下模块可能只引用 F-xx；若模块确实引用了带命令的需求，补上命令与写路径。
    for module in modules:
        for requirement_id in module.get("requirement_ids") or []:
            item = next((row for row in snapshot.items
                         if row["id"] == requirement_id), None)
            if item is None:
                continue
            command, paths = command_for(item.get("text", ""))
            if not command:
                continue
            for path in paths:
                if path not in module["write_paths"]:
                    module["write_paths"].append(path)
            if command_is_runnable(command):
                line = f"cmd: {command}"
                if line not in module["acceptance_items"]:
                    module["acceptance_items"] = list(module["acceptance_items"]) + [line]

    _dedupe_module_write_paths(modules)

    if unresolved and isinstance(snapshot.product, dict):
        raise ContractError(
            "FROZEN_ACCEPTANCE_MISSING",
            "以下功能没有可追溯的冻结需求验收，不能用泛化验收兜底："
            + "、".join(str(row.get("name") or row.get("feature") or "")
                       for row in unresolved[:4]),
            "acceptance")
    if unresolved:
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": ("以下功能暂未对应到明确需求，是否确认纳入首版："
                         + "、".join(row["name"] for row in unresolved)),
            "impact": [row["feature"] for row in unresolved],
            "blocking": False, "candidates": [],
            "origin": "features", "resolution": None,
        })
    if inferred:
        impacts = list(dict.fromkeys(
            ref for row in inferred for ref in row["refs"]))
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": ("以下功能由讨论推断，是否确认纳入首版："
                         + "、".join(row["name"] for row in inferred)),
            "impact": impacts, "blocking": False, "candidates": [],
            "origin": "features", "resolution": None,
        })
    if missing_estimates:
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": ("以下功能缺少草案工作包估算，计划评审前需补齐："
                         + "、".join(row["name"] for row in missing_estimates)),
            "impact": [row["feature"] for row in missing_estimates],
            "blocking": False, "candidates": [],
            "origin": "features", "resolution": None,
        })
    contract = deepcopy(frozen_delivery_contract(snapshot))
    app_type = frozen_app_type(snapshot)
    design_contract = None
    if design:
        converted = convert_design_to_spec(
            snapshot, design, decisions=decisions, acceptance=acceptance,
            features=payload, base=base, contract=contract)
        decisions = converted["decisions"]
        modules = converted["modules"]
        mapping = converted["mapping"]
        acceptance = converted["acceptance"]
        deliverables = converted["deliverables"]
        if (app_type == "web" and contract.get("capability") == "static_web"
                and contract.get("delivery") == "single_file"):
            _legacy_augment_web_spec(snapshot, decisions, modules, mapping,
                                     acceptance, base, app_type)
            _remap_collapsed_single_file_design(converted, modules)
        if design or any(deliverables.get(key) for key in ("entry", "required", "pages",
                                                           "static_assets", "seed_data",
                                                           "runtime_generated")):
            contract["deliverables"] = deliverables
        for gap in design_gap_rows(design):
            open_items.append({
                "id": f"OPEN-{len(open_items) + 1:02d}",
                **{key: gap.get(key) for key in
                   ("question", "impact", "blocking", "candidates", "origin", "resolution")},
                **({key: gap[key] for key in ("scope", "severity", "category", "target_refs",
                                             "verification") if key in gap}),
            })
        contract = attach_shared_resources(contract, modules,
                                           declared=converted["shared_resources"])
        module_bindings = {
            module["id"]: {
                "design_keys": [str(module.get("module_key") or "").casefold(),
                                str(module.get("name") or "").casefold()],
                "matched": True,
                "declared_depends_on": list(
                    next((row.get("depends_on_raw") or [] for row in
                          converted["canonical"].get("modules") or []
                          if row.get("module_id") == module["id"]), [])),
                "resolved_depends_on": list(module.get("depends_on") or []),
            } for module in modules
        }
        design_contract = _build_design_contract(
            base, design, module_bindings=module_bindings,
            unresolved=converted["unresolved_calls"], contract=contract,
            canonical=converted["canonical"], conversion_errors=converted["errors"])
    else:
        # 旧规格（无 Draft.design）只读兼容：保留历史模板补齐，不用于新草案。
        _legacy_augment_web_spec(snapshot, decisions, modules, mapping, acceptance, base, app_type)
        _link_interface_acceptance(modules, acceptance)
        deliverables = normalize_deliverables(design, modules)
        if any(deliverables.get(key) for key in ("entry", "required", "pages",
                                                 "static_assets", "seed_data",
                                                 "runtime_generated")):
            contract["deliverables"] = deliverables
        if not any(module["depends_on"] for module in modules):
            open_items.append({
                "id": f"OPEN-{len(open_items) + 1:02d}",
                "question": "未能推断功能间依赖，计划图可能退化为串行，是否补充依赖关系？",
                "impact": [module["id"] for module in modules],
                "blocking": False, "candidates": [],
                "origin": "features", "resolution": None,
            })
        contract = attach_shared_resources(contract, modules)
    non_goals = _baseline_non_goals(snapshot)
    not_adopted = _draft_not_adopted(snapshot, base, other,
                                     {d["requirement_ids"][0]: d["choice"]
                                      for d in decisions if d.get("requirement_ids")})
    architecture = _delivery_architecture(contract, base)
    return Spec(
        spec_id="SPEC-001", version=1, status="draft",
        snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
        snapshot_hash=snapshot.hash,
        architecture=architecture,
        base_draft=base.draft_id,
        decisions=decisions, modules=modules, mapping=mapping, acceptance=acceptance,
        non_goals=non_goals, open_items=open_items, not_adopted=not_adopted,
        effort=effort_for(modules),
        review_ref={"file": "review.json", "hash": content_hash(reviews)},
        app_type=app_type,
        requirements=frozen_requirements(snapshot),
        delivery_contract=contract,
        constraints=[str(item.get("text") or "") for item in snapshot.constraints
                     if str(item.get("text") or "").strip()],
        design_contract=design_contract,
        source_binding=spec_source_binding(snapshot, base, reviews,
                                           features=payload),
    )

def save_spec(spec: Spec, directory: str | Path) -> Path:
    root = Path(directory)
    versioned = write_json(root / f"spec.v{spec.version}.json", spec.to_json())
    write_json(root / "spec.json", spec.to_json())
    return versioned


def load_spec(directory: str | Path) -> Spec:
    path = Path(directory)
    if path.is_dir():
        path = path / "spec.json"
    return Spec.from_json(read_json(path))
