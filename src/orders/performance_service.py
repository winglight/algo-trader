"""One performance read model for cards, SPEC details, calendar and reports."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from src.orders.account_identity import account_from_summary
from ati_shared_sdk.common.pricing_defaults import resolve_index_future_point_value
from ati_shared_sdk.common.accounting.performance import (
    PerformanceLedger,
    VERSION,
    decoded,
    timestamp,
    execution_evidence,
)


MANIFEST_TIMEOUT_SECONDS = 2.0


def _execution_contract_multiplier(row: Mapping[str, Any]) -> Any:
    """Translate stored display price scales into currency per contract point."""
    evidence = execution_evidence(row.get("fill_metadata"))
    if evidence.get("contractMultiplier") not in (None, ""):
        return evidence["contractMultiplier"]
    metadata = decoded(row.get("fill_metadata"), {})
    accounting = (metadata.get("extensions") or {}).get("accounting") or {}
    policy = accounting.get("realizedPnl") or {}
    if isinstance(policy, Mapping) and policy.get("priceMultiplier") not in (None, ""):
        return policy["priceMultiplier"]
    sec_type = str(row.get("sec_type") or row.get("asset_class") or "").upper()
    if sec_type in {"FUT", "FUTURE"}:
        point_value = resolve_index_future_point_value(row.get("symbol"))
        if point_value is not None:
            return point_value
    # The legacy price_multiplier column is used to normalize avg fill price.
    # Preserve existing non-futures behavior; it is not a futures point value.
    return row.get("execution_multiplier")


class PerformanceScopeError(ValueError):
    def __init__(self, code: str, reason: str | None = None):
        from src.account_scope_diagnostics import account_scope_detail
        super().__init__(code)
        self.detail = account_scope_detail(code, reason)


@dataclass(frozen=True)
class CurrentPerformanceAccountScope:
    adapter_id: str
    profile_id: str
    broker_account_id: str
    account: str = field(repr=False)
    profile_revision: int = 0
    broker_environment: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class PerformanceExecutionSnapshot:
    """One detached SELECT result shared by scope proof and ledger replay."""

    as_of: datetime
    rows: tuple[Mapping[str, Any], ...] = field(repr=False)
    manifest_before: dict[str, str] | None = field(default=None, repr=False)
    manifest_after: dict[str, str] | None = field(default=None, repr=False)


class PerformanceService:
    def __init__(self, repository: Any) -> None:
        self.repository = repository

    async def current_account_scope(self) -> CurrentPerformanceAccountScope | None:
        provider = getattr(self.repository, "performance_account_scope_provider", None)
        if provider is None:
            return None
        try:
            scope = await asyncio.wait_for(provider(), timeout=MANIFEST_TIMEOUT_SECONDS)
            if not isinstance(scope, CurrentPerformanceAccountScope):
                raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE")
            return scope
        except PerformanceScopeError:
            raise
        except TimeoutError:
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROVIDER_TIMEOUT") from None
        except Exception:
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE") from None

    async def current_account_ledger(
        self, *, as_of: datetime | None = None, matched_reporting: bool = False,
        presentation_scope: list[CurrentPerformanceAccountScope] | None = None,
    ) -> PerformanceLedger:
        """Pin current card totals to a selected account."""
        before = await self.current_account_scope()
        if before is None:
            # Standalone repositories retain the strict, single-account contract.
            return await self.ledger(as_of=as_of, matched_reporting=matched_reporting)
        cache = getattr(self.repository, "daily_metrics_cache", None)
        if cache is not None and as_of is None:
            ledger = await cache.read_ledger(before, matched_reporting=matched_reporting)
        else:
            ledger = await self.ledger(
                as_of=as_of, matched_reporting=matched_reporting,
                adapter_id=before.adapter_id, account=before.account,
            )
        after = await self.current_account_scope()
        if before != after:
            raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED", "LEDGER_SCOPE_CHANGED")
        if (presentation_scope is not None and before.broker_environment in {"PAPER", "LIVE"}
                and before.broker_environment == after.broker_environment):
            presentation_scope.append(before)
        return ledger

    async def execution_snapshot(
        self, *, as_of: datetime | None = None, matched_reporting: bool = False,
    ) -> PerformanceExecutionSnapshot:
        """Capture all canonical fills once, including late commits with old fill times."""
        manifest_before = await self._reporting_manifest() if matched_reporting else None
        cutoff = as_of or datetime.now(timezone.utc)
        sql = (
            "SELECT o.*, f.order_id AS fill_order_id, f.adapter_execution_id, f.fill_time, "
            "COALESCE(f.adapter_id, o.adapter_id) AS fill_adapter_id, f.quantity AS execution_quantity, "
            "f.price AS execution_price, f.commission AS execution_commission, "
            "f.realized_pnl AS execution_reported_pnl, f.currency AS execution_currency, "
            "f.commission_currency AS execution_fee_currency, f.pnl_currency AS execution_pnl_currency, "
            "f.price_multiplier AS execution_multiplier, f.adapter_metadata AS fill_metadata "
            "FROM order_fills f LEFT JOIN orders o ON o.id = f.order_id "
            "WHERE f.fill_time <= ? AND JSON_UNQUOTE(JSON_EXTRACT(f.adapter_metadata, "
            "'$.extensions.accounting.performanceVersion')) = ?"
        )
        rows = deepcopy(await self.repository.fetch_all(sql, (cutoff, VERSION)))
        rows = [
            r
            for r in rows
            if (decoded(r.get("fill_metadata"), {}).get("extensions") or {})
            .get("accounting", {})
            .get("performanceVersion")
            == VERSION
        ]
        manifest_after = await self._reporting_manifest() if matched_reporting else None
        return PerformanceExecutionSnapshot(cutoff, tuple(rows), manifest_before, manifest_after)

    async def ledger(
        self,
        *,
        as_of: datetime | None = None,
        matched_reporting: bool = False,
        adapter_id: str | None = None,
        account: str | None = None,
        _source: PerformanceExecutionSnapshot | None = None,
    ) -> PerformanceLedger:
        # New fills are tagged at capture. Query only that accounting cohort;
        # no old-order synthesis, historical repair, or migration is performed.
        provider = getattr(self.repository, "performance_adapter_provider", None)
        if adapter_id is None and provider is not None:
            try:
                adapter_id = await asyncio.wait_for(provider(), timeout=MANIFEST_TIMEOUT_SECONDS)
            except Exception as exc:
                raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE") from exc
        source = _source or await self.execution_snapshot(
            as_of=as_of, matched_reporting=matched_reporting,
        )
        manifest_before = source.manifest_before
        rows = source.rows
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
            native_fill = (decoded(row.get("fill_metadata"), {}).get("native") or {}
                           if row.get("asset_class") in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"} else {})
            facts.append(
                {
                    **row,
                    "order_id": row.get("id"),
                    "fill_time": row.get("fill_time")
                    or row.get("executed_at")
                    or row.get("created_at"),
                    "adapter_id": row.get("fill_adapter_id"),
                    "order_filled_quantity": row.get("filled_quantity"),
                    "quantity": native_fill.get("fillQuantityDecimal") or row.get("execution_quantity"),
                    "price": native_fill.get("fillPriceDecimal") or row.get("execution_price"),
                    "commission": row.get("execution_commission"),
                    "realized_pnl": row.get("execution_reported_pnl"),
                    "currency": row.get("execution_currency") or row.get("currency"),
                    "commission_currency": row.get("execution_fee_currency"),
                    "pnl_currency": row.get("execution_pnl_currency"),
                    "price_multiplier": _execution_contract_multiplier(row),
                    "adapter_metadata": row.get("fill_metadata"),
                }
            )
        ledger = PerformanceLedger(facts)
        ledger.account_scope = {"adapterId": scope[0], "accountId": scope[1]}
        manifest_after = source.manifest_after
        # Read fresh on both sides of the source query. A profile switch, missing
        # manifest, or mixed adapter scope must never relax strict accounting.
        if (
            matched_reporting
            and manifest_before is not None
            and manifest_before == manifest_after
            and manifest_before["environment"] == "PAPER"
            and scope[0]
            and manifest_before["profile_id"] == scope[0]
            and manifest_before["adapter_id"] == scope[0]
            and all(str(f.get("adapter_id") or "") == scope[0] for f in facts)
        ):
            ledger.reporting_policy = "paper_matched_only"
        return ledger

    async def order_account_scopes(
        self, *, adapter_id: str, order_ids: set[str],
        _source: PerformanceExecutionSnapshot | None = None,
    ) -> dict[str, set[str]]:
        """Resolve missing order accounts from their own canonical executions.

        This does not filter ledger replay: opening lots and fees can belong to
        other orders. No current/default account or unrelated history is used.
        An empty account marks an execution lacking proof, distinct from an
        order with no executions. Keep it even if another fill has an account.
        """
        if not order_ids:
            return {}
        if _source is not None:
            rows = _source.rows
        else:
            ids = tuple(sorted(order_ids))
            placeholders = ",".join("?" for _ in ids)
            rows = await self.repository.fetch_all(
                "SELECT f.order_id, o.account, "
                "COALESCE(f.adapter_id, o.adapter_id) AS fill_adapter_id, "
                "f.adapter_metadata AS fill_metadata "
                "FROM order_fills f LEFT JOIN orders o ON o.id = f.order_id "
                f"WHERE f.order_id IN ({placeholders}) AND f.fill_time <= ? "
                "AND JSON_UNQUOTE(JSON_EXTRACT(f.adapter_metadata, "
                "'$.extensions.accounting.performanceVersion')) = ?",
                (*ids, datetime.now(timezone.utc), VERSION),
            )
        scopes: dict[str, set[str]] = {}
        for row in rows:
            order_id = str(row.get("fill_order_id", row.get("order_id", row.get("id"))))
            if order_id not in order_ids or str(row.get("fill_adapter_id") or "") != adapter_id:
                continue
            metadata = decoded(row.get("fill_metadata"), {})
            if (metadata.get("extensions") or {}).get("accounting", {}).get("performanceVersion") != VERSION:
                continue
            stored_account = row.get("account")
            proven_account = execution_evidence(row.get("fill_metadata")).get("account")
            accounts = {str(a) for a in (stored_account, proven_account) if a}
            scopes.setdefault(order_id, set()).update(accounts or {""})
        return scopes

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
        if (adapter_id is None and account is None
                and getattr(self.repository, "daily_metrics_cache", None) is not None):
            ledger = await self.current_account_ledger()
        else:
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


def active_account_scope_provider(client_factory):
    """Read the Broker Runner's proven current binding without connecting or trading."""
    async def read():
        if client_factory is None:
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE")
        client = client_factory()
        try:
            rows = await client.get_account_summary(None)
        finally:
            await client.close()

        def value(row, key):
            raw = row.get(key) if isinstance(row, Mapping) else getattr(row, key, None)
            return str(raw or "").strip()

        def single(values):
            unique = set(values)
            if len(unique) != 1 or "" in unique:
                raise ValueError("account identity unavailable or inconsistent")
            return next(iter(unique))

        try:
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                raise ValueError("account identity unavailable or inconsistent")
            account = single(value(row, "account") for row in rows)
            identity = {
                tag: single(value(row, "value") for row in rows if value(row, "tag") == tag)
                for tag in ("BrokerAdapterId", "BrokerProfileId", "BrokerAccountId")
            }
            adapter = identity["BrokerAdapterId"].lower()
            account = account_from_summary(
                rows,
                adapter_id=adapter,
                broker_account_id=identity["BrokerAccountId"],
                account_fingerprint=hashlib.sha256(account.encode("utf-8")).hexdigest(),
            )
        except (TypeError, ValueError):
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE") from None
        return CurrentPerformanceAccountScope(
            adapter_id=adapter,
            profile_id=identity["BrokerProfileId"],
            broker_account_id=identity["BrokerAccountId"],
            account=account,
        )

    return read


def persisted_account_scope_provider(client_factory, *, internal_token: str = ""):
    """Use the Runner's persisted binding, never a live balance request."""
    async def read():
        if client_factory is None or not internal_token:
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROVIDER_UNAVAILABLE")
        client = client_factory()
        try:
            try:
                payload = await client.get_performance_account_scope(internal_token=internal_token)
            except Exception as exc:
                code = getattr(exc, "code", "")
                details = getattr(exc, "details", None)
                payload = details.get("payload") if isinstance(details, Mapping) else None
                detail = payload.get("detail", payload) if isinstance(payload, Mapping) else None
                reason = detail.get("reason") if isinstance(detail, Mapping) else None
                if code == "ACCOUNT_SCOPE_CHANGED":
                    raise PerformanceScopeError(code, reason) from None
                if code == "BROKER_ADMIN_AUTHENTICATION_REQUIRED":
                    reason = "UPSTREAM_AUTHENTICATION_REQUIRED"
                elif not isinstance(detail, Mapping) or detail.get("code") != "ACCOUNT_SCOPE_UNAVAILABLE":
                    reason = "UPSTREAM_UNAVAILABLE"
                raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", reason) from None
        finally:
            await client.close()
        if not isinstance(payload, Mapping) or payload.get("schemaVersion") != "performance-account-scope.v1":
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "SCOPE_RESPONSE_INVALID")
        values = [payload.get(key) for key in ("adapterId", "profileId", "brokerAccountId", "account")]
        revision = payload.get("profileRevision")
        if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "SCOPE_FIELDS_INVALID")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "SCOPE_REVISION_INVALID")
        environment = payload.get("brokerEnvironment")
        return CurrentPerformanceAccountScope(*values, profile_revision=revision,
            broker_environment=environment if environment in ("PAPER", "LIVE") else None)

    return read
