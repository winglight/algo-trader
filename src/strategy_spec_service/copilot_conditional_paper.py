"""Private, explicitly composed Strategy → Orders capability.

Production has no registered local provider for this port. In particular it
must not be implemented by the unauthenticated general /orders/intent API.
"""
import re

from ati_shared_sdk.common.schemas import OrderIntent

from .copilot_conditional_state import QuoteEvidence


class ConditionalPaperAuthority:
    def __init__(self, *, ordered_service, capability_probe, quote_provider, risk_scope_guard):
        self._orders = ordered_service
        self._capability_probe = capability_probe
        if not callable(risk_scope_guard):
            raise ValueError("Conditional Paper requires a trusted same-account Risk guard")
        self._quote_provider = quote_provider
        self._risk_scope_guard = risk_scope_guard

    async def available(self, plan):
        try:
            return await self._capability_probe(plan["contract"]) is True
        except Exception:
            return False

    async def bind(self, operation, plan, expires_at):
        contract = plan["contract"]
        value = await self._orders._bind_copilot_conditional_future(
            command_id="copilot-plan:" + operation, contract_id=contract["id"],
            local_symbol=contract["localSymbol"], expires_at=expires_at,
        )
        if (not isinstance(value, dict) or type(value.get("token")) is not str
                or re.fullmatch(r"[A-Za-z0-9_-]{43}", value["token"]) is None
                or type(value.get("nativeAccount")) is not str or not value["nativeAccount"]
                or value.get("expiresAt") != expires_at):
            raise ValueError("Native Paper arm binding unavailable")
        return value

    async def quote(self, contract_id):
        quote = await self._quote_provider(contract_id)
        return quote if type(quote) is QuoteEvidence else None

    async def evaluate(self, binding, operation, evaluate):
        # Must be provided by trusted production integration, not a request:
        # fence the same account across actual Risk evaluation (including an
        # away/back generation change), or attest its explicit scoped decision.
        async with self._risk_scope_guard(binding, operation):
            return await evaluate()

    async def submit(self, prepared, binding, risk_at, quote_at):
        proof = {"token":binding["token"], "riskCheckedAt":risk_at.timestamp(),
                 "quoteCheckedAt":quote_at.timestamp()}
        return await self._orders._submit_copilot_conditional_intent(
            OrderIntent.model_validate(prepared["intent"]), proof=proof,
        )


class ConditionalOrdersServiceClient:
    """Reuse discovered Orders transport; only the private opt-in routes exist here."""
    def __init__(self, orders_client, token):
        from src.copilot_conditional_service_auth import token_or_none
        self._orders_client = orders_client
        self._token = token_or_none(token)
        if self._token is None:
            raise ValueError("The scoped conditional Strategy credential is unavailable")

    async def _request(self, action, payload):
        from src.copilot_conditional_service_auth import PREFIX
        return await self._orders_client._request(
            "POST", PREFIX + "/" + action, json=payload,
            headers={"Authorization":"Bearer " + self._token}, ensure_ready=False, retry_attempts=0,
        )

    async def _bind_copilot_conditional_future(self, *, command_id, contract_id, local_symbol, expires_at):
        return await self._request("bind", {
            "commandId":command_id, "contractId":contract_id, "localSymbol":local_symbol, "expiresAt":expires_at,
        })

    async def _submit_copilot_conditional_intent(self, intent, *, proof):
        return await self._request("release", {
            "intent":intent.model_dump(by_alias=True, mode="json"), "proof":proof,
        })
