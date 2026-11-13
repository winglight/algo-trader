"""Compare complete historical days without imputing missing financial facts."""
from decimal import Decimal
import json

COMPLETE = {"COMPLETE", "COMPLETE_NO_SELECTION", "COMPLETE_NO_TRADES"}


def day_metrics(days, initial_cash=None):
    valid = [d for d in days if d["state"] in COMPLETE and d.get("net_pnl") is not None
             and (not d.get("scan_coverage") or d["scan_coverage"].get("complete") is True)]
    values = [Decimal(str(d["net_pnl"])) for d in valid]
    equity = peak = drawdown = Decimal(0)
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    def total(field):
        return str(sum((Decimal(str(d[field])) for d in valid), Decimal(0))) if valid and all(d.get(field) is not None for d in valid) else None
    metrics = [json.loads(d['portfolio_metrics_json']) if isinstance(d.get('portfolio_metrics_json'), str)
               else d.get('portfolio_metrics_json') for d in valid]
    known = bool(valid) and all(isinstance(item, dict) for item in metrics)
    trade_count = sum(d.get('trade_count') or 0 for d in valid)
    profit = sum((Decimal(item['grossProfit']) for item in metrics), Decimal(0)) if known else None
    loss = sum((Decimal(item['grossLoss']) for item in metrics), Decimal(0)) if known else None
    initial = Decimal(str(initial_cash)) if initial_cash is not None else None
    curve, running, peak_equity, equity_drawdown = [], Decimal(0), Decimal(0), Decimal(0)
    if known:
        for day, item in zip(valid, metrics):
            opening = Decimal(str(item['initialCash']))
            for point in item['equityPoints']:
                normalized = running+Decimal(str(point['equity']))-opening
                peak_equity = max(peak_equity, normalized)
                equity_drawdown = max(equity_drawdown, peak_equity-normalized)
                curve.append({'at': point['at'], 'equity': str(normalized+(initial or 0))})
            running += Decimal(str(day['net_pnl']))
    return {"completeDays": len(valid), "netRealizedPnl": str(sum(values, Decimal(0))) if valid else None,
            'grossRealizedPnl': total('gross_pnl'), 'fees': total('fees'),
            'returnPercent': float(sum(values, Decimal(0))/initial*100) if valid and initial and initial > 0 else None,
            'winRate': sum(item['winningTrades'] for item in metrics)/trade_count if known and trade_count else None,
            'profitFactor': float(profit/loss) if known and loss > 0 else None,
            'maxDrawdown': str(equity_drawdown) if known else None,
            'equityCurve': curve if known else None, 'drawdownBasis': 'FIVE_MINUTE_OPEN_CLOSE_EQUITY',
            'selectedCount': sum(item['selectedCount'] for item in metrics) if known else None,
            "dailyRealizedMaxDrawdown": str(drawdown) if valid else None,
            "profitableDays": sum(v > 0 for v in values), "losingDays": sum(v < 0 for v in values),
            "tradeCount": trade_count,
            "firstCompleteDate": str(valid[0]["session_date"]) if valid else None,
            "lastCompleteDate": str(valid[-1]["session_date"]) if valid else None}


def compare_days(records):
    """records: [(frozen combination row, normalized daily rows)]. No executions."""
    if len(records) < 2:
        raise ValueError("REPORT_COMPARISON_REQUIRES_MULTIPLE_COMBINATIONS")
    snapshots = [json.loads(row["snapshot_json"]) for row, _ in records]
    # Strategy hashes naturally differ; the selector, source and economics must not.
    keys = ("screenerId", "definitionHash", "selection", "execution")
    differences = [key for key in keys if any(s.get(key) != snapshots[0].get(key) for s in snapshots[1:])]
    policies = {row.get("instrument_spec_policy", "historical-only") for row, _ in records}
    if len(policies) != 1:
        differences.append("instrumentSpecPolicy")
    maps = [{str(d["session_date"]): d for d in days if d["state"] in COMPLETE
             and d.get("net_pnl") is not None
             and (not d.get("scan_coverage") or d["scan_coverage"].get("complete") is True)}
            for _, days in records]
    common = set.intersection(*(set(m) for m in maps))
    # A matching date alone is not evidence of matching selected inputs.
    matched, excluded = [], []
    for day in sorted(common):
        facts = [m[day] for m in maps]
        hashes = {d.get("scan_plan_hash") for d in facts}
        selectors = {d.get("selection_policy") for d in facts}
        consumed = [d.get("consumed_scan_hashes") for d in facts]
        consumed = [json.loads(v) if isinstance(v, str) else v for v in consumed]
        evidence_matches = all(isinstance(v, list) for v in consumed) and all(sorted(v) == sorted(consumed[0]) for v in consumed)
        if not evidence_matches or None in hashes or len(hashes) != 1 or None in selectors or len(selectors) != 1:
            excluded.append({"date": day, "reason": "REPORT_SELECTION_EVIDENCE_MISMATCH"})
        else:
            matched.append(day)
    return {"comparable": not differences and bool(matched), "differences": differences,
            "commonDates": matched, "excludedDates": excluded,
            "scope": "COMMON_COMPLETE_DAYS", "drawdownBasis": "FIVE_MINUTE_OPEN_CLOSE_EQUITY",
            "items": [{"comboId": row["combo_id"], "strategyName": row["strategy_name"],
                       "versionId": row["version_id"], "versionLabel": row["version_label"],
                       "availableCompleteDays": len(m),
                       **day_metrics([m[d] for d in matched], initial_cash=snapshot.get('execution',{}).get('initialCash'))}
                      for (row, _), m, snapshot in zip(records, maps, snapshots)]}
