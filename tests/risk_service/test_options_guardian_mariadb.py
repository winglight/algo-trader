"""Designed PREPARED/lease/control/recovery flow with real Risk and Orders storage."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExecutionSpec
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import OptionProtectionClient, ProtectionCloseRequest, ProtectionTighten
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.options_leases import OptionWriterLeaseRepository
from src.orders.options_lease_service import OptionWriterLeaseService
from src.orders.routes.options_leases import router as lease_router
from src.risk_service.options_protection import OptionProtectionRepository
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.routes.options_protection import router as protection_router
from tests.risk_service.test_exposure_repository_mariadb import database, request
from ati_shared_sdk.common.change_workers import notifying_sessions
from tests.options_change_fixture import MemoryChangeSignals

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


def test_prepared_session_renews_independently_and_recovers_original_controls():
    async def scenario():
        async with database() as (exposure, scope, now, sessions):
            sql = (ROOT / "data/algo_trader.sql").read_text()
            async with sessions() as session:
                await session.execute(re.search(r"CREATE TABLE IF NOT EXISTS option_order_account \([\s\S]*?\n\) ENGINE=InnoDB;", sql).group())
                for suffix in ("WRITER_LEASES", "PROTECTION"):
                    block = sql.split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN")[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END")[0]
                    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                    for statement in block.split(";"):
                        if statement.strip(): await session.execute(statement)
            target = ExecutionTarget(**scope.model_dump(), profile_id="profile", expected_generation=7)
            data = deepcopy(json.loads((ROOT / "tests/orders/fixtures/options-journal.json").read_text())["spec"])
            data["execution_target"] = target.model_dump(mode="json")
            data["basket_id"] = scope.account_id
            for binding in data["bindings"]:
                binding.update(profile_id=target.profile_id, generation=target.expected_generation)
            spec = OptionExecutionSpec.model_validate(data)
            auth = OptionServiceAuth({"risk": "r" * 32, "options": "o" * 32})
            orders_app, risk_app = FastAPI(), FastAPI()
            for app in (orders_app, risk_app):
                app.state.options_service_auth = auth
                app.add_exception_handler(OptionDomainError, option_error_response)
            orders_app.state.option_writer_service = OptionWriterLeaseService(OptionWriterLeaseRepository(sessions), SimpleNamespace(guard=AsyncMock()))
            orders_app.include_router(lease_router)
            signals = MemoryChangeSignals()
            exposure.sessions = notifying_sessions(sessions, signals)
            protection = OptionProtectionRepository(exposure)
            risk_app.state.option_protection_repository = protection
            risk_app.include_router(protection_router)
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_app), base_url="http://orders") as orders_http, httpx.AsyncClient(transport=httpx.ASGITransport(app=risk_app), base_url="http://risk") as risk_http:
                    orders = OptionOrdersClient("http://orders", service_token="r" * 32, client=orders_http)
                    client = OptionProtectionClient("http://risk", service_token="o" * 32, client=risk_http)
                    guardian = OptionGuardian(protection, orders=orders, instance_id="guardian-a")
                    estimate = request(scope, owner_id=scope.account_id + "-round")
                    receipt = await guardian.prepare(estimate, spec, orders_checkpoint="orders-0")
                    identity = receipt["protection"]["session"]["protection_session_id"]
                    state = await client.get(identity, target)
                    assert state.session.status == "PREPARED" and state.session.guardian_epoch == 1
                    assert receipt["reservation"]["status"] == "HELD"
                    assert await guardian.prepare(estimate, spec, orders_checkpoint="orders-0") == receipt
                    hints = list(signals.events)
                    await guardian.heartbeat(state)
                    assert signals.events == hints, 'Lease keepalives must not wake downstream financial reads'
                    original_expiry = state.session.lease_expires_at
                    await guardian.run_once()
                    state = await client.get(identity, target)
                    assert state.session.lease_expires_at > original_expiry
                    assert state.close_reason == "TIME" and state.last_evaluation.reason == "DUE_AT"
                    progress_count = sum(topic == 'risk.options.progress' for topic, _ in signals.events)
                    await guardian.run_once()
                    assert sum(topic == 'risk.options.progress' for topic, _ in signals.events) == progress_count
                    state = await client.get(identity, target)
                    stop = ProtectionTighten(context=target, command_id="tighten", expected_version=state.session.resource_version,
                        new_stop_value=decimal_string(decimal_value(state.session.effective_stop_value) + 1), reason="user control")
                    tightened = await client.tighten(identity, stop)
                    assert tightened.session.effective_stop_value == stop.new_stop_value
                    assert await client.tighten(identity, stop) == tightened
                    # A lease/input tick after UI read cannot reject a reduction
                    # intent; its current quantity and price are resolved later.
                    await guardian.run_once()
                    close = ProtectionCloseRequest(context=target, command_id="close", expected_version=tightened.session.resource_version, reason="USER")
                    requested = await client.request_close(identity, close)
                    assert ('risk.options.command', scope.key) in signals.events
                    assert requested.session.status == "EXIT_REQUESTED" and requested.active_close_intent_id
                    assert await client.request_close(identity, close) == requested
                    blocked = await protection.input_failure(identity, target, owner=guardian.instance_id,
                        epoch=requested.session.guardian_epoch, reason='PRICE_POLICY_EXCEEDED')
                    assert blocked.session.status == 'EXIT_REQUESTED'
                    assert {'PRICE_POLICY_EXCEEDED','EXIT_BLOCKED_PRICE'} <= set(blocked.health_reasons)
                    assert blocked.active_close_intent_id == requested.active_close_intent_id
                    assert blocked.session.actual_legs == requested.session.actual_legs
                    assert blocked.close_authorization is None
                    new_repository = OptionProtectionRepository(exposure)
                    restarted = OptionGuardian(new_repository, orders=orders, instance_id="guardian-b")
                    with pytest.raises(OptionDomainError, match="WRITER_LEASE_BUSY"):
                        await restarted.heartbeat(requested)
                    async with sessions() as session:
                        await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id", {"id": identity})
                    await restarted.run_once()
                    recovered = await new_repository.get(identity, target)
                    assert (recovered.session.status, recovered.session.guardian_epoch) == ("RECOVERING", 2)
                    assert recovered.active_close_intent_id == requested.active_close_intent_id
                    assert recovered.session.effective_stop_value == tightened.session.effective_stop_value
                    with pytest.raises(OptionDomainError, match="WRITER_FENCED"):
                        await guardian.heartbeat(requested)
                    assert (await exposure.get(scope, receipt["reservation"]["reservation_id"]))["status"] == "HELD"
            finally:
                async with sessions() as session:
                    for table in ("option_protection_command", "option_protection_session", "option_writer_command", "option_writer_outbox", "option_writer_lease", "option_order_account"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": scope.key})
    asyncio.run(scenario())
