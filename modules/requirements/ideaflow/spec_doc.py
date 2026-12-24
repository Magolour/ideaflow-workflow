"""规格导出：同一版本产出 JSON 与 Markdown，两者指向同一个内容哈希。

Markdown 给人读，JSON 给下游消费；两者都带 `spec_id + version + hash`，
`verify_export` 可以随时核对它们是否仍是同一版。
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from .contracts import ContractError
from .drafts import SATISFIES_LABEL
from .snapshot import Snapshot, load as load_snapshot
from .spec import Spec, collect_shared_resources
from .storage import content_hash, read_json, write_json, write_text


def _cell(value: Any) -> str:
    return str(value).replace("|", "／").replace("\n", " ").strip()


def portable_markdown(markdown: str, spec: dict[str, Any]) -> str:
    """保留阅读正文，并携带同版规格和审查记录供编排器校验。"""
    document = markdown.replace('\r\n', '\n').replace('\r', '\n').rstrip()
    if '<!-- ideaflow-spec:v1\n' in document:
        raise ValueError('规格 Markdown 已包含机读数据，不能重复封装')
    envelope = {'format': 'ideaflow-spec-markdown/v1',
                'document_sha256': hashlib.sha256(document.encode('utf-8')).hexdigest(),
                'spec': spec}
    encoded = base64.b64encode(json.dumps(envelope, ensure_ascii=False).encode('utf-8')).decode('ascii')
    return document + '\n\n<!-- ideaflow-spec:v1\n' + encoded + '\n-->\n'


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "（无）\n"
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    lines += ["| " + " | ".join(_cell(item) for item in row) + " |" for row in rows]
    return "\n".join(lines) + "\n"


def _title(snapshot: Snapshot) -> str:
    for line in snapshot.raw_text.splitlines():
        text = line.strip().lstrip("#").strip()
        if text and not text.startswith("约束") and len(text) > 3:
            return text[:40]
    return "设计规格"


def render_spec_markdown(spec: Spec, snapshot: Snapshot) -> str:
    """生成规格正文。内容只来自规格与快照，不含时间戳，保证可复现。"""
    decision_by_req = {rid: row for row in spec.decisions
                       for rid in (row.get("requirement_ids") or [])}
    module_by_req = {rid: row for row in spec.modules
                     for rid in (row.get("requirement_ids") or [])}
    acceptance_by_req = {row["requirement_id"]: row for row in spec.acceptance}

    parts: list[str] = []
    parts += [f"# 设计规格：{_title(snapshot)}", ""]
    parts += [f"> 规格 `{spec.spec_id}` ｜ 版本 {spec.version} ｜ "
              f"内容哈希 `{spec.hash[:16]}…` ｜ 基线草案 {spec.base_draft}",
              ">",
              f"> 需求快照 `{spec.snapshot_id}` v{spec.snapshot_version}"
              f"（`{spec.snapshot_hash[:16]}…`）",
              ">",
              f"> 同版机读文件：`spec.v{spec.version}.json`"]
    if spec.escalation:
        parts += [">", f"> ⚠ 存在未决人工问题 `{spec.escalation['id']}`，"
                       f"确认前不能作为开发依据。"]
    if spec.review:
        review = spec.review
        counts = review["audit"]["counts"]
        label = {"approved": "通过", "awaiting_human": "待人工决策", "blocked": "有阻断"}[review["status"]]
        parts += [">", f"> 规格审查：{label} ｜ 阻断 {counts['blocking']} 条 ｜ "
                       f"审查记录 `audit.v{spec.version}.json`"]
    parts += [""]

    summary = next((row["text"] for row in snapshot.requirements), _title(snapshot))
    parts += ["## 1 背景与问题定义", ""]
    parts += [f"输入想法：{summary}", "",
              "原始描述只给出目标，缺少可直接开发的边界、验收与取舍；"
              "本规格把讨论结论固化为可执行的设计基线。", ""]

    parts += ["## 2 目标用户与使用场景", ""]
    users = [f"- {row['text']}" for row in snapshot.requirements[:4]]
    parts += users or ["- 使用原始需求描述中的直接用户。"]
    parts += ["", "场景：用户从触发需求到完成目标的主路径，对应第 4 章需求与第 10 章验收。", ""]

    parts += ["## 3 项目目标与非目标", ""]
    parts += [f"- 目标：交付 {len(spec.modules)} 个模块，覆盖 {len(snapshot.requirements)} 条明确需求。"]
    parts += [f"- 非目标：{row['item']}（{row['reason']}）" for row in spec.non_goals] or ["- 非目标：未记录。"]
    parts += [""]

    parts += ["## 4 功能需求与优先级", ""]
    rows = []
    for requirement in snapshot.requirements:
        rid = requirement["id"]
        decision = decision_by_req.get(rid, {})
        module = module_by_req.get(rid, {})
        acceptance = acceptance_by_req.get(rid, {})
        rows.append([
            rid, requirement["text"], requirement.get("priority", "—"),
            decision.get("id", "—"), module.get("id", "—"),
            acceptance.get("id", "—"),
            SATISFIES_LABEL.get(decision.get("satisfies", ""), "—"),
        ])
    parts += [_table(["需求", "内容", "优先级", "决策", "模块", "验收", "满足程度"], rows), ""]

    parts += ["## 5 业务流程与业务规则", ""]
    for decision in spec.decisions:
        requirement_id = (decision["requirement_ids"][0]
                          if decision.get("requirement_ids") else "未映射需求")
        parts += [f"### {decision['id']} · {requirement_id}", ""]
        parts += [f"- **选择**：{decision['choice']}",
                  f"- **理由**：{decision['reason']}",
                  f"- **来源**：{'、'.join(decision['draft_ids'])}"
                  + (f" ｜ 主张 {'、'.join(decision['claim_ids'])}"
                     if decision["claim_ids"] else ""),
                  f"- **满足程度**：{SATISFIES_LABEL[decision['satisfies']]}" +
                  ("（待人工确认）" if decision["needs_human"] else ""), ""]
    parts += ["业务规则：每条决策的选择即为该需求的实现规则；"
              "未采纳方案见第 3 章非目标，未决问题见第 11 章。", ""]

    parts += ["## 6 总体系统架构", ""]
    parts += [spec.architecture, ""]
    shared_resources = collect_shared_resources(spec)
    if shared_resources:
        parts += ["### 共享资源责任边界", "",
                  _table(["资源", "类型", "维护方", "访问接口", "契约版本", "消费模块"],
                         [[row.get("id"), row.get("kind") or "—",
                           row.get("owner_module") or "—",
                           row.get("access_interface") or "—",
                           row.get("contract_version") or "—",
                           "、".join(row.get("consumer_modules") or []) or "—"]
                          for row in shared_resources]),
                  "共享数据库、Schema 与公共数据模型只能由上述维护方提供同一有效契约，"
                  "消费模块引用该契约，不得各自定义不兼容版本。", ""]

    parts += ["## 7 功能模块及职责", ""]
    parts += [_table(["模块", "职责", "需求", "写路径", "估算"],
                     [[row["id"], row["responsibility"],
                       "、".join(row["requirement_ids"]) or "未映射",
                       "、".join(row.get("write_paths") or []) or "—",
                       row.get("estimate_days") if row.get("estimate_days") is not None else "待补"]
                      for row in spec.modules]), ""]

    parts += ["## 8 模块接口、输入输出与数据结构", ""]
    for module in spec.modules:
        estimate = module.get("estimate_days")
        estimate_text = (f"估算 {estimate} 天" if isinstance(estimate, (int, float))
                         else "估算待补")
        parts += [f"### {module['id']} {module['name']}", "",
                  f"对应需求：{'、'.join(module['requirement_ids'])} ｜ "
                  f"决策：{'、'.join(module['decision_ids'])} ｜ "
                  f"{estimate_text}", "",
                  f"职责：{module['responsibility']}", ""]
        parts += [_table(["接口", "调用方", "入参", "出参"],
                         [[row["name"], row["caller"], row["input"], row["output"]]
                          for row in module["interfaces"]])]
    parts += ["数据结构：模块间只传结构化对象；接口统一返回 result | error，"
              "错误对象包含 code / message / path。", ""]

    parts += ["## 9 非功能需求与技术约束", ""]
    nfr = [f"- {row['text']}" for row in snapshot.constraints]
    parts += nfr or ["- 未声明额外非功能约束。"]
    parts += ["- 单次运行不写入未知估算，缺失值保留为 null 并进入待确认。", ""]

    parts += ["## 10 可验证的验收标准", ""]
    parts += [_table(["编号", "需求", "验收条件", "验证方式"],
                     [[row["id"], row["requirement_id"], row["criterion"], row["verify"]]
                      for row in spec.acceptance])]

    parts += ["## 11 风险、估算与未决问题", ""]
    parts += ["### 11.1 风险与未决问题", ""]
    parts += [_table(["编号", "问题", "影响", "是否阻断", "候选"],
                     [[row["id"], row["question"], "、".join(row["impact"]),
                       "阻断" if row["blocking"] else "可延后",
                       "；".join(f"{item['draft']}：{item['choice']}"
                                 for item in row["candidates"])]
                      for row in spec.open_items])]
    parts += ["### 11.2 估算", ""]
    parts += [f"- 期望 {spec.effort['expected_total']} 天，"
              f"标准差 {spec.effort['deviation_total']} 天",
              f"- 对外承诺 {spec.effort['commit_days']} 天（期望 + 1σ）", ""]
    parts += [_table(["工作包", "期望", "标准差"],
                     [[row["name"], row["expected"], row["deviation"]]
                      for row in spec.effort["rows"]])]

    if spec.escalation:
        question = spec.escalation
        parts += ["### 11.3 需人工决策", ""]
        parts += [f"#### {question['id']} {question['question']}", ""]
        parts += ["**背景**", ""]
        parts += [f"- {line}" for line in question["background"]]
        parts += [""]
        parts += [_table(["选项", "方案", "代价（天）", "说明"],
                         [[row["key"], row["text"], row["cost_days"], row["consequence"]]
                          for row in question["options"]])]
        parts += [f"- **影响范围**：需求 {'、'.join(question['affected']['requirements']) or '—'}"
                  f" ｜ 约束 {'、'.join(question['affected']['constraints']) or '—'}",
                  f"- **不决策的后果**：{question['if_undecided']}",
                  f"- **建议**：{question['recommended']}（仅建议，不代替决定）", ""]

    parts += ["## 12 用户需求清单", ""]
    parts += [_table(["编号", "用户需求", "优先级", "类型", "来源"],
                     [[row["id"], row["text"], row.get("priority", "—"),
                       "非功能" if row["type"] == "constraint" else "功能",
                       (row.get("source") or {}).get("section", "—")]
                      for row in snapshot.items if row["type"] in ("requirement", "constraint")]), ""]

    parts += ["## 13 数据结构设计", ""]
    data_rows = []
    for module in spec.modules:
        for interface in module.get("interfaces") or []:
            data_rows.append([module["id"], interface.get("name", "—"),
                              interface.get("input", "—"), interface.get("output", "—")])
    parts += [_table(["模块", "接口/对象", "输入", "输出"], data_rows), ""]
    parts += ["对象约定：跨模块只传结构化对象；错误统一返回 `{code, message, path}`，"
              "前端按 `code` 展示可恢复错误，不解析自然语言。", ""]

    parts += ["## 14 API 接口设计", ""]
    api_rows = []
    for module in spec.modules:
        for interface in module.get("interfaces") or []:
            api_rows.append([interface.get("name", "—"), module["id"],
                             interface.get("caller", "—"), interface.get("input", "—"),
                             interface.get("output", "—")])
    parts += [_table(["接口", "所属模块", "调用方", "入参", "出参"], api_rows), ""]
    parts += ["接口为内部应用层契约；对外 HTTP 接口以运行目录的 `manifest.json` 与"
              "编排器契约为准。", ""]

    parts += ["## 15 核心业务流程", ""]
    by_id = {module["id"]: module for module in spec.modules}
    for module in spec.modules:
        deps = module.get("depends_on") or []
        if deps:
            path = " → ".join([by_id[dep]["name"] for dep in deps if dep in by_id]
                              + [module["name"]])
            parts += [f"- {path}"]
        else:
            parts += [f"- {module['name']}（入口模块）"]
    parts += ["", "以上依赖来自功能间最小依赖推断；没有推断出依赖时保留为空并进入待确认。", ""]

    parts += ["## 16 异常处理", ""]
    exception_rows = []
    for decision in spec.decisions:
        if decision.get("satisfies") != "full":
            exception_rows.append([decision["id"], decision.get("scope", "—"),
                                   SATISFIES_LABEL.get(decision["satisfies"], "—"),
                                   decision.get("choice", "—")])
    parts += [_table(["决策", "范围", "状态", "当前处理"], exception_rows),
              "阻断与待确认项见第 11 章；接口错误统一用 code/message/path 返回，"
              "前端提供重试与返回入口。", ""]

    parts += ["## 17 安全与权限设计", ""]
    security = [row["text"] for row in snapshot.constraints
                if any(word in row["text"] for word in ("安全", "权限", "合规", "隐私", "审核"))]
    if security:
        parts += [f"- {text}" for text in security]
    else:
        parts += ["- 原始输入未声明安全、权限或合规约束；本规格不凭空补充指标，"
                  "相关项保留为待确认。"]
    parts += ["- 模型配置只保存在本次会话内存中；API Key 不写入运行产物。", ""]

    parts += ["## 18 测试与验收计划", ""]
    parts += [_table(["验收编号", "需求", "判据", "验证方式", "状态"],
                     [[row["id"], row["requirement_id"], row["criterion"], row["verify"],
                       "待执行" if spec.status != "confirmed" else "待执行（规格已确认）"]
                      for row in spec.acceptance]), ""]
    parts += ["执行顺序：接口契约测试 → 核心流程走查 → 异常路径 → 非功能指标；"
              "任一阻断项未关闭前不进入开发排期。", ""]

    parts += ["## 附录 A 需求追溯矩阵", ""]
    rows = []
    for requirement in snapshot.requirements:
        rid = requirement["id"]
        decision = decision_by_req.get(rid, {})
        module = module_by_req.get(rid, {})
        acceptance = acceptance_by_req.get(rid, {})
        rows.append([rid, requirement["text"], decision.get("id", "—"),
                     module.get("id", "—"), acceptance.get("id", "—")])
    parts += [_table(["需求", "内容", "决策", "模块", "验收"], rows), ""]

    parts += ["## 附录 版本信息", ""]
    parts += [_table(["项目", "值"], [
        ["规格", f"{spec.spec_id} v{spec.version}"],
        ["内容哈希", f"`{spec.hash}`"],
        ["需求快照", f"{spec.snapshot_id} v{spec.snapshot_version} `{spec.snapshot_hash}`"],
        ["同版文件", f"`spec.v{spec.version}.json` ｜ `spec.v{spec.version}.md`"],
        ["评审记录", f"`{spec.review_ref['file']}`"],
    ])]
    return portable_markdown("\n".join(parts).rstrip() + "\n", spec.to_json())


def build_handoff_views(spec: Spec, snapshot: Snapshot) -> dict[str, Any]:
    """从同一规格派生全局/模块交接视图，不改写验收或引入第二份真相源。"""
    source = {
        "spec_id": spec.spec_id,
        "version": spec.version,
        "hash": spec.hash,
        "snapshot_id": spec.snapshot_id,
        "snapshot_version": spec.snapshot_version,
        "snapshot_hash": spec.snapshot_hash,
    }
    product = snapshot.product if isinstance(getattr(snapshot, "product", None), dict) else {}
    constraints = [{
        "id": item.get("id"), "text": item.get("text"),
        "priority": item.get("priority"),
        "source": copy.deepcopy(item.get("source") or {}),
    } for item in snapshot.constraints]
    constraint_texts = {str(item.get("text") or "") for item in constraints}
    for text in spec.constraints or []:
        if text and text not in constraint_texts:
            constraints.append({"id": "", "text": text, "priority": "must", "source": {}})
            constraint_texts.add(text)
    non_goals = copy.deepcopy(spec.non_goals)
    shared_resources = collect_shared_resources(spec)
    shared_interfaces = []
    for module in spec.modules:
        for interface in module.get("interfaces") or []:
            if isinstance(interface, dict):
                shared_interfaces.append({
                    "module_id": module.get("id"),
                    "name": interface.get("name"),
                    "operation": interface.get("operation"),
                    "caller": interface.get("caller"),
                    "input": interface.get("input"),
                    "output": interface.get("output"),
                    "signature": interface.get("signature"),
                    "parameters": copy.deepcopy(interface.get("parameters") or []),
                    "returns": copy.deepcopy(interface.get("returns")),
                    "errors": copy.deepcopy(interface.get("errors") or []),
                    "requirement_ids": list(interface.get("requirement_ids") or []),
                    "acceptance_ids": list(interface.get("acceptance_ids") or []),
                })
            elif interface is not None:
                shared_interfaces.append({"module_id": module.get("id"),
                                          "name": str(interface)})
    global_view = {
        "schema_version": "handoff-v1",
        "kind": "global",
        "source": source,
        "product": {
            "goal": copy.deepcopy(product.get("goal", "")),
            "target_users": copy.deepcopy(product.get("target_users", [])),
            "scenarios": copy.deepcopy(product.get("scenarios", [])),
            "platform": copy.deepcopy(product.get("platform", [])),
            "non_goals": copy.deepcopy(product.get("non_goals", [])),
            "launch_conditions": copy.deepcopy(product.get("launch_conditions", [])),
        },
        "delivery": {
            "architecture": spec.architecture,
            "delivery_contract": copy.deepcopy(spec.delivery_contract or {}),
        },
        "constraints": copy.deepcopy(constraints),
        "non_goals": copy.deepcopy(non_goals),
        "shared_resources": copy.deepcopy(shared_resources),
        "shared_interfaces": shared_interfaces,
        "deliverables": copy.deepcopy((spec.delivery_contract or {}).get("deliverables") or {}),
        "design_gaps": [{
            key: copy.deepcopy(row.get(key)) for key in
            ("id", "question", "impact", "blocking", "origin", "resolution")
            if row.get(key) not in (None, [], "")
        } for row in spec.open_items if row.get("origin") == "design"],
        "modules": [{
            "id": module.get("id"), "name": module.get("name"),
            "responsibility": module.get("responsibility"),
            "requirement_ids": list(module.get("requirement_ids") or []),
            "depends_on": list(module.get("depends_on") or []),
            "write_paths": list(module.get("write_paths") or []),
        } for module in spec.modules],
        "acceptance_index": [{
            "id": row.get("id"), "requirement_id": row.get("requirement_id"),
            "criterion": row.get("criterion"),
        } for row in spec.acceptance],
    }
    acceptance_by_id = {str(row.get("id") or ""): row for row in spec.acceptance}
    compact_constraints = [
        {key: copy.deepcopy(item.get(key)) for key in ("id", "text", "priority")}
        for item in constraints
    ]
    module_views = []
    for module in spec.modules:
        module_id = str(module.get("id") or "")
        acc_ids: list[str] = []
        for item in module.get("acceptance_items") or []:
            text = str(item).strip()
            if text in acceptance_by_id and text not in acc_ids:
                acc_ids.append(text)
        for row in spec.acceptance:
            row_id = str(row.get("id") or "")
            if row_id and row_id not in acc_ids and module_id in (row.get("module_ids") or []):
                acc_ids.append(row_id)
        acc_rows = []
        for acc_id in acc_ids:
            source_row = acceptance_by_id.get(acc_id)
            if not source_row:
                continue
            acc_rows.append({
                key: copy.deepcopy(source_row.get(key))
                for key in ("id", "requirement_id", "criterion", "input", "expected",
                            "verify", "origin", "module_ids")
                if key in source_row
            })
        module_resources = [
            copy.deepcopy(resource) for resource in shared_resources
            if str(resource.get("owner_module") or "") == module_id
            or module_id in (resource.get("consumer_modules") or [])
        ]
        module_view = {
            "schema_version": "handoff-v1",
            "kind": "module",
            "source": source,
            "module": {
                "id": module_id, "name": module.get("name"),
                "responsibility": module.get("responsibility"),
                "interfaces": copy.deepcopy(module.get("interfaces") or []),
                "depends_on": list(module.get("depends_on") or []),
                "downstream": [str(other.get("id") or "") for other in spec.modules
                               if module_id in (other.get("depends_on") or [])],
                "requirement_ids": list(module.get("requirement_ids") or []),
                "decision_ids": list(module.get("decision_ids") or []),
                "write_paths": list(module.get("write_paths") or []),
                "deliverable": module.get("deliverable"),
                "deliverables": copy.deepcopy(module.get("deliverables") or []),
                "estimate_days": module.get("estimate_days"),
                **({"logical_units": copy.deepcopy(module.get("logical_units") or [])}
                   if module.get("logical_units") else {}),
            },
            "requirements": [{
                key: copy.deepcopy(row.get(key))
                for key in ("id", "name", "text", "priority", "actors", "trigger",
                            "rules", "exceptions")
                if key in row and row.get(key) not in (None, [], "")
            } for row in spec.requirements
                if str(row.get("id") or "") in (module.get("requirement_ids") or [])],
            "constraints": copy.deepcopy(compact_constraints),
            "non_goals": copy.deepcopy(non_goals),
            "shared_resources": module_resources,
            "design_gaps": [{
                key: copy.deepcopy(row.get(key)) for key in
                ("id", "question", "impact", "blocking", "origin", "resolution")
                if row.get(key) not in (None, [], "")
            } for row in spec.open_items if row.get("origin") == "design"
                and (module_id in (row.get("impact") or [])
                     or not row.get("impact"))],
            "acceptance_ids": acc_ids,
            "acceptance": acc_rows,
        }
        module_views.append(module_view)
    return {
        "schema_version": "handoff-v1",
        "source": source,
        "global": global_view,
        "modules": module_views,
        "views": {
            "global": "handoff.global.json",
            "modules": "handoff.modules.json",
        },
    }


def export_spec(spec: Spec, snapshot: Snapshot, directory: str | Path,
                *, publish: bool = True) -> dict[str, Any]:
    """写出同版 JSON 与 Markdown，并返回可核对的摘要。

    `spec.v{n}.json` / `spec.json` 只保留 spec 契约内的字段；导出元数据
    （artifacts）单独写到 `spec.bundle.json`，避免污染下游消费的规格文件。
    全局/模块交接视图写到独立派生文件，携带同版版本和哈希。
    """
    root = Path(directory)
    json_name = f"spec.v{spec.version}.json"
    md_name = f"spec.v{spec.version}.md"
    bundle_name = "spec.bundle.json"
    handoff = build_handoff_views(spec, snapshot)
    markdown = render_spec_markdown(spec, snapshot)

    pure = spec.to_json()
    module_doc = {
        "schema_version": handoff["schema_version"], "source": handoff["source"],
        "modules": handoff["modules"],
    }
    bundle = {**pure,
              "artifacts": {"json": json_name, "markdown": md_name,
                            "bundle": bundle_name, "content_hash": spec.hash,
                            "handoff_global": "handoff.global.json",
                            "handoff_modules": "handoff.modules.json",
                            "handoff_global_sha256": content_hash(handoff["global"]),
                            "handoff_modules_sha256": content_hash(module_doc)}}
    write_json(root / json_name, pure)
    write_text(root / md_name, markdown)
    write_json(root / "handoff.global.json", handoff["global"])
    write_json(root / "handoff.modules.json", module_doc)
    if publish:
        write_text(root / "spec.md", markdown)
        write_json(root / bundle_name, bundle)
        write_json(root / "spec.json", pure)
    return {
        "spec_id": spec.spec_id,
        "version": spec.version,
        "content_hash": spec.hash,
        "json": json_name,
        "markdown": md_name,
        "bundle": bundle_name,
        "handoff_global": "handoff.global.json",
        "handoff_modules": "handoff.modules.json",
        "json_sha256": content_hash(pure),
        "markdown_sha256": content_hash(markdown),
        "markdown_text": markdown,
    }


def verify_export(directory: str | Path, version: int) -> dict[str, Any]:
    """核对 JSON 与 Markdown 是否同版：版本、哈希、互相引用。"""
    root = Path(directory)
    json_path = root / f"spec.v{version}.json"
    md_path = root / f"spec.v{version}.md"
    if not json_path.exists() or not md_path.exists():
        raise ContractError("EXPORT_NOT_FOUND", "找不到同版导出文件", "export")

    payload = read_json(json_path)
    bundle_path = root / "spec.bundle.json"
    bundle = read_json(bundle_path) if bundle_path.exists() else payload
    markdown = md_path.read_text(encoding="utf-8")
    checks: dict[str, bool] = {}
    try:
        spec = Spec.from_json(payload)
        checks["json_integrity"] = True
    except ContractError:
        spec = None
        checks["json_integrity"] = False

    digest = payload.get("hash", "")
    artifacts = bundle.get("artifacts", {})
    checks["version_matches"] = payload.get("version") == version
    checks["markdown_matches_version"] = f"版本 {version} ｜" in markdown
    checks["artifacts_link"] = (artifacts.get("markdown") == md_path.name
                                and artifacts.get("json") == json_path.name
                                and (bundle_path.exists() or bool(artifacts)))
    checks["hash_in_markdown"] = bool(digest) and f"`{digest}`" in markdown
    checks["markdown_links_json"] = f"`spec.v{version}.json`" in markdown
    checks["handoff_source_matches"] = True
    checks["handoff_body_matches"] = True
    handoff_global_path = root / "handoff.global.json"
    module_path = root / "handoff.modules.json"
    if handoff_global_path.exists() or module_path.exists():
        expected_source = {
            "spec_id": payload.get("spec_id"), "version": version, "hash": digest,
            "snapshot_id": ((payload.get("snapshot_ref") or {}).get("snapshot_id")),
            "snapshot_version": ((payload.get("snapshot_ref") or {}).get("version")),
            "snapshot_hash": ((payload.get("snapshot_ref") or {}).get("hash")),
        }
        views: dict[str, Any] = {}
        for path in (handoff_global_path, module_path):
            if not path.exists():
                checks["handoff_source_matches"] = False
                continue
            try:
                view = read_json(path)
            except (OSError, ValueError, TypeError):
                checks["handoff_source_matches"] = False
                continue
            views[path.name] = view
            source = view.get("source") if isinstance(view, dict) else None
            if not isinstance(source, dict) or any(
                    source.get(key) != value for key, value in expected_source.items()
                    if value is not None):
                checks["handoff_source_matches"] = False
        # 可信导出流程保存的正文指纹；只改正文而保留 source 头也必须失败。
        fingerprint_keys = {
            "handoff.global.json": "handoff_global_sha256",
            "handoff.modules.json": "handoff_modules_sha256",
        }
        for name, key in fingerprint_keys.items():
            view = views.get(name)
            recorded = artifacts.get(key) if isinstance(artifacts, dict) else ""
            if view is None:
                continue
            if recorded:
                if content_hash(view) != recorded:
                    checks["handoff_body_matches"] = False
        # 有同版快照时再做确定性重派生比较，避免同时篡改正文与指纹绕过校验。
        if spec is not None:
            snapshot_file = root / f"snapshot.v{spec.snapshot_version}.json"
            if not snapshot_file.is_file():
                snapshot_file = root / "snapshot.json"
            if snapshot_file.is_file():
                try:
                    snapshot = load_snapshot(snapshot_file)
                except (ContractError, OSError, ValueError, TypeError):
                    snapshot = None
                if snapshot is not None and (
                        snapshot.snapshot_id == spec.snapshot_id
                        and snapshot.version == spec.snapshot_version
                        and snapshot.hash == spec.snapshot_hash):
                    derived = build_handoff_views(spec, snapshot)
                    derived_module = {
                        "schema_version": derived["schema_version"],
                        "source": derived["source"],
                        "modules": derived["modules"],
                    }
                    if (views.get("handoff.global.json") is not None
                            and content_hash(views["handoff.global.json"])
                            != content_hash(derived["global"])):
                        checks["handoff_body_matches"] = False
                    if (views.get("handoff.modules.json") is not None
                            and content_hash(views["handoff.modules.json"])
                            != content_hash(derived_module)):
                        checks["handoff_body_matches"] = False
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "version": version,
        "content_hash": digest,
        "json": json_path.name,
        "markdown": md_path.name,
        "bundle": bundle_path.name if bundle_path.exists() else "",
        "spec": spec,
    }
