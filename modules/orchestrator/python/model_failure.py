"""Provider failures stay separate from invalid model output and product defects."""


class ProviderUnavailable(RuntimeError):
    def __init__(self, category, message):
        self.category = category
        super().__init__(message)


def permanent(error):
    if isinstance(error, (ProviderUnavailable, SystemExit)):
        return True
    status = getattr(error, 'status', None) or getattr(error, 'status_code', None)
    code = str(getattr(error, 'code', ''))
    return status in {401, 402, 403} or code in {
        'CLI_AUTH_REQUIRED', 'CLI_START_FAILED', 'LLM_NOT_CONFIGURED',
        'LLM_AUTH_ERROR', 'LLM_QUOTA_EXHAUSTED', 'LLM_FORBIDDEN', 'CLI_MODEL_UNAVAILABLE'}
