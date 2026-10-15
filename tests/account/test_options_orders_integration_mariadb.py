"""Account HTTP -> Orders HTTP -> real financial authority; broker input is synthetic."""

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.order_events import native_order_reference
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from ati_shared_sdk.common.options.round_cashflows import project_round_cashflows
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationRequest, LifecycleAllocationQuery
from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery,project_delivery_lots
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.options_service.reconciliation_views import owned_lifecycle_receipt
from src.account.options_repository import OptionAccountRepository
from src.account.options_service import OptionAccountEvidenceService
from src.account.routes.options import router
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_account_fees import OptionAccountFeeCollector
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_lifecycle_allocation import OptionLifecycleAllocationService
from src.orders.routes.options_lifecycle import router as lifecycle_router
from src.orders.routes.options_fees import router as fees_router
from src.orders.routes.options_protection import router as protection_router
from src.orders.options_fee_review import OptionFeeReviewService
from tests.account.test_options_repository_mariadb import database as account_database, evidence, copy
from tests.orders.test_options_groups_mariadb import database as orders_database, inputs, prepare, record, execution
from tests.orders.test_options_ownership_mariadb import app as orders_app, make_service, native_link


pytestmark = pytest.mark.integration


async def local_lifecycle_flow(sessions, orders, guard, spec, opening, allocation):
    """Use the original native event and real Orders lots through Local controls."""
    from pathlib import Path
    from uuid import uuid4
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
    from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationReceipt
    from ati_shared_sdk.common.http_security import create_access_token
    from src.options_service.application import CreateBasket, create_app
    from src.options_service.repository import LocalOptionsRepository, wire
    from src.options_service.service import LocalOptionsService
    sql=(Path(__file__).resolve().parents[2]/'data/algo_trader.sql').read_text()
    async with sessions() as session:
        for suffix in ('LOCAL_ORCHESTRATION','LOCAL_IMPORTS'):
            block=sql.split(f'-- ATI_OPTIONS_V9_{suffix}_BEGIN',1)[1].split(f'-- ATI_OPTIONS_V9_{suffix}_END',1)[0]
            block='\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--'))
            for statement in block.split(';'):
                if statement.strip(): await session.execute(statement)
    subject='lifecycle-reviewer-'+str(uuid4())
    repository=LocalOptionsRepository(sessions)
    await repository.create(CreateBasket(basket_id=spec.basket_id,execution_target=allocation.context),subject,'create-anchor')
    group=opening.order_group
    entry=OptionEntryRequest(context=allocation.context,spec=spec,command_id=group.command_id,round_id=group.round_id,
        order_group_id=group.order_group_id,intent_id=group.intent_id)
    anchor=dict(round_id=group.round_id,basket_id=spec.basket_id,resource_version=1,state='ARMED',grant=dict(trade_date=spec.entry_policy.trade_date),entry_request=entry.model_dump(mode='json'))
    async with sessions() as session:
        await session.execute('''INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,payload,payload_hash)
            VALUES (:id,:basket,:day,1,'ARMED',:payload,:hash)''',dict(id=group.round_id,basket=spec.basket_id,
            day=spec.entry_policy.trade_date,payload=wire(anchor),hash=digest(anchor)))
    service=LocalOptionsService(repository,risk=None,orders=orders,guard=guard)
    app=create_app(service,jwt_secret='lifecycle-fixture',worker_enabled=False)
    token=create_access_token(subject,secret='lifecycle-fixture',expire_minutes=5)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://local',headers={'Authorization':'Bearer '+token}) as local:
            path='/options-api/v1/rounds/'+group.round_id+'/lifecycle-review'
            response=await local.get(path,params={'event_ref':allocation.event_ref})
            assert response.status_code==200,response.text
            review=response.json()
            assert review['can_allocate'] and review['previous_event_ref']==allocation.previous_event_ref
            assert 'previous' not in review and 'account_checkpoint' not in review
            assert {item['lot_id'] for item in review['lots']} >= {choice.lot_id for choice in allocation.allocations}
            request=dict(context=allocation.context.model_dump(mode='json'),expected_version=review['resource_version'],
                event_ref=allocation.event_ref,previous_event_ref=allocation.previous_event_ref,review_hash=review['review_hash'],
                allocations=[choice.model_dump(mode='json') for choice in allocation.allocations],reason='Review the retained native revision against the actual owned lot.')
            outsider=create_access_token('outsider-'+subject,secret='lifecycle-fixture',expire_minutes=5)
            assert (await local.get(path,params={'event_ref':allocation.event_ref},headers={'Authorization':'Bearer '+outsider})).status_code==404
            stale=await local.post(path+'/allocate',json={**request,'review_hash':'0'*64},headers={'Idempotency-Key':'stale-'+allocation.command_id})
            assert stale.status_code==409,stale.text
            accepted=await local.post(path+'/allocate',json=request,headers={'Idempotency-Key':allocation.command_id})
            assert accepted.status_code==202,accepted.text
            identity=accepted.json()['resource_id']
            # Rebuild the Local worker before it handles the durable intent.
            restarted=LocalOptionsService(LocalOptionsRepository(sessions),risk=None,orders=orders,guard=guard)
            finished=await restarted.process_control(identity)
            assert finished['phase']=='SUCCEEDED' and finished['approved_by']==subject and finished['request']['reason']==request['reason']
            result=await local.get('/options-api/v1/controls/'+identity)
            assert result.status_code==200 and result.json()['phase']=='SUCCEEDED'
            assert (await local.post(path+'/allocate',json=request,headers={'Idempotency-Key':allocation.command_id})).json()==accepted.json()
            assert (await restarted.process_control(identity))['result']==finished['result']
            receipt=LifecycleAllocationReceipt.model_validate(finished['result'])
            # Exercise the same native assignment/correction/reversal facts,
            # without creating another financial scenario or approval fixture.
            import csv
            import io
            from src.options_service.round_queries import RoundEvidenceQuery, frozen_round_metadata, round_item_matches
            from src.options_service.round_exports import round_csv
            archive=await orders.lifecycle_allocations(LifecycleAllocationQuery(context=entry.context,after_sequence=0,limit=100))
            metadata=await frozen_round_metadata(repository,anchor,entry)
            summaries=[owned_lifecycle_receipt(item,spec.basket_id,group.round_id,
                affected_lots=archive.affected_lots.get(item.event.revision_ref,())) for item in archive.receipts]
            summaries=[item for item in summaries if item is not None]
            current=next(item for item in summaries if item['sequence']==receipt.financial_sequence)
            event_date=current['effective_at'][:10] if current['effective_at'] else current['effective_date']
            state='REVERSED' if current['reversed'] else 'REVIEW_REQUIRED' if current['review_required'] else 'ATTRIBUTED'
            filters=RoundEvidenceQuery(environment=entry.context.environment,account_id=entry.context.account_id,
                underlying=spec.legs[0].contract.underlying,basket_id=spec.basket_id,plan_version=spec.plan_version,
                template_id=spec.template_pins[0].template_id if spec.template_pins else 'CUSTOM',
                status=state,from_date=date.fromisoformat(event_date),to_date=date.fromisoformat(event_date))
            selected=[item for item in summaries if round_item_matches(metadata,filters,item,'lifecycle')]
            assert current in selected
            assert not round_item_matches(metadata,filters.model_copy(update={'plan_version':spec.plan_version+1}),current,'lifecycle')
            content,headers=round_csv(dict(metadata,items=selected,source_state='LIFECYCLE_ARCHIVE'),filters,'lifecycle')
            rows=list(csv.DictReader(io.StringIO(content)))
            exported=next(item for item in rows if item['sequence']==str(receipt.financial_sequence))
            assert exported['cash_delta']==current['cash_delta'] and exported['report_as_of']==headers['X-Options-As-Of']
            assert 'attributions' not in exported and 'affected_lots' not in exported
            deliveries=await orders.delivery_lots(DeliveryLotQuery(context=entry.context,basket_id=spec.basket_id,round_id=group.round_id,limit=100))
            items=[dict(item.model_dump(mode='json'),signed_remaining_shares=item.signed_remaining_shares,
                available_shares=item.available_shares) for item in deliveries.items]
            delivery_filters=filters.model_copy(update={'status':'OPEN'})
            selected=[item for item in items if round_item_matches(metadata,delivery_filters,item,'deliveries')]
            content,headers=round_csv(dict(metadata,items=selected,source_state='LIFECYCLE_ALLOCATION'),delivery_filters,'deliveries')
            rows=list(csv.DictReader(io.StringIO(content)))
            assert len(rows)==len(selected)==int(headers['X-Options-Row-Count'])
            assert [item['signed_remaining_shares'] for item in rows]==[str(item['signed_remaining_shares']) for item in selected]
            if current['reversed']:
                assert not rows
            return receipt
    finally:
        async with sessions() as session:
            for table in ('option_local_control','option_local_operation','option_local_round'):
                await session.execute(f'DELETE FROM {table} WHERE basket_id=:basket',dict(basket=spec.basket_id))
            await session.execute('DELETE FROM option_local_basket WHERE basket_id=:basket',dict(basket=spec.basket_id))
            for table in ('option_local_event','option_local_event_cursor'):
                await session.execute(f'DELETE FROM {table} WHERE subject=:subject',dict(subject=subject))


async def review_fee_flow(orders_application, orders_http, collector, target, basket_id, fill_id, account, fills, cash):
    """Continue the existing unlinked fee through the Local user API."""
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.http_security import create_access_token
    from src.options_service.application import create_app
    from src.options_service.service import LocalOptionsService

    orders_application.state.option_fee_review_service = OptionFeeReviewService(collector)
    orders = OptionOrdersClient("http://orders", service_token="s" * 32, client=orders_http)
    async def read(basket, subject):
        if basket != basket_id or subject != "fee-reviewer":
            raise OptionDomainError("BASKET_NOT_FOUND", "Basket is not owned by this user.", status=404)
        return {"execution_target": target.model_dump(mode="json")}
    repository = SimpleNamespace(read=read, sessions=collector.sessions,
        operation_id=lambda basket, subject, command: digest([basket, subject, command]))
    service = LocalOptionsService(repository, risk=None, orders=orders, guard=collector.guard)
    app = create_app(service, jwt_secret="f" * 32, worker_enabled=False)
    token = create_access_token("fee-reviewer", secret="f" * 32, expire_minutes=10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local",
        headers={"Authorization": "Bearer " + token}) as local:
        path = f"/options-api/v1/baskets/{basket_id}/fees"
        response = await local.get(path + "/pending")
        assert response.status_code == 200, response.text
        pending = response.json()["fees"]
        assert len(pending) == 1 and pending[0]["fee"]["broker_execution_id"] is None
        request = dict(fee_key=pending[0]["fee_key"], fee_hash=pending[0]["fee_hash"], fill_id=fill_id,
            expected_fee_revision=2, reason="Associate the retained ORF fee after explicit user review.")
        stale = await local.post(path + "/allocate", json={**request, "expected_fee_revision": 1},
            headers={"Idempotency-Key": "stale-fee-review"})
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "ACCOUNT_FEE_REVISION_CONFLICT"
        response = await local.post(path + "/allocate", json=request, headers={"Idempotency-Key": "review-unlinked-fee"})
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["request"]["reviewed_by"] == "fee-reviewer" and receipt["fee"]["broker_execution_id"] is None
        assert receipt["revision"]["revision"] == 3 and receipt["revision"]["fee_cash"] == "0.27"
        orders_application.state.option_fee_review_service = OptionFeeReviewService(
            OptionAccountFeeCollector(collector.sessions, collector.client, collector.guard))
        assert (await local.post(path + "/allocate", json=request,
            headers={"Idempotency-Key": "review-unlinked-fee"})).json() == receipt
        assert (await local.get(path + "/pending")).json()["fees"] == []
        assert (await local.post(path + "/allocate", json={**request, "reason": "changed"},
            headers={"Idempotency-Key": "review-unlinked-fee"})).status_code == 409
    financial = await fills.get_fill(target, fill_id)
    assert financial["fee"]["revision"] == 3 and financial["commission_decimal"] == "0.27"
    proof = await account.snapshot(target, refresh=True)
    assert len(proof.ownership.allocated_fee_refs) == 3 and proof.observation.cash_available == cash
    assert proof.ownership.lots and all(abs(item.signed_remaining_contracts) == 2 for item in proof.ownership.lots)


async def review_ib_fee_flow(orders_application, orders_http, collector, target, basket_id, fill, account, fills, cash):
    """Continue the original fee/refund review with retained native commissions."""
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.http_security import create_access_token
    from ati_shared_sdk.common.options.models import FeeRevision
    from src.options_service.application import create_app
    from src.options_service.service import LocalOptionsService

    base = FeeRevision(fill_id=fill.fill_id, revision=1, fee_cash="0.6", currency="USD",
        status="FINAL", effective_at=fill.effective_at)
    await fills.record_fee(target, fee=base, raw_ref="explicit-ib-commission-fixture")
    assert await collector.collect(target) == 0
    orders_application.state.option_fee_review_service = OptionFeeReviewService(collector)
    orders = OptionOrdersClient("http://orders", service_token="s" * 32, client=orders_http)
    async def read(basket, subject):
        assert (basket, subject) == (basket_id, "fee-reviewer")
        return {"execution_target": target.model_dump(mode="json")}
    repository = SimpleNamespace(read=read, sessions=collector.sessions,
        operation_id=lambda basket, subject, command: digest([basket, subject, command]))
    app = create_app(LocalOptionsService(repository, risk=None, orders=orders, guard=collector.guard),
        jwt_secret="f" * 32, worker_enabled=False)
    token = create_access_token("fee-reviewer", secret="f" * 32, expire_minutes=10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local",
        headers={"Authorization": "Bearer " + token}) as local:
        path = f"/options-api/v1/baskets/{basket_id}/fees"
        pending = (await local.get(path + "/pending")).json()["fees"]
        assert [item["fee"]["fee_cash"] for item in pending] == ["0.12", "-0.02"]
        for index, expected in enumerate(("0.72", "0.7")):
            request = dict(fee_key=pending[index]["fee_key"], fee_hash=pending[index]["fee_hash"],
                fill_id=fill.fill_id, expected_fee_revision=index + 1,
                reason="Reviewed cash adjustment separate from the retained execution commission.")
            response = await local.post(path + "/allocate", json=request,
                headers={"Idempotency-Key": "review-ib-fee-" + str(index)})
            assert response.status_code == 200, response.text
            receipt = response.json()
            assert receipt["revision"]["fee_cash"] == expected and receipt["revision"]["status"] == "PROVISIONAL"
            orders_application.state.option_fee_review_service = OptionFeeReviewService(
                OptionAccountFeeCollector(collector.sessions, collector.client, collector.guard))
            assert (await local.post(path + "/allocate", json=request,
                headers={"Idempotency-Key": "review-ib-fee-" + str(index)})).json() == receipt
        assert (await local.get(path + "/pending")).json()["fees"] == []
    # The next native fee revision changes only the base, retaining both
    # reviewed adjustments and an independent financial revision sequence.
    updated = base.model_copy(update=dict(revision=2, fee_cash="0.62"))
    await fills.record_fee(target, fee=updated, raw_ref="explicit-ib-commission-correction-fixture")
    financial = await fills.get_fill(target, fill.fill_id)
    assert financial["fee"]["revision"] == 4 and financial["commission_decimal"] == "0.72"
    await fills.record_fee(target, fee=updated, raw_ref="replayed-ib-commission-fixture")
    await fills.record_fee(target, fee=base, raw_ref="replayed-original-ib-commission-fixture")
    assert await fills.get_fill(target, fill.fill_id) == financial
    proof = await account.snapshot(target, refresh=True)
    assert len(proof.ownership.allocated_fee_refs) == 2 and proof.observation.cash_available == cash
    assert all(abs(lot.signed_remaining_contracts) == 2 for lot in proof.ownership.lots)


@pytest.mark.parametrize("broker_name", ["ALPACA", "IBKR", "provider-v3"])
def test_full_account_refresh_and_checkpoint_recovery_use_orders_authority_and_block_external_changes(broker_name):
    async def scenario():
        async with account_database(broker=broker_name) as (account, target, now, account_sessions):
            account.clock = lambda: datetime.now(timezone.utc)
            now[0] = account.clock()
            async with orders_database(target) as (groups, fills, sessions, _):
                spec, command = inputs(target)
                await prepare(groups, sessions, spec, command)
                for index in (0, 1): await record(groups, fills, target, command, leg_index=index)
                await native_link(OptionEventInbox(sessions), target, command)
                observed, _, caps = evidence(target, now[0])
                positions = []
                for leg in spec.legs:
                    quantity = 2 if leg.ratio > 0 else -2
                    positions.append(copy(observed.positions[0], contract=leg.contract.model_dump(mode="json"),
                        broker_position_ref=leg.leg_id, broker_binding_id=leg.leg_id,
                        signed_contracts=quantity, cost_basis_cash=str(quantity * 240)))
                owned_ref = native_order_reference(target, "fixture-session", "17")
                native_fill = execution(command)
                fee = dict(source="custom-account-fee" if broker_name == "provider-v3" else "ALPACA_ACCOUNT_FEE", activity_id="fee-1", fee_subtype="ORF", fee_cash="0.12",
                    currency="USD", effective_at=None, effective_date="2026-10-06",
                    broker_execution_id=native_fill.broker_execution_id, raw_ref="native-fee-1")
                observed = copy(observed, positions=positions, open_order_refs=[owned_ref], fees=[fee,
                    {**fee, "activity_id": "fee-2", "fee_cash": "0.03", "raw_ref": "native-fee-2"},
                    {**fee, "activity_id": "unlinked-fee", "broker_execution_id": None, "raw_ref": "native-fee-3"}])
                if broker_name == "IBKR":
                    observed = copy(observed, fees=[])
                broker = SimpleNamespace(guard_target=AsyncMock(), option_account_observation=AsyncMock(return_value=observed),
                    option_account_capabilities=AsyncMock(return_value=caps))
                orders_application = orders_app(make_service(sessions, target))
                orders_application.state.options_service_auth = OptionServiceAuth({"account": "a" * 32, "options": "s" * 32})
                orders_application.include_router(lifecycle_router)
                orders_application.include_router(fees_router)
                orders_application.include_router(protection_router)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_application), base_url="http://orders") as orders_http:
                    remote = OptionOrdersClient("http://orders", service_token="a" * 32, client=orders_http)
                    application = FastAPI()
                    application.add_exception_handler(OptionDomainError, option_error_response)
                    application.state.options_service_auth = OptionServiceAuth({"risk": "r" * 32, "orders": "o" * 32, "options": "s" * 32})
                    application.state.option_account_service = OptionAccountEvidenceService(account, broker=broker, orders=remote)
                    application.include_router(router)
                    path = f"/internal/options/v1/accounts/{target.account_id}"
                    body = dict(context=target.model_dump(mode="json"), max_age_ms=5000, refresh=True, include_positions=True, include_open_orders=True)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://account",
                            headers={"Authorization": "Bearer " + "r" * 32}) as http:
                        consumer = OptionAccountClient("http://account", service_token="r" * 32, client=http)
                        first = (await consumer.snapshot(target, refresh=True)).require_fresh().model_dump(mode="json")
                        assert await consumer.capabilities(target) == caps
                        assert first["complete"] and len(first["ownership"]["lots"]) == 2
                        assert first["ownership"]["owned_order_refs"] == [owned_ref]
                        restored = OptionAccountRepository(account_sessions)
                        assert await restored.by_checkpoint(target, first["checkpoint"]) == first
                        refreshed = await http.post(path + "/snapshots", json=body)
                        assert refreshed.status_code == 200, refreshed.text
                        assert refreshed.json()["complete"] and refreshed.json()["account_sequence"] == 2
                        assert refreshed.json()["observation"] == first["observation"]
                        assert refreshed.json()["checkpoint"] != first["checkpoint"]
                        # Subsequent original lifecycle/fee steps request a new
                        # broker observation, rather than replaying the initial
                        # five-second snapshot after a long review operation.
                        async def current_observation(_target):
                            value = broker.option_account_observation.return_value
                            observed_at = utc_string(datetime.now(timezone.utc))
                            return copy(value, snapshot_id=value.snapshot_id + '-' + observed_at,
                                as_of=observed_at, received_at=observed_at,
                                positions=[copy(position, broker_as_of=observed_at, received_at=observed_at)
                                    for position in value.positions])
                        broker.option_account_observation.side_effect = current_observation
                        if broker_name != "IBKR":
                            # Existing background journal pass also attributes exact Account fees.
                            orders_account = OptionAccountClient("http://account", service_token="o" * 32, client=http)
                            guard = orders_application.state.option_ownership_service.guard
                            async def journal(query):
                                return JournalPage(context=query.context, after_sequence=0, head_sequence=0,
                                    next_sequence=0, has_more=False, events=[])
                            runner = SimpleNamespace(option_journal_events=AsyncMock(side_effect=journal))
                            collector = OptionJournalCollector(sessions, runner, guard)
                            collector.account_fees = OptionAccountFeeCollector(sessions, orders_account, guard)
                            assert all(entry.allocation_status == "UNALLOCATED" for entry in (await orders_account.fees(target)).fees)
                            await collector.collect(target)
                            financial = await fills.get_fill(target, native_fill.fill_id)
                            assert financial["commission_decimal"] == "0.15" and financial["fee"]["revision"] == 2
                            assert financial["fee"]["status"] == "PROVISIONAL"
                            assert financial["fee"]["effective_at"] == native_fill.effective_at
                            allocated_fees = await consumer.snapshot(target, refresh=True)
                            assert len(allocated_fees.ownership.allocated_fee_refs) == 2
                            assert allocated_fees.observation.cash_available == observed.cash_available
                            fee_page = await orders_account.fees(target)
                            assert [entry.allocation_status for entry in fee_page.fees] == ["ALLOCATED", "ALLOCATED", "UNALLOCATED"]
                            assert all(entry.fee.effective_date == "2026-10-06" and entry.fee.effective_at is None for entry in fee_page.fees)
                            collector.account_fees = OptionAccountFeeCollector(sessions, orders_account, guard)
                            await collector.collect(target)
                            assert await fills.get_fill(target, native_fill.fill_id) == financial
                            await review_fee_flow(orders_application, orders_http, collector.account_fees,
                                target, spec.basket_id, native_fill.fill_id, consumer, fills, observed.cash_available)
                        # External position changes are differences, never new allocated lots.
                        external = copy(positions[0], signed_contracts=3, cost_basis_cash="720")
                        broker.option_account_observation.return_value = copy(observed, snapshot_id="external", positions=[external, positions[1]],
                            open_order_refs=[owned_ref, "external-order"])
                        response = await http.post(path + "/snapshots", json=body)
                        assert response.status_code == 200, response.text
                        second = response.json()
                        assert not second["complete"] and {"UNOWNED_ORDERS", "UNALLOCATED_POSITION"} <= set(second["blocking_reasons"])
                        assert second["ownership"]["lots"] == first["ownership"]["lots"]
                        # Lifecycle is review-only until Orders explicitly allocates its revision.
                        short = next(leg for leg in spec.legs if leg.ratio < 0)
                        from decimal import Decimal
                        cash = str(Decimal(short.contract.strike) * 100)
                        if broker_name == "IBKR":
                            from tests.account.ib_flex_fixture import assignment
                            event = await assignment(target, short, account_sessions, observed.as_of, account_http=http, broker=broker)
                            observed = copy(observed, fees=[fee.model_dump(mode="json") for fee in broker.fixture_flex_fees],
                                fees_complete=False, fee_quality_reasons=["IB_COMMISSION_RECONCILIATION_REQUIRED"])
                        else:
                            from tests.account.alpaca_lifecycle_fixture import assignment as alpaca_assignment
                            event = await alpaca_assignment(target, short, account_sessions)
                        after_assignment = [copy(p, signed_contracts=-1, cost_basis_cash="-240")
                            if p.contract.contract_id == short.contract.contract_id else p for p in positions]
                        broker.option_account_observation.return_value = copy(observed, snapshot_id="assignment",
                            positions=after_assignment, lifecycle_events=[event])
                        response = await http.post(path + "/snapshots", json=body)
                        assert response.status_code == 200, response.text
                        assert "UNALLOCATED_LIFECYCLE" in response.json()["blocking_reasons"]
                        assert response.json()["ownership"]["allocated_lifecycle_refs"] == []
                        assert not (await consumer.snapshot(target)).complete
                        orders_account = OptionAccountClient("http://account", service_token="o" * 32, client=http)
                        if broker_name == "IBKR":
                            fee_page = await orders_account.fees(target)
                            assert [entry.fee.fee_cash for entry in fee_page.fees] == ["0.12", "-0.02"]
                            assert all(entry.allocation_status == "UNALLOCATED" for entry in fee_page.fees)
                            assert all(entry.fee.broker_execution_id is None for entry in fee_page.fees)
                            await review_ib_fee_flow(orders_application, orders_http,
                                OptionAccountFeeCollector(sessions, orders_account, orders_application.state.option_ownership_service.guard),
                                target, spec.basket_id, native_fill, consumer, fills, observed.cash_available)
                        orders_application.state.option_lifecycle_service = OptionLifecycleAllocationService(
                            orders_application.state.option_ownership_service, orders_account)
                        options = OptionOrdersClient("http://orders", service_token="s" * 32, client=orders_http)
                        owned_short = next(lot for lot in first["ownership"]["lots"] if lot["contract_id"] == short.contract.contract_id)
                        allocation = LifecycleAllocationRequest(context=target, command_id="assign-owned-lot",
                            event_ref=event.revision_ref, previous_event_ref=None,
                            allocations=[dict(lot_id=owned_short["lot_id"], contracts=1)])
                        receipt = await local_lifecycle_flow(sessions,options,orders_application.state.option_ownership_service.guard,spec,command,allocation)
                        allocation = receipt.request
                        financial_query = ProtectionOrdersQuery(context=target, basket_id=command.order_group.basket_id,
                            round_id=command.order_group.round_id, protection_session_id=command.order_group.protection_session_id,
                            plan_hash=command.order_group.plan_hash)
                        initial_cash = project_round_cashflows(await options.research_snapshot(financial_query))
                        assert initial_cash.lifecycle_cashflow == Decimal(cash) and initial_cash.quantities_agree
                        assert not initial_cash.delivery_flat
                        own = receipt.attributions[0]
                        projected = owned_lifecycle_receipt(receipt,own.basket_id,own.round_id,detail=True)
                        assert projected['delivered_shares'] == -100 and projected['cash_delta'] == own.cash_delta
                        assert projected['effective_at'] == receipt.event.effective_at and projected['effective_date'] == receipt.event.effective_date
                        assert projected['attributions'] == [item.model_dump(mode='json') for item in receipt.attributions if item.round_id==own.round_id and item.basket_id==own.basket_id]
                        assert owned_lifecycle_receipt(receipt,'another-basket',own.round_id,detail=True) is None
                        assert receipt.review_required and receipt.disposition == "REVIEW_ONLY"
                        assert receipt.attributions[0].delivered_shares == -100
                        assert Decimal(receipt.attributions[0].cash_delta) == Decimal(cash)
                        # A restarted handler recovers the immutable command receipt.
                        orders_application.state.option_lifecycle_service = OptionLifecycleAllocationService(
                            orders_application.state.option_ownership_service, orders_account)
                        assert await options.allocate_lifecycle(allocation) == receipt
                        page = await options.lifecycle_allocations(LifecycleAllocationQuery(context=target, after_sequence=0, limit=100))
                        assert page.receipts == [receipt] and not page.has_more
                        delivery_query=DeliveryLotQuery(context=target,basket_id=own.basket_id,round_id=own.round_id,limit=1)
                        delivered=await options.delivery_lots(delivery_query)
                        assert delivered.items==project_delivery_lots([receipt]) and not delivered.has_more
                        delivery=delivered.items[0]
                        assert delivery.signed_delivered_shares==-100 and delivery.cash_delta==own.cash_delta
                        assert delivery.source_option_lot_id==own.lot_id and delivery.effective_at==event.effective_at and delivery.effective_date==event.effective_date
                        after=await options.delivery_lots(delivery_query.model_copy(update=dict(after_lot_id=delivery.lot_id,expected_checkpoint=delivered.checkpoint)))
                        assert not after.items and not after.has_more and after.checkpoint==delivered.checkpoint
                        allocated = await consumer.snapshot(target, refresh=True)
                        assert allocated.ownership.allocated_lifecycle_refs == [event.revision_ref]
                        assert next(lot for lot in allocated.ownership.lots if lot.lot_id == owned_short["lot_id"]).signed_remaining_contracts == -1
                        assert not allocated.unallocated_lifecycle
                        if broker_name == "IBKR":
                            corrected = await assignment(target, short, account_sessions, observed.as_of,
                                account_http=http, broker=broker, contracts=2)
                        else:
                            corrected = await alpaca_assignment(target, short, account_sessions, status="correct", contracts=2)
                        revised_positions = [copy(p, signed_contracts=0, cost_basis_cash="0")
                            if p.contract.contract_id == short.contract.contract_id else p for p in positions]
                        broker.option_account_observation.return_value = copy(observed, snapshot_id="assignment-corrected",
                            positions=revised_positions, lifecycle_events=[corrected])
                        correction = LifecycleAllocationRequest(context=target, command_id="correct-owned-assignment",
                            event_ref=corrected.revision_ref, previous_event_ref=event.revision_ref,
                            allocations=[dict(lot_id=owned_short["lot_id"], contracts=2)])
                        revised = await local_lifecycle_flow(sessions,options,orders_application.state.option_ownership_service.guard,spec,command,correction)
                        correction = revised.request
                        assert revised.event.revision == 2 and revised.event.correction_of_revision == 1
                        assert revised.attributions[0].delivered_shares == -200
                        assert Decimal(revised.attributions[0].cash_delta) == 2 * Decimal(cash)
                        assert await options.allocate_lifecycle(correction) == revised
                        financial = await options.research_snapshot(financial_query)
                        assert len(financial.lifecycle_effects) == 1
                        assert project_round_cashflows(financial).lifecycle_cashflow == 2 * Decimal(cash)

                        revised_delivery=await options.delivery_lots(delivery_query)
                        assert len(revised_delivery.items)==1 and revised_delivery.items[0].lot_id==delivery.lot_id
                        assert revised_delivery.items[0].delivery_event_id==delivery.delivery_event_id
                        assert revised_delivery.items[0].signed_delivered_shares==-200
                        assert revised_delivery.items==project_delivery_lots([receipt,revised])
                        with pytest.raises(OptionDomainError) as stale_delivery:
                            await options.delivery_lots(delivery_query.model_copy(update=dict(after_lot_id=delivery.lot_id,expected_checkpoint=delivered.checkpoint)))
                        assert stale_delivery.value.code=='DELIVERY_PAGE_CHANGED' and stale_delivery.value.status==409
                        latest = await consumer.snapshot(target, refresh=True)
                        assert latest.ownership.allocated_lifecycle_refs == [corrected.revision_ref]
                        assert not latest.unallocated_lifecycle
                        assert all(item.unallocated_signed_contracts == 0 for item in allocated.position_diffs)
                        assert "DELIVERED_ASSET_REVIEW_REQUIRED" in allocated.blocking_reasons and not allocated.complete
                        # An explicit normalized zero revision cancels the
                        # previous economic effect; omitted broker rows cannot.
                        previous_event = corrected
                        if broker_name == "IBKR":
                            canceled = await assignment(target, short, account_sessions, observed.as_of,
                                account_http=http, broker=broker, contracts=2, canceled=True)
                            assert await assignment(target, short, account_sessions, observed.as_of,
                                account_http=http, broker=broker, expected_revision=3) == canceled
                        else:
                            canceled = await alpaca_assignment(target, short, account_sessions, status="canceled", contracts=2)
                            # Re-reading original executed bytes after cancel must
                            # return the saved latest revision, never revive it.
                            assert await alpaca_assignment(target, short, account_sessions) == canceled
                        assert canceled.revision == 3 and canceled.correction_of_revision == corrected.revision
                        assert canceled.signed_option_contracts_delta == canceled.delivered_shares == 0 and canceled.cash_delta == "0"
                        broker.option_account_observation.return_value = copy(observed, snapshot_id="assignment-reversed",
                            positions=positions, lifecycle_events=[canceled])
                        reversal = LifecycleAllocationRequest(context=target, command_id="reverse-owned-assignment",
                            event_ref=canceled.revision_ref, previous_event_ref=previous_event.revision_ref, allocations=[])
                        reversed_receipt = await local_lifecycle_flow(sessions,options,orders_application.state.option_ownership_service.guard,spec,command,reversal)
                        reversal = reversed_receipt.request
                        assert not reversed_receipt.review_required and not reversed_receipt.attributions
                        orders_application.state.option_lifecycle_service = OptionLifecycleAllocationService(
                            orders_application.state.option_ownership_service, orders_account)
                        assert await options.allocate_lifecycle(reversal) == reversed_receipt
                        archive=await options.lifecycle_allocations(LifecycleAllocationQuery(context=target,after_sequence=0,limit=100))
                        assert archive.receipts==[receipt,revised,reversed_receipt]
                        affected=archive.affected_lots[canceled.revision_ref]
                        assert len(affected)==1 and affected[0].lot_id==own.lot_id
                        assert set(affected[0].model_dump())=={'lot_id','basket_id','round_id','leg_id','contract_id'}
                        zero=owned_lifecycle_receipt(reversed_receipt,own.basket_id,own.round_id,detail=True,affected_lots=affected)
                        assert zero['reversed'] and zero['signed_option_contracts_delta']==zero['delivered_shares']==0
                        assert zero['cash_delta']=='0' and zero['attributions']==[]
                        assert zero['affected_lots']==[item.model_dump(mode='json') for item in affected]
                        assert owned_lifecycle_receipt(reversed_receipt,'another-basket',own.round_id,detail=True,affected_lots=affected) is None
                        assert not (await options.delivery_lots(delivery_query)).items
                        financial = await options.research_snapshot(financial_query)
                        assert financial.lifecycle_effects == financial.delivery_lots == financial.delivery_exits == []
                        assert project_round_cashflows(financial).lifecycle_cashflow == 0
                        assert project_round_cashflows(financial).quantities_agree

                        assert project_delivery_lots(archive.receipts)==[]
                        restored_position = await consumer.snapshot(target, refresh=True)
                        assert restored_position.ownership.allocated_lifecycle_refs == [canceled.revision_ref]
                        assert not restored_position.unallocated_lifecycle
                        assert "DELIVERED_ASSET_REVIEW_REQUIRED" not in restored_position.blocking_reasons
                        assert next(lot for lot in restored_position.ownership.lots if lot.lot_id == owned_short["lot_id"]).signed_remaining_contracts == -2
                        assert all(item.unallocated_signed_contracts == 0 for item in restored_position.position_diffs)
                        assert await restored.by_checkpoint(target, first["checkpoint"]) == first
    asyncio.run(scenario())
