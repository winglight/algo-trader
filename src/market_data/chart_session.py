"""Market session status and scheduled changes for the chart quote panel."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

import httpx

from ati_shared_sdk.common.broker import BrokerError
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.common.session_risk import session_calendar


async def describe_chart_session(service: Any, quote: Mapping[str, Any]) -> dict[str, Any]:
    now = datetime.now(UTC)
    symbol = quote["symbol"]
    sec_type = quote.get("sec_type")
    exchange = quote.get("exchange")
    contract_id = quote.get("contract_id") or quote.get("con_id")
    if contract_id:
        try:
            async with asyncio.timeout(2.5):
                client = await service._ensure_ib_client()
                reader = getattr(client, "request_session_calendar", None)
                if callable(reader):
                    selection = "RTH" if sec_type == "STK" else "ETH"
                    rows = await reader(
                        {"conId": contract_id, "symbol": symbol, "secType": sec_type, "exchange": exchange},
                        symbol=symbol, session=selection, timestamp=now,
                    )
                    windows = session_calendar(rows, symbol=symbol).sessions
                    now = datetime.now(UTC)
                    if now < windows[-1].closed:
                        transitions = {}
                        for window in windows:
                            for opened, closed in window.matching_intervals or ((window.opened, window.closed),):
                                if opened > now:
                                    transitions[opened] = True
                                if closed > now:
                                    transitions[closed] = False
                        return {
                            "is_open": any(window.is_matching(now) for window in windows),
                            "transitions": [
                                {"at": timestamp.isoformat(), "is_open": opened}
                                for timestamp, opened in sorted(transitions.items())
                            ],
                        }
        except (BrokerError, httpx.HTTPError, TimeoutError, ValueError):
            # The optional broker calendar must not delay or hide the quote.
            pass

    market = {"symbol": symbol, "exchange": exchange, "sec_type": sec_type}
    opened = is_market_open(now, **market)
    if not opened:
        boundary = next_market_open(now, **market)
    else:
        # Locate the next boundary from the same regular schedule used by
        # market-data streams, including the daily CME maintenance break.
        boundary = now.replace(second=0, microsecond=0)
        step = timedelta(minutes=30)
        until = boundary + timedelta(days=2)
        while boundary < until and is_market_open(boundary, **market):
            boundary += step
        if boundary < until:
            minute = timedelta(minutes=1)
            while boundary - minute > now and not is_market_open(boundary - minute, **market):
                boundary -= minute
        else:
            boundary = now
    transitions = []
    if boundary > now:
        transitions.append({"at": boundary.isoformat(), "is_open": not opened})
        if opened:
            next_open = next_market_open(boundary, **market)
            if next_open > boundary:
                transitions.append({"at": next_open.isoformat(), "is_open": True})
    return {"is_open": opened, "transitions": transitions}
