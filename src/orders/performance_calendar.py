"""Presentation adapter for the PnL calendar; accounting lives in the SDK."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Mapping

from fastapi import HTTPException

from ati_shared_sdk.common.accounting.performance import MARKET_TZ, Round, aggregate
from .performance_service import PerformanceScopeError, PerformanceService


def numeric(value):
    return float(value) if value is not None else None


async def calendar_snapshot(
    repository,
    *,
    start: date | None,
    end: date | None,
    month_anchor: date,
    symbol_filter: str | None = None,
    strategy_filter: str | None = None,
    matched_reporting: bool = False,
) -> dict[str, Any]:
    from datetime import datetime, timezone

    first = start or month_anchor.replace(day=1)
    if end is None:
        next_month = date(
            month_anchor.year + (month_anchor.month == 12), month_anchor.month % 12 + 1, 1
        )
        last = next_month - timedelta(days=1)
    else:
        last = end

    def boundary(day):
        return datetime.combine(day, datetime.min.time(), MARKET_TZ).astimezone(timezone.utc)

    try:
        ledger = await PerformanceService(repository).current_account_ledger(
            matched_reporting=matched_reporting,
        )
    except PerformanceScopeError as exc:
        code = str(exc)
        raise HTTPException(
            503 if code == "ACCOUNT_SCOPE_UNAVAILABLE" else 409,
            detail=exc.detail if "reason" in exc.detail else code,
        ) from None
    def reporting_owner(owner):
        return 'copilot' if str(owner).startswith('copilot-plan:') else owner
    owner_options = sorted({reporting_owner(e['owner']) for e in ledger.events})
    owners = None if strategy_filter in {None, "", "all"} else {
        e['owner'] for e in ledger.events if reporting_owner(e['owner']) == strategy_filter or e['owner'] == strategy_filter}
    # Base-symbol filters only affect presentation/query scope, never lot match.
    matching_symbols = None
    if symbol_filter:
        from .routes.orders import _matches_symbol_filter

        matching_symbols = {
            e["symbol"] for e in ledger.events if _matches_symbol_filter(symbol_filter, e["symbol"])
        }
        owners = owners if owners is not None else {e["owner"] for e in ledger.events}
    snap = ledger.snapshot(
        start=boundary(first), end=boundary(last + timedelta(days=1)), owners=owners,
        symbols=matching_symbols,
    )
    if snap["quality"]["status"] not in {"COMPLETE", "PARTIAL"} or snap["metrics"]["netRealizedPnl"] is None:
        return unavailable_calendar(
            snap,
            month_anchor=month_anchor,
            strategy_options=owner_options,
            base_symbols=sorted({e["symbol"] for e in ledger.events}),
        )
    return build_calendar(
        snap,
        month_anchor=month_anchor,
        strategy_options=owner_options,
        base_symbols=sorted({e["symbol"] for e in ledger.events}),
        rounds_by_id=ledger.rounds,
    )


def build_calendar(
    snap: dict[str, Any], *, month_anchor: date, strategy_options=None, base_symbols=None,
    rounds_by_id: Mapping[str, Round] | None = None,
) -> dict[str, Any]:
    events, rounds, m = snap["events"], snap["rounds"], snap["metrics"]
    # A time-filtered snapshot only includes rounds completed inside its window.
    # Use the full replay's metadata so earlier partial exits retain the same
    # identity, including when the final close is outside the selected period.
    round_dates = {r["id"]: (r["openedAt"], r["at"]) for r in rounds}
    if rounds_by_id is not None:
        round_dates.update({
            identifier: (cycle.opened_at, cycle.closed_at)
            for identifier, cycle in rounds_by_id.items()
        })

    def round_trip_fields(event):
        identifier = event.get("roundId") if event.get("entryId") else None
        opened_at, closed_at = round_dates.get(identifier, (None, None))
        return {
            # Canonical IDs contain account scope. Only expose an opaque,
            # deterministic identity; never infer one from symbol or entry ID.
            "RoundTripID": (
                "round-" + hashlib.sha256(identifier.encode("utf-8")).hexdigest()
                if identifier else None
            ),
            "RoundTripOpenDateTime": opened_at.isoformat() if opened_at else None,
            "RoundTripCloseDateTime": closed_at.isoformat() if closed_at else None,
            "RoundTripCompleted": bool(
                closed_at
                and closed_at.astimezone(MARKET_TZ).date()
                == event["at"].astimezone(MARKET_TZ).date()
            ),
        }

    trades = [
        {
            "TransactionID": e["id"],
            "EntryTransactionID": e["entryId"],
            **round_trip_fields(e),
            "Symbol": e["symbol"],
            "TradeDate": e["at"].astimezone(MARKET_TZ).date().isoformat(),
            "DateTime": e["at"].isoformat(),
            "Quantity": float(e["qty"]),
            "FifoPnlRealized": numeric(e["net"]),
            "Commission": numeric(e["fee"]),
            "GrossPnlRealized": numeric(e["gross"]),
            "Buy/Sell": "Buy" if e["side"] in {"BUY", "BOT"} else "Sell",
            "PositionSide": "Long" if e["openingSide"] in {"BUY", "BOT"} else "Short",
            "OpenDateTime": e["openedAt"].isoformat() if e["openedAt"] else None,
            "TradeAmount": float(e["price"] * e["qty"] * e["multiplier"]),
            "NetRoi": None,
            "Instrument": e["secType"],
            "Strategy": e["owner"],
            "StrategyName": e["name"],
            "AttributedStrategyIds": [e["owner"]],
            "AttributedStrategyNames": [e["name"]],
            "PnlAllocation": "entry_price",
            "PositionEffect": "close" if e["entryId"] else "open",
        }
        for e in events
    ]
    def matched_segment_count(items):
        # Detail rows are lot allocations; completed position rounds are a
        # separate metric and must not be replaced by execution/row counts.
        return sum(e["entryId"] is not None for e in items)

    day_items = []
    cumulative = peak = Decimal(0)
    max_drawdown = Decimal(0)
    for point in snap["byDay"]:
        day_trades = [t for t in trades if t["TradeDate"] == point["date"]]
        groups = []
        for symbol in sorted({t["Symbol"] for t in day_trades}):
            items = [
                e
                for e in events
                if e["symbol"] == symbol
                and e["at"].astimezone(MARKET_TZ).date().isoformat() == point["date"]
            ]
            cycles = [
                r
                for r in rounds
                if r["symbol"] == symbol
                and r["at"].astimezone(MARKET_TZ).date().isoformat() == point["date"]
            ]
            totals = aggregate(items, cycles)
            group_trades = [t for t in day_trades if t["Symbol"] == symbol]
            sides = {t["PositionSide"] for t in group_trades}
            groups.append(
                {
                    "key": point["date"] + "__" + symbol,
                    "date": point["date"],
                    "symbol": symbol,
                    "instrument": group_trades[0]["Instrument"],
                    "side": next(iter(sides)) if len(sides) == 1 else "Mixed",
                    "tradeTimes": totals["tradeCount"],
                    "matchedSegmentCount": matched_segment_count(items),
                    "netPnl": numeric(totals["netRealizedPnl"]),
                    "winCount": totals["winCount"],
                    "absPnl": float(sum(abs(e["net"]) for e in items)),
                    "roi": None,
                    "netRoi": None,
                    "openDateTime": group_trades[0]["OpenDateTime"],
                    "trades": group_trades,
                }
            )
        cumulative += Decimal(point["netRealizedPnl"])
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
        day_items.append(
            {
                "date": point["date"],
                "netPnl": numeric(point["netRealizedPnl"]),
                "tradeCount": point["tradeCount"],
                "matchedSegmentCount": sum(t["EntryTransactionID"] is not None for t in day_trades),
                "symbolCount": len(groups),
                "winRate": point["winRate"],
                "roi": None,
                "trades": day_trades,
                "groups": groups,
                "cumulativePnl": float(cumulative),
                "drawdown": float(peak - cumulative),
            }
        )
    net_rounds = [r["net"] for r in rounds if r["net"] is not None]
    positives = [v for v in net_rounds if v > 0]
    negatives = [-v for v in net_rounds if v < 0]
    durations = [(r["at"] - r["openedAt"]).total_seconds() / 60 for r in rounds]
    stats = {
        "netPnl": numeric(m["netRealizedPnl"]),
        "totalTrades": m["tradeCount"],
        "matchedSegmentCount": matched_segment_count(events),
        "winRate": m["winRate"],
        "avgTradePnl": float(sum(net_rounds) / len(net_rounds)) if net_rounds else None,
        "profitFactor": m["profitFactor"],
        "avgWinLossRatio": float(
            (sum(positives) / len(positives)) / (sum(negatives) / len(negatives))
        )
        if positives and negatives
        else None,
        "maxDrawdown": float(max_drawdown),
        "avgDurationMinutes": sum(durations) / len(durations) if durations else None,
        "avgDailyPnl": numeric(m["netRealizedPnl"]) / len(day_items) if day_items else None,
        "profitDayRate": sum(d["netPnl"] > 0 for d in day_items) / len(day_items)
        if day_items
        else None,
        **{k: m[k] for k in ("winCount", "lossCount", "flatCount")},
        "dayWinCount": sum(d["netPnl"] > 0 for d in day_items),
        "dayLossCount": sum(d["netPnl"] < 0 for d in day_items),
        "dayFlatCount": sum(d["netPnl"] == 0 for d in day_items),
    }

    def cycle_series(labels, classify):
        bins = [[r["net"] for r in rounds if classify(r) == label] for label in labels]
        return {
            "labels": labels,
            "net": [float(sum(values)) for values in bins],
            "winRate": [
                sum(v > 0 for v in values) / len(values) if values else 0 for values in bins
            ],
        }

    def duration_bucket(r):
        minutes = (r["at"] - r["openedAt"]).total_seconds() / 60
        return (
            "0-15m"
            if minutes < 15
            else "15-30m"
            if minutes < 30
            else "30-60m"
            if minutes < 60
            else "1-2h"
            if minutes < 120
            else "2-4h"
            if minutes < 240
            else "4h+"
        )

    symbol_rows = []
    for symbol in sorted({e["symbol"] for e in events}):
        items = [e for e in events if e["symbol"] == symbol]
        cycles = [r for r in rounds if r["symbol"] == symbol]
        totals = aggregate(items, cycles)
        symbol_rows.append(
            {
                "symbol": symbol,
                "net": numeric(totals["netRealizedPnl"]),
                "profit": float(sum((r["net"] for r in cycles if r["net"] > 0), Decimal(0))),
                "loss": float(sum((r["net"] for r in cycles if r["net"] < 0), Decimal(0))),
                "trades": totals["tradeCount"],
            }
        )
    weekly = defaultdict(list)
    for point in day_items:
        d = date.fromisoformat(point["date"])
        weekly[(d - timedelta(days=d.weekday())).isoformat()].append(point)
    weekly_stats = {
        "labels": [],
        "net": [],
        "tradeCount": [],
        "winRate": [],
        "profitAmount": [],
        "lossAmount": [],
        "avgWinLossRatio": [],
    }
    weekly_metrics = []
    for week, points in sorted(weekly.items()):
        cycles = [
            r
            for r in rounds
            if week
            <= r["at"].astimezone(MARKET_TZ).date().isoformat()
            < (date.fromisoformat(week) + timedelta(days=7)).isoformat()
        ]
        weekly_stats["labels"].append(week[5:])
        weekly_stats["net"].append(sum(p["netPnl"] for p in points))
        weekly_stats["tradeCount"].append(len(cycles))
        weekly_stats["winRate"].append(
            sum(r["net"] > 0 for r in cycles) / len(cycles) if cycles else 0
        )
        weekly_stats["profitAmount"].append(
            float(sum((r["net"] for r in cycles if r["net"] > 0), Decimal(0)))
        )
        weekly_stats["lossAmount"].append(
            float(-sum((r["net"] for r in cycles if r["net"] < 0), Decimal(0)))
        )
        weekly_stats["avgWinLossRatio"].append(None)
        week_events = [
            e
            for e in events
            if week
            <= e["at"].astimezone(MARKET_TZ).date().isoformat()
            < (date.fromisoformat(week) + timedelta(days=7)).isoformat()
        ]
        totals = aggregate(week_events, cycles)
        weekly_metrics.append(
            {
                "weekStart": week,
                "tradeCount": totals["tradeCount"],
                "netPnl": numeric(totals["netRealizedPnl"]),
                "winRate": totals["winRate"],
                "maxWin": float(max([Decimal(0), *(r["net"] for r in cycles)])),
                "maxLoss": float(min([Decimal(0), *(r["net"] for r in cycles)])),
                "followsDailyLimit": all(
                    sum(
                        r["at"].astimezone(MARKET_TZ).date().isoformat() == p["date"]
                        for r in cycles
                    )
                    <= 3
                    for p in points
                ),
            }
        )
    month_points = [d for d in day_items if d["date"].startswith(month_anchor.strftime("%Y-%m"))]
    month_rounds = [
        r
        for r in rounds
        if r["at"].astimezone(MARKET_TZ).strftime("%Y-%m") == month_anchor.strftime("%Y-%m")
    ]
    charts = {
        "dailyNet": {
            "labels": [d["date"][5:] for d in day_items],
            "data": [d["netPnl"] for d in day_items],
        },
        "dailyCumulative": {
            "labels": [d["date"][5:] for d in day_items],
            "data": [d["cumulativePnl"] for d in day_items],
        },
        "drawdown": {
            "labels": [d["date"][5:] for d in day_items],
            "data": [d["drawdown"] for d in day_items],
        },
        "durationPerformance": cycle_series(
            ["0-15m", "15-30m", "30-60m", "1-2h", "2-4h", "4h+"], duration_bucket
        ),
        "timePerformance": cycle_series(
            [f"{h:02d}:00" for h in range(24)],
            lambda r: r["at"].astimezone(MARKET_TZ).strftime("%H:00"),
        ),
        "symbolPerformance": {
            "labels": [r["symbol"] for r in symbol_rows],
            "data": [r["net"] for r in symbol_rows],
        },
        "topProfitableSymbols": sorted(
            [r for r in symbol_rows if r["profit"] > 0], key=lambda r: -r["profit"]
        )[:5],
        "mostLossSymbols": sorted(
            [r for r in symbol_rows if r["loss"] < 0], key=lambda r: r["loss"]
        )[:5],
        "weeklyStats": weekly_stats,
    }
    return {
        "quality": snap["quality"],
        **({"reportingScope": snap["reportingScope"]} if "reportingScope" in snap else {}),
        "trades": trades,
        "month_anchor": month_anchor.isoformat(),
        "strategy_options": strategy_options or [],
        "strategy_labels": {e["owner"]: e["name"] for e in events},
        "base_symbol_options": base_symbols or [],
        "trade_dates": [d["date"] for d in day_items],
        "days": day_items,
        "month_summary": {
            "netPnl": sum(d["netPnl"] for d in month_points),
            "tradeCount": len(month_rounds),
            "matchedSegmentCount": matched_segment_count([
                e for e in events
                if e["at"].astimezone(MARKET_TZ).strftime("%Y-%m") == month_anchor.strftime("%Y-%m")
            ]),
            "symbolCount": len(
                {
                    t["Symbol"]
                    for t in trades
                    if t["TradeDate"].startswith(month_anchor.strftime("%Y-%m"))
                }
            ),
            "winRate": sum(r["net"] > 0 for r in month_rounds) / len(month_rounds)
            if month_rounds
            else None,
            "roi": None,
        },
        "stats": stats,
        "charts": charts,
        "weeklyMetrics": weekly_metrics,
        "ledgerRevision": snap["ledgerRevision"],
        "calculationVersion": snap["calculationVersion"],
    }


def unavailable_calendar(
    snap: dict[str, Any], *, month_anchor: date, strategy_options=None, base_symbols=None
) -> dict[str, Any]:
    """Return the read-model outcome without manufacturing a complete PnL.

    A missing lot/link is a data-quality outcome, not a transport failure.
    Do not render valid-looking partial totals or synthesize opening inventory.
    Keep scope selectors and actionable evidence available so the caller can
    narrow the query or reconcile the original execution records.
    """
    # Only expose non-secret attribution evidence, never account IDs or raw
    # broker payloads. This is diagnostic readback, not a lot/link repair.
    by_fill = {e["id"]: e for e in snap["events"]}
    issues = []
    for issue in snap["quality"]["issues"]:
        event = by_fill.get(issue.get("fillId"), {})
        issues.append({
            **issue,
            "symbol": event.get("symbol"),
            "entryOrderIds": sorted({
                str(link.get("order_id") or link.get("orderId"))
                for link in event.get("links", [])
                if link.get("order_id") or link.get("orderId")
            }),
        })
    if not issues and snap["quality"]["status"] != "EMPTY":
        issues.append({"code": "CURRENCY_CONVERSION_REQUIRED"})
    return {
        "quality": {
            **snap["quality"],
            "status": "EMPTY" if snap["quality"]["status"] == "EMPTY" else "INCOMPLETE",
            "metricStatus": "UNAVAILABLE",
            "issues": issues,
        },
        **({"reportingScope": snap["reportingScope"]} if "reportingScope" in snap else {}),
        "trades": [],
        "month_anchor": month_anchor.isoformat(),
        "strategy_options": strategy_options or [],
        "strategy_labels": {e["owner"]: e["name"] for e in snap["events"]},
        "base_symbol_options": base_symbols or [],
        "trade_dates": [],
        "days": [],
        "month_summary": {
            key: None for key in ("netPnl", "tradeCount", "matchedSegmentCount", "symbolCount", "winRate", "roi")
        },
        "stats": {
            key: None for key in (
                "netPnl", "totalTrades", "matchedSegmentCount", "winRate", "avgTradePnl", "profitFactor",
                "avgWinLossRatio", "maxDrawdown", "avgDurationMinutes", "avgDailyPnl",
                "profitDayRate", "winCount", "lossCount", "flatCount",
                "dayWinCount", "dayLossCount", "dayFlatCount",
            )
        },
        "charts": {
            "dailyNet": {"labels": [], "data": []},
            "dailyCumulative": {"labels": [], "data": []},
            "drawdown": {"labels": [], "data": []},
            "durationPerformance": {"labels": [], "net": [], "winRate": []},
            "timePerformance": {"labels": [], "net": [], "winRate": []},
            "symbolPerformance": {"labels": [], "data": []},
            "topProfitableSymbols": [],
            "mostLossSymbols": [],
            "weeklyStats": {
                key: [] for key in (
                    "labels", "net", "tradeCount", "winRate", "profitAmount",
                    "lossAmount", "avgWinLossRatio",
                )
            },
        },
        "weeklyMetrics": [],
        "ledgerRevision": snap["ledgerRevision"],
        "calculationVersion": snap["calculationVersion"],
    }
