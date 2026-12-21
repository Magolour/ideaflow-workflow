"""Provider failures stay separate from invalid model output and product defects."""

import json as _json
import os as _os
import time as _time
import urllib.error as _urlerror


_RESERVED_EXTRA_BODY_KEYS = {"model", "messages", "api_key"}
_NO_THINKING_ENDPOINTS: set[tuple[str, str]] = set()


def env_extra_body() -> dict:
    """从环境变量 AI_EXTRA_BODY 解析附加请求体；非法或非对象时安全退回空字典。"""
    raw = _os.getenv("AI_EXTRA_BODY", "").strip()
    if not raw:
        return {}
    try:
        parsed = _json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if k not in _RESERVED_EXTRA_BODY_KEYS}


def should_disable_thinking(base_url: str, model: str, payload: dict) -> bool:
    if "reasoning_effort" in payload:
        return False
    return (str(base_url or "").rstrip("/"), str(model or "").strip()) in _NO_THINKING_ENDPOINTS


def mark_disable_thinking(base_url: str, model: str) -> None:
    _NO_THINKING_ENDPOINTS.add((str(base_url or "").rstrip("/"), str(model or "").strip()))


def parse_chat_json_response(data: dict) -> tuple[dict | None, dict]:
    """解析 OpenAI 兼容响应中的 JSON 对象，并返回截断/思考耗尽诊断信息。"""
    choices = data.get("choices") if isinstance(data, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    finish_reason = str(choice.get("finish_reason") or "").strip().lower()
    raw_content = message.get("content")
    text = raw_content.strip() if isinstance(raw_content, str) else ""
    reasoning_raw = message.get("reasoning") or message.get("reasoning_content") or ""
    reasoning = reasoning_raw if isinstance(reasoning_raw, str) else ""
    meta = {
        "finish_reason": finish_reason,
        "content_chars": len(text),
        "reasoning_chars": len(reasoning),
        "thinking_truncated": finish_reason == "length" and bool(reasoning.strip()),
    }
    cleaned = text
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned[4:] if cleaned.lower().startswith("json") else cleaned
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None, meta
    try:
        parsed = _json.loads(cleaned[start:end + 1])
    except ValueError:
        try:
            parsed, _ = _json.JSONDecoder().raw_decode(cleaned, start)
        except ValueError:
            return None, meta
    if not isinstance(parsed, dict):
        return None, meta
    return parsed, meta


def format_bad_json_error(meta: dict) -> str:
    if meta.get("thinking_truncated"):
        return (
            f"模型思考耗尽输出上限且未返回完整 JSON 对象"
            f"（finish_reason=length，reasoning={meta.get('reasoning_chars', 0)} 字符）"
        )
    if meta.get("finish_reason") == "length":
        return (
            f"模型输出被截断且未返回完整 JSON 对象"
            f"（finish_reason=length，content={meta.get('content_chars', 0)} 字符）"
        )
    return "模型未返回 JSON 对象"


class ProviderUnavailable(RuntimeError):
    def __init__(self, category, message):
        self.category = category
        super().__init__(message)


# 配置/认证类错误重试没有意义；瞬时网络与限流错误才有限退避重试。
PERMANENT_CODES = {
    'CLI_AUTH_REQUIRED', 'CLI_START_FAILED', 'CLI_UNKNOWN_ROLE', 'CLI_BAD_PROFILE',
    'CLI_CONFIG_INVALID', 'LLM_NOT_CONFIGURED', 'LLM_AUTH_ERROR',
    'LLM_QUOTA_EXHAUSTED', 'LLM_FORBIDDEN', 'CLI_MODEL_UNAVAILABLE',
    'CLI_QUOTA_EXHAUSTED',
}
TRANSIENT_CODES = {
    'CLI_NETWORK_UNAVAILABLE', 'CLI_NETWORK_DENIED', 'LLM_TIMEOUT',
    'LLM_NETWORK_UNAVAILABLE', 'LLM_RATE_LIMITED',
}
TRANSIENT_STATUS = {408, 409, 425, 429}
MAX_RETRY_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 0.5


def permanent(error):
    if isinstance(error, (ProviderUnavailable, SystemExit)):
        return True
    status = getattr(error, 'status', None) or getattr(error, 'status_code', None)
    code = str(getattr(error, 'code', '') or '')
    if code in PERMANENT_CODES:
        return True
    return status in {401, 402, 403}


def retryable(error):
    """仅瞬时网络/限流/服务端错误可有限重试；认证、配额与配置错误一律不重试。"""
    if permanent(error):
        return False
    status = getattr(error, 'status', None) or getattr(error, 'status_code', None)
    code = str(getattr(error, 'code', '') or '')
    if code in TRANSIENT_CODES:
        return True
    if isinstance(status, int) and (status in TRANSIENT_STATUS or status >= 500):
        return True
    return isinstance(error, (_urlerror.URLError, TimeoutError, OSError))


def classify(error):
    """返回 {category, retryable}，供调用方决定是否有限退避重试。"""
    status = getattr(error, 'status', None) or getattr(error, 'status_code', None)
    code = str(getattr(error, 'code', '') or '')
    category = str(getattr(error, 'category', '') or '')
    if status in {401, 403} or code in {'LLM_AUTH_ERROR', 'LLM_FORBIDDEN',
                                        'CLI_AUTH_REQUIRED'}:
        category = 'authentication'
    elif status == 402 or code in {'LLM_QUOTA_EXHAUSTED', 'CLI_QUOTA_EXHAUSTED'}:
        category = 'quota'
    elif code in {'LLM_NOT_CONFIGURED', 'CLI_START_FAILED', 'CLI_UNKNOWN_ROLE',
                  'CLI_BAD_PROFILE', 'CLI_CONFIG_INVALID'}:
        category = 'configuration'
    elif isinstance(error, (_urlerror.URLError, TimeoutError, OSError)) or (
            isinstance(status, int) and (status in TRANSIENT_STATUS or status >= 500)):
        category = 'network'
    elif not category:
        category = type(error).__name__
    return {'category': category, 'retryable': retryable(error)}


def supports_temperature(model: str) -> bool:
    """部分模型（如 kimi-k3 系列）不接受 temperature 参数，需按模型能力裁剪请求体。"""
    return not str(model or "").strip().lower().startswith("kimi-k3")


def backoff(attempt: int, base: float = RETRY_BACKOFF_SECONDS) -> float:
    return base * (2 ** max(0, int(attempt)))


def sleep_before_retry(attempt: int, base: float = RETRY_BACKOFF_SECONDS) -> None:
    _time.sleep(backoff(attempt, base))
