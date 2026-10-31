"""Real fee service/SDK/HTTP over isolated SQLite bookkeeping (no broker/DB service).

SQLite exercises the scope SQL and receipt persistence. Only MariaDB lock syntax
is translated; collector financial projection and fill-view authority are mocks.
MariaDB locking/isolation requires the separate integration test environment.
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.account_evidence import AccountFeeEvidence, account_key
from ati_shared_sdk.common.options.account_fees import AccountFeePage
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.fee_allocation import (
    FeeAllocationRequest,
    PendingFeeQuery,
    LegacyFeeAllocationRequest,
)
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand, Fill, FeeRevision
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.orders.options_fee_review import OptionFeeReviewService, retained
from src.orders.routes.options_fees import router

FIXTURE = json.loads((Path(__file__).parent / "fixtures/options-journal.json").read_text())


class Database:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.create_function("JSON_UNQUOTE", 1, lambda value: value)
        self.db.create_function("UTC_TIMESTAMP", 1, lambda _: "2026-10-31 00:00:00")
        for ddl in [
            "option_order_account(account_key PRIMARY KEY,broker,environment,account_id,account_sequence,updated_at)",
            "option_order_group(group_id PRIMARY KEY,account_key,basket_id,payload_hash,request)",
            "option_execution_identity(account_key,fill_id,revision,broker_execution_id,contract_id,order_fill_id,payload_hash,payload)",
            "option_account_fee_receipt(account_key,fee_key,source_cursor,fee_payload,fee_hash,account_page,page_hash,state,reason,fill_id,fee_revision,allocation_payload,allocation_hash)",
            "option_fee_revision(account_key,fill_id,revision)",
            "option_account_fee_review(account_key,command_id,request_hash,receipt,receipt_hash)",
            "option_fee_review_command(command_id PRIMARY KEY,request_hash)",
        ]:
            self.db.execute("CREATE TABLE " + ddl)

    @asynccontextmanager
    async def sessions(self):
        try:
            yield self
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    async def execute(self, sql, params=None):
        sql = (
            sql.replace(" FOR UPDATE", "")
            .replace("ON DUPLICATE KEY UPDATE account_key=account_key", "ON CONFLICT DO NOTHING")
            .replace("ON DUPLICATE KEY UPDATE command_id=command_id", "ON CONFLICT DO NOTHING")
        )
        if "information_schema.tables" in sql:
            values = [{"base_present": 1, "command_present": 0, "index_present": 0}]
        elif sql.strip().startswith(
            "CREATE TABLE IF NOT EXISTS option_fee_review_command"
        ) or sql.strip().startswith("ALTER TABLE option_account_fee_review"):
            values = []
        elif sql.strip() == "SELECT UTC_TIMESTAMP(6) AS now":
            values = [{"now": datetime(2026, 10, 31)}]
        else:
            values = [dict(row) for row in self.db.execute(sql, params or {})]
        return N(
            mappings=lambda: N(all=lambda: values, first=lambda: values[0] if values else None)
        )

    def add_execution(self, suffix="", basket="basket"):
        wire = deepcopy(FIXTURE["commands"][0])
        group = wire["order_group"]
        group["execution_target"]["account_id"] = "historical" + suffix
        group["order_group_id"] = "group" + suffix
        group["basket_id"] = basket
        wire["payload_hash"] = content_hash("OptionOrderGroupCommand", wire)
        command = OptionOrderGroupCommand.model_validate(wire)
        target = command.order_group.execution_target
        key = account_key(target)
        leg = command.order_group.legs[0]
        fill = Fill(
            fill_id="fill" + suffix,
            broker_execution_id="native" + suffix,
            revision=1,
            order_group_id=group["order_group_id"],
            leg_id=leg.leg_id,
            contract_id=leg.contract_id,
            side=leg.side,
            contracts=1,
            price="1",
            multiplier=100,
            effective_at="2026-10-05T14:00:00Z",
            source=target.broker,
            is_bust=False,
        )
        fill_wire = fill.model_dump(mode="json")
        self.db.execute(
            "INSERT INTO option_order_group VALUES (?,?,?,?,?)",
            (group["order_group_id"], key, basket, wire["payload_hash"], json.dumps(wire)),
        )
        self.db.execute(
            "INSERT INTO option_execution_identity VALUES (?,?,?,?,?,?,?,?)",
            (
                key,
                fill.fill_id,
                1,
                fill.broker_execution_id,
                fill.contract_id,
                1,
                digest(fill_wire),
                json.dumps(fill_wire),
            ),
        )
        self.db.commit()
        return target, fill

    def add_fee(self, target, cursor=1):
        fee = AccountFeeEvidence(
            source="fixture",
            activity_id=target.account_id + str(cursor),
            fee_subtype="adjustment",
            fee_cash="1",
            currency="USD",
            effective_at=None,
            effective_date="2026-10-05",
            broker_execution_id=None,
            raw_ref="fixture-statement",
        )
        page = AccountFeePage(
            execution_target=target,
            checkpoint="a" * 64,
            fees=[
                dict(cursor=cursor, fee_key=fee.fee_key, fee=fee, allocation_status="UNALLOCATED")
            ],
            next_cursor=cursor,
            has_more=False,
            source_complete=True,
            quality_reasons=[],
        )
        f, p = fee.model_dump(mode="json"), page.model_dump(mode="json")
        self.db.execute(
            "INSERT INTO option_account_fee_receipt VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                account_key(target),
                fee.fee_key,
                cursor,
                json.dumps(f),
                digest(f),
                json.dumps(p),
                digest(p),
                "PENDING",
                None,
                None,
                None,
                None,
                None,
            ),
        )
        self.db.commit()
        return fee


def setup():
    db = Database()

    async def post(session, target, account, item, fee, fill, review):
        revision = FeeRevision(
            fill_id=fill.fill_id,
            revision=review.expected_fee_revision + 1,
            fee_cash=fee.fee_cash,
            currency="USD",
            status="PROVISIONAL",
            effective_at=fill.effective_at,
        )
        db.db.execute(
            "UPDATE option_account_fee_receipt SET state='APPLIED' WHERE account_key=? AND fee_key=?",
            (account_key(target), fee.fee_key),
        )
        return revision, "c" * 64

    collector = N(
        sessions=db.sessions,
        fills=N(_view=AsyncMock()),
        post=AsyncMock(side_effect=post),
        guard=N(guard=AsyncMock(side_effect=AssertionError("No live guard"))),
    )
    service = OptionFeeReviewService(collector)
    app = FastAPI()
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.state.options_service_auth = OptionServiceAuth({"options": "o" * 32, "account": "a" * 32})
    app.state.option_fee_review_service = service
    app.include_router(router)
    return db, service, app


def request(fee, fill, command="command"):
    return FeeAllocationRequest(
        basket_id="basket",
        command_id=command,
        fee_key=fee.fee_key,
        fee_hash=digest(fee.model_dump(mode="json")),
        fill_id=fill.fill_id,
        expected_fee_revision=0,
        reviewed_by="owner",
        reason="Statement verified",
    )


def test_http_query_empty_historical_pagination_and_fill_required():
    async def run():
        db, service, app = setup()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://orders"
        ) as http:
            client = OptionOrdersClient("http://orders", service_token="o" * 32, client=http)
            query = PendingFeeQuery(basket_id="basket", after_cursor=0, limit=1)
            assert not (await client.pending_fees(query)).fees
            target, fill = db.add_execution()
            fee = db.add_fee(target)
            db.add_fee(target, 2)
            page = await client.pending_fees(query)
            assert page.fees[0].fee_key == fee.fee_key and page.has_more and page.next_cursor == 1
            other, other_fill = db.add_execution("old")
            other_fee = db.add_fee(other)
            with pytest.raises(OptionDomainError, match="Select a fill") as error:
                await client.pending_fees(query)
            assert error.value.code == "ACCOUNT_FEE_FILL_REQUIRED"
            page = await client.pending_fees(
                query.model_copy(update={"fill_id": fill.fill_id, "after_cursor": 1})
            )
            assert [x.cursor for x in page.fees] == [2] and not page.has_more
            page = await client.pending_fees(
                query.model_copy(update={"fill_id": other_fill.fill_id})
            )
            assert page.fees[0].fee_key == other_fee.fee_key and page.next_cursor == 1
            service.collector.guard.guard.assert_not_awaited()

    asyncio.run(run())


def test_http_allocate_original_ledger_idempotency_and_cross_ledger_conflict():
    async def run():
        db, service, app = setup()
        target, fill = db.add_execution()
        fee = db.add_fee(target)
        other, other_fill = db.add_execution("old")
        other_fee = db.add_fee(other)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://orders"
        ) as http:
            client = OptionOrdersClient("http://orders", service_token="o" * 32, client=http)
            command = request(fee, fill)
            result = await client.allocate_fee(command)
            assert result == await client.allocate_fee(command)
            assert service.collector.post.await_count == 1
            assert service.collector.post.call_args.args[1] == target
            with pytest.raises(OptionDomainError) as error:
                await client.allocate_fee(request(other_fee, other_fill))
            assert error.value.code == "IDEMPOTENCY_CONFLICT"
            assert service.collector.post.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "case,code",
    [
        ("other_basket", "ACCOUNT_FEE_EXECUTION_PENDING"),
        ("other_ledger", "ACCOUNT_FEE_NOT_FOUND"),
        ("hash", "ACCOUNT_FEE_CONFLICT"),
        ("revision", "ACCOUNT_FEE_REVISION_CONFLICT"),
        ("native", "ACCOUNT_FEE_REFERENCE_CONFLICT"),
    ],
)
def test_wrong_economic_attribution_and_cas_rejected(case, code):
    async def run():
        db, service, _ = setup()
        target, fill = db.add_execution()
        fee = db.add_fee(target)
        if case == "other_basket":
            _, fill = db.add_execution("other", basket="someone-else")
        if case == "other_ledger":
            other, _ = db.add_execution("other")
            fee = db.add_fee(other)
        command = request(fee, fill)
        if case == "hash":
            command = command.model_copy(update={"fee_hash": "d" * 64})
        if case == "revision":
            command = command.model_copy(update={"expected_fee_revision": 2})
        if case == "native":
            # Native-linked fee has a separate attribution path; don't fake its hash.
            changed = fee.model_copy(update={"broker_execution_id": "native"})
            page = AccountFeePage(
                execution_target=target,
                checkpoint="a" * 64,
                fees=[
                    dict(
                        cursor=1,
                        fee_key=changed.fee_key,
                        fee=changed,
                        allocation_status="UNALLOCATED",
                    )
                ],
                next_cursor=1,
                has_more=False,
                source_complete=True,
                quality_reasons=[],
            )
            f, p = changed.model_dump(mode="json"), page.model_dump(mode="json")
            db.db.execute(
                "UPDATE option_account_fee_receipt SET fee_payload=?,fee_hash=?,account_page=?,page_hash=?",
                (json.dumps(f), digest(f), json.dumps(p), digest(p)),
            )
            db.db.commit()
            command = request(changed, fill)
        with pytest.raises(OptionDomainError) as error:
            await service.allocate(command)
        assert error.value.code == code
        service.collector.post.assert_not_awaited()

    asyncio.run(run())


def test_legacy_receipt_bytes_preserved_and_legacy_context_never_routes():
    async def run():
        db, service, _ = setup()
        target, fill = db.add_execution()
        fee = db.add_fee(target)
        command = request(fee, fill)
        result = await service.allocate(command)
        old = LegacyFeeAllocationRequest(**command.model_dump(mode="json"), context=target)
        legacy = result.model_copy(update={"request": old})
        wire = legacy.model_dump(mode="json")
        saved = dict(
            account_key=account_key(target),
            command_id=old.command_id,
            request_hash=digest(old.model_dump(mode="json")),
            receipt=json.dumps(wire),
            receipt_hash=digest(wire),
        )
        assert retained(saved).model_dump(mode="json") == wire
        db.db.execute(
            "UPDATE option_account_fee_review SET request_hash=?,receipt=?,receipt_hash=?",
            (saved["request_hash"], saved["receipt"], saved["receipt_hash"]),
        )
        db.db.commit()
        # Redundant malicious legacy connection values must not be interpreted.
        normalized = FeeAllocationRequest.model_validate(
            {**command.model_dump(mode="json"), "context": {"account_id": "not-a-target"}}
        )
        replay = await service.allocate(normalized)
        assert replay.model_dump(mode="json") == wire
        assert service.collector.post.await_count == 1

    asyncio.run(run())


def test_private_port_requires_options_service_credential():
    async def run():
        _, _, app = setup()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://orders"
        ) as http:
            for token, status in [("", 401), ("a" * 32, 403)]:
                response = await http.post(
                    "/internal/options/v1/fees/query",
                    headers={"Authorization": "Bearer " + token},
                    json=dict(basket_id="basket", after_cursor=0, limit=5),
                )
                assert response.status_code == status

    asyncio.run(run())


def test_upgrade_empty_guard_still_finds_other_ledger_legacy_command():
    async def run():
        db, service, _ = setup()
        target, fill = db.add_execution()
        fee = db.add_fee(target)
        result = await service.allocate(request(fee, fill))
        legacy = result.model_copy(
            update={
                "request": LegacyFeeAllocationRequest(
                    **result.request.model_dump(mode="json"), context=target
                )
            }
        )
        wire = legacy.model_dump(mode="json")
        db.db.execute(
            "UPDATE option_account_fee_review SET request_hash=?,receipt=?,receipt_hash=?",
            (digest(legacy.request.model_dump(mode="json")), json.dumps(wire), digest(wire)),
        )
        db.db.execute("DELETE FROM option_fee_review_command")
        db.db.commit()
        other, other_fill = db.add_execution("old")
        other_fee = db.add_fee(other)
        with pytest.raises(OptionDomainError) as error:
            await service.allocate(request(other_fee, other_fill))
        assert error.value.code == "IDEMPOTENCY_CONFLICT"
        assert service.collector.post.await_count == 1
        assert (
            retained(
                dict(db.db.execute("SELECT * FROM option_account_fee_review").fetchone())
            ).model_dump(mode="json")
            == wire
        )

    asyncio.run(run())


def test_changed_execution_evidence_is_not_used_as_fee_scope():
    async def run():
        db, service, _ = setup()
        target, fill = db.add_execution()
        db.add_fee(target)
        db.db.execute("UPDATE option_execution_identity SET payload_hash=?", ("f" * 64,))
        db.db.commit()
        with pytest.raises(OptionDomainError) as error:
            await service.query(
                PendingFeeQuery(basket_id="basket", fill_id=fill.fill_id, after_cursor=0, limit=20)
            )
        assert error.value.code == "ACCOUNT_FEE_CONFLICT"

    asyncio.run(run())


def test_lazy_and_canonical_installer_register_idempotent_command_schema():
    import re
    from scripts.maintenance.install_options_schema import schema_statements

    root = Path(__file__).resolve().parents[2]
    statements = list(schema_statements((root / "data/algo_trader.sql").read_text()))
    creates = [
        x
        for x in statements
        if x.startswith("CREATE TABLE IF NOT EXISTS option_fee_review_command ")
    ]
    assert len(creates) == 1
    assert any(
        x.startswith(
            "ALTER TABLE option_account_fee_review ADD INDEX IF NOT EXISTS idx_option_fee_review_command"
        )
        for x in statements
    )
    migration = (root / "data/migrations/20261031_option_fee_review_command.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS option_fee_review_command" in migration
    assert "ADD INDEX IF NOT EXISTS idx_option_fee_review_command" in migration

    async def run():
        db, service, _ = setup()
        original = db.execute
        executed = []

        async def execute(sql, params=None):
            executed.append(sql)
            return await original(sql, params)

        db.execute = execute
        await service.ensure_schema()
        await service.ensure_schema()
        def normalized(sql):
            return re.sub(r"\s+", " ", sql).strip()
        assert len(executed) == 3
        assert normalized(executed[1]) == normalized(creates[0])
        assert (
            normalized(executed[2])
            == "ALTER TABLE option_account_fee_review ADD INDEX IF NOT EXISTS idx_option_fee_review_command (command_id)"
        )

        @asynccontextmanager
        async def broken():
            yield N(execute=AsyncMock(side_effect=RuntimeError("DDL unavailable")))

        broken_service = OptionFeeReviewService(N(sessions=broken))
        with pytest.raises(OptionDomainError) as error:
            await broken_service.ensure_schema()
        assert error.value.status == 503 and not broken_service._schema_ready

    asyncio.run(run())
    assert (
        "await app.state.option_fee_review_service.ensure_schema()"
        not in (root / "src/orders/application.py").read_text()
    )


def test_missing_optional_schema_does_not_initialize_until_authorized_fee_call():
    async def run():
        db, service, app = setup()
        original = db.execute
        calls = []

        async def execute(sql, params=None):
            calls.append(sql)
            if "information_schema.tables" in sql:
                return N(
                    mappings=lambda: N(
                        first=lambda: {"base_present": 0, "command_present": 0, "index_present": 0}
                    )
                )
            return await original(sql, params)

        db.execute = execute
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://orders"
        ) as http:
            body = dict(basket_id="basket", after_cursor=0, limit=20)
            assert (
                await http.post("/internal/options/v1/fees/query", json=body)
            ).status_code == 401
            assert calls == []
            response = await http.post(
                "/internal/options/v1/fees/query",
                headers={"Authorization": "Bearer " + "o" * 32},
                json=body,
            )
            assert (
                response.status_code == 503
                and response.json()["error"]["code"] == "ACCOUNT_FEE_SCHEMA_UNAVAILABLE"
            )
            assert len(calls) == 1 and not service._schema_ready
            assert not any("CREATE" in sql or "ALTER" in sql for sql in calls)
            # Installing schema later can recover without restarting unrelated Orders.
            db.execute = original
            response = await http.post(
                "/internal/options/v1/fees/query",
                headers={"Authorization": "Bearer " + "o" * 32},
                json=body,
            )
            assert response.status_code == 200 and service._schema_ready

    asyncio.run(run())


def test_schema_singleflight_unknown_ddl_readback_and_cancellation():
    async def run():
        db, service, _ = setup()
        original = db.execute
        calls = []
        installed = False

        async def execute(sql, params=None):
            nonlocal installed
            calls.append(sql)
            await asyncio.sleep(0)
            if "information_schema.tables" in sql and installed:
                return N(
                    mappings=lambda: N(
                        first=lambda: {"base_present": 1, "command_present": 1, "index_present": 1}
                    )
                )
            if sql.strip().startswith("ALTER TABLE"):
                installed = True
                raise RuntimeError("DDL response lost after commit")
            return await original(sql, params)

        db.execute = execute
        await asyncio.gather(service.ensure_schema(), service.ensure_schema())
        assert service._schema_ready
        assert len([x for x in calls if "information_schema.tables" in x]) == 2
        assert len([x for x in calls if x.strip().startswith("CREATE TABLE")]) == 1
        assert len([x for x in calls if x.strip().startswith("ALTER TABLE")]) == 1

        @asynccontextmanager
        async def cancelled():
            raise asyncio.CancelledError()
            yield

        interrupted = OptionFeeReviewService(N(sessions=cancelled))
        with pytest.raises(asyncio.CancelledError):
            await interrupted.ensure_schema()
        assert not interrupted._schema_ready

    asyncio.run(run())
