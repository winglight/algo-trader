"""Cloud credits terminal-state reporting for Strategy Studio jobs."""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping

import httpx

LOGGER = logging.getLogger(__name__)


def cloud_credit_context(worker_context: Mapping[str, Any] | None) -> dict[str, str]:
    context = worker_context if isinstance(worker_context, Mapping) else {}
    reference_id = str(context.get("__cloudCreditReferenceId__") or "").strip()
    if not reference_id:
        return {}
    return {
        "originalReferenceId": reference_id,
        "tenantId": str(context.get("__cloudTenantId__") or "").strip(),
        "userId": str(context.get("__cloudUserId__") or "").strip(),
        "creditReason": str(context.get("__cloudCreditReason__") or "").strip(),
        "creditAmount": str(context.get("__cloudCreditAmount__") or "").strip(),
    }


async def report_credit_terminal_failure(
    *,
    platform_url: str | None,
    service_secret: str | None,
    worker_context: Mapping[str, Any] | None,
    status: str,
    product: str,
    run_id: str,
    error: str | None = None,
) -> None:
    credit_context = cloud_credit_context(worker_context)
    if not credit_context:
        return
    tenant_id = credit_context.get("tenantId") or ""
    if not tenant_id:
        LOGGER.warning("Skipping cloud credit terminal report for %s %s: tenant id missing", product, run_id)
        return
    if not platform_url:
        LOGGER.warning("Skipping cloud credit terminal report for %s %s: cloud platform URL is not configured", product, run_id)
        return
    headers = {"X-Request-Id": f"{run_id}:terminal"}
    if service_secret:
        headers["X-Cloud-Service-Secret"] = service_secret
    payload = {
        "tenantId": tenant_id,
        "userId": credit_context.get("userId") or None,
        "status": status,
        "originalReferenceId": credit_context["originalReferenceId"],
        "reason": f"{credit_context.get('creditReason') or product}_terminal_failure_refund",
        "referenceType": product,
        "referenceId": f"{run_id}:terminal-refund",
        "metadata": {
            "runId": run_id,
            "product": product,
            "error": error,
            "chargedCredits": credit_context.get("creditAmount") or None,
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
            "Cloud credit terminal report failed for %s %s: status=%s body=%s",
            product,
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
    tenant_id: str | None,
    user_id: str | None,
    product: str,
    module: str,
    model: str | None,
    request_id: str | None,
    log_id: str | None,
    token_usage: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    usage = token_usage if isinstance(token_usage, Mapping) else {}
    total_tokens = _int_from_mapping(usage, "totalTokens", "total_tokens")
    if total_tokens <= 0:
        return None
    normalized_tenant_id = str(tenant_id or "").strip()
    if not normalized_tenant_id:
        return None
    if not platform_url:
        LOGGER.warning("Skipping Strategy Studio LLM credit usage report: cloud platform URL is not configured")
        return None
    normalized_tokens_per_credit = max(int(tokens_per_credit or 1), 1)
    credits = max(1, int(math.ceil(total_tokens / normalized_tokens_per_credit)))
    reference_id = log_id or request_id or f"studio-llm-{module}"
    headers = {"X-Request-Id": f"{reference_id}:llm-usage"}
    if service_secret:
        headers["X-Cloud-Service-Secret"] = service_secret
    payload = {
        "tenantId": normalized_tenant_id,
        "userId": str(user_id or "").strip() or None,
        "credits": credits,
        "reason": "llm_token_usage",
        "referenceType": "strategy_studio_llm_log",
        "referenceId": reference_id,
        "metadata": {
            "product": product,
            "module": module,
            "model": model,
            "requestId": request_id,
            "logId": log_id,
            "tokenUsage": dict(usage),
            "tokensPerCredit": normalized_tokens_per_credit,
        },
    }
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.post(
            f"{platform_url.rstrip('/')}/internal/credits/usage",
            json=payload,
            headers=headers,
        )
    if response.status_code >= 400:
        LOGGER.warning(
            "Strategy Studio LLM credit usage report failed: status=%s body=%s",
            response.status_code,
            response.text,
        )
    return {
        "credits": credits,
        "totalTokens": total_tokens,
        "tokensPerCredit": normalized_tokens_per_credit,
        "referenceId": reference_id,
    }
