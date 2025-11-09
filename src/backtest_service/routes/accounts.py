"""Account snapshot and equity routes for backtests."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from typing import Mapping

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..accounts import AccountLedgerRegistry
from ..persistence import PersistenceManager
from .backtests import get_backtest_service_dependency


router = APIRouter(prefix="/api/backtests/{run_id}/account", tags=["backtest-accounts"])


class AccountPosition(BaseModel):
    symbol: str
    quantity: float
    avg_price: float


class AccountSnapshotResponse(BaseModel):
    run_id: str
    cash: float
    equity: float
    market_value: float
    realized_pnl: float
    unrealized_pnl: float
    total_pnl: float
    fees_paid: float
    timestamp: datetime
    positions: list[AccountPosition]


class AccountEquitySample(BaseModel):
    timestamp: datetime
    equity: float
    cash: float
    market_value: float
    realized_pnl: float
    unrealized_pnl: float
    total_pnl: float
    fees_paid: float


class AccountEquityResponse(BaseModel):
    run_id: str
    count: int
    items: list[AccountEquitySample]


class AccountPositionsResponse(BaseModel):
    run_id: str
    count: int
    items: list[AccountPosition]


def _get_account_registry(request: Request) -> AccountLedgerRegistry:
    registry = getattr(request.app.state, "account_registry", None)
    if registry is None:
        raise RuntimeError("Account ledger registry has not been initialised")
    return registry


def _get_persistence_manager(request: Request) -> PersistenceManager | None:
    manager = getattr(request.app.state, "persistence_manager", None)
    return manager


@router.get("", response_model=AccountSnapshotResponse)
async def get_account_snapshot(
    run_id: str,
    registry: AccountLedgerRegistry = Depends(_get_account_registry),
    persistence: PersistenceManager | None = Depends(_get_persistence_manager),
    service=Depends(get_backtest_service_dependency),
) -> AccountSnapshotResponse:
    run = await service.get_run(run_id)
    snapshot = await _active_snapshot(registry, run.run_id)
    if snapshot is None:
        persisted = _load_persisted_curve(persistence, run.run_id)
        if persisted:
            snapshot = persisted[-1]
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account snapshot unavailable")
    return AccountSnapshotResponse(**_serialise_snapshot(snapshot, run.run_id))


@router.get("/equity", response_model=AccountEquityResponse)
async def get_account_equity(
    run_id: str,
    registry: AccountLedgerRegistry = Depends(_get_account_registry),
    persistence: PersistenceManager | None = Depends(_get_persistence_manager),
    service=Depends(get_backtest_service_dependency),
) -> AccountEquityResponse:
    run = await service.get_run(run_id)
    events = await registry.get_events(run.run_id)
    if not events:
        events = _load_persisted_curve(persistence, run.run_id)
    if not events:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account equity curve unavailable")
    samples = [_serialise_equity_sample(event) for event in events]
    return AccountEquityResponse(run_id=run.run_id, count=len(samples), items=samples)


@router.get("/positions", response_model=AccountPositionsResponse)
async def get_account_positions(
    run_id: str,
    registry: AccountLedgerRegistry = Depends(_get_account_registry),
    persistence: PersistenceManager | None = Depends(_get_persistence_manager),
    service=Depends(get_backtest_service_dependency),
) -> AccountPositionsResponse:
    run = await service.get_run(run_id)
    snapshot = await _active_snapshot(registry, run.run_id)
    if snapshot is None:
        persisted = _load_persisted_curve(persistence, run.run_id)
        if persisted:
            snapshot = persisted[-1]
    positions = _serialise_positions(snapshot.get("positions") if snapshot else None)
    return AccountPositionsResponse(run_id=run.run_id, count=len(positions), items=positions)


async def _active_snapshot(
    registry: AccountLedgerRegistry, run_id: str
) -> Mapping[str, object] | None:
    ledger = await registry.get_ledger(run_id)
    if ledger is not None:
        try:
            return ledger.snapshot()
        except Exception:  # pragma: no cover - defensive
            pass
    event = await registry.get_latest_event(run_id)
    return event


def _load_persisted_curve(
    persistence: PersistenceManager | None, run_id: str
) -> list[dict[str, object]]:
    if persistence is None:
        return []
    directory = persistence.run_directory(run_id)
    path = directory / persistence.ACCOUNT_FILENAME
    if not path.exists():
        return []
    samples: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            payload = {key: row.get(key) for key in (reader.fieldnames or [])}
            payload["run_id"] = run_id
            samples.append(payload)
    return samples


def _serialise_snapshot(snapshot: Mapping[str, object], run_id: str) -> dict[str, object]:
    return {
        "run_id": run_id,
        "cash": _coerce_float(snapshot.get("cash")),
        "equity": _coerce_float(snapshot.get("equity")),
        "market_value": _coerce_float(snapshot.get("market_value")),
        "realized_pnl": _coerce_float(snapshot.get("realized_pnl")),
        "unrealized_pnl": _coerce_float(snapshot.get("unrealized_pnl")),
        "total_pnl": _coerce_float(snapshot.get("total_pnl")),
        "fees_paid": _coerce_float(snapshot.get("fees_paid")),
        "timestamp": _coerce_timestamp(snapshot.get("timestamp")),
        "positions": _serialise_positions(snapshot.get("positions")),
    }


def _serialise_equity_sample(sample: Mapping[str, object]) -> AccountEquitySample:
    return AccountEquitySample(
        timestamp=_coerce_timestamp(sample.get("timestamp")),
        equity=_coerce_float(sample.get("equity")),
        cash=_coerce_float(sample.get("cash")),
        market_value=_coerce_float(sample.get("market_value")),
        realized_pnl=_coerce_float(sample.get("realized_pnl")),
        unrealized_pnl=_coerce_float(sample.get("unrealized_pnl")),
        total_pnl=_coerce_float(sample.get("total_pnl")),
        fees_paid=_coerce_float(sample.get("fees_paid")),
    )


def _serialise_positions(data: object) -> list[AccountPosition]:
    if not isinstance(data, Mapping):
        return []
    positions: list[AccountPosition] = []
    for symbol, details in data.items():
        symbol_name = str(symbol).strip()
        if not symbol_name:
            continue
        quantity = 0.0
        avg_price = 0.0
        if isinstance(details, Mapping):
            quantity = _coerce_float(details.get("quantity"))
            avg_price = _coerce_float(
                details.get("avg_price")
                or details.get("average_price")
                or details.get("price")
            )
        positions.append(
            AccountPosition(symbol=symbol_name, quantity=quantity, avg_price=avg_price)
        )
    return positions


def _coerce_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    if isinstance(value, str) and value:
        token = value.strip()
        if token.endswith("Z"):
            token = token[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(token).astimezone(timezone.utc)
        except ValueError:  # pragma: no cover - defensive parsing
            pass
    return datetime.now(timezone.utc)


def _coerce_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0

