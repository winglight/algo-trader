#!/usr/bin/env python3
"""Fail-closed Phase 8 broker E2E acceptance driver.

The driver is deliberately step based.  It never waits for or guesses a trading
outcome, never polls switch operations, and never accepts credentials on the
command line.  Mutating commands require the approval flags frozen in the
Phase 8 implementation plan.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from uuid import uuid4


RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PAPER_SYMBOLS = frozenset({"AAPL", "SPY", "TSLA"})
ROUND_TRIP_SYMBOLS = frozenset({"AAPL", "SPY"})
SWITCH_TARGETS = frozenset({"sim", "alpaca_paper", "ibkr_paper"})
TERMINAL_SWITCH_STATUSES = frozenset(
    {"blocked", "completed", "failed_rolled_back", "failed_manual_intervention"}
)
SENSITIVE_KEY_PARTS = ("password", "secret", "token", "credential", "authorization")
ACCOUNT_KEY_PARTS = ("account", "acct_number", "acctnumber")


class Phase8Error(RuntimeError):
    """Raised for a fail-closed Phase 8 validation error."""


class ApiError(Phase8Error):
    def __init__(self, status: int, payload: Any) -> None:
        self.status = int(status)
        self.payload = payload
        super().__init__(f"HTTP {status}: {_safe_error_message(payload)}")


def _safe_error_message(payload: Any) -> str:
    if isinstance(payload, Mapping):
        detail = payload.get("detail")
        if isinstance(detail, Mapping):
            return str(detail.get("code") or detail.get("message") or "request failed")
        if isinstance(detail, str):
            return detail
    return "request failed"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_run_id(run_id: str) -> str:
    raw = str(run_id or "")
    value = raw.strip()
    if raw != value or not RUN_ID_PATTERN.fullmatch(value):
        raise Phase8Error("run-id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    return value


def read_secret_file(path_value: str) -> str:
    path = Path(path_value).expanduser()
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise Phase8Error("credential file is unavailable") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise Phase8Error("credential file must be a regular non-symlink file")
    mode = stat.S_IMODE(metadata.st_mode)
    if mode not in {0o400, 0o600}:
        raise Phase8Error("credential file mode must be 0400 or 0600")
    try:
        value = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise Phase8Error("credential file cannot be read") from exc
    lines = value.splitlines()
    if len(lines) != 1 or not lines[0]:
        raise Phase8Error("credential file must contain exactly one non-empty line")
    if len(lines[0]) > 4096:
        raise Phase8Error("credential file value is unexpectedly large")
    return lines[0]


def account_fingerprint(value: Any, run_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}\0{value}".encode("utf-8")).hexdigest()
    return f"account_fp:{digest[:12]}"


def sanitize(value: Any, run_id: str, *, key: str = "") -> Any:
    normalized_key = key.replace("-", "_").lower()
    if any(part in normalized_key for part in SENSITIVE_KEY_PARTS):
        return "[REDACTED]"
    if (
        not isinstance(value, (Mapping, list, tuple))
        and any(part == normalized_key or normalized_key.endswith(f"_{part}") for part in ACCOUNT_KEY_PARTS)
    ):
        if value in (None, ""):
            return value
        return account_fingerprint(value, run_id)
    if isinstance(value, Mapping):
        return {str(item_key): sanitize(item, run_id, key=str(item_key)) for item_key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(item, run_id) for item in value]
    return value


class EvidenceRecorder:
    def __init__(self, root: Path, run_id: str) -> None:
        self.run_id = _validate_run_id(run_id)
        self.directory = root.expanduser().resolve() / self.run_id
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        self.path = self.directory / "evidence.jsonl"
        if not self.path.exists():
            self.path.touch(mode=0o600)
        os.chmod(self.path, 0o600)

    def emit(self, event: str, payload: Any) -> None:
        record = {
            "timestamp": _utc_now(),
            "run_id": self.run_id,
            "event": str(event),
            "payload": sanitize(payload, self.run_id),
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        os.chmod(self.path, 0o600)

    def submitted_order_ids(self) -> set[int]:
        result: set[int] = set()
        if not self.path.exists():
            return result
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("event") not in {"limit_order_submitted", "market_order_submitted"}:
                continue
            payload = record.get("payload") or {}
            order = payload.get("order") if isinstance(payload, Mapping) else None
            if isinstance(order, Mapping):
                try:
                    result.add(int(order.get("id")))
                except (TypeError, ValueError):
                    pass
        return result


@dataclass
class ApiClient:
    base_url: str
    username: str
    password: str
    timeout: float = 20.0
    token: str | None = None

    def __post_init__(self) -> None:
        parsed = urlparse(self.base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise Phase8Error("Phase 8 driver only permits loopback HTTP endpoints")
        self.base_url = self.base_url.rstrip("/")

    def login(self) -> None:
        payload = self.request(
            "POST",
            "/api/login",
            body={"username": self.username, "password": self.password},
            authenticated=False,
        )
        if not isinstance(payload, Mapping) or not str(payload.get("access_token") or ""):
            raise Phase8Error("login response did not contain an access token")
        self.token = str(payload["access_token"])

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        authenticated: bool = True,
    ) -> Any:
        request_headers = {"Accept": "application/json", **dict(headers or {})}
        if authenticated:
            if not self.token:
                raise Phase8Error("API client is not authenticated")
            request_headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(dict(body)).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.base_url}{path}",
            data=data,
            headers=request_headers,
            method=method.upper(),
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                payload = None
            raise ApiError(exc.code, payload) from exc
        except (URLError, TimeoutError) as exc:
            raise Phase8Error("loopback API request failed") from exc
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise Phase8Error("API returned a non-JSON response") from exc


def _items(payload: Any, key: str) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        payload = payload.get(key) or payload.get("items") or []
    if not isinstance(payload, Sequence) or isinstance(payload, (str, bytes, Mapping)):
        return []
    return [item for item in payload if isinstance(item, Mapping)]


def position_quantity(payload: Any, symbol: str) -> float:
    target = symbol.strip().upper()
    total = 0.0
    for item in _items(payload, "positions"):
        if str(item.get("symbol") or "").strip().upper() != target:
            continue
        try:
            total += float(item.get("position", item.get("quantity", item.get("qty", 0))) or 0)
        except (TypeError, ValueError):
            raise Phase8Error(f"position quantity for {target} is invalid")
    return total


def latest_price(payload: Any) -> float:
    if not isinstance(payload, Mapping):
        raise Phase8Error("latest-price response is invalid")
    for key in ("price", "last", "last_price", "close"):
        try:
            value = float(payload.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    raise Phase8Error("latest-price response has no positive price")


def require_paper_approval(args: argparse.Namespace) -> None:
    if not bool(getattr(args, "paper_orders_approved", False)):
        raise Phase8Error("Paper mutation requires --paper-orders-approved")
    reference = str(getattr(args, "approval_reference", "") or "").strip()
    if not reference:
        raise Phase8Error("Paper mutation requires --approval-reference")


def require_switch_approval(args: argparse.Namespace) -> None:
    if not bool(getattr(args, "switches_approved", False)):
        raise Phase8Error("adapter activation requires --switches-approved")
    if not str(getattr(args, "approval_reference", "") or "").strip():
        raise Phase8Error("adapter activation requires --approval-reference")


def _runtime(client: ApiClient) -> Mapping[str, Any]:
    payload = client.request("GET", "/runtime/broker-adapters")
    if not isinstance(payload, Mapping):
        raise Phase8Error("broker runtime response is invalid")
    return payload


def _positions(client: ApiClient) -> Any:
    return client.request("GET", "/account/positions")


def _open_orders(client: ApiClient) -> Any:
    query = urlencode(
        [
            ("page", "1"),
            ("page_size", "200"),
            ("status", "PendingSubmit"),
            ("status", "PreSubmitted"),
            ("status", "Submitted"),
        ]
    )
    return client.request("GET", f"/orders?{query}")


def command_baseline(client: ApiClient, recorder: EvidenceRecorder) -> None:
    runtime = _runtime(client)
    positions = _positions(client)
    orders = _open_orders(client)
    system = client.request("GET", "/system/info")
    payload = {"runtime": runtime, "positions": positions, "open_orders": orders, "system": system}
    recorder.emit("baseline", payload)
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_activate(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    require_switch_approval(args)
    target = str(args.target).strip()
    if target not in SWITCH_TARGETS:
        raise Phase8Error("target is not in the approved adapter allowlist")
    runtime = _runtime(client)
    if bool(runtime.get("gate_active")):
        raise Phase8Error("broker switch gate is already active")
    if str(runtime.get("active_profile_id") or "") == target:
        raise Phase8Error("target adapter is already active")
    idempotency_key = f"phase8-{recorder.run_id}-{target}-{uuid4().hex[:10]}"
    payload = client.request(
        "POST",
        f"/runtime/broker-adapters/{target}/activate",
        body={},
        headers={"Idempotency-Key": idempotency_key},
    )
    recorder.emit("switch_requested", {"target": target, "operation": payload})
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_validate_target(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    target = str(args.target).strip()
    if target not in SWITCH_TARGETS:
        raise Phase8Error("target is not in the approved adapter allowlist")
    payload = client.request("POST", f"/runtime/broker-adapters/{target}/validate", body={})
    recorder.emit("target_validated", {"target": target, "result": payload})
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_operation(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    operation_id = str(args.operation_id).strip()
    if not operation_id.startswith("bsw_"):
        raise Phase8Error("operation-id is invalid")
    payload = client.request("GET", f"/runtime/broker-adapter-switches/{operation_id}")
    status_value = str(payload.get("status") or "") if isinstance(payload, Mapping) else ""
    if args.expect and status_value != args.expect:
        raise Phase8Error(f"switch status is {status_value or 'unknown'}, expected {args.expect}")
    recorder.emit("switch_reconciled", payload)
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_limit(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    require_paper_approval(args)
    symbol = str(args.symbol).upper()
    if symbol not in ROUND_TRIP_SYMBOLS:
        raise Phase8Error("limit-cancel symbol must be AAPL or SPY")
    runtime = _runtime(client)
    if str(runtime.get("active_profile_id") or "") != "alpaca_paper":
        raise Phase8Error("Alpaca Paper must be active")
    if position_quantity(_positions(client), symbol) != 0:
        raise Phase8Error(f"{symbol} position must be zero before limit-cancel test")
    market_payload = client.request("GET", f"/market/price/latest?{urlencode({'symbol': symbol})}")
    market_price = latest_price(market_payload)
    limit_value = float(args.limit_price)
    if limit_value <= 0 or limit_value > market_price * 0.5:
        raise Phase8Error("BUY limit price must be positive and no more than 50% of latest price")
    client_order_id = f"p8-{recorder.run_id[:20]}-{symbol.lower()}-lmt-{uuid4().hex[:8]}"
    body = {
        "symbol": symbol,
        "side": "BUY",
        "quantity": 1,
        "order_type": "LMT",
        "limit_price": limit_value,
        "tif": "DAY",
        "sec_type": "STK",
        "currency": "USD",
        "outsideRth": False,
        "client_order_id": client_order_id,
        "command_id": client_order_id,
        "notes": f"phase8:{recorder.run_id}:limit-cancel",
    }
    payload = client.request("POST", "/orders", body=body)
    recorder.emit(
        "limit_order_submitted",
        {"symbol": symbol, "quantity": 1, "latest_price": market_price, "limit_price": limit_value, **dict(payload or {})},
    )
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_market(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    require_paper_approval(args)
    symbol = str(args.symbol).upper()
    side = str(args.side).upper()
    if symbol not in PAPER_SYMBOLS or side not in {"BUY", "SELL"}:
        raise Phase8Error("market order is outside the approved symbol/side allowlist")
    if symbol == "TSLA" and side != "SELL":
        raise Phase8Error("TSLA is approved only for selling an existing one-share long")
    runtime = _runtime(client)
    if str(runtime.get("active_profile_id") or "") != "alpaca_paper":
        raise Phase8Error("Alpaca Paper must be active")
    quantity = position_quantity(_positions(client), symbol)
    if side == "BUY" and (symbol not in ROUND_TRIP_SYMBOLS or quantity != 0):
        raise Phase8Error(f"{symbol} BUY requires an approved round-trip symbol with zero position")
    if side == "SELL" and quantity != 1:
        raise Phase8Error(f"{symbol} SELL requires a confirmed long position of exactly 1 share")
    client_order_id = f"p8-{recorder.run_id[:20]}-{symbol.lower()}-{side.lower()}-{uuid4().hex[:8]}"
    body = {
        "symbol": symbol,
        "side": side,
        "quantity": 1,
        "order_type": "MKT",
        "tif": "DAY",
        "sec_type": "STK",
        "currency": "USD",
        "outsideRth": False,
        "client_order_id": client_order_id,
        "command_id": client_order_id,
        "notes": f"phase8:{recorder.run_id}:market-{side.lower()}",
    }
    payload = client.request("POST", "/orders", body=body)
    recorder.emit(
        "market_order_submitted",
        {"symbol": symbol, "side": side, "quantity": 1, "position_before": quantity, **dict(payload or {})},
    )
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_cancel(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    require_paper_approval(args)
    try:
        order_id = int(args.order_id)
    except (TypeError, ValueError) as exc:
        raise Phase8Error("order-id must be an integer") from exc
    if order_id not in recorder.submitted_order_ids():
        raise Phase8Error("refusing to cancel an order not created by this run-id")
    query = urlencode({"reason": f"phase8:{recorder.run_id}:approved-cancel", "wait_for_identifier": "true"})
    payload = client.request("DELETE", f"/orders/{order_id}?{query}")
    recorder.emit("order_cancel_requested", {"order_id": order_id, **dict(payload or {})})
    print(json.dumps(sanitize(payload, recorder.run_id), ensure_ascii=False, indent=2))


def command_future_rejection(client: ApiClient, recorder: EvidenceRecorder, args: argparse.Namespace) -> None:
    require_paper_approval(args)
    runtime = _runtime(client)
    if str(runtime.get("active_profile_id") or "") != "alpaca_paper":
        raise Phase8Error("Alpaca Paper must be active")
    client_order_id = f"p8-{recorder.run_id[:20]}-mnq-reject-{uuid4().hex[:8]}"
    body = {
        "symbol": "MNQ",
        "side": "BUY",
        "quantity": 1,
        "order_type": "MKT",
        "sec_type": "FUT",
        "currency": "USD",
        "client_order_id": client_order_id,
        "command_id": client_order_id,
        "notes": f"phase8:{recorder.run_id}:capability-rejection",
    }
    try:
        payload = client.request("POST", "/orders", body=body)
    except ApiError as exc:
        if exc.status not in {400, 409, 422}:
            raise
        recorder.emit("future_order_rejected", {"status": exc.status, "response": exc.payload})
        print(json.dumps(sanitize({"status": exc.status, "response": exc.payload}, recorder.run_id), ensure_ascii=False, indent=2))
        return
    recorder.emit("future_order_unexpectedly_accepted", payload)
    raise Phase8Error("MNQ future order was unexpectedly accepted")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5173")
    parser.add_argument("--username", default="ati-guest")
    parser.add_argument("--admin-password-file", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--evidence-root", default="logs/phase8")
    parser.add_argument("--approval-reference", default="")
    parser.add_argument("--paper-orders-approved", action="store_true")
    parser.add_argument("--switches-approved", action="store_true")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("baseline")
    validate_target = subparsers.add_parser("validate-target")
    validate_target.add_argument("--target", required=True, choices=sorted(SWITCH_TARGETS))
    activate = subparsers.add_parser("activate")
    activate.add_argument("--target", required=True, choices=sorted(SWITCH_TARGETS))
    operation = subparsers.add_parser("operation")
    operation.add_argument("--operation-id", required=True)
    operation.add_argument("--expect", choices=sorted(TERMINAL_SWITCH_STATUSES))
    limit_order = subparsers.add_parser("submit-limit")
    limit_order.add_argument("--symbol", required=True, choices=sorted(ROUND_TRIP_SYMBOLS))
    limit_order.add_argument("--limit-price", required=True, type=float)
    market_order = subparsers.add_parser("submit-market")
    market_order.add_argument("--symbol", required=True, choices=sorted(PAPER_SYMBOLS))
    market_order.add_argument("--side", required=True, choices=("BUY", "SELL"))
    cancel = subparsers.add_parser("cancel")
    cancel.add_argument("--order-id", required=True)
    subparsers.add_parser("future-rejection")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        run_id = _validate_run_id(args.run_id)
        password = read_secret_file(args.admin_password_file)
        recorder = EvidenceRecorder(Path(args.evidence_root), run_id)
        client = ApiClient(args.base_url, args.username, password)
        client.login()
        commands = {
            "baseline": lambda: command_baseline(client, recorder),
            "validate-target": lambda: command_validate_target(client, recorder, args),
            "activate": lambda: command_activate(client, recorder, args),
            "operation": lambda: command_operation(client, recorder, args),
            "submit-limit": lambda: command_limit(client, recorder, args),
            "submit-market": lambda: command_market(client, recorder, args),
            "cancel": lambda: command_cancel(client, recorder, args),
            "future-rejection": lambda: command_future_rejection(client, recorder, args),
        }
        commands[args.command]()
        return 0
    except Phase8Error as exc:
        print(f"Phase 8 validation failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
