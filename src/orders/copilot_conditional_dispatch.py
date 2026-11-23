"""Reach only the existing authenticated Orders→Runner lane, without fallback."""
from collections.abc import Mapping

from algo_trader_broker_sdk import OrderResult
from algo_trader_broker_sdk.serialization import dataclass_from_payload, dataclass_to_payload
from ati_shared_sdk.common.options.errors import require

PREFIX = "/broker/exposure/v1/copilot/future"


def _headers(client):
    token = getattr(client, "_options_service_token", None)
    require(isinstance(token, str) and bool(token), "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE",
            "Authenticated Orders→Runner lane is unavailable.")
    return {"Authorization": f"Bearer {token}"}


async def bind(client, *, command_id, contract_id, local_symbol, expires_at):
    return await client._post(
        PREFIX + "/bind",
        {"commandId":command_id, "contractId":contract_id, "localSymbol":local_symbol, "expiresAt":expires_at},
        headers=_headers(client),
    )


def validate_proof(proof):
    require(isinstance(proof, Mapping) and frozenset(proof) == {"token", "riskCheckedAt", "quoteCheckedAt"},
            "COPILOT_CONDITIONAL_ENTRY_INVALID", "Orders requires the original binding and evidence freshness.")
    return dict(proof)


async def release(client, *, command_id, request, proof):
    proof = validate_proof(proof)
    result = await client._post_order(
        PREFIX + "/release", {**proof, "commandId":command_id, "order":dataclass_to_payload(request)},
        headers=_headers(client),
    )
    return dataclass_from_payload(OrderResult, result)
