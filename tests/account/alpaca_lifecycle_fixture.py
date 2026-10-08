"""Native Alpaca NTA fixture in the existing Account -> Orders walkthrough."""

from dataclasses import asdict
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from algo_trader_broker_adapter_alpaca_paper import AlpacaPaperAdapter
from algo_trader_broker_sdk.options import ActivityQuery, OptionVerifiedAccount
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.account_evidence import LifecycleEvidence
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.account.options_projection import RunnerAccountEvidence
from src.broker_runner.options_lifecycle import OptionLifecycleArchive
from src.broker_runner.options_routes import router


async def assignment(target, short, sessions, *, status="executed", contracts=1):
    key = short.contract
    symbol = f"{key.underlying}{key.expiry.replace('-', '')[2:]}{key.right}{int(Decimal(key.strike) * 1000):08d}"
    native_id, asset_id = "f37ca6f0-1111-4111-8111-111111111111", "f37ca6f0-2222-4222-8222-222222222222"
    native_account = "f37ca6f0-3333-4333-8333-333333333333"
    metadata = dict(id=native_id, symbol=symbol, underlying_symbol=key.underlying, root_symbol=key.underlying,
        underlying_asset_id=asset_id, style="american", multiplier="100", size="100",
        expiration_date=key.expiry, type="call" if key.right == "C" else "put", strike_price=key.strike,
        status="inactive", tradable=False, deliverables=[dict(type="equity", symbol=key.underlying,
            asset_id=asset_id, amount="100", allocation_percentage="100", delayed_settlement=False)])
    shares = -contracts * 100 * (1 if key.right == "C" else -1)
    identity = "20261007190000000::f37ca6f0-4444-4444-8444-444444444444"
    parent = dict(id=identity, activity_type="OPASN", date="2026-10-07", symbol=symbol,
        qty=str(contracts), net_amount="0", status=status)
    delivery = dict(id=identity, activity_type="OPTRD", date=parent["date"], symbol=key.underlying,
        qty=str(shares), net_amount=str(-Decimal(shares) * Decimal(key.strike)), status=status)

    async def resource(path, *, params=None):
        if path == "/v2/account": return canonical_bytes(dict(id=native_account))
        if path == "/v2/options/contracts/" + symbol: return canonical_bytes(metadata)
        assert path == "/v2/account/activities"
        assert params["direction"] == "desc"
        return canonical_bytes([delivery if params["activity_types"] == "OPTRD" else parent])

    # A fresh adapter and archive on every call prove revisions survive restart.
    adapter = AlpacaPaperAdapter(dict(alpaca_api_key_id="fixture", alpaca_secret_key="fixture"),
        backend=SimpleNamespace(get_option_resource=resource))
    adapter._connected, adapter._account_id = True, native_account
    scope = RunnerAccountEvidence.scope(target)
    verified = OptionVerifiedAccount(scope, "ALPACA", native_account)
    runtime = SimpleNamespace(verified_account=AsyncMock(return_value=(adapter, verified)),
        guard=AsyncMock(return_value=(adapter, None)))
    app = FastAPI()
    app.state.option_context, app.state.option_lifecycle_archive = runtime, OptionLifecycleArchive(sessions)
    app.state.options_service_auth = OptionServiceAuth({"account": "a" * 32})
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runner") as http:
        runner = BrokerRunnerClient(object(), options_service_token="a" * 32)
        async def connected(): return http
        runner._ensure_client = connected
        query = ActivityQuery(**asdict(scope), since=None, cursor=None, limit=100)
        page = await runner.option_lifecycle_events(query)
        assert page.complete and len(page.events) == 1, page
        repeated = await runner.option_lifecycle_events(query)
        assert repeated.complete and repeated.events == page.events
        item = page.events[0]
    return LifecycleEvidence(source=item.source, activity_id=item.event_id, revision=item.revision, kind=item.kind,
        contract_id=item.canonical_id, signed_option_contracts_delta=item.signed_option_contracts_delta,
        underlying=item.underlying, delivered_shares=item.delivered_shares, cash_delta=item.cash_delta,
        currency=item.currency, effective_at=item.effective_at, correction_of_revision=item.correction_of_revision,
        raw_ref=item.raw_ref, effective_date=item.effective_date)
