"""Confirmed price changes preserve the native remaining quantity and never need Risk."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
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
from tests.orders.test_options_groups_mariadb import database, inputs
from tests.orders.test_options_inbox_mariadb import apply, correlation, execution


@pytest.mark.integration
@pytest.mark.parametrize("case", ["partially_filled", "fully_filled", "unbalanced", "abandoned", "never_sent",
                                 "preflight_refused", "historical_unsent"])
def test_confirmed_open_replace(case):
    async def scenario():
        async with database() as (repo, _, sessions, target):
            base, _ = inputs(target)
            now = datetime.now(timezone.utc)
            wire = base.model_dump(mode="json")
            wire["entry_policy"].update(mode="MANUAL_START", trigger="IMMEDIATE_WHEN_ELIGIBLE",
                valid_from=utc_string(now - timedelta(minutes=1)), entry_deadline=utc_string(now + timedelta(minutes=5)),
                trade_date=now.date().isoformat())
            wire["exit_policy"]["due_at"] = utc_string(now + timedelta(minutes=10))
            wire["confirmation"].update(confirmed_at=utc_string(now - timedelta(seconds=1)),
                quote_as_of=utc_string(now - timedelta(seconds=2)), manual_override_reason="USER_FIXED_PER_LEG_LIMIT_PRICES")
            spec = OptionExecutionSpec.model_validate(wire)
            opening = ConfirmedOptionOpen(order_id=target.account_id, spec=spec)
            service = OptionGroupService(repo, guard=SimpleNamespace(guard=AsyncMock()), risk=None)
            service._confirmed_price = AsyncMock(return_value="alpaca_paper")
            if case == "preflight_refused":
                await OptionEventInbox(sessions).receive(target, source="TEST_UNRELATED",
                    raw_payload=b'{"kind":"unrelated"}', native_event_id="other-order")
            receipt = await service.accept_confirmed_open(opening)
            original, scope = opening.command(1), opening.scope()
            identity = receipt.resource_id
            dispatch = OptionGroupDispatchRepository(sessions)
            if case in {"preflight_refused", "historical_unsent"}:
                from ati_shared_sdk.common.options.cancel import OptionCancelRequest
                from src.broker_runner.option_dispatch import OptionDispatchRepository
                if case == "preflight_refused":
                    service.runner = SimpleNamespace(submit_option_group=AsyncMock(
                        side_effect=OptionDomainError("BROKER_OPTIONS_CONTRACT_INVALID", "Fixture pre-send refusal")))
                    await service.dispatch(original)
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
                    guard=service.guard), account=None)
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
            broker_ahead = False
            async def observe(query):
                return await evidence.snapshot(target, observed_runner_head=0, protection_query=query)
            async def account_snapshot(checked, *, refresh):
                assert checked == target and refresh
                orders = await observe(scope)
                as_of = utc_string(datetime.now(timezone.utc))
                contracts = {leg.contract.contract_id:leg.contract for leg in spec.legs}
                positions = [SimpleNamespace(contract=contracts[lot.contract_id], broker_as_of=as_of,
                    signed_contracts=lot.signed_remaining_contracts) for lot in orders.ownership.lots]
                if broker_ahead:
                    positions.append(SimpleNamespace(contract=spec.legs[0].contract, broker_as_of=as_of, signed_contracts=1))
                return SimpleNamespace(complete=False,
                    observation=SimpleNamespace(execution_target=target, as_of=as_of, open_order_refs=[],
                        orders_complete=True, positions_complete=True, positions=positions))
            async def finish(*, abandon=False):
                return await finish_confirmed_open(repo, SimpleNamespace(repository=evidence, protection_snapshot=observe),
                    SimpleNamespace(snapshot=account_snapshot), identity, request,
                    adapter=AsyncMock(return_value="alpaca_paper"), abandon=abandon)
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
                broker_ahead = True
                with pytest.raises(OptionDomainError, match="BROKER_POSITION_CHANGED"):
                    await finish()
                assert len((await observe(scope)).groups) == 1
                broker_ahead = False
            result = await finish()
            if case in {"abandoned","fully_filled","unbalanced"}:
                assert result.status == "SUPERSEDED"
                assert len((await observe(scope)).groups) == 1
                return
            assert result.status == "ACCEPTED" and await finish() == result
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
