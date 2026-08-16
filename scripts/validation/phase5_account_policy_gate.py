#!/usr/bin/env python3
"""Verify and, when explicitly approved, set the Phase 5 OKX Demo account policy."""

from __future__ import annotations

import argparse
import asyncio
import re
import stat
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    from scripts.validation.phase4_read_only_gate import (
        EvidenceWriter,
        GateFailure,
        _iso_now,
    )
except ModuleNotFoundError:
    from phase4_read_only_gate import (  # type: ignore[no-redef]
        EvidenceWriter,
        GateFailure,
        _iso_now,
    )


SYMBOLS = ("BTC/USDT:USDT", "ETH/USDT:USDT")
TARGET = "okx-perpetual-demo-paper-1"
REQUIRED_KEYS = (
    "BROKER_RUNNER_CCXT_CRYPTO_API_KEY",
    "BROKER_RUNNER_CCXT_CRYPTO_SECRET",
    "BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE",
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GateFailure(message)


def _env(path: Path) -> dict[str, str]:
    mode = stat.S_IMODE(path.stat().st_mode)
    _require(mode & 0o077 == 0, "Broker Runner env file must be mode 0600")
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key.strip()] = value
    for key in REQUIRED_KEYS:
        _require(bool(values.get(key)), f"required credential is missing: {key}")
    _require(
        values.get("BROKER_RUNNER_CCXT_CRYPTO_SANDBOX", "true").lower() == "true",
        "sandbox must be enabled",
    )
    _require(
        values.get("BROKER_RUNNER_CCXT_CRYPTO_LIVE", "false").lower() == "false",
        "Live must remain disabled",
    )
    return values


def _decimal(value: Any) -> Decimal:
    try:
        result = Decimal(str(value or "0"))
    except (InvalidOperation, ValueError) as exc:
        raise GateFailure("broker returned an invalid position quantity") from exc
    _require(result.is_finite(), "broker returned a non-finite position quantity")
    return result


def _flat_baseline(
    positions: Sequence[Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    non_flat = []
    for row in positions:
        info = row.get("info") if isinstance(row.get("info"), Mapping) else {}
        if _decimal(row.get("contracts") or info.get("pos")) != 0:
            non_flat.append(row)
    _require(not non_flat, "Gate C requires a completely flat Demo derivatives account")
    _require(not orders, "Gate C requires zero open Demo derivatives orders")
    return {"positionsObserved": len(positions), "nonFlatPositions": 0, "openOrders": 0}


def _policy_row(mode: Mapping[str, Any], leverage: Mapping[str, Any]) -> dict[str, Any]:
    values = sorted(
        {
            str(leverage.get("longLeverage") or leverage.get("leverage") or ""),
            str(leverage.get("shortLeverage") or leverage.get("leverage") or ""),
        }
    )
    margin_mode = str(leverage.get("marginMode") or "").upper() or "UNKNOWN"
    return {
        "positionMode": "HEDGE" if bool(mode.get("hedged")) else "ONE_WAY",
        "marginMode": margin_mode,
        "leverage": values,
        "matches": not bool(mode.get("hedged")) and margin_mode == "ISOLATED" and values == ["2"],
    }


async def _read_policy(exchange: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for symbol in SYMBOLS:
        mode = await exchange.fetch_position_mode(symbol)
        leverage = await exchange.fetch_leverage(symbol, {"marginMode": "isolated"})
        result[symbol] = _policy_row(mode, leverage)
    return result


async def _run(args: argparse.Namespace, writer: EvidenceWriter) -> dict[str, Any]:
    import ccxt.async_support as ccxt

    values = _env(Path(args.env_file).resolve())
    exchange = ccxt.okx(
        {
            "apiKey": values[REQUIRED_KEYS[0]],
            "secret": values[REQUIRED_KEYS[1]],
            "password": values[REQUIRED_KEYS[2]],
            "enableRateLimit": True,
            "timeout": args.request_timeout_ms,
            "headers": {"x-simulated-trading": "1"},
            "options": {
                "defaultType": "swap",
                "adjustForTimeDifference": True,
                "fetchMarkets": {"types": ["spot", "swap"]},
            },
        }
    )
    exchange.set_sandbox_mode(True)
    mutations: list[str] = []
    try:
        await exchange.load_markets(reload=True)
        positions = await exchange.fetch_positions(None, {"type": "swap"})
        orders = await exchange.fetch_open_orders(None, {"type": "swap"})
        baseline = _flat_baseline(positions, orders)
        before = await _read_policy(exchange)
        writer.event(
            "phase5_account_policy_precheck",
            {"target": TARGET, "baseline": baseline, "policy": before},
        )
        if args.apply:
            _require(bool(args.approval_id), "--apply requires --approval-id")
            if any(row["positionMode"] != "ONE_WAY" for row in before.values()):
                await exchange.set_position_mode(False)
                mutations.append("set_position_mode:ONE_WAY")
            for symbol, row in before.items():
                if row["marginMode"] != "ISOLATED":
                    await exchange.set_margin_mode("isolated", symbol)
                    mutations.append(f"set_margin_mode:{symbol}:ISOLATED")
                if row["leverage"] != ["2"]:
                    await exchange.set_leverage(2, symbol, {"marginMode": "isolated"})
                    mutations.append(f"set_leverage:{symbol}:2")
            positions = await exchange.fetch_positions(None, {"type": "swap"})
            orders = await exchange.fetch_open_orders(None, {"type": "swap"})
            baseline = _flat_baseline(positions, orders)
        after = await _read_policy(exchange)
        _require(
            all(row["matches"] for row in after.values()),
            "Gate C policy readback did not match",
        )
        summary = {
            "decision": "PASS",
            "gate": "gate-c",
            "completedAtUtc": _iso_now(),
            "target": TARGET,
            "environment": "PAPER",
            "sandbox": True,
            "live": False,
            "approvalId": args.approval_id or None,
            "mutationAuthorized": bool(args.apply),
            "mutations": mutations,
            "baseline": baseline,
            "policyBefore": before,
            "policyAfter": after,
        }
        writer.event("phase5_account_policy_completed", summary)
        return summary
    finally:
        await exchange.close()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--env-file", default="config/broker_runner_service.env")
    parser.add_argument("--evidence-root", default="logs/phase5")
    parser.add_argument("--request-timeout-ms", type=int, default=30000)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--approval-id")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", args.run_id):
        parser.error("run id contains unsafe characters")
    if args.apply and not args.approval_id:
        parser.error("--apply requires --approval-id")
    if args.request_timeout_ms < 1000 or args.request_timeout_ms > 60000:
        parser.error("request timeout must be between 1000 and 60000 ms")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    try:
        summary = asyncio.run(_run(args, writer))
        writer.summary(summary)
        return 0
    except BaseException as exc:
        summary = {
            "decision": "FAIL",
            "gate": "gate-c",
            "completedAtUtc": _iso_now(),
            "failureType": type(exc).__name__,
            "failure": str(exc),
            "mutationAuthorized": bool(args.apply),
        }
        writer.summary(summary)
        print(f"Phase 5 account policy gate failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
