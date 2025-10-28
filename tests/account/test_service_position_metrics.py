from __future__ import annotations

import pytest

from src.account.config import AccountServiceSettings
from src.account.service import AccountDataService, PositionSnapshot
from src.common.pricing_defaults import resolve_index_future_point_value


def _build_service() -> AccountDataService:
    settings = AccountServiceSettings(publish_on_startup=False)
    return AccountDataService(settings, ib_client_factory=lambda: None)


def test_update_position_metrics_applies_index_future_multiplier() -> None:
    service = _build_service()

    snapshot = PositionSnapshot(
        account="TEST",
        contract_id=1,
        symbol="MNQM4",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        position=2.0,
        avg_cost=17895.0,
        price_scale=0.5,
        price_scale_source="rule.mnq",
    )
    snapshot.mark_price = 17900.0

    service._update_position_metrics(snapshot)

    expected_multiplier = resolve_index_future_point_value(snapshot.symbol)
    assert expected_multiplier is not None
    expected_pnl = (
        snapshot.mark_price - snapshot.avg_cost
    ) * snapshot.position * expected_multiplier
    assert snapshot.unrealized_pnl == pytest.approx(expected_pnl)
    assert snapshot.loss_started_at is None
    assert snapshot.loss_duration == pytest.approx(0.0)
