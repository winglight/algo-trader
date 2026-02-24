"""HTTP client for invoking the configured News LLM provider."""

from __future__ import annotations

import json
import time
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from .llm_logs import NewsLlmLogStore
from .news_llm import NewsLlmConnectionConfig

_DEFAULT_UPSTREAM_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


def _resolve_upstream_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    path = parsed.path.strip()
    if not path or path == "/":
        path = "/chat"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _resolve_authorization_header(token: str) -> str | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    parts = raw.split(" ", 1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return f"{parts[0].strip()} {parts[1].strip()}"
    return f"Bearer {raw}"


def _build_status_error_message(error: httpx.HTTPStatusError) -> str:
    response = error.response
    detail = ""
    try:
        payload = response.json()
        if isinstance(payload, Mapping):
            detail = str(payload.get("detail") or payload.get("error") or "").strip()
    except Exception:
        detail = ""
    if not detail:
        try:
            detail = response.text.strip()
        except Exception:
            detail = ""
    if detail.startswith("<!DOCTYPE html") or detail.startswith("<html"):
        detail = ""
    status = response.status_code
    target = str(response.request.url)
    if response.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        detail = (
            "Upstream blocked the request with Cloudflare challenge; "
            "use a server-to-server API endpoint or allow this route to bypass bot checks."
        )
    if detail:
        return f"AI upstream request failed ({status}) at {target}: {detail}"
    return f"AI upstream request failed ({status}) at {target}"


class NewsLlmClient:
    """Send LLM requests and capture structured logs."""

    def __init__(self, config: NewsLlmConnectionConfig, log_store: NewsLlmLogStore) -> None:
        self._config = config
        self._log_store = log_store

    async def request_completion(
        self,
        *,
        payload: Mapping[str, Any],
        prompt_template_id: str | None,
        symbols: list[str],
        request_id: str | None = None,
    ) -> Mapping[str, Any]:
        start_time = time.perf_counter()
        error_message: str | None = None
        response_payload: Mapping[str, Any] | None = None
        try:
            response_payload = await self._post(payload)
            return response_payload
        except Exception as exc:  # pragma: no cover - network dependency
            error_message = str(exc)
            raise
        finally:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            self._log_store.log_request(
                symbols=symbols,
                prompt_template_id=prompt_template_id,
                request_id=request_id,
                request_payload=payload,
                response_payload=response_payload,
                duration_ms=round(duration_ms, 2),
                error=error_message,
                model=self._config.model,
            )

    async def _post(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        target_url = _resolve_upstream_url(self._config.url)
        if not target_url:
            raise ValueError("LLM URL is not configured")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": _DEFAULT_UPSTREAM_USER_AGENT,
        }
        authorization = _resolve_authorization_header(self._config.token)
        if authorization:
            headers["Authorization"] = authorization
        body = json.dumps(payload, ensure_ascii=False)
        timeout = max(float(self._config.timeout_seconds or 0), 1.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                response = await client.post(target_url, content=body, headers=headers)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise RuntimeError(_build_status_error_message(exc)) from exc
        data = response.json()
        if isinstance(data, Mapping):
            return data
        return {"payload": data}


__all__ = ["NewsLlmClient"]
