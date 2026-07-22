#!/usr/bin/env python3
"""Fail-closed ProjectX provider_api preflight and one-order limit canary.

The default ``preflight`` command is read-only. ``execute-limit-canary`` can
submit real provider mutations and therefore requires an exact, permissioned
scope file with an explicit risk acknowledgement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import stat
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from scripts.validation.projectx_read_only_soak import EvidenceWriter


CHICAGO = ZoneInfo("America/Chicago")
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CLIENT_ORDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
CONFIRMATION_TEXT = "I_ACCEPT_REAL_MNQ_ORDER_RISK"
TICK_SIZE = 0.25
MIN_AWAY_TICKS = 20
MAX_AWAY_TICKS = 100
CANARY_START_MINUTE = 9 * 60 + 30
CANARY_END_MINUTE = 14 * 60 + 30
SCOPE_KEYS = {
    "account",
    "contractId",
    "templateHash",
    "localDeviceId",
    "quantity",
    "side",
    "limitPrice",
    "clientOrderId",
    "stopLossTicks",
    "takeProfitTicks",
    "executeProviderMutations",
    "confirmRealOrderRisk",
}


class ProjectXProviderCanaryError(RuntimeError):
    """Raised when a canary safety or acceptance invariant fails."""


class ProviderApiError(ProjectXProviderCanaryError):
    def __init__(self, method: str, path: str, status: int) -> None:
        self.method = method
        self.path = path
        self.status = status
        super().__init__(f"Broker Runner returned HTTP {status} for {method} {path}")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _mapping(value: Any, *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ProjectXProviderCanaryError(f"{field_name} must be an object")
    return value


def _items(value: Any, *, field_name: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise ProjectXProviderCanaryError(f"{field_name} must be an object array")
    return list(value)


def _parse_utc(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ProjectXProviderCanaryError(f"{field_name} must be a UTC timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ProjectXProviderCanaryError(f"{field_name} is not ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ProjectXProviderCanaryError(f"{field_name} must include a timezone")
    return parsed.astimezone(UTC)


def _number(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise ProjectXProviderCanaryError(f"{field_name} must be numeric")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ProjectXProviderCanaryError(f"{field_name} must be numeric") from exc
    if not math.isfinite(parsed):
        raise ProjectXProviderCanaryError(f"{field_name} must be finite")
    return parsed


def _fingerprint(run_id: str, namespace: str, value: Any) -> str:
    digest = hashlib.sha256(
        f"{run_id}\0{namespace}\0{value}".encode("utf-8")
    ).hexdigest()
    return f"{namespace}_fp:{digest[:16]}"


def _position_quantity(items: list[Mapping[str, Any]]) -> float:
    total = 0.0
    for item in items:
        for key in ("position", "quantity", "qty", "size"):
            if item.get(key) is not None:
                total += _number(item[key], field_name=f"position.{key}")
                break
    return total


@dataclass(frozen=True, slots=True)
class CanaryScope:
    account: str
    contract_id: str
    template_hash: str
    local_device_id: str
    side: str
    limit_price: float
    client_order_id: str
    stop_loss_ticks: int
    take_profit_ticks: int

    def activation(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "contractId": self.contract_id,
            "templateHash": self.template_hash,
            "quantity": 1,
            "localDeviceId": self.local_device_id,
            "confirm": True,
        }

    def order(self) -> dict[str, Any]:
        return {
            "symbol": "MNQ",
            "side": self.side,
            "quantity": 1,
            "order_type": "LMT",
            "limit_price": self.limit_price,
            "tif": "DAY",
            "client_order_id": self.client_order_id,
            "adapter_parameters": {
                "stopLossTicks": self.stop_loss_ticks,
                "takeProfitTicks": self.take_profit_ticks,
            },
        }


def read_scope_file(path_value: str) -> CanaryScope:
    path = Path(path_value).expanduser()
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise ProjectXProviderCanaryError("scope file is unavailable") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ProjectXProviderCanaryError("scope file must be a regular non-symlink file")
    if stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}:
        raise ProjectXProviderCanaryError("scope file mode must be 0400 or 0600")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProjectXProviderCanaryError("scope file must contain valid JSON") from exc
    scope = _mapping(payload, field_name="scope")
    unknown = set(scope) - SCOPE_KEYS
    missing = SCOPE_KEYS - set(scope)
    if unknown or missing:
        raise ProjectXProviderCanaryError(
            f"scope keys mismatch; missing={sorted(missing)}, unknown={sorted(unknown)}"
        )
    if scope.get("executeProviderMutations") is not True:
        raise ProjectXProviderCanaryError("executeProviderMutations must be true")
    if scope.get("confirmRealOrderRisk") != CONFIRMATION_TEXT:
        raise ProjectXProviderCanaryError(
            f"confirmRealOrderRisk must equal {CONFIRMATION_TEXT}"
        )
    if isinstance(scope.get("quantity"), bool) or type(scope.get("quantity")) is not int or scope.get("quantity") != 1:
        raise ProjectXProviderCanaryError("canary quantity must equal 1")
    side = str(scope.get("side") or "").strip().upper()
    if side not in {"BUY", "SELL"}:
        raise ProjectXProviderCanaryError("canary side must be BUY or SELL")
    client_order_id = str(scope.get("clientOrderId") or "").strip()
    if not CLIENT_ORDER_ID_PATTERN.fullmatch(client_order_id):
        raise ProjectXProviderCanaryError("clientOrderId must be a unique 1-64 character ID")
    stop_loss_ticks = scope.get("stopLossTicks")
    take_profit_ticks = scope.get("takeProfitTicks")
    if (
        isinstance(stop_loss_ticks, bool)
        or not isinstance(stop_loss_ticks, int)
        or stop_loss_ticks <= 0
        or isinstance(take_profit_ticks, bool)
        or not isinstance(take_profit_ticks, int)
        or take_profit_ticks <= 0
    ):
        raise ProjectXProviderCanaryError("bracket ticks must be positive integers")
    values = {
        key: str(scope.get(key) or "").strip()
        for key in ("account", "contractId", "templateHash", "localDeviceId")
    }
    if any(not value for value in values.values()):
        raise ProjectXProviderCanaryError("provider scope identity values must be non-empty")
    return CanaryScope(
        account=values["account"],
        contract_id=values["contractId"],
        template_hash=values["templateHash"],
        local_device_id=values["localDeviceId"],
        side=side,
        limit_price=_number(scope.get("limitPrice"), field_name="limitPrice"),
        client_order_id=client_order_id,
        stop_loss_ticks=stop_loss_ticks,
        take_profit_ticks=take_profit_ticks,
    )


@dataclass(frozen=True, slots=True)
class PreflightResult:
    account_fingerprint: str
    contract_fingerprint: str
    template_fingerprint: str
    device_fingerprint: str
    quote_timestamp: str
    bid: float
    ask: float
    limit_distance_ticks: float | None

    def payload(self) -> dict[str, Any]:
        return {
            "accountFingerprint": self.account_fingerprint,
            "contractFingerprint": self.contract_fingerprint,
            "templateFingerprint": self.template_fingerprint,
            "deviceFingerprint": self.device_fingerprint,
            "quoteTimestamp": self.quote_timestamp,
            "bid": self.bid,
            "ask": self.ask,
            "limitDistanceTicks": self.limit_distance_ticks,
            "openOrderCount": 0,
            "positionQuantity": 0,
            "armed": False,
            "killSwitch": True,
        }


def evaluate_preflight(
    *,
    status: Any,
    open_orders: Any,
    positions: Any,
    run_id: str,
    scope: CanaryScope | None,
    now: datetime | None = None,
) -> PreflightResult:
    observed_at = (now or _utc_now()).astimezone(UTC)
    payload = _mapping(status, field_name="provider status")
    if payload.get("schemaVersion") != 1 or payload.get("adapterId") != "projectx_topstep":
        raise ProjectXProviderCanaryError("provider status identity mismatch")
    if payload.get("executionMode") != "provider_api":
        raise ProjectXProviderCanaryError("provider adapter is not in provider_api mode")
    if payload.get("armed") is not False or payload.get("killSwitch") is not True:
        raise ProjectXProviderCanaryError("provider adapter must start disarmed with kill switch")
    if payload.get("maxOrderQuantity") != 1:
        raise ProjectXProviderCanaryError("provider max order quantity is not 1")
    orders = _items(open_orders, field_name="open orders")
    position_rows = _items(positions, field_name="positions")
    if orders:
        raise ProjectXProviderCanaryError("provider has open orders before canary")
    if abs(_position_quantity(position_rows)) > 1e-9:
        raise ProjectXProviderCanaryError("provider has a position before canary")
    identities = {
        "account": str(payload.get("account") or "").strip(),
        "contract": str(payload.get("contractId") or "").strip(),
        "template": str(payload.get("templateHash") or "").strip(),
        "device": str(payload.get("localDeviceId") or "").strip(),
    }
    if any(not value for value in identities.values()):
        raise ProjectXProviderCanaryError("provider status scope identity is incomplete")
    if scope is not None and identities != {
        "account": scope.account,
        "contract": scope.contract_id,
        "template": scope.template_hash,
        "device": scope.local_device_id,
    }:
        raise ProjectXProviderCanaryError("scope file does not match provider status exactly")
    quote = _mapping(payload.get("quote"), field_name="provider quote")
    if quote.get("symbol") != "MNQ":
        raise ProjectXProviderCanaryError("provider quote is not MNQ")
    bid = _number(quote.get("bid"), field_name="quote.bid")
    ask = _number(quote.get("ask"), field_name="quote.ask")
    if bid <= 0 or ask <= bid:
        raise ProjectXProviderCanaryError("provider quote bid/ask is invalid")
    quote_at = _parse_utc(quote.get("timestamp"), field_name="quote.timestamp")
    quote_age = (observed_at - quote_at).total_seconds()
    if quote_age < -2 or quote_age > 5:
        raise ProjectXProviderCanaryError("provider quote is stale or in the future")
    distance = None
    if scope is not None:
        if abs(round(scope.limit_price / TICK_SIZE) * TICK_SIZE - scope.limit_price) > 1e-9:
            raise ProjectXProviderCanaryError("limitPrice is not aligned to the MNQ tick size")
        distance = (
            (bid - scope.limit_price) / TICK_SIZE
            if scope.side == "BUY"
            else (scope.limit_price - ask) / TICK_SIZE
        )
        if distance < MIN_AWAY_TICKS or distance > MAX_AWAY_TICKS - 1:
            raise ProjectXProviderCanaryError(
                f"limitPrice must be {MIN_AWAY_TICKS}-{MAX_AWAY_TICKS - 1} ticks away from the market"
            )
        local = observed_at.astimezone(CHICAGO)
        minute = local.hour * 60 + local.minute
        if not CANARY_START_MINUTE <= minute < CANARY_END_MINUTE:
            raise ProjectXProviderCanaryError(
                "provider canary is allowed only from 09:30 through 14:29 America/Chicago"
            )
    return PreflightResult(
        account_fingerprint=_fingerprint(run_id, "account", identities["account"]),
        contract_fingerprint=_fingerprint(run_id, "contract", identities["contract"]),
        template_fingerprint=_fingerprint(run_id, "template", identities["template"]),
        device_fingerprint=_fingerprint(run_id, "device", identities["device"]),
        quote_timestamp=quote_at.isoformat(),
        bid=bid,
        ask=ask,
        limit_distance_ticks=distance,
    )


class LoopbackProviderClient:
    def __init__(self, base_url: str, *, timeout_seconds: float) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ProjectXProviderCanaryError(
                "ProjectX provider canary only permits loopback HTTP endpoints"
            )
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def request(
        self, method: str, path: str, *, body: Mapping[str, Any] | None = None
    ) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(dict(body)).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            raise ProviderApiError(method, path, exc.code) from exc
        except (URLError, TimeoutError) as exc:
            raise ProjectXProviderCanaryError(
                f"Broker Runner request failed for {method} {path}"
            ) from exc
        try:
            return json.loads(raw) if raw else None
        except json.JSONDecodeError as exc:
            raise ProjectXProviderCanaryError(
                f"Broker Runner returned non-JSON for {method} {path}"
            ) from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, body: Mapping[str, Any]) -> Any:
        return self.request("POST", path, body=body)


def _safe_order_fingerprint(run_id: str, order_id: Any) -> str:
    if order_id in {None, ""}:
        raise ProjectXProviderCanaryError("provider order response has no order ID")
    return _fingerprint(run_id, "order", order_id)


def _final_state(client: LoopbackProviderClient) -> tuple[Mapping[str, Any], list, list]:
    return (
        _mapping(client.get("/broker/provider/status"), field_name="final status"),
        _items(client.get("/broker/orders/open"), field_name="final open orders"),
        _items(client.get("/broker/account/positions"), field_name="final positions"),
    )


def execute_limit_canary(
    *,
    client: LoopbackProviderClient,
    writer: EvidenceWriter,
    run_id: str,
    scope: CanaryScope,
    preflight: PreflightResult,
) -> dict[str, Any]:
    failures: list[str] = []
    order_fingerprint: str | None = None
    mutation_phase_started = False
    try:
        mutation_phase_started = True
        armed = _mapping(
            client.post("/broker/provider/arm", scope.activation()),
            field_name="arm response",
        )
        if armed.get("armed") is not True or armed.get("killSwitch") is not False:
            raise ProjectXProviderCanaryError("provider did not enter armed state")
        writer.event("provider_armed", preflight.payload())

        order = _mapping(
            client.post("/broker/orders/future", scope.order()),
            field_name="order response",
        )
        order_id = order.get("adapter_order_id", order.get("adapterOrderId"))
        order_fingerprint = _safe_order_fingerprint(run_id, order_id)
        if order.get("adapter_id", order.get("adapterId")) != "projectx_topstep":
            raise ProjectXProviderCanaryError("provider order adapter identity mismatch")
        writer.event(
            "limit_order_submitted",
            {
                "orderFingerprint": order_fingerprint,
                "clientOrderFingerprint": _fingerprint(
                    run_id, "client_order", scope.client_order_id
                ),
                "side": scope.side,
                "quantity": 1,
                "limitPrice": scope.limit_price,
                "stopLossTicks": scope.stop_loss_ticks,
                "takeProfitTicks": scope.take_profit_ticks,
            },
        )

        modified_price = scope.limit_price + (
            -TICK_SIZE if scope.side == "BUY" else TICK_SIZE
        )
        client.post(
            f"/broker/orders/{order_id}/modify",
            {"quantity": 1, "limit_price": modified_price},
        )
        writer.event(
            "limit_order_modified",
            {"orderFingerprint": order_fingerprint, "limitPrice": modified_price},
        )
        client.post(f"/broker/orders/{order_id}/cancel", {})
        writer.event("limit_order_cancel_requested", {"orderFingerprint": order_fingerprint})
        positions_after_cancel = _items(
            client.get("/broker/account/positions"),
            field_name="positions after cancel",
        )
        if abs(_position_quantity(positions_after_cancel)) > 1e-9:
            raise ProjectXProviderCanaryError(
                "canary limit order filled unexpectedly before cleanup"
            )
    except Exception as exc:
        failures.append(
            str(exc)
            if isinstance(exc, ProjectXProviderCanaryError)
            else f"canary system failure: {type(exc).__name__}"
        )
    finally:
        if mutation_phase_started:
            try:
                killed = _mapping(
                    client.post(
                        "/broker/provider/kill-switch",
                        {"reason": f"provider_canary_complete:{run_id}"},
                    ),
                    field_name="kill-switch response",
                )
                writer.event(
                    "kill_switch_engaged",
                    {"armed": killed.get("armed"), "killSwitch": killed.get("killSwitch")},
                )
            except Exception as exc:
                detail = (
                    str(exc)
                    if isinstance(exc, ProjectXProviderCanaryError)
                    else type(exc).__name__
                )
                failures.append(f"kill switch failed: {detail}")

    final_armed: bool | None = None
    final_kill_switch: bool | None = None
    final_open_order_count: int | None = None
    final_position_quantity: float | None = None
    try:
        final_status, final_orders, final_positions = _final_state(client)
        final_armed = final_status.get("armed")
        final_kill_switch = final_status.get("killSwitch")
        final_open_order_count = len(final_orders)
        final_position_quantity = _position_quantity(final_positions)
        if final_status.get("armed") is not False or final_status.get("killSwitch") is not True:
            failures.append("final provider state is not disarmed with kill switch engaged")
        if final_orders:
            failures.append("provider has open orders after canary cleanup")
        if abs(final_position_quantity) > 1e-9:
            failures.append("provider has a non-flat position after canary cleanup")
    except Exception as exc:
        detail = (
            str(exc)
            if isinstance(exc, ProjectXProviderCanaryError)
            else type(exc).__name__
        )
        failures.append(f"final state verification failed: {detail}")
    result = {
        "schemaVersion": 1,
        "runId": run_id,
        "status": "passed" if not failures else "failed",
        "completedAt": _utc_now().isoformat(),
        "accountFingerprint": preflight.account_fingerprint,
        "contractFingerprint": preflight.contract_fingerprint,
        "orderFingerprint": order_fingerprint,
        "mutationsAttempted": True,
        "finalArmed": final_armed,
        "finalKillSwitch": final_kill_switch,
        "finalOpenOrderCount": final_open_order_count,
        "finalPositionQuantity": final_position_quantity,
        "failures": failures,
    }
    writer.summary(result)
    writer.event("provider_canary_completed", result)
    return result


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "execute-limit-canary"))
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--evidence-root", default="logs/projectx-provider-canary")
    parser.add_argument("--http-timeout-seconds", type=float, default=15.0)
    parser.add_argument("--scope-file")
    args = parser.parse_args(argv)
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ProjectXProviderCanaryError(
            "run-id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        )
    LoopbackProviderClient(args.base_url, timeout_seconds=args.http_timeout_seconds)
    if args.http_timeout_seconds <= 0:
        raise ProjectXProviderCanaryError("http-timeout-seconds must be positive")
    if args.command == "execute-limit-canary" and not args.scope_file:
        raise ProjectXProviderCanaryError("execute-limit-canary requires --scope-file")
    if args.command == "preflight" and args.scope_file:
        raise ProjectXProviderCanaryError("preflight does not accept a scope file")
    return args


def run(args: argparse.Namespace) -> int:
    client = LoopbackProviderClient(args.base_url, timeout_seconds=args.http_timeout_seconds)
    writer = EvidenceWriter(Path(args.evidence_root), args.run_id)
    scope = read_scope_file(args.scope_file) if args.scope_file else None
    try:
        preflight = evaluate_preflight(
            status=client.get("/broker/provider/status"),
            open_orders=client.get("/broker/orders/open"),
            positions=client.get("/broker/account/positions"),
            run_id=args.run_id,
            scope=scope,
        )
        writer.event("provider_preflight_passed", preflight.payload())
        if args.command == "preflight":
            result = {
                "schemaVersion": 1,
                "runId": args.run_id,
                "status": "passed",
                "completedAt": _utc_now().isoformat(),
                **preflight.payload(),
                "mutationsAttempted": False,
            }
            writer.summary(result)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        if scope is None:
            raise ProjectXProviderCanaryError("validated scope is required")
        result = execute_limit_canary(
            client=client,
            writer=writer,
            run_id=args.run_id,
            scope=scope,
            preflight=preflight,
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["status"] == "passed" else 2
    except ProjectXProviderCanaryError as exc:
        result = {
            "schemaVersion": 1,
            "runId": args.run_id,
            "status": "failed",
            "completedAt": _utc_now().isoformat(),
            "mutationsAttempted": False,
            "failures": [str(exc)],
        }
        writer.summary(result)
        writer.event("provider_canary_failed", result)
        print(f"ProjectX provider canary failed: {exc}", file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except ProjectXProviderCanaryError as exc:
        print(f"ProjectX provider canary failed: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
