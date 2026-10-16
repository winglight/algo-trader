"""One performance read model for cards, SPEC details, calendar and reports."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from ati_shared_sdk.common.accounting.performance import (
    PerformanceLedger,
    VERSION,
    decoded,
    timestamp,
    execution_evidence,
)


MANIFEST_TIMEOUT_SECONDS = 2.0


class PerformanceScopeError(ValueError):
    pass


class PerformanceService:
    def __init__(self, repository: Any) -> None:
        self.repository = repository

    async def ledger(
        self,
        *,
        as_of: datetime | None = None,
        matched_reporting: bool = False,
        adapter_id: str | None = None,
        account: str | None = None,
    ) -> PerformanceLedger:
        # New fills are tagged at capture. Query only that accounting cohort;
        # no old-order synthesis, historical repair, or migration is performed.
        provider = getattr(self.repository, "performance_adapter_provider", None)
        if adapter_id is None and provider is not None:
            try:
                adapter_id = await asyncio.wait_for(provider(), timeout=MANIFEST_TIMEOUT_SECONDS)
            except Exception as exc:
                raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE") from exc
        manifest_before = await self._reporting_manifest() if matched_reporting else None
        cutoff = as_of or datetime.now(timezone.utc)
        sql = (
            "SELECT o.*, f.adapter_execution_id, f.fill_time, "
            "COALESCE(f.adapter_id, o.adapter_id) AS fill_adapter_id, f.quantity AS execution_quantity, "
            "f.price AS execution_price, f.commission AS execution_commission, "
            "f.realized_pnl AS execution_reported_pnl, f.currency AS execution_currency, "
            "f.commission_currency AS execution_fee_currency, f.pnl_currency AS execution_pnl_currency, "
            "f.price_multiplier AS execution_multiplier, f.adapter_metadata AS fill_metadata "
            "FROM order_fills f LEFT JOIN orders o ON o.id = f.order_id "
            "WHERE f.fill_time <= ? AND JSON_UNQUOTE(JSON_EXTRACT(f.adapter_metadata, "
            "'$.extensions.accounting.performanceVersion')) = ?"
        )
        rows = await self.repository.fetch_all(sql, (cutoff, VERSION))
        rows = [
            r
            for r in rows
            if (decoded(r.get("fill_metadata"), {}).get("extensions") or {})
            .get("accounting", {})
            .get("performanceVersion")
            == VERSION
        ]
        rows = [
            {
                **r,
                "account": r.get("account")
                or execution_evidence(r.get("fill_metadata")).get("account"),
            }
            for r in rows
        ]
        scopes = {
            (str(r.get("fill_adapter_id") or ""), str(r.get("account") or ""))
            for r in rows
            if r.get("account")
        }
        if adapter_id:
            scopes = {s for s in scopes if s[0] == adapter_id}
        if account:
            scopes = {s for s in scopes if s[1] == account}
        if len(scopes) > 1:
            raise PerformanceScopeError("AMBIGUOUS_ACCOUNT_SCOPE")
        scope = next(iter(scopes), (adapter_id or "", account or ""))
        facts = []
        for row in rows:
            if (
                row.get("account")
                and (str(row.get("fill_adapter_id") or ""), str(row.get("account"))) != scope
            ):
                continue
            if adapter_id and str(row.get("fill_adapter_id") or "") != adapter_id:
                continue
            facts.append(
                {
                    **row,
                    "order_id": row.get("id"),
                    "fill_time": row.get("fill_time")
                    or row.get("executed_at")
                    or row.get("created_at"),
                    "adapter_id": row.get("fill_adapter_id"),
                    "order_filled_quantity": row.get("filled_quantity"),
                    "quantity": row.get("execution_quantity"),
                    "price": row.get("execution_price"),
                    "commission": row.get("execution_commission"),
                    "realized_pnl": row.get("execution_reported_pnl"),
                    "currency": row.get("execution_currency") or row.get("currency"),
                    "commission_currency": row.get("execution_fee_currency"),
                    "pnl_currency": row.get("execution_pnl_currency"),
                    "price_multiplier": row.get("execution_multiplier"),
                    "adapter_metadata": row.get("fill_metadata"),
                }
            )
        ledger = PerformanceLedger(facts)
        ledger.account_scope = {"adapterId": scope[0], "accountId": scope[1]}
        manifest_after = await self._reporting_manifest() if matched_reporting else None
        # Read fresh on both sides of the source query. A profile switch, missing
        # manifest, or mixed adapter scope must never relax strict accounting.
        if (
            manifest_before is not None
            and manifest_before == manifest_after
            and manifest_before["environment"] == "PAPER"
            and scope[0]
            and manifest_before["profile_id"] == scope[0]
            and manifest_before["adapter_id"] == scope[0]
            and all(str(f.get("adapter_id") or "") == scope[0] for f in facts)
        ):
            ledger.reporting_policy = "paper_matched_only"
        return ledger

    async def _reporting_manifest(self) -> dict[str, str] | None:
        provider = getattr(self.repository, "performance_manifest_provider", None)
        if provider is None:
            return None
        try:
            manifest = await asyncio.wait_for(provider(), timeout=MANIFEST_TIMEOUT_SECONDS)
            adapter = str(manifest.get("adapter_id") or "").strip()
            profile = str(manifest.get("profile_id") or adapter).strip()
            environment = str(manifest.get("environment") or "").strip().upper()
            if not adapter or not profile or environment not in {"PAPER", "LIVE", "SIMULATED"}:
                return None
            return {"adapter_id": adapter, "profile_id": profile, "environment": environment}
        except Exception:
            # A report can still be served strictly while broker metadata is down.
            return None

    async def query(
        self,
        *,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        owners: set[str] | None = None,
        package_id: int | None = None,
        version_id: int | None = None,
        symbol: str | None = None,
        adapter_id: str | None = None,
        account: str | None = None,
    ) -> dict[str, Any]:
        as_of = datetime.now(timezone.utc)
        ledger = await self.ledger(as_of=as_of, adapter_id=adapter_id, account=account)
        result = ledger.snapshot(
            start=timestamp(start),
            end=timestamp(end),
            owners=owners,
            package_id=package_id,
            version_id=version_id,
            symbol=symbol,
        )
        result["scope"] = {
            **ledger.account_scope,
            "fromInclusive": timestamp(start).isoformat() if start else None,
            "toExclusive": timestamp(end).isoformat() if end else None,
            "asOf": as_of.isoformat(),
        }
        return result


def public_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {key: val for key, val in snapshot.items() if key not in {"events", "rounds"}}


def active_adapter_provider(redis_manager):
    async def read():
        if redis_manager is None:
            return None
        from ati_shared_sdk.common.broker_switch import BrokerSwitchStore

        return await BrokerSwitchStore(redis_manager).read_selection()

    return read


def active_manifest_provider(client_factory):
    """Read metadata only; never start/connect a broker or retain stale metadata."""
    async def read():
        if client_factory is None:
            return None
        client = client_factory()
        try:
            return await client.get_manifest()
        finally:
            await client.close()

    return read
