"""Read-only order PnL projection from the same ledger as performance reports.

Broker tax-lot realized PnL remains diagnostic evidence, never the UI total.
No order/fill amounts are persisted or rewritten by this adapter.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from src.orders.performance_service import PerformanceScopeError, PerformanceService

LOGGER = logging.getLogger(__name__)


def project_order_pnl(
    snapshot: Mapping[str, Any], order_ids: set[str]
) -> dict[str, Any]:
    """Select this order's events, never a complete round shared by other orders."""
    events = [e for e in snapshot["events"] if str(e["orderId"]) in order_ids]
    policy = snapshot.get("reportingScope", {}).get("policy", "strict")
    result = {
        "pnl": None,
        "realized_pnl": None,
        "unrealized_pnl": None,
        "pnl_estimated": False,
        "pnl_source": "canonical_ledger",
        "pnl_quality": "UNAVAILABLE",
        "pnl_reporting_policy": policy,
        "pnl_ledger_revision": snapshot.get("ledgerRevision"),
        "pnl_calculation_version": snapshot.get("calculationVersion"),
    }
    if not events:
        return result
    # An account-wide issue must not hide unrelated, fully matched orders.
    # Keep errors on this execution and its opening execution authoritative,
    # including an invalid remainder when another portion matched successfully.
    dependencies = {str(e["id"]) for e in events} | {
        str(e["entryId"]) for e in events if e.get("entryId")
    }
    if any(
        issue.get("orderId") in (None, '', 'None')
        or not issue.get("fillId")
        or not issue.get("instrument")
        or str(issue.get("orderId")) in order_ids
        or str(issue.get("fillId")) in dependencies
        for issue in snapshot["quality"].get("issues", [])
    ):
        return result
    if any(e.get("net") is None for e in events):
        return result
    if len({e.get("currency") for e in events}) > 1:
        return result
    # Snapshot already applies the active reporting policy's fee allocation.
    # Strict books entry expense on entry; paper matched-only allocates entry
    # fees to each matched closing portion. Do not allocate them a second time.
    net = sum((e["net"] for e in events), Decimal(0))
    result.update(pnl=float(net), realized_pnl=float(net), pnl_quality="AVAILABLE")
    return result


async def enrich_order_payloads(
    repository: Any,
    records: Sequence[Any],
    payloads: Sequence[dict[str, Any]],
) -> None:
    """One ledger per explicit account/adapter scope, independent of page dates."""
    groups: dict[tuple[str, str], list[tuple[Any, dict[str, Any]]]] = defaultdict(list)
    for record, payload in zip(records, payloads, strict=True):
        payload["broker_reported_pnl"] = getattr(record, "pnl", payload.get("pnl"))
        payload["broker_reported_realized_pnl"] = getattr(
            record, "realized_pnl", payload.get("realized_pnl")
        )
        payload["broker_reported_unrealized_pnl"] = getattr(
            record, "unrealized_pnl", payload.get("unrealized_pnl")
        )
        payload["commission_source"] = "broker_reported"
        payload.update(
            pnl=None,
            realized_pnl=None,
            unrealized_pnl=None,
            pnl_estimated=False,
            pnl_source="canonical_ledger",
            pnl_quality="UNAVAILABLE",
        )
        adapter = str(record.adapter_id or "")
        account = str(record.account or "")
        if adapter:
            groups[adapter, account].append((record, payload))
    try:
        from .options_order_performance import enrich_option_orders
        await enrich_option_orders(repository, records, payloads)
    except Exception:
        LOGGER.exception('orders.option_pnl_projection_unavailable')
    option_payloads = {id(payload) for payload in payloads if payload.get('pnl_ledger_kind')=='OPTIONS'}
    groups = {key: [(record,payload) for record,payload in items if id(payload) not in option_payloads]
        for key,items in groups.items()}
    groups = {key: items for key,items in groups.items() if items}
    if not groups:
        return
    service = PerformanceService(repository)
    try:
        # One detached JOIN result is the source of relationships, account
        # proof and every replay. A cutoff alone cannot exclude late commits.
        source = await service.execution_snapshot(matched_reporting=True)
    except Exception:
        LOGGER.exception("orders.canonical_pnl_projection_unavailable")
        return
    for (adapter, account), items in groups.items():
        # Events inherit opener metadata; derive actual child relationships
        # from the same order/fill JOIN, never a separate earlier orders read.
        children = source.rows
        order_ids_by_record = {
            str(record.id): {str(record.id)} | {
                str(child["id"])
                for child in children
                if str(child.get("parent_order_id")) == str(record.id)
                and child.get("source") == "child_fill"
                and str(child.get("adapter_id") or "") == adapter
            }
            for record, _ in items
        }
        batches: dict[str, list[tuple[Any, dict[str, Any]]]] = defaultdict(list)
        evidence_ids = set().union(*order_ids_by_record.values())
        try:
            scopes = await service.order_account_scopes(
                adapter_id=adapter, order_ids=evidence_ids, _source=source,
            )
        except Exception:
            LOGGER.exception("orders.canonical_pnl_projection_unavailable")
            continue
        for record, payload in items:
            order_ids = order_ids_by_record[str(record.id)]
            verify_ids = order_ids & evidence_ids
            accounts = set().union(*(scopes.get(i, set()) for i in verify_ids))
            proven_accounts = accounts - {""}
            if account:
                proven_accounts.add(account)
            if len(proven_accounts) > 1:
                # A conflicting child must not become a partial parent total.
                # Preserve the error without hiding other orders on the page.
                try:
                    raise PerformanceScopeError("AMBIGUOUS_ACCOUNT_SCOPE")
                except PerformanceScopeError:
                    LOGGER.exception("orders.canonical_pnl_projection_unavailable")
                continue
            if "" in accounts or not proven_accounts:
                # One fill without account proof cannot borrow another fill's
                # account, nor may its real fees silently disappear from PnL.
                continue
            scope_account = next(iter(proven_accounts))
            # Blank children with no executions have nothing to project. Only
            # include them once ALL canonical executions prove the same scope.
            order_ids_by_record[str(record.id)] = order_ids - {
                i for i in verify_ids if scopes.get(i) != {scope_account}
            }
            batches[scope_account].append((record, payload))
        for scope_account, batch in batches.items():
            try:
                ledger = await service.ledger(
                    matched_reporting=True,
                    adapter_id=adapter,
                    account=scope_account,
                    _source=source,
                )
                snapshot = ledger.snapshot()
                projections = [
                    (payload, project_order_pnl(snapshot, order_ids_by_record[str(record.id)]))
                    for record, payload in batch
                ]
                recovered = {key[-1] for key in getattr(ledger, "recovered_manual_open_orders", ())
                             if key[:2] == (adapter, scope_account)}
                for payload, projection in projections:
                    payload.update(projection)
                    if str(payload.get("id")) in recovered:
                        payload.update(position_effect="OPEN", metrics_owner_id="MANUAL",
                                       strategy="MANUAL", strategy_name="Manual")
            except Exception:
                # Order visibility/status must survive an unavailable accounting
                # service. Never fall back to the incompatible broker tax-lot PnL.
                LOGGER.exception("orders.canonical_pnl_projection_unavailable")
