from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_routes import router
from src.broker_runner.account_service import BrokerAccountProfileService


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "wrong", "secret"])
@pytest.mark.parametrize("exists", [False, True])
async def test_identity_route_requires_internal_auth_and_filters_output(token, exists):
    repo = SimpleNamespace(account_with_profile=AsyncMock(return_value={
        "id": "account", "profile_id": "inactive-profile", "broker_account_ref": "PRIVATE",
        "balance": "PRIVATE", "secrets": "PRIVATE",
    } if exists else None))
    app = FastAPI()
    app.include_router(router)
    app.state.broker_admin_api_token = "secret"
    app.state.broker_account_profile_service = BrokerAccountProfileService(repo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runner") as client:
        response = await client.get("/broker/admin/accounts/account/identity", headers={
            "X-Broker-Admin-Token": token,
        } if token else {})
    if token != "secret":
        assert response.status_code == 401
        repo.account_with_profile.assert_not_awaited()
    else:
        repo.account_with_profile.assert_awaited_once_with("account")
        assert response.status_code == (200 if exists else 404)
        if exists:
            assert response.json() == {"broker_account_id": "account", "profile_id": "inactive-profile"}
    assert "PRIVATE" not in response.text


@pytest.mark.asyncio
async def test_membership_lookup_uses_single_parameterized_join_excluding_deleted_records():
    repository = object.__new__(BrokerAccountRepository)
    repository.fetch_one = AsyncMock(return_value=None)
    assert await repository.account_with_profile("untrusted' OR 1=1") is None
    repository.fetch_one.assert_awaited_once()
    sql, params = repository.fetch_one.call_args.args
    assert params == ("untrusted' OR 1=1",)
    assert "untrusted" not in sql
    assert "JOIN broker_adapter_profiles p ON p.id = a.profile_id" in sql
    assert "a.id = ?" in sql
    assert "a.deleted_at IS NULL" in sql
    assert "p.deleted_at IS NULL" in sql
