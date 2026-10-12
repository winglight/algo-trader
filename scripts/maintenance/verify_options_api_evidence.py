"""Offline replay of privately retained IB/Alpaca reads; never grants trading.

Run in the Broker Runner container with --directory pointing to the ignored
data/artifacts archive. Only counts, public contract symbols and hashes leave
the archive. No credentials, account IDs or financial amounts are printed.
"""

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from algo_trader_broker_sdk.options import (
    BrokerOptionBinding, OptionConnectionContext, OptionScope, QualificationBatch,
    option_from_payload,
)
from algo_trader_broker_sdk.options_account import OptionAccountPermissions, OptionAccountState
from algo_trader_broker_sdk.options_calendar import OptionCalendar
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
from algo_trader_broker_adapter_alpaca_paper.options_calendar import wire_time
from algo_trader_broker_adapter_alpaca_paper.options_fees import read as read_fees
from algo_trader_broker_adapter_alpaca_paper.options_greeks import normalized_greeks, snapshot_greeks
from algo_trader_broker_adapter_alpaca_paper.options_lifecycle import records
from algo_trader_broker_adapter_alpaca_paper.options_reads import contract_from_native
from algo_trader_broker_adapter_alpaca_paper.raw_stream import decode_native
from ati_shared_sdk.common.options.valuation import ZeroRatePoint


async def verify(directory):
    checks = []

    def raw(name):
        return (directory / name).read_bytes()

    def passed(name, **details):
        checks.append(dict(name=name, result="PASS", **details))

    for name, cls in (
        ("ib-context", OptionConnectionContext),
        ("ib-account-permissions", OptionAccountPermissions),
        ("ib-account-state", OptionAccountState),
        ("ib-qualification", QualificationBatch),
        ("ib-calendar", OptionCalendar),
        ("ib-qqq-qualification", QualificationBatch),
        ("ib-qqq-calendar", OptionCalendar),
        ("ib-capabilities", OptionCapabilities),
    ):
        payload = raw(name + ".json")
        option_from_payload(cls, json.loads(payload))
        passed(name, sha256=sha256(payload).hexdigest())

    account = decode_native(raw("alpaca-account.json"))
    assert account["currency"] == "USD" and account["status"] == "ACTIVE"
    passed("alpaca-account-approval", approved_level=account["options_approved_level"],
           trading_level=account["options_trading_level"])
    rows = decode_native(raw("alpaca-calendar.json"))
    for row in rows:
        assert wire_time(row["date"], row["open"]) < wire_time(row["date"], row["close"])
    passed("alpaca-calendar-time-zone", rows=len(rows))
    history = records(raw("alpaca-activities-all.json"))
    assert len(history) < 100, "This archive needs the remaining activity pages"
    passed("alpaca-activity-native-page", rows=len(history), page_exhausted=True,
           counts=dict(Counter(row["activity_type"] for row, _ in history)),
           option_lifecycle_rows=sum(row["activity_type"] in {"OPEXC", "OPASN", "OPEXP", "OPTRD"}
                                     for row, _ in history))

    page = decode_native(raw("alpaca-contracts.json"))
    contracts = {row["symbol"]: (row, contract_from_native(row))
                 for row in page["option_contracts"]}
    qqq = decode_native(raw("alpaca-qqq-contract.json"))
    contracts[qqq["symbol"]] = qqq, contract_from_native(qqq)
    assert page.get("next_page_token") is None
    passed("alpaca-contract-standard-deliverable", rows=len(contracts), page_exhausted=True)
    observed = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    # An offline-only scope cannot be used as a real Local account context.
    scope = OptionScope("options/1.0", sha256(b"offline-readback-only").hexdigest(),
                        "OFFLINE_READBACK_ONLY", 1, "OFFLINE_READBACK_ONLY", "paper")
    for name in ("alpaca-snapshots.json", "alpaca-qqq-snapshot.json"):
        payload = raw(name)
        snapshot = decode_native(payload)
        for symbol, item in snapshot["snapshots"].items():
            row, contract = contracts[symbol]
            binding = BrokerOptionBinding("alpaca_paper", "0.3.0rc3", "paper", scope.account,
                contract.canonical_id, row["id"], symbol, None, observed,
                sha256(json.dumps(row, default=str, sort_keys=True).encode()).hexdigest())
            observation = snapshot_greeks(item, binding, feed="INDICATIVE", received=observed,
                                          response_hash=sha256(payload).hexdigest())
            normalized = normalized_greeks(item, observation)
            assert observation is not None
            assert "GREEKS_LIVE_DATA_UNVERIFIED" in observation.reason_codes
            passed("alpaca-indicative-greek-normalization", symbol=symbol,
                   non_null_greeks=sum(value is not None for value in normalized[:5]),
                   execution_authority=False, same_input_american_benchmark=False)

    class RetainedFeePage:
        async def get_option_resource(self, path, *, params):
            assert path == "/v2/account/activities"
            assert params == dict(activity_types="FEE", direction="desc", page_size=100)
            return raw("alpaca-fees.json")

    class Readback:
        _backend = RetainedFeePage()

        async def _option_bound(self, request):
            assert request == scope
            return SimpleNamespace(scope=scope), account, raw("alpaca-account.json")

        def _option_still_bound(self, bound):
            assert bound.scope == scope

    async def retain(payload):
        return sha256(payload).hexdigest()

    fees, reasons = await read_fees(Readback(), scope, retain_evidence=retain)
    assert "FEE_RECORDS_UNRESOLVED" not in reasons and "FEE_PAGE_INCOMPLETE" not in reasons
    passed("alpaca-native-account-fees", rows=len(fees), reason_codes=list(reasons),
           option_fee_allocation_verified=False)
    dividend = decode_native(raw("alpaca-dividends.json"))
    assert dividend.get("next_page_token") is None
    dividends = dividend["corporate_actions"].get("cash_dividends", [])
    for item in dividends:
        assert item["symbol"] in {"SPY", "QQQ"} and item["rate"] >= 0
        for field in ("ex_date", "record_date", "payable_date", "process_date"):
            datetime.strptime(item[field], "%Y-%m-%d")
    passed("alpaca-dividend-native-fields", rows=len(dividends), page_exhausted=True,
           announcement_time_provided=False, future_coverage_verified=False)
    curve = json.loads(raw("fed-last-curve.json"))
    for year in range(1, 31):
        ZeroRatePoint(tenor_seconds=year * 365 * 86400,
                      zero_rate=str(Decimal(curve[f"SVENY{year:02}"]) / 100))
    passed("fed-public-zero-rate-units", rows=30, curve_date=curve["Date"],
           short_tenor_directly_observed=False, execution_source_certified=False)
    return dict(observed_at=observed, checks=checks, actual_orders_submitted=0,
                execution_authority=False, real_option_lifecycle_certified=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(verify(args.directory)), indent=2))
    except Exception as exc:
        # Raw rows and account identities must not enter exception output.
        print(json.dumps(dict(result="FAIL", error_type=type(exc).__name__)))
        raise SystemExit(1) from None
