"""签核前预览与正式 PRD 共用一份快照，不读取讨论提案。"""
from __future__ import annotations

import hashlib
import re

from .ai_srs import case_is_concrete
from .contracts import ContractError
from .storage import write_text

_EXAMPLE = re.compile(
    r"^(?:输入|操作|执行)?\s*[:：]?\s*(.+?)\s*(?:→|=>|->|[,，]\s*(?=预期|输出|返回))"
    r"\s*(?:预期(?:结果|输出)?|输出|返回)?\s*[:：]?\s*(.+)$")
VERIFY = "依次执行每组输入，逐项比对实际结果与预期结果，任一不符即失败"


def _example(text, condition):
    if case := parse_example(condition or text):
        return case
    if condition:
        return {"input": text, "expected": condition}
    # 离线草案只给出可复现的功能示例，用户在签核前可核对。
    examples = (
        ("查询|检索|筛选|搜索|查找", "准备记录 A01 和 B02，用 A01 检索", "结果只含 A01，不含 B02"),
        ("汇总|统计", "准备两条不同记录，执行统计", "记录总数为 2"),
        ("导出", "选中记录 A01 和 B02 并导出", "导出内容包含 A01 和 B02 各一次"),
        ("删除|取消|移除", "先建立 A01 和 B02，再移除 A01", "仅 B02 仍在有效列表中"),
        ("修改|编辑|更新", "将 A01 的名称从甲改为乙并重新打开", "A01 的名称为乙"),
        ("新建|创建|添加|发布|录入|登记|报名|保存|提交|上传|预约", "提交一条标识为 A01 的记录", "新增且仅新增一条 A01 记录"),
        ("查看|显示|浏览", "打开已存在的记录 A01", "详情中的标识为 A01"),
        ("通知|提醒", "触发一次约定的提醒事件", "指定接收人收到一条对应的提醒"),
        ("登录", "以不存在的账号 A01 登录", "拒绝登录，未创建会话"),
    )
    for pattern, action, expected in examples:
        if re.search(pattern, text):
            return {"input": f"{text}：{action}", "expected": expected}
    return None


def needs_example(item):
    return any(not case_is_concrete(_example(item["text"], condition))
               for condition in item["acceptance"] or [""])


def parse_example(text):
    match = _EXAMPLE.fullmatch(text.strip())
    if match:
        case = dict(zip(("input", "expected"), match.groups()))
        if case_is_concrete(case):
            return case
    return None


def acceptance_rows(snapshot):
    rows = []
    for item in snapshot.requirements:
        text = re.split(r"[,，]?\s*验收(?:标准)?(?:是|为|[:：])", item["text"])[0].strip()
        cases = [_example(text, condition) or {
            "input": f"打开「{text}」的操作入口一次",
            "expected": "出现一个可交互的操作入口，未显示未处理异常",
        } for condition in item["acceptance"] or [""]]
        rows.append({"id": "ACC-" + item["id"][2:], "requirement_id": item["id"],
                     "criterion": "；".join(f"输入：{c['input']} → 预期：{c['expected']}" for c in cases),
                     "cases": cases, "verify": VERIFY})
    return rows


def scope_text(snapshot):
    lines = ["## 目标用户与范围", ""]
    audience = []
    for item in snapshot.requirements:
        match = re.search(r"(?:面向|供|针对|为)([^，。；,：]{1,14}?)(?:提供|使用|设计|开发|打造)"
                          r"|^(.{1,10}?)(?:可以|能够|需要|可通过|查询|发布|登记|提交|查看)", item["text"])
        if match:
            audience.append(match[1] or match[2])
    for item in snapshot.constraints:
        if "目标用户：" in item["text"]:
            audience.append(item["text"].split("目标用户：", 1)[1])
    lines += ["目标用户：" + ("、".join(dict.fromkeys(audience)) or "未单独指定，按下列使用场景验收"), ""]
    for item, acc in zip(snapshot.requirements, acceptance_rows(snapshot)):
        lines.extend([f"### {item['id']} · {item['text']}", "",
                      f"{acc['id']} ｜ {acc['criterion']}", ""])
    lines += [VERIFY, "", "## 范围限制与非目标", ""]
    lines += [f"- {item['id']} {item['text']}" for item in snapshot.constraints] or ["未声明额外限制。"]
    recommendations = [item for item in snapshot.items
                       if item.get("source", {}).get("actor") == "system:recommendation"]
    if recommendations:
        lines += ["", "## 讨论建议", "", "以下是可调整的设计建议，供规格评审参考。", ""]
        lines += [f"- {item['id']} {item['text']}" for item in recommendations]
    return "\n".join(lines) + "\n"


def render_prd(snapshot):
    if snapshot.status != "confirmed" or not snapshot.confirmed_by or not snapshot.confirmed_at:
        raise ContractError("UNSIGNED_PRD", "请先签核需求快照", "confirmed_by")
    return (f"# 产品需求文档（PRD）\n\n快照 {snapshot.snapshot_id} v{snapshot.version} "
            f"｜ 确认人：{snapshot.confirmed_by} ｜ 确认时间：{snapshot.confirmed_at}\n\n"
            f"快照哈希：\x60{snapshot.hash}\x60\n\n" + scope_text(snapshot))


def prd_ref(snapshot):
    return {"file": f"prd.v{snapshot.version}.md", "version": snapshot.version,
            "hash": hashlib.sha256(render_prd(snapshot).encode()).hexdigest(),
            "confirmed_by": snapshot.confirmed_by, "confirmed_at": snapshot.confirmed_at}


def save_prd(snapshot, root):
    text = render_prd(snapshot)
    path = root / prd_ref(snapshot)["file"]
    if path.exists() and path.read_text("utf-8") != text:
        raise ContractError("STALE_PRD", "该版本已签核，不能覆盖旧版 PRD", "snapshot")
    write_text(path, text)
    write_text(root / "prd.md", text)
    return text


def journeys(snapshot, acceptance):
    result = []
    for row in acceptance:
        for index, case in enumerate(row.get("cases", []), 1):
            if not case_is_concrete(case):
                continue
            result.append({"journey_id": f"UJ-{row['id'][4:]}-{index}",
                           "title": f"{row['id']} · {snapshot.by_id(row['requirement_id'])['text']}",
                           "steps": [case["input"]], "expected_outcome": case["expected"]})
    return result
