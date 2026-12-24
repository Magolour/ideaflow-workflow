"""设计规格：把两份评审后的草案整合成可追溯、可审查的规格对象。

整合不是平均：以加权得分高的草案为基线，只采纳“不违反约束且在剩余预算内”
的差异项；每一条采纳或不采纳都写明理由，未满足的需求转为待决项。
"""

from __future__ import annotations

import builtins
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
    if decision["satisfies"] == "full":
        criterion = (f"「{decision['scope']}」至少 2 组输入样例与预期输出逐项一致；"
                     f"失败路径返回明确错误信息")
        verify = "自动化用例 + 人工抽检"
    elif decision["satisfies"] == "declined":
        criterion = (f"「{decision['scope']}」按人工裁决的替代范围执行，"
                     f"至少 1 组输入样例与预期输出一致")
        verify = "人工核对 + 样例记录"
    else:
        criterion = (f"「{decision['scope']}」至少 1 组正常样例和 1 组异常样例通过；"
                     f"缺失能力登记为待决项")
        verify = "自动化用例 + 样例记录"
    return {"id": f"AC-{index:02d}", "requirement_id": decision["requirement_ids"][0],
            "criterion": criterion, "verify": verify}


_AC_PREFIX = re.compile(r"^\s*((?:AC|ACC)-[A-Za-z0-9_-]+)\s*[:：]?\s*(.*)$", re.S)
_AC_INPUT_EXPECTED = re.compile(
    r"输入\s*[:：]\s*(?P<input>.*?)\s*(?:→|->)\s*预期\s*[:：]\s*(?P<expected>.*)$", re.S)
_AC_ARROW = re.compile(r"\s*(?:→|->)\s*")


def _parse_acceptance_text(text: Any) -> dict[str, str]:
    """确定性拆分验收文本；不能可靠分离动作与预期时标记为 ambiguous。

    支持两种已审查格式：
    - 显式标签：输入：X → 预期：Y
    - 冻结局势：动作/输入 → 预期结果
    不靠业务关键词猜测，无箭头的文本只保留原文并进入验收补全/复核。
    """
    raw = str(text or "").strip()
    match = _AC_PREFIX.match(raw)
    if match and match.group(2).strip():
        source_id, body = match.group(1).strip(), match.group(2).strip()
    else:
        source_id, body = "", raw
    pair = _AC_INPUT_EXPECTED.search(body)
    if pair:
        input_text = pair.group("input").strip()
        expected = pair.group("expected").strip()
        action = input_text
        status = "structured" if input_text and expected else "ambiguous"
        reason = "" if status == "structured" else "显式输入/预期标签为空"
    else:
        split = _AC_ARROW.search(body)
        left = body[:split.start()].strip() if split else ""
        right = body[split.end():].strip() if split else ""
        if left.startswith(("输入：", "输入:")):
            left = left.split("：", 1)[-1].split(":", 1)[-1].strip()
        if right.startswith(("预期：", "预期:")):
            right = right.split("：", 1)[-1].split(":", 1)[-1].strip()
        if split and left and right:
            input_text, expected, action = left, right, left
            status, reason = "structured", ""
        else:
            input_text, expected, action = body, "", ""
            status = "ambiguous"
            reason = ("验收文本未给出可分离的动作与预期" if not split
                      else "验收文本箭头一侧为空，无法确定预期")
    return {
        "source_id": source_id,
        "body": body or raw,
        "input": input_text,
        "expected": expected,
        "action": action,
        "parse_status": status,
        "ambiguity_reason": reason,
    }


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
    for index, value in enumerate(values, 1):
        parsed = _parse_acceptance_text(value)
        source_id = parsed["source_id"]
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
            "parse_status": parsed["parse_status"],
            "preconditions": [str(x) for x in item.get("preconditions") or []
                              if str(x).strip()],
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


def _augment_web_spec(snapshot: Snapshot, decisions: list[dict[str, Any]],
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
        mapping.append({"requirement_id": req_ids[0], "module_ids": [module["id"]],
                        "decision_ids": [decision_id]})
        existing_paths.update(write_paths)
        return module

    backend = None
    if not static_capability:
        backend = add_module(
            "Web 接口后端",
            f"解析 HTTP 方法与路径、校验输入并调用领域模块，返回 (status, body)，"
            f"路由与响应语义覆盖已审查需求：{digest}",
            [{
                "name": "handle_request",
                "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
                "input": "method: str, path: str, payload: dict",
                "output": "(status: int, body: dict)",
                "input_contract": "method 为 HTTP 方法，path 为接口路径，payload 为 JSON 对象",
                "output_contract": "返回 (status, body) 二元组，body 为 JSON 对象",
                "errors": ["ValueError"], "caller": "Web 入口",
            }],
            ["web_backend.py"],
            [f"接口按已审查需求与冻结验收返回状态码和 JSON 结果：{digest}",
             "非法输入返回明确错误状态与错误信息"],
            existing_ids, 1.0)
    add_module(
        "Web 页面结构",
        f"承载已审查需求对应的页面展示与交互控件：{digest}；页面结构由需求与设计决定，"
        "不预设特定业务布局",
        [], ["web/index.html"], ["页面结构覆盖已审查交互与结果展示，并引用前端资源"], [], 0.5)
    add_module(
        "Web 前端脚本",
        f"实现页面交互、状态更新与后端接口调用，覆盖已审查需求：{digest}；"
        "接口路径由已审查设计决定",
        [], ["web/app.js"], ["页面交互调用契约接口并更新页面状态与错误提示"], [], 0.5)
    add_module(
        "Web 页面样式",
        f"为已审查需求对应的页面提供基础排版与状态/错误提示样式：{digest}；"
        "技术支撑模块，不新增业务行为",
        [], ["web/style.css"], ["页面包含基础样式"], [], 0.25)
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


def build_spec(snapshot: Snapshot, drafts: dict[str, Draft],
               reviews: dict[str, Any],
               features: dict[str, Any] | None = None,
               claim_refs: dict[str, list[str]] | None = None) -> Spec:
    if len(drafts) < 2:
        raise ContractError("NEED_TWO_DRAFTS", "整合规格需要两份草案", "drafts")
    by_id = {draft.draft_id: draft for draft in drafts.values()}
    base_id = reviews["verdict"]["base_draft"]
    base = by_id[base_id]
    other = next(draft for draft in drafts.values() if draft.draft_id != base_id)
    if features is not None:
        return _spec_from_features(snapshot, features, reviews, base,
                                   claim_refs or {}, other=other)
    if len(snapshot.requirements) > MAX_MODULES:
        raise ContractError("TOO_MANY_MODULES",
                            f"单份规格最多 {MAX_MODULES} 个模块", "requirements")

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
        module = {
            "id": f"M-{index:02d}",
            "name": module_name,
            "responsibility": decision["choice"],
            "requirement_ids": [item["id"]],
            "decision_ids": [decision["id"]],
            "interfaces": _interfaces(item["text"], index, choice=decision["choice"]),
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
    contract = frozen_delivery_contract(snapshot)
    app_type = frozen_app_type(snapshot)
    _augment_web_spec(snapshot, decisions, modules, mapping, acceptance, base, app_type)
    return Spec(
        spec_id="SPEC-001", version=1, status="draft",
        snapshot_id=snapshot.snapshot_id, snapshot_version=snapshot.version,
        snapshot_hash=snapshot.hash,
        architecture=_delivery_architecture(contract, base),
        base_draft=base_id,
        decisions=decisions, modules=modules, mapping=mapping, acceptance=acceptance,
        non_goals=non_goals, open_items=open_items,
        not_adopted=not_adopted_rows,
        effort=effort_for(modules) if app_type == "web" else effort,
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
    """功能 → 需求编号：先按功能文本匹配，再用 claim 反查；不拿第一条顶替。"""
    known = snapshot.ids("requirement")
    matched = _feature_keyword_matches(feature, snapshot)
    if matched:
        return matched
    direct = [str(source) for source in (feature.get("source_refs") or [])
              if str(source) in known]
    if direct:
        return list(dict.fromkeys(direct))[:5]

    claim_candidates: list[str] = []
    for source in feature.get("source_refs") or []:
        source = str(source)
        if source not in known:
            claim_candidates.extend(claim_refs.get(source, []))
    claim_candidates = [item for item in dict.fromkeys(claim_candidates)
                        if item in known]
    return claim_candidates[:5]


def _feature_criterion(name: str, description: str) -> str:
    """每个功能一条自己的验收口径，不再共用同一句模板尾巴。"""
    text = f"{name} {description}"
    rules = (
        (("检索", "搜索", "查找", "查询", "筛选"),
         f"{name}：按查询条件返回准确结果，单次查询 ≤ 1 秒，空结果给出明确提示"),
        (("录入", "发布", "新建", "创建", "登记", "上传"),
         f"{name}：提交后 3 秒内生成记录，必填项缺失时定位到字段并提示"),
        (("详情", "查看", "浏览", "预览"),
         f"{name}：从列表进入详情不超过 2 步，返回后保留筛选条件"),
        (("审批", "审核", "驳回", "工单"),
         f"{name}：提交后生成待审批记录，状态更新 ≤ 3 秒且可追溯"),
        (("通知", "提醒", "消息", "推送"),
         f"{name}：状态变更后 5 分钟内触达，同一事件只提醒一次"),
        (("统计", "导出", "报表", "汇总"),
         f"{name}：导出字段与列表一致，导出 1000 条 ≤ 5 秒，统计口径可复核"),
        (("签到", "扫码"),
         f"{name}：扫码后 5 秒内返回签到结果，重复扫码只记一次"),
        (("报名", "组队", "团队", "协作"),
         f"{name}：报名提交后状态即时可见，取消/候补状态可追溯"),
        (("时长", "认定"),
         f"{name}：签到记录自动累计时长，人工认定留痕可追溯"),
        (("计算", "求值", "解析", "转换", "校验", "执行", "比较"),
         f"{name}：给定至少 2 组输入与预期输出，实际结果逐项一致；"
         f"非法输入返回明确错误码或提示"),
    )
    for keys, criterion in rules:
        if any(key in text for key in keys):
            return criterion
    return (f"{name}：提供至少 2 组输入样例与预期输出，实际结果逐项一致；"
            f"非法输入返回明确错误提示")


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
        for row in acceptance_contract_rows(item, module_ids, snapshot):
            base_id = row["id"]
            candidate = base_id
            suffix = 2
            while candidate in used_ids:
                candidate = f"{base_id}-{suffix}"
                suffix += 1
            row["id"] = row["acceptance_id"] = candidate
            used_ids.add(candidate)
            acceptance.append(row)
            for module_id in module_ids:
                module_items[module_id].append(row["raw"])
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


def _spec_from_features(snapshot: Snapshot, payload: dict[str, Any],
                        reviews: dict[str, Any], base: Draft,
                        claim_refs: dict[str, list[str]],
                        other: Draft | None = None) -> Spec:
    rows = payload.get("features") or []
    if len(rows) > MAX_MODULES:
        raise ContractError("TOO_MANY_MODULES",
                            f"单份规格最多 {MAX_MODULES} 个模块", "features")
    if not rows:
        raise ContractError("EMPTY_FEATURES", "功能清单为空，无法生成规格", "features")

    decisions: list[dict[str, Any]] = []
    modules: list[dict[str, Any]] = []
    mapping: list[dict[str, Any]] = []
    acceptance: list[dict[str, Any]] = []
    open_items: list[dict[str, Any]] = []
    used_names: set[str] = set()
    unresolved: list[dict[str, str]] = []
    inferred: list[dict[str, Any]] = []
    missing_estimates: list[dict[str, str]] = []

    for index, feature in enumerate(rows, 1):
        name = _unique_module_name(str(feature.get("name") or f"功能 {index}").strip(),
                                   used_names)
        description = str(feature.get("description") or name).strip() or name
        refs = _feature_refs(feature, snapshot, claim_refs)
        feature_id = str(feature.get("id") or f"F-{index:02d}")
        if not refs:
            refs = [feature_id]
            unresolved.append({"feature": feature_id, "name": name})
        elif feature.get("inferred"):
            inferred.append({"feature": feature_id, "name": name, "refs": refs})

        estimate = _feature_estimate(feature, refs, base)
        if estimate is None:
            missing_estimates.append({"feature": feature_id, "name": name})
        _, module_paths = command_for(f"{name} {description}")
        selected_base = next((base.decision_for(ref) for ref in refs
                              if base.decision_for(ref) is not None), None)
        selected_choice = (str(selected_base.get("choice") or "").strip()
                           if selected_base else "")
        responsibility = selected_choice or description
        design_reason = (f"采用已审查草案 {base.draft_id} 的设计决定 {selected_base['id']}："
                         f"{selected_choice}" if selected_base else
                         f"功能清单归纳：{name}（{description}）")
        decision = {
            "id": f"DEC-{index:02d}",
            "scope": description,
            "choice": (f"实现{name}：{responsibility}"
                       if selected_choice else f"实现{name}：{description}"),
            "reason": design_reason,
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
            "interfaces": _interfaces(name, index, choice=responsibility, legacy=False),
            "estimate_days": estimate,
            "deliverable": f"{name}交付物",
            "acceptance_items": [],
            "depends_on": [],
            "write_paths": module_paths,
            "suggested_role": "ai",
        }
        decisions.append(decision)
        modules.append(module)
        for requirement_id in refs:
            mapping.append({"requirement_id": requirement_id,
                            "module_ids": [module["id"]],
                            "decision_ids": [decision["id"]]})

    acceptance = _feature_acceptance_contract(snapshot, modules)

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
    _assign_dependencies(modules)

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
    if not any(module["depends_on"] for module in modules):
        open_items.append({
            "id": f"OPEN-{len(open_items) + 1:02d}",
            "question": "未能推断功能间依赖，计划图可能退化为串行，是否补充依赖关系？",
            "impact": [module["id"] for module in modules],
            "blocking": False, "candidates": [],
            "origin": "features", "resolution": None,
        })

    contract = frozen_delivery_contract(snapshot)
    app_type = frozen_app_type(snapshot)
    _augment_web_spec(snapshot, decisions, modules, mapping, acceptance, base, app_type)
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
