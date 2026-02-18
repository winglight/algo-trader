"""HTTP client for invoking the configured News LLM provider."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Mapping

import httpx

from .llm_logs import NewsLlmLogStore
from .news_llm import NewsLlmConnectionConfig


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
        attempts = 2
        try:
            for attempt in range(attempts):
                try:
                    response_payload = await self._post(payload)
                    return response_payload
                except Exception:
                    if attempt >= attempts - 1:
                        raise
                    await asyncio.sleep(0.5)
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
        if not self._config.url:
            raise ValueError("LLM URL is not configured")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._config.token:
            headers["Authorization"] = f"Bearer {self._config.token}"
        body = json.dumps(payload, ensure_ascii=False)
        timeout = max(float(self._config.timeout_seconds or 0), 1.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(self._config.url, content=body, headers=headers)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, Mapping):
            return data
        return {"payload": data}


__all__ = ["NewsLlmClient"]
