"""Continue the existing isolated stock main flow with an attributed delivery exit."""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import httpx

from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.account_evidence import BrokerPositionEvidence, LifecycleEvidence
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.delivery_close import DeliveryCloseRequest
from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationRequest
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from ati_shared_sdk.common.options.round_cashflows import project_round_cashflows
from src.orders.options_lifecycle_allocation import OptionLifecycleAllocationService
from src.orders.routes.options_lifecycle import router as lifecycle_router
from src.orders.routes.options_protection import router as protection_router
from src.options_service.application import CreateBasket, create_app
from src.options_service.repository import LocalOptionsRepository, wire
from src.options_service.service import LocalOptionsService
from tests.account.test_options_repository_mariadb import copy
from tests.orders.test_options_groups_mariadb import database, inputs, prepare, record
from tests.orders.test_options_ownership_mariadb import make_service
from tests.risk_service.test_exposure_api_security import TOKENS


async def delivery_exit_main_flow(fixture):
    env = fixture.env
    async with database(target_override=env.target,keep_account=True) as (groups, fills, sessions, target):
        spec, opening = inputs(target, suffix='delivery')
        await prepare(groups, sessions, spec, opening)
        for index in (0, 1):
            await record(groups, fills, target, opening, leg_index=index)
        ownership = make_service(sessions, target)
        ownership.guard = fixture.guard
        fixture.broker_source.delivery_ownership = ownership
        # Exercise a long call on Alpaca, assignment of a short call on IB.
        # Both directions use the same original stock services and native reads.
        selected = 0 if fixture.broker == 'ALPACA' else 1
        direction = 1 if selected == 0 else -1
        contract = spec.legs[selected].contract
        now = utc_string(datetime.now(timezone.utc))
        event = LifecycleEvidence(source='ALPACA_ACTIVITIES' if fixture.broker == 'ALPACA' else 'IB_ACCOUNT',
            activity_id='delivery-' + target.account_id, revision=1, kind='EXERCISE' if direction == 1 else 'ASSIGNMENT',
            contract_id=contract.contract_id, signed_option_contracts_delta=-direction, underlying='SPY',
            delivered_shares=100 * direction, cash_delta=str(-100 * direction * Decimal(contract.strike)),
            currency='USD', effective_at=now, correction_of_revision=None, raw_ref='synthetic-native-delivery')
        positions = []
        for index, leg in enumerate(spec.legs):
            quantity = (1 if index == 0 else -1) * (1 if index == selected else 2)
            positions.append(BrokerPositionEvidence(contract=leg.contract, broker_binding_id='delivery-fixture-' + str(index),
                broker_position_ref='delivery-position-' + str(index), signed_contracts=quantity,
                cost_basis_cash=str(quantity * 100 * Decimal('1.123456789012')), cost_basis_unit='CASH_TOTAL',
                average_premium_per_unit=None, deliverable_hash=digest('STANDARD_100_SHARES'), raw_cost_ref='native-cost',
                broker_as_of=now, received_at=now))
        fixture.broker_source.delivery_positions = positions
        fixture.broker_source.delivery_events = [event]
        fixture.native_position[0] = direction * 100
        lifecycle = OptionLifecycleAllocationService(ownership, fixture.remote_account)
        fixture.orders_app.state.option_lifecycle_service = lifecycle
        fixture.orders_app.state.option_ownership_service = ownership
        fixture.orders_app.include_router(lifecycle_router)
        fixture.orders_app.include_router(protection_router)
        original = await ownership.option_ownership(target)
        selected_lot = next(item for item in original.lots if item.contract_id == contract.contract_id)
        allocation = await lifecycle.allocate(LifecycleAllocationRequest(context=target, command_id='attribute-native-delivery',
            event_ref=event.revision_ref, previous_event_ref=None, allocations=[dict(lot_id=selected_lot.lot_id, contracts=1)]))
        assert allocation.review_required and allocation.attributions[0].delivered_shares == direction * 100
        before = await fixture.remote_account.snapshot(target, refresh=True)
        assert not before.complete and set(before.blocking_reasons) == {'DELIVERED_ASSET_REVIEW_REQUIRED', 'OWNERSHIP_INCOMPLETE'}
        await env.repo.refresh_account(before)
        original_option_quantities = [(item.lot_id, item.signed_remaining_contracts) for item in before.ownership.lots]
        query = DeliveryLotQuery(context=target, basket_id=spec.basket_id, round_id=opening.order_group.round_id)
        lot = (await lifecycle.delivery_lots(query)).items[0]
        assert lot.available_shares == 100 and lot.closed_shares == lot.reserved_close_shares == 0

        source = (Path(__file__).resolve().parents[2] / 'data/algo_trader.sql').read_text()
        async with sessions() as session:
            for suffix in ('LOCAL_ORCHESTRATION', 'LOCAL_IMPORTS'):
                block = source.split(f'-- ATI_OPTIONS_V9_{suffix}_BEGIN')[1].split(f'-- ATI_OPTIONS_V9_{suffix}_END')[0]
                block = '\n'.join(line for line in block.splitlines() if not line.lstrip().startswith('--'))
                for statement in block.split(';'):
                    if statement.strip():
                        await session.execute(statement)
        subject = 'delivery-owner-' + target.account_id
        local_repository = LocalOptionsRepository(sessions)
        await local_repository.create(CreateBasket(basket_id=spec.basket_id, execution_target=target), subject, 'create-delivery-anchor')
        group = opening.order_group
        entry = OptionEntryRequest(context=target, spec=spec, command_id=group.command_id, round_id=group.round_id,
            order_group_id=group.order_group_id, intent_id=group.intent_id)
        anchor = dict(round_id=group.round_id, basket_id=spec.basket_id, resource_version=1, state='ARMED', entry_request=entry.model_dump(mode='json'))
        async with sessions() as session:
            await session.execute('''INSERT INTO option_local_round (round_id,basket_id,trade_date,round_no,state,payload,payload_hash)
                VALUES (:id,:basket,:day,1,'ARMED',:payload,:hash)''', dict(id=group.round_id,basket=spec.basket_id,
                day=spec.entry_policy.trade_date,payload=wire(anchor),hash=digest(anchor)))
        orders = OptionOrdersClient('http://orders', service_token=TOKENS['options'], client=fixture.orders_http)
        financial_query = ProtectionOrdersQuery(context=target, basket_id=spec.basket_id, round_id=group.round_id,
            protection_session_id=group.protection_session_id, plan_hash=group.plan_hash)
        before_cash = project_round_cashflows(await orders.research_snapshot(financial_query))
        assert before_cash.quantities_agree and not before_cash.delivery_flat
        assert before_cash.lifecycle_cashflow == Decimal(event.cash_delta) and before_cash.delivery_exit_cashflow == 0
        local_service = LocalOptionsService(local_repository, risk=None, orders=orders, guard=fixture.guard)
        local_app = create_app(local_service, jwt_secret='delivery-fixture', worker_enabled=False)
        command_id = 'close-approved-delivery'
        operation = local_repository.operation_id(spec.basket_id, subject, command_id)
        command = DeliveryCloseRequest(context=target, command_id='delivery_' + operation, basket_id=spec.basket_id,
            round_id=group.round_id, lot_id=lot.lot_id, event_ref=lot.event_ref, quantity=100, limit_price='20')
        fixture.delivery_native.update(order_id=992,native_id='992' if fixture.broker=='IBKR' else '00000000-0000-4000-8000-000000000006',
            ref=str(uuid5(NAMESPACE_URL,command.request_ref)),side='SELL' if direction>0 else 'BUY',quantity=100,status=['new'])
        token = create_access_token(subject,secret='delivery-fixture',expire_minutes=5)
        close_order = None
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=local_app),base_url='http://local',
                    headers={'Authorization':'Bearer '+token}) as local:
                payload = dict(context=target.model_dump(mode='json'),expected_version=1,lot_id=lot.lot_id,
                    event_ref=lot.event_ref,quantity=100,limit_price='20',reason='Confirm the native delivery against its original option lot.')
                path = '/options-api/v1/rounds/' + group.round_id + '/delivery-close'
                accepted = await local.post(path,json=payload,headers={'Idempotency-Key':command_id})
                assert accepted.status_code==202,accepted.text
                assert fixture.adapter.place_stock_order_guarded.await_count==2
                restarted = LocalOptionsService(LocalOptionsRepository(sessions),risk=None,orders=orders,guard=fixture.guard)
                pending = await restarted.process_control(accepted.json()['resource_id'])
                assert pending['phase']=='OBSERVING' and pending['result']['phase']=='ACKNOWLEDGED', pending
                close_order = pending['result']['order_id']
                assert pending['approved_by']==subject and pending['request']['reason']==payload['reason']
                assert fixture.adapter.place_stock_order_guarded.await_count==3
                reserved = (await lifecycle.delivery_lots(query)).items[0]
                assert reserved.reserved_close_shares==100 and reserved.closed_shares==reserved.available_shares==0
                retained = await env.dispatch_repo.get(target,close_order)
                assert retained['request'].claim.estimation_source=='delivery-owned-close-v1'
                assert retained['native_dispatch'].stock.side==fixture.delivery_native['side']
                assert retained['native_dispatch'].stock.position_effect=='CLOSE'
                assert retained['estimate'].required_cash==('1' if direction>0 else '2001')
                assert retained['receipt'].held_risk_cash=='0' and retained['receipt'].bound_order_group_id is None
                assert not (await fixture.service.repository.get_by_id(close_order)).entry_order_links
                # A native ACK does not consume the reservation. The existing
                # worker uses native terminal quantities and independent fills.
                fixture.delivery_native['status'][0]='filled'
                fixture.native_position[0]=0
                execution_id='0001.fixture.992.01' if fixture.broker=='IBKR' else '00000000-0000-4000-8000-000000000007'
                from src.orders.models import OrderFillRecord
                await fixture.service.repository.insert_fill(OrderFillRecord(order_id=close_order,adapter_id=fixture.adapter_id,
                    adapter_execution_id=execution_id,fill_time=datetime.now(timezone.utc),quantity=100,price=20,currency='USD'))
                fixture.activities.append(dict(id='202610090003::'+execution_id,activity_type='FILL',type='fill',
                    order_id=fixture.delivery_native['native_id'],symbol='SPY',side=fixture.delivery_native['side'].lower(),
                    qty='100',price='20',transaction_time=utc_string(datetime.now(timezone.utc))))
                assert await fixture.worker.tick()==[close_order],fixture.worker.last_errors
                finished=await restarted.process_control(accepted.json()['resource_id'])
                assert finished['phase']=='SUCCEEDED' and finished['result']['closed_shares']==100 and finished['result']['reserved_shares']==0
                after=(await lifecycle.delivery_lots(query)).items[0]
                assert after.signed_remaining_shares==after.reserved_close_shares==after.available_shares==0 and after.closed_shares==100
                final=await fixture.remote_account.snapshot(target,refresh=True)
                assert final.complete and [(item.lot_id,item.signed_remaining_contracts) for item in final.ownership.lots]==original_option_quantities
                financial = await orders.research_snapshot(financial_query)
                projected = project_round_cashflows(financial)
                assert projected.delivery_flat and projected.quantities_agree
                assert projected.lifecycle_cashflow == Decimal(event.cash_delta)
                assert projected.delivery_exit_cashflow == direction * 2000 and projected.closed_stock_shares == 100
                assert projected.exit_cashflow == Decimal(event.cash_delta) + direction * 2000
                assert projected.stock_fill_count == 1 and len(financial.delivery_exits[0].executions) == 1
                assert projected.fees_cash is None and projected.net_cashflow is None
                # The existing native commission update is retained before
                # legacy rounding and revises this same execution, not its qty.
                from ati_shared_sdk.common.trade_update import TradeUpdate
                fee_update = TradeUpdate(adapter_id=fixture.adapter_id, adapter_order_id=fixture.delivery_native['native_id'], adapter_execution_id=execution_id,
                    event_time=datetime.now(timezone.utc), message=dict(commissionReport=dict(
                        execId=execution_id, commission=0.123456789012, currency='USD')))
                saved = await fixture.service.repository.get_by_id(close_order)
                changed, _ = await fixture.service._backfill_existing_fill_metrics_from_update(saved, fee_update)
                assert changed
                financial = await orders.research_snapshot(financial_query)
                execution = financial.delivery_exits[0].executions[0]
                assert execution.fee_cash == '0.123456789012' and execution.fee_status == 'PROVISIONAL'
                assert project_round_cashflows(financial).delivery_exit_cashflow == direction * 2000
                from src.options_service.research_lifecycle import research_lifecycle
                actions = {item.order_group.order_group_id:item.order_group.action for item in financial.protection.groups}
                public_cash, public = research_lifecycle(financial, scope='isolated-research', include_fees=True, actions=actions)
                assert public_cash.delivery_exit_cashflow == direction * 2000
                assert public_cash.lifecycle_cashflow == Decimal(event.cash_delta)
                assert public['delivery_exits'][0]['executions'][0]['fee_cash'] == '0.123456789012'
                assert public['lifecycle_effects'][0]['activity_id'] != event.activity_id
                assert target.account_id not in wire(public) and 'context' not in wire(public)
                # Validate the export from these actual retained Orders facts
                # through the same public contract consumed by Cloud.
                import json
                from ati_shared_sdk.common.options.canonical import decimal_string
                from ati_shared_sdk.common.options.contract import content_hash
                from ati_shared_sdk.common.options.models import IngestExecutionSample, OptionSelection
                from ati_shared_sdk.common.options.research_exchange import sample_projection
                golden = json.loads((Path(__file__).resolve().parents[3] / 'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())
                sample = dict(golden['sample'], schema='option.execution-sample/v2', environment='PAPER', status='RESIDUAL_EXPOSURE',
                    plan_hash=financial_query.plan_hash, opened_at=min(fill.effective_at for fill in financial.fills),
                    closed_at=None, closed_ny_date=None, entry_cashflow=decimal_string(public_cash.entry_cashflow),
                    exit_cashflow=decimal_string(public_cash.exit_cashflow), option_exit_cashflow=decimal_string(public_cash.option_exit_cashflow),
                    lifecycle_cashflow=decimal_string(public_cash.lifecycle_cashflow), delivery_exit_cashflow=decimal_string(public_cash.delivery_exit_cashflow),
                    fees_cash=decimal_string(public_cash.known_fees_cash), fees_status='PROVISIONAL', net_pnl=None,
                    stock_fill_count=public_cash.stock_fill_count, closed_stock_shares=public_cash.closed_stock_shares)
                sample['content_hash'] = content_hash('OptionExecutionSampleV2', sample)
                details = dict(sample_ref={key:sample[key] for key in ('instance_id','source_event_id','revision','content_hash')},
                    actual_fills=[fill.model_dump(mode='json') for fill in financial.fills],
                    fee_revisions=[fee.model_dump(mode='json') for fee in financial.fee_revisions], interventions=[], **public)
                projected = sample_projection(IngestExecutionSample.model_validate(dict(sample=sample, details=details)),
                    OptionSelection.model_validate(golden['selection']))
                assert projected.exit_cashflow == public_cash.exit_cashflow and projected.quantities == public_cash.quantities
                hidden_cash, hidden = research_lifecycle(financial, scope='isolated-research', include_fees=False, actions=actions)
                assert hidden['delivery_exits'][0]['executions'][0]['fee_cash'] is None
                assert hidden_cash.fees_cash is None and hidden_cash.known_fees_cash == 0
                assert (await local.post(path,json=payload,headers={'Idempotency-Key':command_id})).json()==accepted.json()
                assert fixture.adapter.place_stock_order_guarded.await_count==3
        finally:
            saved_order = await fixture.service.repository.get_by_command_id(command.command_id)
            if saved_order is not None:
                fixture.delivery_native['local_order_id'] = saved_order.id
            async with sessions() as session:
                for table in ('option_local_control','option_local_operation','option_local_round'):
                    await session.execute(f'DELETE FROM {table} WHERE basket_id=:basket',dict(basket=spec.basket_id))
                await session.execute('DELETE FROM option_local_basket WHERE basket_id=:basket',dict(basket=spec.basket_id))
                for table in ('option_local_event','option_local_event_cursor'):
                    await session.execute(f'DELETE FROM {table} WHERE subject=:subject',dict(subject=subject))
