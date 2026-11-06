from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.errors import BrokerError

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSide, OrderStatus, OrderType, PositionEffect
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission
from src.orders.close_admission import linked_entry_remaining


def record(identifier, *, quantity=100, filled=0, side=OrderSide.BUY,
           status=OrderStatus.SUBMITTED, links=None, **kwargs):
    return OrderRecord(id=identifier, adapter_id="ibkr_paper", account="paper",
                       symbol="QQQ", side=side, sec_type="STK", quantity=quantity,
                       filled_quantity=filled, status=status, order_type=OrderType.MARKET,
                       contract_fingerprint="conid:320227571", entry_order_links=links,
                       reduce_only=side is OrderSide.BUY,
                       position_effect=PositionEffect.CLOSE if side is OrderSide.BUY else PositionEffect.OPEN,
                       **kwargs)


def link(identifier, quantity):
    return {"order_id": str(identifier), "quantity": quantity}


def setup(records, *, position=-100, quantity=20, metadata=None):
    pending = record(419, quantity=quantity, status=OrderStatus.PENDING_SUBMIT,
                     links=[link(417, quantity)])
    repository = SimpleNamespace(
        list_close_admission_orders=AsyncMock(return_value=records + [pending]),
        update_fields=AsyncMock(return_value=pending),
    )
    service = OrderExecutionService(repository, OrdersServiceSettings())
    service._broker_manifest_cache = {"capabilities": {"asset_classes": ["STK","FUT"],
        "order_types": ["MKT","LMT","STP","STP LMT"],"time_in_force": ["DAY","GTC"]}}
    service._load_open_position = AsyncMock(return_value=SimpleNamespace(position=position))
    submission = OrderSubmission(symbol="QQQ", side=OrderSide.BUY, quantity=quantity,
                                 order_type=OrderType.MARKET, sec_type="STK", account="paper",
                                 reduce_only=True, raw_payload={"contract_id": 320227571,
                                                               "metadata": metadata or {}})
    return service, submission, pending


def admit(service, submission, pending):
    return asyncio.run(service._admit_close_submission(submission, pending, "ibkr_paper"))


def entry(identifier=417, quantity=100):
    return record(identifier, quantity=quantity, filled=quantity,
                  side=OrderSide.SELL, status=OrderStatus.FILLED)


def test_417_418_419_filled_stop_blocks_stale_short_twenty():
    stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)])
    service, submission, pending = setup([entry(), stop], position=-20)
    with pytest.raises(OrderExecutionError, match="already_filled_or_reserved"):
        admit(service, submission, pending)
    service._repository.update_fields.assert_not_awaited()


@pytest.mark.parametrize("status", [OrderStatus.SUBMITTED, OrderStatus.PENDING_SUBMIT, OrderStatus.UNKNOWN])
def test_active_or_unknown_protection_reserves_capacity(status):
    stop = record(418, status=status, links=[link(417, 100)])
    service, submission, pending = setup([entry(), stop])
    with pytest.raises(OrderExecutionError, match="already_filled_or_reserved"):
        admit(service, submission, pending)


def test_cancelled_partial_fill_caps_stale_request():
    stop = record(418, filled=80, status=OrderStatus.CANCELLED, links=[link(417, 100)])
    service, submission, pending = setup([entry(), stop], quantity=50,
                                       metadata={"protective_order_id": 418})
    admit(service, submission, pending)
    assert submission.quantity == pending.quantity == 20
    assert submission.quantity_decimal == "20"


def test_legitimate_partial_close_stays_partial():
    service, submission, pending = setup([entry()], quantity=20)
    admit(service, submission, pending)
    assert submission.quantity == 20
    service._repository.update_fields.assert_not_awaited()


def test_new_entry_lifecycle_is_not_blocked_by_old_stop():
    stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)])
    new_entry = entry(500)
    service, submission, pending = setup([entry(), stop, new_entry])
    pending.entry_order_links = [link(500, 20)]
    admit(service, submission, pending)
    assert submission.quantity == 20


def test_missing_entry_history_does_not_imply_flat():
    service, submission, pending = setup([], position=-30)
    admit(service, submission, pending)
    assert submission.quantity == 20


@pytest.mark.parametrize("position", [0, 20])
def test_zero_or_reversed_broker_position_cannot_be_closed(position):
    service, submission, pending = setup([entry()], position=position)
    with pytest.raises(OrderExecutionError, match="close_no_open_position|does_not_reduce"):
        admit(service, submission, pending)


def test_other_contract_does_not_consume_capacity():
    stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)])
    stop.contract_fingerprint = "conid:999"
    service, submission, pending = setup([entry(), stop])
    admit(service, submission, pending)


@pytest.mark.parametrize("status", [OrderStatus.FILLED, OrderStatus.UNKNOWN, OrderStatus.SUBMITTED])
def test_protective_handoff_requires_terminal_unfilled_capacity(status):
    stop = record(418, filled=100 if status is OrderStatus.FILLED else 0, status=status)
    service, submission, pending = setup([entry(), stop], metadata={"protective_order_id": 418})
    with pytest.raises(OrderExecutionError, match="close_protective"):
        admit(service, submission, pending)


def test_guard_read_failure_fails_closed():
    service, submission, pending = setup([entry()])
    service._repository.list_close_admission_orders.side_effect = RuntimeError("unavailable")
    with pytest.raises(RuntimeError, match="unavailable"):
        admit(service, submission, pending)


def test_partial_close_false_full_close_flag_does_not_mask_reduce_only():
    service, submission, _ = setup([])
    submission.reduce_only = False
    submission.raw_payload = {"close_position": False, "metadata": {"reduce_only": True}}
    assert service._is_reduce_only_submission(submission)
    submission.raw_payload = {}
    submission.reduce_only = True
    assert service._is_reduce_only_submission(submission)


def test_explicit_reverse_keeps_semantics_and_conflict_is_rejected():
    service, submission, _ = setup([])
    submission.reduce_only = False
    submission.position_effect = PositionEffect.REVERSE
    assert not service._is_reduce_only_submission(submission)
    submission.reduce_only = True
    with pytest.raises(OrderExecutionError, match="conflicts_with_reverse"):
        asyncio.run(service.submit_order(submission))


def test_concurrent_close_admission_is_serialized():
    async def scenario():
        service, submission, _ = setup([])
        active = 0
        peak = 0
        async def dispatch(order, *, resume_delivery=None):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.01)
            active -= 1
            return order
        service._submit_order = dispatch
        await asyncio.gather(service.submit_order(submission), service.submit_order(replace(submission)))
        assert peak == 1
    asyncio.run(scenario())


def test_existing_partial_close_reserves_only_its_remaining_quantity():
    prior = record(418, quantity=20, links=[link(417, 20)])
    service, submission, pending = setup([entry(), prior], quantity=20)
    admit(service, submission, pending)
    assert submission.quantity == 20


def test_inflight_partial_fill_consumes_and_reserves_without_double_counting():
    prior = record(418, quantity=80, filled=60, links=[link(417, 80)])
    service, submission, pending = setup([entry(), prior], position=-40, quantity=30)
    admit(service, submission, pending)
    assert submission.quantity == 20


def test_restart_no_preview_links_blocks_known_exhausted_protected_lifecycle():
    opening = entry()
    opening.metrics_owner_id = "spec-deployment:43"
    opening.deployment_id = 43
    stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)],
                  raw_payload={"metadata": {"protective_stop": True}})
    stop.metrics_owner_id = opening.metrics_owner_id
    stop.deployment_id = 43
    service, submission, pending = setup([opening, stop], position=-20)
    pending.entry_order_links = []
    pending.metrics_owner_id = opening.metrics_owner_id
    pending.deployment_id = 43
    with pytest.raises(OrderExecutionError, match="already_filled_or_reserved"):
        admit(service, submission, pending)


def test_restart_protected_history_does_not_block_new_opening_lifecycle():
    opening = entry()
    later = entry(500)
    stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)],
                  raw_payload={"metadata": {"protective_stop": True}})
    for row in [opening, later, stop]:
        row.metrics_owner_id = "spec-deployment:43"
        row.deployment_id = 43
    service, submission, pending = setup([opening, stop, later], position=-20)
    pending.entry_order_links = []
    pending.metrics_owner_id = opening.metrics_owner_id
    pending.deployment_id = 43
    admit(service, submission, pending)


def test_explicit_predecessor_blocks_full_fill_even_without_preview_links():
    stop = record(418, filled=100, status=OrderStatus.FILLED)
    service, submission, pending = setup([entry(), stop], position=-20,
                                       metadata={"protective_order_id": 418})
    pending.entry_order_links = []
    with pytest.raises(OrderExecutionError, match="already_filled"):
        admit(service, submission, pending)


def test_actual_pending_preview_after_full_protective_fill_is_still_rejected():
    from datetime import datetime, timedelta, timezone
    async def scenario():
        opening = entry()
        stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)],
                      raw_payload={"metadata": {"protective_stop": True, "reduce_only": True}})
        now = datetime.now(timezone.utc)
        for index, row in enumerate([opening, stop]):
            row.executed_at = now - timedelta(seconds=5-index)
            row.order_timestamp = row.executed_at
            row.metrics_owner_id = "spec-deployment:43"
            row.deployment_id = 43
        service, submission, _ = setup([opening, stop], position=-20)
        submission.metrics_owner_id = "spec-deployment:43"
        submission.deployment_id = 43
        submission.position_effect = PositionEffect.CLOSE
        submission.contract_fingerprint = "conid:320227571"
        submission.raw_payload["metadata"].update({"position": -20, "close_position": True})
        repo = service._repository
        repo.list_filled_orders_for_attribution = AsyncMock(return_value=[opening, stop])
        async def create(row):
            row.id = 419
            return row
        repo.create = create
        pending = await service._create_pending_record(submission, "exit", "STK", "SMART", "DAY", now, "ibkr_paper")
        assert not pending.entry_order_links  # Real preview sees no remaining lot.
        repo.list_close_admission_orders.return_value = [opening, stop, pending]
        with pytest.raises(OrderExecutionError, match="already_filled_or_reserved"):
            await service._admit_close_submission(submission, pending, "ibkr_paper")
    asyncio.run(scenario())


def test_two_service_instances_keep_committed_reservations_on_restart():
    async def scenario():
        opening = entry()
        first = record(418, quantity=80, status=OrderStatus.PENDING_SUBMIT, links=[link(417, 80)])
        second = record(419, quantity=80, status=OrderStatus.PENDING_SUBMIT, links=[link(417, 80)])
        # Model independent workers' committed reservation-before-read boundary.
        rows = [opening, first, second]
        async def read(**kwargs):
            await asyncio.sleep(0)
            return [replace(row) for row in rows]
        async def update(identifier, values):
            target = next(row for row in rows if row.id == identifier)
            for key, value in values.items():
                setattr(target, key, value)
            return target
        repo = SimpleNamespace(list_close_admission_orders=read, update_fields=update)
        services = [OrderExecutionService(repo, OrdersServiceSettings()) for _ in range(2)]
        submissions = []
        for svc in services:
            svc._load_open_position = AsyncMock(return_value=SimpleNamespace(position=-100))
            submissions.append(OrderSubmission(symbol="QQQ", side=OrderSide.BUY, quantity=80,
                                               order_type=OrderType.MARKET, sec_type="STK", account="paper", reduce_only=True))
        await asyncio.gather(*(svc._admit_close_submission(sub, row, "ibkr_paper")
                               for svc, sub, row in zip(services, submissions, [first, second])))
        assert sum(sub.quantity for sub in submissions) <= 100
        # Restarting the service must retain an accepted-but-unacknowledged row.
        first.quantity = 100
        second.status = OrderStatus.REJECTED
        fresh, requested, pending = setup([opening, first], quantity=20)
        with pytest.raises(OrderExecutionError, match="reserved"):
            await fresh._admit_close_submission(requested, pending, "ibkr_paper")
    asyncio.run(scenario())


def test_legacy_auto_inactive_zombie_still_reserves_after_restart():
    prior = record(418, status=OrderStatus.INACTIVE, links=[link(417, 100)],
                   rejection_reason="Auto-inactive: zombie order (no broker ID)")
    service, submission, pending = setup([entry(), prior])
    with pytest.raises(OrderExecutionError, match="reserved"):
        admit(service, submission, pending)


def test_true_broker_inactive_releases_unfilled_reservation():
    prior = record(418, status=OrderStatus.INACTIVE, links=[link(417, 100)])
    service, submission, pending = setup([entry(), prior])
    admit(service, submission, pending)


def test_unknown_contract_identity_does_not_hide_active_reservation():
    prior = record(418)
    prior.sec_type = "FUT"
    prior.contract_fingerprint = None
    service, submission, pending = setup([prior])
    submission.sec_type = pending.sec_type = "FUT"
    with pytest.raises(OrderExecutionError, match="reserved"):
        admit(service, submission, pending)


def test_post_dispatch_timeout_retains_pending_close_reservation():
    async def scenario():
        service, submission, pending = setup([entry()])
        service._ensure_broker_switch_allows_submission = AsyncMock()
        service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
        service._create_pending_record = AsyncMock(return_value=pending)
        service._submit_to_ib = AsyncMock(side_effect=TimeoutError("response lost after acceptance"))
        service._handle_ib_gateway_failure = AsyncMock()
        service._mark_submission_failed = AsyncMock()
        result = await service.submit_order(submission)
        assert result is pending
        assert service.active_submissions == 0
        service._submit_to_ib.assert_awaited_once()
        service._mark_submission_failed.assert_not_awaited()
        assert pending.status is OrderStatus.PENDING_SUBMIT
    asyncio.run(scenario())


@pytest.mark.parametrize("asset,code,rejected", [
    ("FUT", "FUTURE_REDUCTION_UNCONFIRMED", True),
    ("FUT", "future_order_pre_send_timeout", True),
    ("STK", "MAX_SYMBOL_POSITION", True),
    ("STK", "POSITION_REDUCTION_UNCONFIRMED", True),
    ("FUT", "MAX_SYMBOL_POSITION", False),
    ("STK", "UNCLASSIFIED_BROKER_ERROR", False),
])
def test_close_only_releases_reservation_for_proven_pre_send_rejection(asset, code, rejected):
    async def scenario():
        service, submission, pending = setup([entry()])
        submission.sec_type = pending.sec_type = asset
        if asset == "FUT":
            submission.symbol = pending.symbol = "MNQ"
            submission.local_symbol = pending.local_symbol = "MNQZ6"
            submission.last_trade_date = "202612"
        service._admit_close_submission = AsyncMock()
        service._ensure_broker_switch_allows_submission = AsyncMock()
        service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
        service._create_pending_record = AsyncMock(return_value=pending)
        service._submit_to_ib = AsyncMock(side_effect=BrokerError("Broker guard response", code=code))
        service._handle_ib_gateway_failure = AsyncMock()
        rejected_order = replace(pending, status=OrderStatus.REJECTED)
        service._repository.get_by_id = AsyncMock(return_value=rejected_order)
        service._maybe_publish_status = AsyncMock()
        service._repository.update_fields.return_value = rejected_order

        result = await service.submit_order(submission)

        assert result.status is (OrderStatus.REJECTED if rejected else OrderStatus.PENDING_SUBMIT)
        assert service._repository.update_fields.await_count == int(rejected)
        if rejected:
            order_id, fields = service._repository.update_fields.await_args.args
            assert order_id == pending.id
            assert fields["status"] is OrderStatus.REJECTED
            assert fields["rejection_reason"] == "Broker guard response"

    asyncio.run(scenario())


def test_pre_dispatch_guard_rejection_never_calls_broker():
    async def scenario():
        stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)])
        service, submission, pending = setup([entry(), stop], position=-20)
        service._ensure_broker_switch_allows_submission = AsyncMock()
        service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
        service._create_pending_record = AsyncMock(return_value=pending)
        service._submit_to_ib = AsyncMock()
        service._handle_ib_gateway_failure = AsyncMock()
        service._mark_submission_failed = AsyncMock()
        service._repository.get_by_id = AsyncMock(return_value=pending)
        await service.submit_order(submission)
        service._submit_to_ib.assert_not_awaited()
        service._mark_submission_failed.assert_awaited_once()
    asyncio.run(scenario())


@pytest.mark.parametrize("both_reserved_before_read", [True, False])
def test_two_workers_actual_repository_committed_reservation_visibility(tmp_path, both_reserved_before_read):
    """Two connections/services, real repository insert/query/update, durable SQLite.

    The adapter matches the production session contract (commit on context exit);
    SQLAlchemy/MariaDB commit semantics are separately checked in source review.
    """
    import sqlite3
    from src.orders.repository import OrderRepository

    path = tmp_path / "orders.sqlite"
    columns = (set(OrderRecord._COLUMN_MAP.values()) | {"created_at", "updated_at"}) - {"id"}
    real = {"quantity", "filled_quantity", "remaining_quantity"}
    schema = ["id INTEGER PRIMARY KEY"] + [
        f'"{column}" ' + ("REAL" if column in real else "INTEGER DEFAULT 0" if column in {"is_deleted", "reduce_only"} else "TEXT")
        for column in sorted(columns)
    ]
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE orders (" + ",".join(schema) + ")")

    class Session:
        async def __aenter__(self):
            self.callbacks = []
            self.connection = sqlite3.connect(path)
            self.connection.row_factory = sqlite3.Row
            return self
        async def __aexit__(self, kind, exc, tb):
            if kind is None:
                await self.commit()
            else:
                self.connection.rollback()
            self.connection.close()
        async def execute(self, sql, parameters=()):
            return self.connection.execute(sql, parameters or ())
        async def commit(self):
            self.connection.commit()
            callbacks, self.callbacks = self.callbacks, []
            for callback in callbacks:
                callback()
        def after_commit(self, callback):
            self.callbacks.append(callback)

    async def scenario():
        repositories = [OrderRepository(Session), OrderRepository(Session)]
        opening = await repositories[0].create(entry())
        first = record(418, quantity=80, status=OrderStatus.PENDING_SUBMIT, links=[link(417, 80)])
        second = record(419, quantity=80, status=OrderStatus.PENDING_SUBMIT, links=[link(417, 80)], parent_order_id="bracket-1")
        services = [OrderExecutionService(repo, OrdersServiceSettings()) for repo in repositories]
        requests = []
        for svc in services:
            svc._load_open_position = AsyncMock(return_value=SimpleNamespace(position=-100))
            requests.append(OrderSubmission(symbol="QQQ", side=OrderSide.BUY, quantity=80,
                                            order_type=OrderType.MARKET, sec_type="STK", account="paper", reduce_only=True))
        first = await repositories[0].create(first)
        if both_reserved_before_read:
            second = await repositories[1].create(second)
            # A separate connection really observes both committed records.
            visible = await repositories[0].list_close_admission_orders(symbol="QQQ", adapter_id="ibkr_paper", account="PAPER")
            assert {row.id for row in visible} == {opening.id, first.id, second.id}
            await asyncio.gather(*(svc._admit_close_submission(req, row, "ibkr_paper")
                                   for svc, req, row in zip(services, requests, [first, second])))
        else:
            await services[0]._admit_close_submission(requests[0], first, "ibkr_paper")
            second = await repositories[1].create(second)
            await services[1]._admit_close_submission(requests[1], second, "ibkr_paper")
        persisted = [await repositories[1].get_by_id(identifier) for identifier in (first.id, second.id)]
        assert sum(float(row.quantity) for row in persisted) <= 100
        assert sum(request.quantity for request in requests) <= 100
        # Adapter and account isolation are SQL conditions, not caller assumptions.
        assert not await repositories[1].list_close_admission_orders(symbol="QQQ", adapter_id="ibkr_live", account="paper")
        assert not await repositories[1].list_close_admission_orders(symbol="QQQ", adapter_id="ibkr_paper", account="other")
    asyncio.run(scenario())


def test_queued_old_entry_links_do_not_retarget_reopened_position():
    stop = record(418, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)])
    service, submission, pending = setup([entry(), stop, entry(500)],
                                       metadata={"performanceEntryLinks": [link(417, 20)]})
    pending.entry_order_links = [link(500, 20)]
    with pytest.raises(OrderExecutionError, match="already_filled_or_reserved"):
        admit(service, submission, pending)


def test_cancelled_old_predecessor_does_not_retarget_reopened_position():
    cancelled = record(418, status=OrderStatus.CANCELLED, links=[link(417, 100)])
    actual_close = record(420, filled=100, status=OrderStatus.FILLED, links=[link(417, 100)])
    service, submission, pending = setup([entry(), cancelled, actual_close, entry(500)],
                                       metadata={"protective_order_id": 418})
    pending.entry_order_links = [link(500, 20)]
    with pytest.raises(OrderExecutionError, match="already_filled_or_reserved"):
        admit(service, submission, pending)


def test_expected_open_time_rejects_new_lifecycle_but_preserves_scale_in():
    from datetime import datetime, timezone, timedelta
    opened = datetime.now(timezone.utc) - timedelta(minutes=1)
    old = entry()
    old.executed_at = opened
    new = entry(500)
    new.executed_at = opened + timedelta(seconds=30)
    service, submission, pending = setup([old, new],
                                       metadata={"expected_position_opened_at": opened.isoformat()})
    pending.entry_order_links = [link(500, 20)]
    with pytest.raises(OrderExecutionError, match="lifecycle_changed"):
        admit(service, submission, pending)
    pending.entry_order_links = [link(417, 10), link(500, 10)]
    admit(service, submission, pending)


def test_raw_reverse_conflicting_with_reduce_only_is_rejected_before_persistence():
    async def scenario():
        service, submission, pending = setup([])
        submission.position_effect = None
        submission.raw_payload = {"position_effect": "REVERSE", "reduce_only": True}
        service._ensure_broker_switch_allows_submission = AsyncMock()
        service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
        service._create_pending_record = AsyncMock(return_value=pending)
        with pytest.raises(OrderExecutionError, match="conflicts_with_reverse"):
            await service.submit_order(submission)
        service._create_pending_record.assert_not_awaited()
    asyncio.run(scenario())


def test_expected_position_side_rejects_retargeted_opposite_position_without_history():
    service, submission, pending = setup([], position=20, metadata={"expected_position_side": "SHORT"})
    submission.side = pending.side = OrderSide.SELL
    pending.entry_order_links = []
    with pytest.raises(OrderExecutionError, match="lifecycle_changed"):
        admit(service, submission, pending)


@pytest.mark.parametrize("claimed_group", [None, "unverified-oca-group"])
def test_independent_full_size_take_profit_cannot_displace_protective_stop(claimed_group):
    async def scenario():
        stop = record(418, quantity=100, links=[link(417, 100)],
                      raw_payload={"metadata": {"protective_stop": True, "ocaGroup": claimed_group}})
        stop.order_type = OrderType.STOP
        service, submission, pending = setup([entry(), stop], quantity=100,
                                           metadata={"take_profit_target": True, "ocaGroup": claimed_group})
        submission.order_type = pending.order_type = OrderType.LIMIT
        submission.limit_price = 700
        service._ensure_broker_switch_allows_submission = AsyncMock()
        service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
        service._create_pending_record = AsyncMock(return_value=pending)
        service._submit_to_ib = AsyncMock()
        service._handle_ib_gateway_failure = AsyncMock()
        async def rejected(row, error, **kwargs):
            row.status = OrderStatus.REJECTED
            row.rejection_reason = str(error)
        service._mark_submission_failed = AsyncMock(side_effect=rejected)
        service._repository.get_by_id = AsyncMock(return_value=pending)
        result = await service.submit_order(submission)
        assert result.status is OrderStatus.REJECTED
        assert "reserved" in result.rejection_reason
        service._submit_to_ib.assert_not_awaited()
        # Admission cannot cancel or mutate the already-working protection.
        assert stop.status is OrderStatus.SUBMITTED
        assert stop.quantity == 100
        service._repository.update_fields.assert_not_awaited()
    asyncio.run(scenario())

def test_retained_admission_rejection_keeps_close_reservation():
    async def scenario():
        from ati_shared_sdk.common.options.errors import OptionDomainError
        service, submission, pending = setup([entry()])
        service._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
        service._create_pending_record = AsyncMock(return_value=pending)
        service._mark_submission_failed = AsyncMock()
        service._exposure_admission = SimpleNamespace(
            repository=SimpleNamespace(has_order=AsyncMock(return_value=True)),
            dispatch=AsyncMock(side_effect=OptionDomainError("ACCOUNT_BP_EXCEEDED", "Retained authority")))
        with pytest.raises(OrderExecutionError, match="ACCOUNT_BP_EXCEEDED"):
            await service.submit_order(submission)
        service._mark_submission_failed.assert_not_awaited()
    asyncio.run(scenario())
