"""Select an existing manual lifecycle independently of protection display."""
import ast
import asyncio
import math
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def resolver():
    # Exercise the production selector with in-memory account, tick and lot
    # fixtures; no cache connection, broker, or actual order I/O.
    from src.risk_service import strategy_positions

    path = Path("src/risk_service/position_protection.py")
    module = ast.parse(path.read_text())
    node = next(n for n in module.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "editable_position")
    ns = dict(
        math=math, datetime=datetime, timezone=timezone, sha256=sha256,
        GlobalRiskCache=lambda manager: manager, PositionRiskContext=strategy_positions.PositionRiskContext,
        editable=lambda context, record: bool(context.position_lifecycle_id),
        __name__="src.risk_service.position_protection", __package__="src.risk_service",
    )
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), ns)
    return ns["editable_position"]


def cases(qty=-1, owners=("MANUAL",)):
    from src.risk_service import strategy_positions

    now = datetime.now(timezone.utc)
    rows = [SimpleNamespace(position_owner_id=owner, position_lifecycle_id=str(i), quantity=qty,
                            position_opened_at=now, position_entry_links=("order",), market_price=120, symbol="MNQ")
            for i, owner in enumerate(owners)]
    broker = SimpleNamespace(symbol="MNQ", contract_id=42, sec_type="FUT",
                             account="example", quantity=qty, avg_cost=120, local_symbol="MNQZ6")
    tick = SimpleNamespace(contract_id=42, best_live_price_with_source=lambda **_: (120, "tick"),
                           risk_market_context_fields=lambda _: {"market_timestamp": now})
    service = SimpleNamespace(
        _redis_manager=SimpleNamespace(scope_identity=AsyncMock(return_value={
            "broker_account_id": "profile", "account_fingerprint": sha256(b"example").hexdigest()
        })),
        refresh_positions_from_account=AsyncMock(return_value=[broker]),
        _state_store=SimpleNamespace(get_price=AsyncMock(return_value=tick)),
        settings=SimpleNamespace(price_ticker_stale_seconds=5, price_account_stale_seconds=5),
        _ensure_spec_position_management_for_context=AsyncMock(),
        _resolve_spec_exit_record_for_position=lambda *_a, **_kw: "manual",
    )
    return service, rows, strategy_positions


@pytest.mark.parametrize(
    "owners,submitted,error",
    [(("MANUAL",), -1, None), (("MANUAL",), 1, "position_quantity_changed"),
     (("AUTO",), -1, "position_protection_single_manual_lifecycle_required"),
     (("MANUAL", "AUTO"), -1, "position_protection_single_manual_lifecycle_required"),
     ((), -1, "position_protection_single_manual_lifecycle_required"),
     (("MANUAL",), 0, "position_protection_quantity_required")],
)
def test_manual_selector_does_not_require_saved_protection(monkeypatch, owners, submitted, error):
    service, rows, module = cases(owners=owners)
    source = AsyncMock(return_value=rows)
    monkeypatch.setattr(module, "contexts", source)
    result = resolver()(
        service, symbol="MNQ", contract_id=42, position_id=None, broker_account_id="profile",
        expected_position_quantity=submitted)
    if error:
        with pytest.raises(ValueError, match=error):
            asyncio.run(result)
    else:
        _, selected, security_type = asyncio.run(result)
        assert selected is rows[0] and security_type == "FUT"
        assert source.call_args.kwargs == {"refresh": True}


@pytest.mark.parametrize("field,prices", [("sl", (123, 125)), ("tp", (116, 115))])
def test_first_save_and_update_use_same_risk_storage_and_leave_other_level(monkeypatch, field, prices):
    # Run the production route function and production lifecycle selector, with
    # fixture-only market/ledger observations and a recorded in-memory Risk store.
    service, rows, module = cases()
    monkeypatch.setattr(module, "contexts", AsyncMock(return_value=rows))
    disk = {}
    class Store:
        routing = AsyncMock(return_value=("fixture", "broker_stp"))
        confirmed = staticmethod(lambda _: None)
        schedule = staticmethod(lambda *_: None)

        async def save_level(self, context, key, price):
            disk[(context.position_lifecycle_id, key)] = price
    service._position_protection = Store()
    service.publish_exit_summary_snapshot = AsyncMock()
    import sys
    from fastapi import Request
    from src.position_exit_level_contract import PositionExitLevelUpdate
    monkeypatch.setitem(sys.modules, "src.risk_service.position_protection",
                        SimpleNamespace(editable_position=resolver(), is_copilot_protection=lambda _: False))
    path = Path("src/risk_service/routes/exit_engine.py")
    original = ast.parse(path.read_text())
    fn = next(n for n in original.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "update_position_exit_level")
    fn.decorator_list = []
    ns = dict(Request=Request, PositionExitLevelUpdate=PositionExitLevelUpdate,
              resolve_min_price_increment=lambda *_: 0.25, _get_service=lambda _: service)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
    for price in prices:
        payload = PositionExitLevelUpdate(symbol="MNQ", contract_id=42, position_scope="manual_net",
                                          expected_position_quantity=-1, field=field, price=price)
        receipt = asyncio.run(ns["update_position_exit_level"](None, payload, "profile"))
        assert receipt["position_id"] == rows[0].position_lifecycle_id
        assert receipt["position_scope"] == "manual_net"
        assert receipt["desired_price"] == price
        assert receipt["stop_loss_execution"] == "broker_stp"
        assert disk == {(rows[0].position_lifecycle_id, field): price}
