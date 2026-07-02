"""Cloud credits terminal-state reporting for Agents jobs."""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping

import httpx

LOGGER = logging.getLogger(__name__)


def cloud_credit_context_from_headers(headers: Mapping[str, str]) -> dict[str, str]:
    reference_id = str(headers.get("x-cloud-credit-reference-id") or "").strip()
    if not reference_id:
        return {}
    return {
        "originalReferenceId": reference_id,
        "tenantId": str(headers.get("x-cloud-tenant-id") or "").strip(),
        "userId": str(headers.get("x-cloud-user-id") or "").strip(),
        "creditReason": str(headers.get("x-cloud-credit-reason") or "").strip(),
        "creditAmount": str(headers.get("x-cloud-credit-amount") or "").strip(),
    }


async def report_credit_terminal_failure(
    *,
    platform_url: str | None,
    service_secret: str | None,
    credit_context: Mapping[str, Any] | None,
    status: str,
    run_id: str,
    action_id: str,
    error: str | None = None,
) -> None:
    context = credit_context if isinstance(credit_context, Mapping) else {}
    original_reference_id = str(context.get("originalReferenceId") or "").strip()
    if not original_reference_id:
        return
    tenant_id = str(context.get("tenantId") or "").strip()
    if not tenant_id:
        LOGGER.warning("Skipping Agents credit terminal report for %s: tenant id missing", run_id)
        return
    if not platform_url:
        LOGGER.warning("Skipping Agents credit terminal report for %s: cloud platform URL is not configured", run_id)
        return
    headers = {"X-Request-Id": f"{run_id}:terminal"}
    if service_secret:
        headers["X-Cloud-Service-Secret"] = service_secret
    reason = str(context.get("creditReason") or "agent_action").strip()
    payload = {
        "tenantId": tenant_id,
        "userId": str(context.get("userId") or "").strip() or None,
        "status": status,
        "originalReferenceId": original_reference_id,
        "reason": f"{reason}_terminal_failure_refund",
        "referenceType": "agent_action",
        "referenceId": f"{run_id}:terminal-refund",
        "metadata": {
            "runId": run_id,
            "actionId": action_id,
            "product": "agents",
            "error": error,
            "chargedCredits": str(context.get("creditAmount") or "").strip() or None,
        },
    }
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.post(
            f"{platform_url.rstrip('/')}/internal/credits/task-terminal",
            json=payload,
            headers=headers,
        )
    if response.status_code >= 400:
        LOGGER.warning(
            "Agents credit terminal report failed for %s: status=%s body=%s",
            run_id,
            response.status_code,
            response.text,
        )


def _int_from_mapping(payload: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        try:
            value = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


async def report_llm_token_usage(
    *,
    platform_url: str | None,
    service_secret: str | None,
    tokens_per_credit: int,
    headers: Mapping[str, str],
    module: str,
    model: str | None,
    request_id: str | None,
    log_id: str | None,
    token_usage: Mapping[str, Any] | None,
) -> None:
    usage = token_usage if isinstance(token_usage, Mapping) else {}
    total_tokens = _int_from_mapping(usage, "totalTokens", "total_tokens")
    if total_tokens <= 0:
        return
    tenant_id = str(headers.get("x-cloud-tenant-id") or "").strip()
    if not tenant_id:
        return
    if not platform_url:
        LOGGER.warning("Skipping Agents LLM credit usage report: cloud platform URL is not configured")
        return
    credits = max(1, int(math.ceil(total_tokens / max(int(tokens_per_credit or 1), 1))))
    reference_id = log_id or request_id or f"agents-llm-{module}"
    request_headers = {"X-Request-Id": f"{reference_id}:llm-usage"}
    if service_secret:
        request_headers["X-Cloud-Service-Secret"] = service_secret
    payload = {
        "tenantId": tenant_id,
        "userId": str(headers.get("x-cloud-user-id") or "").strip() or None,
        "credits": credits,
        "reason": "llm_token_usage",
        "referenceType": "agents_llm_log",
        "referenceId": reference_id,
        "metadata": {
            "module": module,
            "model": model,
            "requestId": request_id,
            "logId": log_id,
            "tokenUsage": dict(usage),
            "tokensPerCredit": int(max(tokens_per_credit, 1)),
        },
    }
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.post(
            f"{platform_url.rstrip('/')}/internal/credits/usage",
            json=payload,
            headers=request_headers,
        )
    if response.status_code >= 400:
        LOGGER.warning(
            "Agents LLM credit usage report failed: status=%s body=%s",
            response.status_code,
            response.text,
        )
