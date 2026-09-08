"""Service-to-service adapter for the single Strategy Spec LLM provider.

Business services retain their prompt templates, while provider credentials and
inference are owned by Strategy Spec Service. Requests and responses are not
persisted by this adapter.
"""

from __future__ import annotations

import os
import time
from typing import Any, Mapping

import httpx

from ati_shared_sdk.common.llm_types import LlmRunResult
from ati_shared_sdk.llm import LlmPromptTemplateStore
from ati_shared_sdk.llm.service import render_prompt


class StrategySpecLlmGateway:
    """Render a business template and invoke the one configured local provider."""

    def __init__(
        self,
        *,
        template_store: LlmPromptTemplateStore,
        base_url: str | None = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._template_store = template_store
        self._base_url = (
            base_url
            or os.environ.get("STRATEGY_SPEC_SERVICE_URL")
            or "http://strategy-spec-service:8114"
        ).strip().rstrip("/")
        self._timeout_seconds = max(float(timeout_seconds), 1.0)

    async def run(
        self,
        *,
        module: str,
        variables: Mapping[str, Any],
        template_id: str | None = None,
        request_id: str | None = None,
        max_attempts: int | None = None,
        max_providers: int | None = None,
        timeout_seconds: int | None = None,
        continuation: Mapping[str, Any] | None = None,
        continuation_key: str | None = None,
    ) -> LlmRunResult:
        del max_attempts, max_providers, continuation, continuation_key
        await self._template_store.refresh()
        template = self._template_store.find_template(module, template_id)
        if template is None:
            return LlmRunResult(
                ok=False,
                error=f"No enabled template configured for module '{module}'",
            )

        prompt = render_prompt(template.template, variables).strip()
        if not prompt:
            return LlmRunResult(ok=False, error="Rendered prompt is empty")

        started = time.perf_counter()
        timeout = max(float(timeout_seconds or self._timeout_seconds), 1.0)
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=timeout) as client:
                response = await client.post(
                    "/spec/llm/provider/run",
                    json={
                        "module": module,
                        "template_id": template.id,
                        "request_id": request_id,
                        "variables": {"_renderedPrompt": prompt},
                    },
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, Mapping):
                raise RuntimeError("Strategy Spec LLM response is invalid")
            return LlmRunResult(
                ok=bool(payload.get("ok")),
                text=str(payload["text"]) if payload.get("text") is not None else None,
                json_payload=payload.get("json"),
                error=str(payload["error"]) if payload.get("error") else None,
                duration_ms=float(payload.get("duration_ms") or 0.0),
                model=str(payload["model"]) if payload.get("model") else None,
                log_id=None,
                request_payload=None,
                response_payload=None,
                token_usage=None,
            )
        except Exception as exc:  # noqa: BLE001 - normalize service/provider failures
            return LlmRunResult(
                ok=False,
                error=str(exc) or type(exc).__name__,
                duration_ms=(time.perf_counter() - started) * 1000,
                log_id=None,
                request_payload=None,
                response_payload=None,
                token_usage=None,
            )

    def runtime_status(self) -> dict[str, Any]:
        return {
            "mode": "strategy_spec_single_provider",
            "providerRotation": False,
            "requestLogging": False,
        }


__all__ = ["StrategySpecLlmGateway"]
