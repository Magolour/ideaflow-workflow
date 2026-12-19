"""Provider failures stay separate from invalid model output and product defects."""

import time as _time
import urllib.error as _urlerror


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
