"""Confirmed price changes preserve the native remaining quantity and never need Risk."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.change_workers import notifying_sessions
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, utc_string
from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
from src.orders.options_dispatch import OptionGroupDispatchRepository
from src.orders.options_group_service import OptionGroupService
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_ownership import payload
from src.orders.options_ownership_evidence import OptionOwnershipRepository
from src.orders.options_reprice import finish_confirmed_open
from src.orders.options_store import row
from tests.orders.test_options_groups_mariadb import close, closing, database, inputs, permit, prepare, record, rehash
from tests.orders.test_options_inbox_mariadb import apply, correlation, execution


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PENDING", "SENDING", "SUBMISSION_UNKNOWN"])
async def test_reserved_openings_can_only_recover_previous_native_attempts(status):
    from ati_shared_sdk.common.options.models import ExecutionTarget

    target = ExecutionTarget(account_id="retired-fixture", broker="ALPACA", environment="PAPER",
                             profile_id="fixture", expected_generation=1)
    _, command = inputs(target)
    assert command.order_group.reservation_id is not None
    receipt = object()
    runner = SimpleNamespace(submit_option_group=AsyncMock(return_value=receipt))
    guard = SimpleNamespace(guard=AsyncMock())
    repo = SimpleNamespace(sessions=None, dispatch_state=AsyncMock(return_value={"status": status, "admission_phase": "PENDING"}))
    service = OptionGroupService(repo, guard=guard, risk=None, runner=runner)
    service.dispatches = SimpleNamespace(finish=AsyncMock())
    if status == "PENDING":
        with pytest.raises(OptionDomainError, match="RESERVED_ENTRY_RETIRED"):
            await service.dispatch(command)
        runner.submit_option_group.assert_not_awaited()
    else:
        assert await service.dispatch(command) is receipt
        runner.submit_option_group.assert_awaited_once_with(command, recover=True)
        service.dispatches.finish.assert_awaited_once_with(command, receipt)
    guard.guard.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.parametrize("case", ["partially_filled", "fully_filled", "unbalanced", "abandoned", "never_sent",
                                 "preflight_refused", "global_halt", "historical_unsent"])
def test_confirmed_open_replace(case):
    async def scenario():
        async with database() as (repo, _, sessions, target):
            base, _ = inputs(target)
            now = datetime.now(timezone.utc)
            wire = base.model_dump(mode="json")
            wire["entry_policy"].update(mode="MANUAL_START", trigger="IMMEDIATE_WHEN_ELIGIBLE",
                valid_from=utc_string(now - timedelta(minutes=1)), entry_deadline=utc_string(now + timedelta(minutes=5)),
                trade_date=(now-timedelta(minutes=1)).astimezone(ZoneInfo("America/New_York")).date().isoformat())
            wire["exit_policy"]["due_at"] = utc_string(now + timedelta(minutes=10))
            wire["confirmation"].update(confirmed_at=utc_string(now - timedelta(seconds=1)),
                quote_as_of=utc_string(now - timedelta(seconds=2)), manual_override_reason="USER_FIXED_PER_LEG_LIMIT_PRICES")
            spec = OptionExecutionSpec.model_validate(wire)
            opening = ConfirmedOptionOpen(order_id=target.account_id, spec=spec)
            account = SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace(
                observation=SimpleNamespace(as_of=utc_string(now)))))
            service = OptionGroupService(repo, guard=SimpleNamespace(guard=AsyncMock()), risk=None, account=account)
            service._confirmed_price = AsyncMock(return_value="alpaca_paper")
            receipt = await service.accept_confirmed_open(opening)
            original, scope = opening.command(1), opening.scope()
            identity = receipt.resource_id
            dispatch = OptionGroupDispatchRepository(sessions)
            if case in {"preflight_refused", "global_halt", "historical_unsent"}:
                from ati_shared_sdk.common.options.cancel import OptionCancelRequest
                from src.broker_runner.option_dispatch import OptionDispatchRepository
                if case in {"preflight_refused", "global_halt"}:
                    service.runner = SimpleNamespace(submit_option_group=AsyncMock(
                        side_effect=OptionDomainError("ACCOUNT_HALTED" if case == "global_halt" else
                            "BROKER_OPTIONS_CONTRACT_INVALID", "Fixture pre-send refusal")))
                    await service.dispatch(original)
                    # A later unrelated callback does not undo proof that this
                    # command never reached the native send boundary.
                    await OptionEventInbox(sessions).receive(target, source="fixture-native-stream",
                        raw_payload=b'{"kind":"unrelated"}', native_event_id="other-order")
                else:
                    await dispatch.begin(original, None)
                    await dispatch.finish(original)
                    state = await repo.details(target, identity)
                    await service.cancel(identity, OptionCancelRequest(context=target, command_id="cancel-unsent",
                        expected_version=state["resource_version"], reason="USER"), issuer="options")
                state = await repo.details(target, identity)
                assert state["order_group"]["status"] == "CANCELED" and state["admission_phase"] == "ABORTED"
                with pytest.raises(OptionDomainError, match="DISPATCH_NOT_STARTED"):
                    await OptionDispatchRepository(sessions).begin(original, None, None)
                from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim
                from ati_shared_sdk.common.options.protection import ProtectionTerminalRequest
                from src.orders.options_terminal import OptionTerminalService
                lease = await dispatch.leases.claim(scope.protection_session_id, WriterLeaseClaim(
                    context=target, guardian_instance_id="test-guardian", command_id="track-terminal"))
                source = OptionOwnershipRepository(sessions)
                async def read_orders(query):
                    return await source.snapshot(target, observed_runner_head=0, protection_query=query)
                terminal = OptionTerminalService(SimpleNamespace(repository=source, protection_snapshot=read_orders,
                    guard=service.guard))
                receipt = await terminal.reconcile(ProtectionTerminalRequest(query=scope,
                    guardian_instance_id=lease.guardian_instance_id, guardian_epoch=lease.guardian_epoch))
                assert receipt.account is None
                assert receipt.terminal_groups[0].unsent_cancellation.original == original
                return
            inbox = OptionEventInbox(sessions)
            native = correlation(target, original, native="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                namespace="ALPACA_ORDER_UUID")
            when = utc_string(now)
            async def status(name):
                fact = dict(kind="STATUS", correlation=native, status=name, effective_at=when)
                assert (await apply(inbox, target, fact))["processing_state"] == "APPLIED"
            async def fill(index, quantity=1, *, revision=1):
                fact = execution(target, original, index, effective_at=when, contracts=quantity, revision=revision)
                assert (await apply(inbox, target, fact))["processing_state"] == "APPLIED"
            if case != "never_sent":
                assert await dispatch.begin(original, None)
                link = dict(kind="LINK", correlation=native, leg_id=None)
                assert (await apply(inbox, target, link))["processing_state"] == "APPLIED"
                await status("ACKNOWLEDGED")
            state = await repo.details(target, identity)
            request = OptionReplaceRequest(context=target, command_id="user-drag",
                expected_version=state["resource_version"], new_signed_limit="4.55",
                quote_snapshot_hash=original.quote_snapshot_hash)
            accepted = await service.replace(identity, request, issuer="options")
            assert await service.replace(identity, request, issuer="options") == accepted
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await service.replace(identity, request.model_copy(update={"new_signed_limit":"5.25"}), issuer="options")
            evidence = OptionOwnershipRepository(sessions)
            async def observe(query):
                return await evidence.snapshot(target, observed_runner_head=0, protection_query=query)
            admitted = []
            async def finish(*, abandon=False):
                return await finish_confirmed_open(repo, SimpleNamespace(repository=evidence, protection_snapshot=observe),
                    identity, request, adapter=AsyncMock(return_value="alpaca_paper"), abandon=abandon,
                    on_admitted=admitted.append)
            if case != "never_sent":
                assert (await finish()).status == "WAITING"
            if case == "abandoned":
                assert (await finish(abandon=True)).status == "SUPERSEDED"
                assert (await finish()).status == "SUPERSEDED"
            elif case != "never_sent":
                # Executions after the user's drag but before the broker
                # acknowledges cancellation must reduce the new size.
                await fill(0, spec.groups if case == "fully_filled" else 1)
                if case != "unbalanced":
                    await fill(1, spec.groups if case == "fully_filled" else 1)
                await status("FILLED" if case == "fully_filled" else "CANCELED")
            if case == "partially_filled":
                fact = dict(kind="STATUS", correlation=native, status="CANCELED", effective_at=when)
                delayed = await inbox.receive(target, source="fixture-native-stream",
                    raw_payload=canonical_bytes(fact), native_event_id="delayed-terminal-callback")
                assert not (await observe(scope)).ownership.complete
                waiting = await finish()
                assert (waiting.status, waiting.reason, waiting.successor_group_id) == (
                    "WAITING", "ORDER_EVIDENCE_PENDING", None)
                assert await finish() == waiting
                assert len((await observe(scope)).groups) == 1
                assert admitted == []
                signals = Mock()
                notifying_inbox = OptionEventInbox(notifying_sessions(sessions, signals))
                await notifying_inbox.stage(target, delayed["receipt_id"], fact)
                signals.notify.assert_not_called()
                cleared = await notifying_inbox.apply(target, delayed["receipt_id"])
                assert cleared["processing_state"] == "APPLIED" and cleared["result_ref"]["duplicate_status"]
                signals.notify.assert_called_once_with("orders.options.facts", account_key(target))
                assert await notifying_inbox.apply(target, delayed["receipt_id"]) == cleared
                signals.notify.assert_called_once()
            result = await finish()
            if case in {"abandoned","fully_filled","unbalanced"}:
                assert result.status == "SUPERSEDED"
                assert len((await observe(scope)).groups) == 1
                return
            assert result.status == "ACCEPTED" and await finish() == result
            assert [command.order_group.order_group_id for command in admitted] == [result.successor_group_id]
            async with sessions() as session:
                successor = OptionOrderGroupCommand.model_validate(payload((await row(session,
                    "SELECT request FROM option_order_group WHERE group_id=:id", {"id": result.successor_group_id}))["request"]))
            group = successor.order_group
            assert group.groups == spec.groups - (case == "partially_filled")
            assert group.signed_limit == "4.55" and group.reservation_id is None and group.legs == original.order_group.legs
            assert len((await observe(scope)).groups) == 2
            if case == "partially_filled":
                await fill(0, spec.groups, revision=2)
                service.runner = SimpleNamespace(submit_option_group=AsyncMock())
                await service.dispatch(successor)
                service.runner.submit_option_group.assert_not_awaited()
                retired = await repo.details(target, group.order_group_id)
                assert retired["order_group"]["status"] == "CANCELED" and retired["admission_phase"] == "ABORTED"
            else:
                assert await dispatch.begin(successor, None)
    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.asyncio
async def test_close_replacement_and_archive_ignore_another_rounds_fills():
    from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery, ProtectionReplacementRequest, ProtectionTerminalRequest
    from src.orders.options_terminal import OptionTerminalService

    async with database() as (repo, fills, sessions, target):
        spec, opening = inputs(target)
        await prepare(repo, sessions, spec, opening)
        pending, _ = await OptionGroupDispatchRepository(sessions).pending_page()
        assert opening not in pending
        inbox = OptionEventInbox(sessions)
        when = utc_string(datetime.now(timezone.utc))

        async def terminal(command, native, status):
            linked = correlation(target, command, native=native, namespace="ALPACA_ORDER_UUID")
            assert (await apply(inbox, target, dict(kind="LINK", correlation=linked, leg_id=None)))["processing_state"] == "APPLIED"
            assert (await apply(inbox, target, dict(kind="STATUS", correlation=linked, status=status,
                effective_at=when)))["processing_state"] == "APPLIED"

        await terminal(opening, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "FILLED")
        for index in range(2):
            await record(repo, fills, target, opening, index)
        other_spec, other = inputs(target, suffix="unrelated")
        await prepare(repo, sessions, other_spec, other)
        await inbox.receive(target, source="TEST_UNRELATED", raw_payload=b'{"kind":"unrelated"}',
            native_event_id="other-order-before-close")

        previous, previous_permit = closing(opening, target, suffix="initial-close")
        await close(repo, spec, previous, previous_permit)
        await terminal(previous, "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee", "CANCELED")
        scope = ProtectionOrdersQuery(context=target, protection_session_id=opening.order_group.protection_session_id,
            basket_id=spec.basket_id, round_id=opening.order_group.round_id, plan_hash=opening.order_group.plan_hash)
        source = OptionOwnershipRepository(sessions)

        async def observe(query):
            return await source.snapshot(target, observed_runner_head=0, protection_query=query)

        service = OptionTerminalService(SimpleNamespace(repository=source, protection_snapshot=observe,
            guard=SimpleNamespace(guard=AsyncMock())))
        receipt = await service.replacement(ProtectionReplacementRequest(query=scope, guardian_instance_id="guardian",
            guardian_epoch=1, order_group_id=previous.order_group.order_group_id))
        assert receipt.account is None and receipt.remaining_groups == 2

        await record(repo, fills, target, other, 0, fill_id="unrelated-fill")
        assert (await observe(scope)).financial_sequence > receipt.orders.financial_sequence

        successor, _ = closing(opening, target, suffix="replacement-close")
        wire = successor.model_dump(mode="json")
        wire["order_group"]["intent_id"] = previous.order_group.intent_id
        successor = rehash(wire)
        await repo.accept(successor, spec, adapter_id="alpaca_paper", issuer="risk", guardian_instance_id="guardian",
            close_permit=permit(successor), replacement_receipt=receipt)
        await terminal(successor, "cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee", "FILLED")
        for index in range(2):
            await record(repo, fills, target, successor, index, native=f"replacement-close-{index}")
        completed = await service.reconcile(ProtectionTerminalRequest(query=scope, guardian_instance_id="guardian",
            guardian_epoch=1))
        assert completed.account is None and not completed.orders.ownership.complete
        assert all(lot.signed_remaining_contracts == lot.reserved_close_contracts == 0 for lot in completed.orders.lots)
