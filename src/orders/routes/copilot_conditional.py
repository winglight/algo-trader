"""Only the dedicated Strategy caller can request a conditional bind or release."""
import json

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.schemas import OrderIntent

from src.copilot_conditional_service_auth import BindCommand, PREFIX, ReleaseAuthority, require_strategy_role

router = APIRouter(prefix=PREFIX, include_in_schema=False)


class ConditionalRelease(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: OrderIntent
    proof: ReleaseAuthority


async def _authorized(request, schema):
    state = request.app.state
    require_strategy_role(request.headers, getattr(state, "copilot_conditional_service_token", None))
    require(not request.query_params, "COPILOT_CONDITIONAL_ENTRY_INVALID", "No query overrides are accepted.")
    service = getattr(state, "order_service", None)
    require(service is not None, "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE", "The native Orders service is unavailable.")
    raw = await request.body()
    require(len(raw) <= 64_000, "COPILOT_CONDITIONAL_ENTRY_INVALID", "Conditional command exceeds the bounded size.")

    def pairs(items):
        result = {}
        for key, val in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = val
        return result

    def invalid_constant(_):
        raise ValueError("non-finite number")

    try:
        return service, schema.model_validate(json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant))
    except ValueError as exc:
        raise OptionDomainError("COPILOT_CONDITIONAL_ENTRY_INVALID", "Malformed conditional handoff.") from exc


@router.post("/bind")
async def bind(request: Request):
    service, command = await _authorized(request, BindCommand)
    return await service._bind_copilot_conditional_future(
        command_id=command.command_id, contract_id=command.contract_id,
        local_symbol=command.local_symbol, expires_at=command.expires_at,
    )


@router.post("/release")
async def release(request: Request):
    service, command = await _authorized(request, ConditionalRelease)
    record = await service._submit_copilot_conditional_intent(
        command.intent, proof=command.proof.model_dump(by_alias=True),
    )
    raw = record.as_dict()
    # This tiny internal receipt is only for matching the original armed
    # command. Never return order raw metadata, pricing trace, or the token.
    keys = ("id", "status", "side", "order_type", "limit_price", "quantity", "filled_quantity",
            "avg_fill_price", "fill_price", "position_effect", "exit_reason_semantic",
            "broker_native_status", "rejection_reason", "adapter_id", "adapter_order_id",
            "account", "command_id", "contract_fingerprint", "metrics_owner_id")
    return {key:raw.get(key) for key in keys}
