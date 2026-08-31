"""Broker-reported equity normalization and New York daily aggregation."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .account_models import DailyEquity, FundSnapshot, SnapshotQuality


NEW_YORK = ZoneInfo("America/New_York")


def trading_date_ny(observed_at: datetime):
    if observed_at.tzinfo is None:
        raise ValueError("broker_observed_at must be timezone-aware")
    return observed_at.astimezone(NEW_YORK).date()


def first_daily_equity(broker_account_id: str, snapshot: FundSnapshot) -> DailyEquity:
    # Without the previous NY-day closing sample the first observation is only
    # a degraded opening baseline, even when the raw broker sample is good.
    quality = "degraded"
    return DailyEquity(
        broker_account_id=broker_account_id,
        trading_date_ny=trading_date_ny(snapshot.broker_observed_at),
        opening_equity=snapshot.equity,
        peak_equity=snapshot.equity,
        low_equity=snapshot.equity,
        latest_equity=snapshot.equity,
        closing_equity=snapshot.equity,
        net_cash_flow=snapshot.net_cash_flow,
        adjusted_equity_change=Decimal("0") if snapshot.net_cash_flow is not None else None,
        actual_daily_loss=Decimal("0") if snapshot.net_cash_flow is not None else None,
        broker_daily_pnl=snapshot.broker_daily_pnl,
        currency=snapshot.currency,
        equity_source=snapshot.equity_source,
        metric_quality=quality,
        first_observed_at=snapshot.broker_observed_at,
        last_observed_at=snapshot.broker_observed_at,
        sample_count=1,
        source_revision=snapshot.source_revision,
    )


def apply_snapshot(daily: DailyEquity, snapshot: FundSnapshot) -> DailyEquity:
    """Apply one unique sample without allowing an out-of-order latest rollback."""

    if daily.broker_account_id == "":
        raise ValueError("broker_account_id is required")
    if trading_date_ny(snapshot.broker_observed_at) != daily.trading_date_ny:
        raise ValueError("snapshot belongs to a different New York trading date")
    if snapshot.currency != daily.currency:
        raise ValueError("account snapshot currency changed within a trading day")
    if snapshot.equity_source != daily.equity_source:
        raise ValueError("account snapshot equity source changed within a trading day")

    earlier = snapshot.broker_observed_at < daily.first_observed_at
    later = (
        snapshot.broker_observed_at > daily.last_observed_at
        or (
            snapshot.broker_observed_at == daily.last_observed_at
            and snapshot.source_revision > daily.source_revision
        )
    )
    opening = snapshot.equity if earlier else daily.opening_equity
    latest = snapshot.equity if later else daily.latest_equity
    first_at = min(daily.first_observed_at, snapshot.broker_observed_at)
    last_at = max(daily.last_observed_at, snapshot.broker_observed_at)
    net_cash_flow = daily.net_cash_flow
    if snapshot.net_cash_flow is not None:
        net_cash_flow = snapshot.net_cash_flow

    adjusted = latest - opening - net_cash_flow if net_cash_flow is not None else None
    actual_loss = max(Decimal("0"), -adjusted) if adjusted is not None else None
    quality = daily.metric_quality
    if snapshot.quality is SnapshotQuality.DEGRADED or net_cash_flow is None:
        quality = "degraded"
    return replace(
        daily,
        opening_equity=opening,
        peak_equity=max(daily.peak_equity, snapshot.equity),
        low_equity=min(daily.low_equity, snapshot.equity),
        latest_equity=latest,
        closing_equity=latest,
        net_cash_flow=net_cash_flow,
        adjusted_equity_change=adjusted,
        actual_daily_loss=actual_loss,
        broker_daily_pnl=(
            snapshot.broker_daily_pnl if later else daily.broker_daily_pnl
        ),
        metric_quality=quality,
        first_observed_at=first_at,
        last_observed_at=last_at,
        sample_count=daily.sample_count + 1,
        source_revision=max(daily.source_revision, snapshot.source_revision),
    )
