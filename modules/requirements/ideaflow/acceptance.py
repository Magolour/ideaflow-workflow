"""验收文本的统一解析口径。

基线校验、快照转换、规格结构化、自审查与去重都从这里取得同一份
动作、前提、预期与原文字段，避免不同阶段各自猜分隔符。
"""

from __future__ import annotations

import re
from typing import Any

GENERIC_ACCEPTANCE = re.compile(
    r"打开「?.+?」?的操作入口|出现一个可交互的操作入口|未显示未处理异常|"
    r"按条件判断产品是否正确|功能正常即可|待补充|待确认|TODO|TBD", re.I)
OBSERVABLE_HINT = re.compile(
    r"输入|操作|点击|执行|运行|输出|返回|显示|提示|报错|错误|成功|失败|结果|等于|"
    r"增加|减少|生成|写入|读取|拒绝|接受|状态|分数|长度|数量|退出码|包含|一致|"
    r"进入|更新|记录|通知|提示|响应|→|->|预期|应")
_ACCEPTANCE_ACTION_HINT = re.compile(
    r"按|点击|单击|双击|输入|键入|选择|切换|打开|启动|执行|运行|提交|保存|删除|移除|"
    r"新增|添加|创建|修改|编辑|刷新|关闭|开启|移动|进入|返回|退出|拖拽|上传|下载|取消|"
    r"确认|重新开始|开始|停止|吃到|撞到|连续|依次|构造|方向键")
_ACCEPTANCE_OUTCOME_HINT = re.compile(
    r"不滚动|不会滚动|不移动|不变化|不发生|不出现|不丢失|不显示|保持|保留|仍在|仍存在|"
    r"显示|展示|出现|消失|结束|停止|移动|滚动|更新|新增|减少|移除|删除|清空|恢复|"
    r"进入|返回|输出|提示|报错|错误|拒绝|阻止|拦截|成功|失败|等于|包含|一致|变化|生效|"
    r"可用|可点击|可访问|可见|为空|非空|分数|状态|位置|名字|标题|页面|名单|列表|记录|"
    r"单个文件|内联|仅|全部|无需|不含|无任何|无CDN|无外链|离线")
_ACCEPTANCE_VAGUE_ONLY = re.compile(
    r"尽快|体验|友好|流畅|美观|合理|尽量|适当|优化|完善|达到预期|良好|正常即可")
_ACCEPTANCE_DELIMITER = re.compile(r"\s*(?:→|->)\s*")
_ACCEPTANCE_EXPLICIT = re.compile(
    r"(?:输入|操作|步骤)\s*[:：]\s*(?P<action>.*?)\s*(?:→|->|，|,)\s*(?:预期|结果|预期结果)\s*[:：]?\s*(?P<expected>.*)$",
    re.S)
_AC_PREFIX = re.compile(r"^\s*((?:AC|ACC)-[A-Za-z0-9_-]+)\s*[:：]?\s*(.*)$", re.S)
_AC_INPUT_EXPECTED = re.compile(
    r"输入\s*[:：]\s*(?P<input>.*?)\s*(?:→|->)\s*预期\s*[:：]\s*(?P<expected>.*)$", re.S)
_LABELED_PART = re.compile(
    r"(?:^|[；;。\n]|→|->|，|,)\s*"
    r"(?P<label>前提条件|前置条件|前提|预期结果|预期|结果|操作|动作|步骤|输入)"
    r"\s*(?P<sep>[:：]|(?=\s*(?:为|是)))\s*"
    r"(?P<value>.*?)"
    r"(?=(?:(?:[；;。\n]|→|->|，|,)\s*"
    r"(?:前提条件|前置条件|前提|预期结果|预期|结果|操作|动作|步骤|输入)\s*"
    r"(?:[:：]|(?=\s*(?:为|是))))|$)",
    re.S)
_LABEL_ORDER = ("前提条件", "前置条件", "前提", "操作", "动作", "步骤", "输入",
                "预期结果", "预期", "结果")
_ACTION_KEYS = {"操作", "动作", "步骤", "输入"}
_EXPECTED_KEYS = {"预期结果", "预期", "结果"}
_PRECONDITION_KEYS = {"前提条件", "前置条件", "前提"}
_EXPLICIT_STRUCTURE = re.compile(r"(?:前提条件|前置条件|前提|操作|动作|步骤|输入|预期结果|预期|结果)\s*[:：]|(?:→|->)")
_EXPECTED_MARKER = re.compile(r"(?:预期结果|预期|结果)\s*(?:[:：]|为|是)")


def _clean_labeled(value: str) -> str:
    text = str(value or "").strip().strip("；;，,").strip()
    text = re.sub(r"^(?:为|是)\s*", "", text)
    return text.strip()


def _parse_labeled(body: str) -> dict[str, str] | None:
    """解析「前提：…；操作：… → 预期：…」等标签/箭头混合格式。"""
    parts: dict[str, str] = {}
    order: list[str] = []
    for match in _LABELED_PART.finditer(body):
        label = match.group("label")
        value = _clean_labeled(match.group("value"))
        if label not in parts:
            parts[label] = value
            order.append(label)
        elif value and value not in parts[label]:
            parts[label] = f"{parts[label]}；{value}".strip("；")
    if not parts:
        return None
    precondition = next((parts[key] for key in _LABEL_ORDER
                         if key in _PRECONDITION_KEYS and parts.get(key)), "")
    action = next((parts[key] for key in _LABEL_ORDER
                   if key in _ACTION_KEYS and parts.get(key)), "")
    expected = next((parts[key] for key in _LABEL_ORDER
                     if key in _EXPECTED_KEYS and parts.get(key)), "")
    has_expected_marker = any(key in _EXPECTED_KEYS for key in parts)
    if not action and not expected and not preconditions_only(parts):
        return None
    return {"preconditions": precondition, "action": action,
            "expected": expected, "input": action,
            "has_expected_marker": "1" if has_expected_marker else ""}


def preconditions_only(parts: dict[str, str]) -> bool:
    return any(parts.get(key) for key in ("前提条件", "前置条件", "前提"))


def _split_arrow(value: str) -> tuple[str, str]:
    text = str(value or "").strip()
    match = _ACCEPTANCE_DELIMITER.search(text)
    if not match:
        return text, ""
    left = text[:match.start()].strip()
    right = text[match.end():].strip()
    for prefix in ("预期结果：", "预期结果:", "预期：", "预期:", "结果：", "结果:"):
        if right.startswith(prefix):
            right = right[len(prefix):].strip()
    return left, right


ACCEPTANCE_PROTOCOL_VERSION = 3
def _arrow_segments(value: str) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return []
    return [part.strip() for part in _ACCEPTANCE_DELIMITER.split(text) if part.strip()]



_LEGACY_LABELED_PART = re.compile(
    r"(?P<label>前提条件|前置条件|前提|操作|动作|步骤|输入|预期结果|预期|结果)\s*[:：]\s*"
    r"(?P<value>.*?)(?=(?:[；;]\s*(?:前提条件|前置条件|前提|操作|动作|步骤|输入|预期结果|预期|结果)\s*[:：])|$)",
    re.S)


def parse_acceptance_legacy(text: Any) -> dict[str, str]:
    """历史快照（hash_version <= 2）只读校验专用的旧解析规则。"""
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
        status = "structured" if input_text and expected else "ambiguous"
        reason = "" if status == "structured" else "显式输入/预期标签为空"
        return {
            "source_id": source_id, "body": body or raw, "raw": raw,
            "input": input_text, "expected": expected, "action": input_text,
            "preconditions": "", "parse_status": status, "ambiguity_reason": reason,
        }
    parts: dict[str, str] = {}
    for part in _LEGACY_LABELED_PART.finditer(body):
        label = part.group("label")
        value = str(part.group("value") or "").strip().strip("；;，,").strip()
        if value:
            parts.setdefault(label, value)
    precondition = next((parts[key] for key in ("前提条件", "前置条件", "前提") if parts.get(key)), "")
    action = next((parts[key] for key in ("操作", "动作", "步骤", "输入") if parts.get(key)), "")
    expected = next((parts[key] for key in ("预期结果", "预期", "结果") if parts.get(key)), "")
    if (action or expected) and (action or precondition):
        status = "structured" if action and expected else "ambiguous"
        reason = "" if status == "structured" else "分段验收缺少动作或预期标签内容"
        return {
            "source_id": source_id, "body": body or raw, "raw": raw,
            "input": action, "expected": expected, "action": action,
            "preconditions": precondition, "parse_status": status,
            "ambiguity_reason": reason,
        }
    split = _ACCEPTANCE_DELIMITER.search(body)
    left = body[:split.start()].strip() if split else ""
    right = body[split.end():].strip() if split else ""
    if left.startswith(("输入：", "输入:")):
        left = left.split("：", 1)[-1].split(":", 1)[-1].strip()
    if right.startswith(("预期：", "预期:")):
        right = right.split("：", 1)[-1].split(":", 1)[-1].strip()
    if right.startswith(("预期结果：", "预期结果:", "结果：", "结果:")):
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
        "source_id": source_id, "body": body or raw, "raw": raw,
        "input": input_text, "expected": expected, "action": action,
        "preconditions": "", "parse_status": status, "ambiguity_reason": reason,
    }


def parse_acceptance(text: Any) -> dict[str, str]:
    """确定性拆分验收，保留原文、前提、动作与结果。

    支持：
    - 显式标签：输入：X → 预期：Y
    - 分段标签：前提：…；操作：…；预期：…
    - 标签与箭头混合：前提：…；操作：… → 预期：…
    - 箭头格式：动作/输入 → 结果
    无法可靠拆分但文本带有明确验收结构时返回 ``conversion_failed``，
    不把它误判成“需求不可判定”。
    """
    raw = str(text or "").strip()
    match = _AC_PREFIX.match(raw)
    if match and match.group(2).strip():
        source_id, body = match.group(1).strip(), match.group(2).strip()
    else:
        source_id, body = "", raw

    base = {
        "source_id": source_id, "body": body or raw, "raw": raw,
        "input": "", "expected": "", "action": "", "preconditions": "",
        "steps": _arrow_segments(body),
        "parse_status": "ambiguous", "ambiguity_reason": "",
        "protocol_version": ACCEPTANCE_PROTOCOL_VERSION,
    }

    pair = _AC_INPUT_EXPECTED.search(body)
    if pair:
        input_text = _clean_labeled(pair.group("input"))
        expected = _clean_labeled(pair.group("expected"))
        status = "structured" if input_text and expected else "conversion_failed"
        reason = "" if status == "structured" else "显式输入/预期标签为空，程序未能拆分动作与预期"
        return {**base, "input": input_text, "expected": expected, "action": input_text,
                "parse_status": status, "ambiguity_reason": reason}

    labeled = _parse_labeled(body)
    if labeled is not None:
        action = labeled["action"]
        expected = labeled["expected"]
        precondition = labeled["preconditions"]
        if precondition and not action and not expected:
            segments = _arrow_segments(precondition)
            if len(segments) >= 3:
                precondition = segments[0]
                action = " → ".join(segments[1:-1])
                expected = segments[-1]
                return {**base, "input": action, "action": action, "expected": expected,
                        "preconditions": precondition,
                        "steps": [precondition, *segments[1:]],
                        "parse_status": "structured", "ambiguity_reason": ""}
            if len(segments) == 2:
                return {**base, "input": precondition, "steps": segments,
                        "preconditions": segments[0],
                        "parse_status": "needs_normalization",
                        "ambiguity_reason": "前提标签后只有一个箭头，动作与预期边界不确定，需定向归一化"}
        if action and not expected:
            segments = _arrow_segments(action)
            if len(segments) == 2:
                action, expected = segments[0], segments[1]
            elif len(segments) > 2:
                return {**base, "input": action, "action": action,
                        "preconditions": precondition, "steps": segments,
                        "parse_status": "needs_normalization",
                        "ambiguity_reason": "操作标签下包含多个箭头，需定向归一化动作与预期边界"}
            elif labeled.get("has_expected_marker") and _EXPECTED_MARKER.search(body):
                return {**base, "input": action, "action": action,
                        "preconditions": precondition,
                        "parse_status": "conversion_failed",
                        "ambiguity_reason": "验收含明确预期标签，但程序未能拆分动作与预期"}
        if action and expected:
            status, reason = "structured", ""
        elif _EXPLICIT_STRUCTURE.search(body) and _EXPECTED_MARKER.search(body):
            status = "conversion_failed"
            reason = "验收含明确动作/预期结构，但程序未能拆分动作与预期"
        else:
            status = "ambiguous"
            reason = "分段验收缺少动作或预期标签内容"
        if status == "structured":
            steps = ([precondition] if precondition else []) + [action, expected]
        else:
            steps = list(base.get("steps") or [])
        return {**base, "input": action, "action": action, "expected": expected,
                "preconditions": precondition, "steps": steps,
                "parse_status": status, "ambiguity_reason": reason}

    segments = _arrow_segments(body)
    if len(segments) >= 3:
        return {**base, "input": body, "steps": segments,
                "parse_status": "needs_normalization",
                "ambiguity_reason": "无标签多箭头验收，已保留原文和步骤，需定向归一化前提/动作/预期"}
    if len(segments) == 2:
        input_text = re.sub(r"^(?:输入|操作|步骤)\s*[:：]\s*", "", segments[0]).strip()
        expected = re.sub(r"^预期\s*(?:结果)?\s*[:：]\s*", "", segments[1]).strip()
        if input_text and expected:
            return {**base, "input": input_text, "action": input_text,
                    "expected": expected, "steps": segments,
                    "parse_status": "structured"}
        return {**base, "input": input_text, "expected": expected,
                "action": input_text, "steps": segments,
                "parse_status": "conversion_failed",
                "ambiguity_reason": "验收文本箭头一侧为空，程序未能拆分动作与预期"}

    if _ACCEPTANCE_DELIMITER.search(body) or (
            _EXPLICIT_STRUCTURE.search(body) and _EXPECTED_MARKER.search(body)):
        return {**base, "input": body,
                "parse_status": "conversion_failed",
                "ambiguity_reason": "验收文本含明确结构标记，但程序未能拆分动作与预期"}

    return {**base, "input": body, "parse_status": "ambiguous",
            "ambiguity_reason": "验收文本未给出可分离的动作与预期"}


def _compact_acceptance(text: str) -> str:
    value = str(text or "").replace("×", "*").replace("÷", "/")
    return re.sub(r"\s+", "", value).strip("。；;，,")


def _strip_acceptance_explanation(text: str) -> str:
    value = str(text or "").strip()
    while True:
        match = re.search(r"[（(]([^（）()]*)[）)]\s*$", value)
        if not match:
            break
        value = value[:match.start()].strip()
    return value


def acceptance_semantics(value: Any) -> dict[str, Any]:
    """使用共享解析结果判断验收是否可判定；关键词只发现疑点，不单独裁决。"""
    text = str(value or "").strip()
    result = {"text": text, "action": "", "expected": "", "condition": "",
              "preconditions": "", "status": "ambiguous", "reason": "",
              "source_id": "", "body": text, "input": ""}
    if not text:
        result.update(status="vague", reason="验收文本为空")
        return result
    if GENERIC_ACCEPTANCE.search(text) or re.fullmatch(
            r"[\s。；;，,]*" + _ACCEPTANCE_VAGUE_ONLY.pattern + r"[\s。；;，,]*", text):
        result.update(status="vague", reason="验收只写空泛感受或通用兜底表述")
        return result
    parsed = parse_acceptance(text)
    if parsed.get("parse_status") == "needs_normalization":
        result.update(steps=list(parsed.get("steps") or []),
                      action=str(parsed.get("action") or "").strip(),
                      expected=str(parsed.get("expected") or "").strip(),
                      preconditions=str(parsed.get("preconditions") or "").strip(),
                      input=str(parsed.get("input") or ""),
                      source_id=str(parsed.get("source_id") or ""),
                      body=str(parsed.get("body") or text),
                      status="needs_normalization",
                      reason=str(parsed.get("ambiguity_reason") or "验收需定向归一化"))
        return result
    if parsed.get("parse_status") == "conversion_failed":
        result.update(action=str(parsed.get("action") or "").strip(),
                      expected=str(parsed.get("expected") or "").strip(),
                      preconditions=str(parsed.get("preconditions") or "").strip(),
                      input=str(parsed.get("input") or ""),
                      source_id=str(parsed.get("source_id") or ""),
                      body=str(parsed.get("body") or text),
                      status="conversion_failed",
                      reason=str(parsed.get("ambiguity_reason") or "验收文本转换失败"))
        return result
    action = str(parsed.get("action") or "").strip()
    expected = str(parsed.get("expected") or "").strip()
    preconditions = str(parsed.get("preconditions") or "").strip()
    result.update(action=action, expected=expected, preconditions=preconditions,
                  condition=preconditions, input=str(parsed.get("input") or ""),
                  source_id=str(parsed.get("source_id") or ""),
                  body=str(parsed.get("body") or text))
    explicit_strong = parsed.get("parse_status") == "structured"
    structured = explicit_strong
    if not (action and expected):
        # 无显式结构时，兼容业务文本中的「时/后」或逗号句式；只作疑点识别。
        for pattern in (r"^(?P<action>.+?)(?:时|后|之后|以后)(?P<expected>.+)$",
                        r"^(?P<action>[^，,；;]+)[，,；;](?P<expected>.+)$"):
            match = re.match(pattern, text, re.S)
            if match:
                action = match.group("action").strip()
                expected = match.group("expected").strip()
                result.update(action=action, expected=expected)
                structured = True
                break
    if action and expected:
        stripped = _strip_acceptance_explanation(expected)
        vague_only = bool(stripped and _ACCEPTANCE_VAGUE_ONLY.search(stripped)
                          and not re.search(r"\d", stripped)
                          and not _ACCEPTANCE_OUTCOME_HINT.search(stripped))
        action_ok = bool(_ACCEPTANCE_ACTION_HINT.search(action))
        outcome_ok = bool(_ACCEPTANCE_OUTCOME_HINT.search(stripped)
                          or re.search(r"\d", stripped)
                          or _ACCEPTANCE_ACTION_HINT.search(stripped))
        if vague_only:
            result.update(status="vague", reason="预期只写空泛感受，没有可观察结果")
        elif explicit_strong and action and expected:
            # 显式「输入/操作 → 预期」契约已给出动作与预期；关键词缺失只作疑点，不否决完整契约。
            result.update(status="valid", reason="动作与预期由显式结构给出")
        elif outcome_ok and (structured or action_ok):
            result.update(status="valid", reason="动作与可观察预期明确")
        else:
            result.update(status="needs_review",
                          reason="存在动作与预期表述，但行为依据不足，需要定向复核")
        return result
    if _ACCEPTANCE_VAGUE_ONLY.search(text) and not _ACCEPTANCE_OUTCOME_HINT.search(text):
        result.update(status="vague", reason="验收只写空泛表述，没有可观察结果")
        return result
    if _ACCEPTANCE_OUTCOME_HINT.search(text) and _ACCEPTANCE_ACTION_HINT.search(text):
        result.update(status="needs_review", reason="验收含动作与结果线索，但结构不明确，需定向复核")
        return result
    result.update(status="vague", reason="验收没有给出可观察、可比较的预期结果")
    return result


def is_valid_acceptance(value: Any) -> bool:
    text = str(value or "").strip()
    if len(text) < 6:
        return False
    semantics = acceptance_semantics(text)
    if semantics["status"] in {"valid", "needs_normalization"}:
        return True
    if semantics["status"] == "needs_review":
        # 关键词和固定结构只产生疑点；有明确动作与结果线索时不能仅凭词表缺失判失败。
        return bool(re.search(r"\d", text) or _ACCEPTANCE_ACTION_HINT.search(text)
                    and _ACCEPTANCE_OUTCOME_HINT.search(text))
    if re.search(r"\bR-\d{2}\b", text) and re.search(r"验收|合集|子需求|等价于", text):
        return True
    return bool(OBSERVABLE_HINT.search(text) and not _ACCEPTANCE_VAGUE_ONLY.search(text))
