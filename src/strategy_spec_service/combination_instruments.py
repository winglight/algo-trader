"""Explicit replay-time references, separate from historical candidate evidence."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
import math

from ati_shared_sdk.common.broker.errors import BrokerError

HISTORICAL_ONLY = "historical-only"
CURRENT_REFERENCE = "verified-current-fallback"

# Nasdaq's symbol change links the query symbols across the corporate action.
# Replay still requires an exact match to the original published market data.
_HISTORY_ALIASES = {
    ("conid:918667600", "OMH"): (
        date(2026, 12, 8), "OMSW", "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-910",
    ),
}


def history_query_alias(instrument_id, symbol, session_date):
    entry = _HISTORY_ALIASES.get((instrument_id, symbol))
    if entry is None or session_date >= entry[0]:
        return None
    effective, query_symbol, source = entry
    return {"querySymbol": query_symbol, "effectiveDate": effective.isoformat(), "sourceUrl": source}


def instrument_policy(row):
    policy = row.get("instrument_spec_policy", HISTORICAL_ONLY)
    if policy not in {HISTORICAL_ONLY, CURRENT_REFERENCE}:
        raise ValueError("REPORT_INSTRUMENT_POLICY_INVALID")
    return policy


def reference_spec(details, contract, observed):
    """Use only an exact native contract; never guess a tick or multiplier."""
    con_id = contract.get("conId")
    if type(con_id) is not int or con_id <= 0:
        return None
    specs = []
    for detail in details:
        native = detail.get("contract") or {}
        if native.get("conId") != con_id:
            continue
        tick = detail.get("minTick")
        if isinstance(tick, bool) or not isinstance(tick, (int, float)) or not math.isfinite(tick) or tick <= 0:
            return None
        specs.append({"instrumentId": f"conid:{con_id}", "conId": con_id,
            "symbol": native.get("symbol"), "secType": native.get("secType"),
            "currency": native.get("currency"), "primaryExchange": native.get("primaryExchange"),
            "tickSize": float(tick), "pointValue": 1 if native.get("secType") == "STK" else None,
            "source": "broker-contract-details", "observedAt": observed.astimezone(timezone.utc).isoformat()})
    return specs[0] if specs and all(spec == specs[0] for spec in specs) else None


class ReplayInstrumentReferences:
    """Read only the currently bound broker; never qualify or submit an order.

    One calculation shares its observed reference across days. Once preparation
    succeeds the immutable job manifest owns the reference, including on restart.
    """

    def __init__(self, broker, *, clock=None):
        self.broker = broker
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._cache = {}
        self._lock = asyncio.Lock()

    async def resolve(self, *, contract, instrument_id, reference_request):
        from .combination_refresh import ReportInputsUnavailable
        key = (reference_request, instrument_id)
        async with self._lock:
            if key not in self._cache:
                try:
                    details = await self.broker.request_contract_details(dict(contract))
                except BrokerError as exc:
                    code = ("REPORT_INSTRUMENT_REFERENCE_UNRESOLVED" if exc.code == "broker_contract_qualification_unresolved"
                            else "REPORT_INSTRUMENT_REFERENCE_UNAVAILABLE")
                    raise ReportInputsUnavailable(code) from exc
                except Exception as exc:
                    raise ReportInputsUnavailable("REPORT_INSTRUMENT_REFERENCE_UNAVAILABLE") from exc
                observed = self.clock()
                spec = reference_spec(details, contract, observed)
                if spec is None or spec["instrumentId"] != instrument_id:
                    raise ReportInputsUnavailable("REPORT_INSTRUMENT_REFERENCE_INVALID")
                self._cache[key] = {**spec, "usagePolicy": CURRENT_REFERENCE,
                                    "referenceRequest": reference_request,
                                    "historicalValidity": "not-attested"}
                if len(self._cache) > 256:
                    del self._cache[next(iter(self._cache))]
            return json.loads(json.dumps(self._cache[key]))
