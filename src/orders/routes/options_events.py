"""Authenticated bounded collection; no caller-supplied broker financial facts."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.broker_journal import JournalSyncRequest
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError


router = APIRouter(prefix="/internal/options/v1/order-groups/broker-events", tags=["option-events"])


@router.post("/sync")
async def synchronize(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Explicit service authentication is required.", status=503)
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options", "risk"}))
    try:
        parsed = JournalSyncRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("JOURNAL_REQUEST_INVALID", "A complete execution context and bounded limit are required.") from exc
    collector = getattr(request.app.state, "option_journal_collector", None)
    if collector is None:
        raise OptionDomainError("BROKER_JOURNAL_UNAVAILABLE", "Orders event collector is unavailable.", status=503)
    return await collector.collect(parsed.context, limit=parsed.limit)
