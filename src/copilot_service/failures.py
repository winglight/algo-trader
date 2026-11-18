"""Stable, secret-free inference failures for passive Copilot requests."""
import httpx


KNOWN = frozenset({
    'AGENT_OFFLINE', 'AGENT_SELECTED_DEVICE_OFFLINE', 'AGENT_OUTCOME_UNKNOWN',
    'AGENT_SESSION_UNAVAILABLE', 'AGENT_SELECTED_DEVICE_BINDING_CHANGED',
    'LOCAL_AGENT_TIMEOUT', 'LOCAL_AGENT_BUSY', 'LOCAL_AGENT_PROVIDER_CHANGED',
    'LOCAL_AGENT_INFERENCE_UNAVAILABLE', 'LOCAL_AGENT_SOCKET_UNAVAILABLE',
    'LOCAL_AGENT_REQUEST_FAILED', 'LOCAL_AGENT_EXIT_FAILED', 'LOCAL_AGENT_NOT_INSTALLED',
    'LOCAL_AGENT_NETWORK_FAILED', 'LOCAL_AGENT_AUTH_FAILED', 'LOCAL_AGENT_RATE_LIMITED',
    'LOCAL_AGENT_INVALID_RESPONSE', 'LOCAL_AGENT_EMPTY_RESPONSE',
    'LOCAL_AGENT_INPUT_TOO_LARGE', 'LOCAL_AGENT_OUTPUT_TOO_LARGE',
    'LOCAL_AGENT_MODEL_MISMATCH', 'PRODUCT_GRANT_BINDING_CHANGED',
})


def failure_code(error):
    # Never return arbitrary exception text, URLs, provider bodies or credentials.
    code = str(getattr(error, 'code', None) or error).split(':', 1)[0]
    if code in KNOWN:
        return code
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return 'COPILOT_AI_TIMEOUT'
    if isinstance(error, httpx.TransportError):
        return 'COPILOT_AI_CONNECTION_FAILED'
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in (401, 403):
            return 'COPILOT_AI_AUTH_FAILED'
        if status == 429:
            return 'COPILOT_AI_RATE_LIMITED'
        if status in (400, 404, 422):
            return 'COPILOT_AI_CONFIG_INVALID'
        return 'COPILOT_AI_UNAVAILABLE'
    if code == 'Local LLM provider is disabled':
        return 'COPILOT_AI_DISABLED'
    if code in {'Local LLM provider URL is not configured',
                'local_llm_provider_config_unreadable', 'local_llm_provider_config_invalid'}:
        return 'COPILOT_AI_CONFIG_INVALID'
    return 'COPILOT_REQUEST_FAILED'
