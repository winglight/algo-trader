from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Mapping

import httpx

from ati_shared_sdk.common.llm_types import LlmRunResult
from ati_shared_sdk.common.license_state import (
    default_cloud_gateway_url,
    default_cloud_session_cookie_name,
)

_CLOUD_SESSION_TOKEN: ContextVar[str | None] = ContextVar("strategy_spec_cloud_session_token", default=None)
_CLOUD_SESSION_COOKIE_NAME: ContextVar[str | None] = ContextVar(
    "strategy_spec_cloud_session_cookie_name",
    default=None,
)
_CLOUD_AUTHORIZATION: ContextVar[str | None] = ContextVar(
    "strategy_spec_cloud_authorization",
    default=None,
)


@contextmanager
def remote_agents_llm_context(headers: Mapping[str, str]) -> Iterator[None]:
    session_token = str(headers.get("x-ati-cloud-session-token") or "").strip() or None
    cookie_name = str(headers.get("x-ati-cloud-session-cookie-name") or "").strip() or None
    authorization = str(headers.get("x-ati-cloud-authorization") or "").strip() or None
    session_token_token = _CLOUD_SESSION_TOKEN.set(session_token)
    cookie_name_token = _CLOUD_SESSION_COOKIE_NAME.set(cookie_name)
    authorization_token = _CLOUD_AUTHORIZATION.set(authorization)
    try:
        yield
    finally:
        _CLOUD_AUTHORIZATION.reset(authorization_token)
        _CLOUD_SESSION_TOKEN.reset(session_token_token)
        _CLOUD_SESSION_COOKIE_NAME.reset(cookie_name_token)


class RemoteAgentsLlmService:
    def __init__(self, *, gateway_url: str | None = None, timeout_seconds: float = 300.0) -> None:
        self._gateway_url = str(gateway_url or "").strip().rstrip("/") or default_cloud_gateway_url()
        self._timeout_seconds = max(float(timeout_seconds), 1.0)

    def can_run_without_request_context(self) -> bool:
        # A process-wide token must not authorize paid calls after an unbind.
        # Background cloud research uses its own delegated task identity.
        return False

    async def run(
        self,
        *,
        module: str,
        variables: Mapping[str, Any],
        template_id: str | None = None,
        request_id: str | None = None,
        max_attempts: int | None = None,
        timeout_seconds: int | None = None,
    ) -> LlmRunResult:
        gateway_url = self._gateway_url
        authorization = _CLOUD_AUTHORIZATION.get()
        session_token = _CLOUD_SESSION_TOKEN.get()
        cookie_name = _CLOUD_SESSION_COOKIE_NAME.get() or default_cloud_session_cookie_name()
        if not gateway_url:
            return self._failed(module=module, error="Cloud gateway URL is not configured")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if authorization:
            headers["Authorization"] = authorization
        elif session_token:
            headers["cookie"] = f"{cookie_name}={session_token}"
        else:
            return self._failed(module=module, error="Cloud authorization is not configured")
        payload = {
            "module": module,
            "template_id": template_id,
            "variables": dict(variables),
            "request_id": request_id,
        }
        try:
            async with httpx.AsyncClient(timeout=float(timeout_seconds or self._timeout_seconds)) as client:
                response = await client.post(
                    f"{gateway_url}/agents/llm/run",
                    json=payload,
                    headers=headers,
                )
            response.raise_for_status()
            data = response.json()
        except Exception as exc:  # noqa: BLE001
            return self._failed(module=module, error=str(exc) or "Cloud Agents LLM request failed")
        if not isinstance(data, Mapping):
            return self._failed(module=module, error="Cloud Agents LLM response was not a JSON object")
        return LlmRunResult(
            ok=bool(data.get("ok")),
            text=data.get("text") if isinstance(data.get("text"), str) else None,
            json_payload=data.get("json", data.get("json_payload")),
            error=str(data.get("error") or "").strip() or None,
            duration_ms=self._float_or_none(data.get("duration_ms")),
            model=str(data.get("model") or "").strip() or None,
            log_id=str(data.get("log_id") or "").strip() or None,
            request_payload={"module": module, "template_id": template_id, "variables": dict(variables)},
            response_payload=dict(data),
            token_usage=dict(data.get("token_usage")) if isinstance(data.get("token_usage"), Mapping) else None,
        )

    @staticmethod
    def _failed(*, module: str, error: str) -> LlmRunResult:
        return LlmRunResult(
            ok=False,
            text=None,
            json_payload=None,
            error=error,
            duration_ms=None,
            model=None,
            log_id=None,
            request_payload={"module": module},
            response_payload=None,
            token_usage=None,
        )

    @staticmethod
    def _float_or_none(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
