from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.account.service import AccountDataService, AccountSnapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("value, logical_id, expected", [
    ("true", "account-1", True), ("false", "account-1", False),
    (True, "account-1", False), ("TRUE", "account-1", False),
    (None, "account-1", False), ("true", "", False),
])
async def test_account_identity_forwarded_without_a_verification_flag(value, logical_id, expected):
    published = []

    async def publish(channel, payload, signature, **kwargs):
        published.append((channel, payload))

    async def prices(*args, **kwargs):
        pass

    service = SimpleNamespace(
        _pubsub=object(), _account_update_publish_pending=False,
        _account_channel="account.snapshots", _positions_channel="account.positions",
        _publish_if_changed=publish, _publish_position_prices=prices,
        _strip_position_update_volatility=lambda value: value,
    )
    account = AccountSnapshot(
        account="REAL-TEST", currency="USD", updated_at=datetime.now(timezone.utc),
        metrics={"NetLiquidation": 100}, fields={
            "BrokerAdapterId": {"value": "ibkr_paper"},
            "BrokerProfileId": {"value": "ibkr_paper"},
            "BrokerAccountId": {"value": logical_id},
            "BrokerAccountIdentityVerified": {"value": value},
        },
    )
    await AccountDataService._publish(service, account, [])
    assert len(published) == 2
    for channel, payload in published:
        assert "broker_account_identity_verified" not in payload
        assert payload.get("broker_account_id") == (logical_id or None)
        assert payload["account"] == "REAL-TEST"


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [
    {"BrokerAdapterId": "ibkr_paper", "BrokerAccountId": "new-binding"},
    {"BrokerAdapterId": "ibkr_paper"},
    {},
])
async def test_incremental_unverified_identity_cannot_inherit_cached_proof(identity):
    from ati_shared_sdk.common.broker.dto import AccountSummaryItem
    existing = AccountSnapshot(
        account="REAL-TEST", currency="USD", updated_at=datetime.now(timezone.utc),
        metrics={"NetLiquidation": 100}, fields={
            "BrokerAdapterId": {"value": "ibkr_paper"},
            "BrokerProfileId": {"value": "ibkr_paper"},
            "BrokerAccountId": {"value": "old-binding"},
            "BrokerAccountIdentityVerified": {"value": "true"},
            "NetLiquidation": {"value": "100", "currency": "USD"},
        },
    )

    async def cached():
        return existing, ()

    async def update(account, positions):
        pass

    service = SimpleNamespace(
        _cache=SimpleNamespace(get=cached, update=update),
        _account_snapshots_by_id={"REAL-TEST": existing},
        _account_update_pending_accounts=set(), _primary_account_id="REAL-TEST",
        _positions_by_account={}, _schedule_account_update_publish=lambda: None,
    )
    rows = [AccountSummaryItem(account="REAL-TEST", tag="BuyingPower", value="200", currency="USD")]
    rows += [AccountSummaryItem(account="REAL-TEST", tag=tag, value=value, currency="") for tag, value in identity.items()]
    await AccountDataService._handle_ib_account_update(service, rows)
    updated = service._account_snapshots_by_id["REAL-TEST"]
    assert "BrokerAccountIdentityVerified" not in updated.fields
    assert updated.fields["NetLiquidation"]["value"] == "100"
    if identity:
        assert updated.fields.get("BrokerAccountId", {}).get("value") == identity.get("BrokerAccountId")
