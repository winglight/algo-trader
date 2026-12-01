"""Capture read-only IBKR session evidence from the client and Gateway under test."""

import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime, time, timedelta
from importlib.metadata import version
import inspect
import json
from zoneinfo import ZoneInfo

from ib_async import Contract, IB, Order
from ib_async.client import Client
from ib_async.decoder import Decoder


NEW_YORK = ZoneInfo("America/New_York")
ORDER_FIELDS = ("outsideRth", "includeEarly", "conditionsIncludeEarly", "includeOvernight",
                "conditionsIncludeOvernight")


def client_evidence():
    result = {
        "ib_async": version("ib_async"),
        "client_protocol": [Client.MinClientVersion, Client.MaxClientVersion],
        "order_model": {field: field in Order.__dataclass_fields__ for field in ORDER_FIELDS},
    }
    for name, method in (("place_order", Client.placeOrder), ("open_order", Decoder.openOrder),
                         ("completed_order", Decoder.completedOrder)):
        try:
            source = inspect.getsource(method)
        except (OSError, TypeError):
            result[name + "_source_references"] = None
        else:
            result[name + "_source_references"] = {field: field in source for field in ORDER_FIELDS}
    return result


def closing_timestamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use an ISO timestamp with an offset.") from exc
    if stamp.utcoffset() is None or stamp > datetime.now(UTC):
        raise argparse.ArgumentTypeError("Use a past ISO timestamp with an offset.")
    return stamp.astimezone(UTC)


def market_contract(value):
    identifier, _, exchange = value.partition(":")
    if not identifier.isdecimal() or int(identifier) < 1 or not exchange.isascii() or not exchange.isalnum():
        raise argparse.ArgumentTypeError("Use CONID:EXCHANGE, for example an exact contract on SMART.")
    return int(identifier), exchange.upper()


def bar_summary(bars, end):
    start = end - timedelta(days=1)
    if any(not isinstance(bar.date, datetime) or bar.date.utcoffset() is None for bar in bars):
        raise ValueError("Expected aware intraday timestamps")
    stamps = [bar.date.astimezone(UTC) for bar in bars if start <= bar.date < end]
    local_stamps = [stamp.astimezone(NEW_YORK) for stamp in stamps]
    by_ny_hour = Counter(stamp.strftime("%Y-%m-%d %H:00 %z") for stamp in local_stamps)
    return {"requested_start_utc": start.isoformat(), "requested_end_utc": end.isoformat(),
            "rows": len(stamps), "duplicates": len(stamps) - len(set(stamps)),
            "out_of_order": any(left > right for left, right in zip(stamps, stamps[1:])),
            "first_utc": min(stamps).isoformat() if stamps else None,
            "last_utc": max(stamps).isoformat() if stamps else None,
            "observed_rows_by_ny_hour": dict(sorted(by_ny_hour.items())),
            "observed_0355_to_0359_ny": sorted(stamp.isoformat() for stamp in set(local_stamps)
                                               if time(3, 55) <= stamp.time() < time(4))}


async def capture(result, name, request, summarize):
    try:
        result[name] = summarize(await asyncio.wait_for(request, timeout=60))
        return True
    except Exception as exc:
        result[name] = {"status": "request_failed", "error_type": type(exc).__name__}
        if isinstance(getattr(exc, "code", None), int):
            result[name]["ib_error_code"] = exc.code
        return False


async def observe(args, result):
    ib = IB()
    ib.RaiseRequestErrors = True
    ib.wrapper.clientId = args.client_id
    try:
        # The transport handshake skips account and order synchronization.
        if not await capture(result, "gateway", ib.client.connectAsync(
                args.host, args.port, clientId=args.client_id, timeout=15),
                lambda _: {"server_protocol": ib.client.serverVersion()}):
            return False
        con_id, exchange = args.contract
        contract = Contract(conId=con_id, exchange=exchange)

        def details(rows):
            if len(rows) != 1 or rows[0].contract.conId != con_id:
                raise ValueError("Expected one exact contract")
            row = rows[0]
            return {"con_id": con_id, "requested_exchange": exchange, "symbol": row.contract.symbol,
                    "security_type": row.contract.secType, "valid_exchanges": row.validExchanges,
                    "time_zone": row.timeZoneId, "trading_hours": row.tradingHours, "liquid_hours": row.liquidHours}

        observed = await capture(result, "contract", ib.reqContractDetailsAsync(contract), details)
        if observed and args.end is not None:
            for use_rth in (False, True):
                suffix = "rth" if use_rth else "all"
                schedule_ok = await capture(result, "schedule_" + suffix,
                    ib.reqHistoricalScheduleAsync(contract, 1, args.end, useRTH=use_rth),
                    lambda row: {"time_zone": row.timeZone,
                                 "sessions": [{"start": session.startDateTime, "end": session.endDateTime,
                                               "reference_date": session.refDate} for session in row.sessions]})
                await asyncio.sleep(11)
                bars_ok = await capture(result, "bars_" + suffix,
                    ib.reqHistoricalDataAsync(contract, args.end, "1 D", "1 min", "TRADES", use_rth,
                                              formatDate=2, timeout=0),
                    lambda bars: bar_summary(bars, args.end))
                observed = observed and schedule_ok and bars_ok
                if not use_rth:
                    await asyncio.sleep(11)
        if args.scanner:
            scanner_ok = await capture(result, "scanner_parameters", ib.reqScannerParametersAsync(),
                                       lambda xml: {"xml_bytes": len(xml.encode())})
            observed = observed and scanner_ok
        return observed
    finally:
        ib.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="Already authenticated Gateway host. Omit for an offline client check.")
    parser.add_argument("--port", type=int)
    parser.add_argument("--client-id", type=int, help="An unused, nonzero API client ID.")
    parser.add_argument("--contract", type=market_contract, help="Exact CONID:EXCHANGE to inspect.")
    parser.add_argument("--end", type=closing_timestamp, help="Exclusive end of the historical sample in ISO format.")
    parser.add_argument("--scanner", action="store_true", help="Also request scanner capability parameters.")
    args = parser.parse_args()
    if args.host:
        if args.port is None or not 1 <= args.port <= 65535 or not args.client_id or args.client_id < 0 or not args.contract:
            parser.error("A Gateway check requires --host, --port, --client-id and --contract.")
    elif any(item is not None for item in (args.port, args.client_id, args.contract, args.end)) or args.scanner:
        parser.error("Gateway arguments require --host.")
    result = client_evidence()
    observed = not args.host or asyncio.run(observe(args, result))
    print(json.dumps(result, indent=2))
    return 0 if observed else 1


if __name__ == "__main__":
    raise SystemExit(main())
