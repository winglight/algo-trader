from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.server.security import AuthenticatedUser
from src.strategy.routes import _assert_intent_authorized


def _request_with_roles(trader_roles: tuple[str, ...], admin_roles: tuple[str, ...]):
    settings = SimpleNamespace(
        intent_trader_roles=trader_roles,
        intent_admin_roles=admin_roles,
    )
    app = SimpleNamespace(state=SimpleNamespace(strategy_settings=settings))
    return SimpleNamespace(app=app)


def _user(*roles: str) -> AuthenticatedUser:
    now = datetime.now(timezone.utc)
    return AuthenticatedUser(
        username="tester",
        roles=tuple(roles),
        issued_at=now,
        expires_at=now + timedelta(minutes=30),
    )


def test_intent_rbac_allows_trader_for_pause() -> None:
    request = _request_with_roles(("trader", "admin"), ("admin",))
    _assert_intent_authorized(request, _user("trader"), "PAUSE_ENTRY")


def test_intent_rbac_blocks_trader_for_flatten() -> None:
    request = _request_with_roles(("trader", "admin"), ("admin",))
    with pytest.raises(HTTPException) as exc:
        _assert_intent_authorized(request, _user("trader"), "FLATTEN")
    assert exc.value.status_code == 403


def test_intent_rbac_allows_admin_for_flatten() -> None:
    request = _request_with_roles(("trader", "admin"), ("admin",))
    _assert_intent_authorized(request, _user("admin"), "FLATTEN")
