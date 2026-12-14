"""Reserve physical delivery lots; reuse the original admitted stock order writer."""

from datetime import datetime, timezone
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery
from ati_shared_sdk.common.options.delivery_close import (
    DeliveryCloseAllocation, DeliveryCloseReceipt, DeliveryCloseRequest, DeliveryReductionEvidence,
)
from ati_shared_sdk.common.options.delivery_lots import OwnedDeliveryLot, project_delivery_lots
from ati_shared_sdk.common.options.errors import require

from .options_store import lock_account, row


async def delivery_records(session, target, *, research_round=None):
    params = {'key': account_key(target)}
    condition = ''
    if research_round is not None:
        params.update(basket=research_round.basket_id, round=research_round.round_id)
        condition = """ AND BINARY JSON_VALUE(request_payload,'$.basket_id')=:basket
                         AND BINARY JSON_VALUE(request_payload,'$.round_id')=:round"""
    records = (await session.execute('SELECT * FROM order_delivery_close WHERE account_key=:key'
        + condition + ' ORDER BY command_id LIMIT 10001', params)).mappings().all()
    require(len(records) <= 10000, 'OWNERSHIP_EVIDENCE_LIMIT', 'Delivery close history exceeds its evidence bound.')
    return records


async def delivery_balances(session, target, *, research_round=None):
    from .options_lifecycle_allocation import latest
    originals = project_delivery_lots(await latest(session, target, research_round=research_round))
    if research_round is not None:
        originals = [lot for lot in originals if (lot.basket_id,lot.round_id) == (research_round.basket_id,research_round.round_id)]
    records = await delivery_records(session, target, research_round=research_round)
    quantities = {}
    identities = {lot.lot_id for lot in originals}
    for stored in records:
        request = DeliveryCloseRepository.request(stored)
        if stored['phase'] == 'SETTLED':
            await verify_delivery_settlement(session, target, stored)
        reserved, consumed = int(stored['reserved_quantity']), int(stored['consumed_quantity'])
        require((not reserved and not consumed) or request.lot_id in identities,
                'DELIVERY_QUANTITY_CONFLICT', 'A revised delivery cannot erase reserved or executed stock exits.')
        value = quantities.setdefault(request.lot_id, [0, 0])
        value[0] += consumed
        value[1] += reserved
    return [OwnedDeliveryLot.model_validate({**lot.model_dump(mode='json'),
        'closed_shares': quantities.get(lot.lot_id, [0, 0])[0],
        'reserved_close_shares': quantities.get(lot.lot_id, [0, 0])[1]}) for lot in originals]


async def verify_delivery_settlement(session, target, stored):
    from ati_shared_sdk.common.options.models import Reservation
    from .exposure_dispatch import ExposureDispatchRepository
    from .stock_reflection import CashReflectionRepository
    from .stock_control import CashControlRepository
    from ati_shared_sdk.common.options.stock_control import StockControlEvidence
    allocation = DeliveryCloseRepository.allocation(stored)
    require(account_key(allocation.context) == account_key(target), 'DELIVERY_CLOSE_INVALID',
            'Delivery settlement belongs to another financial account.')
    reflections = CashReflectionRepository(ExposureDispatchRepository(None))
    params = {'key': account_key(target), 'order': allocation.order_id}
    retained = await row(session, 'SELECT * FROM order_cash_reflection WHERE account_key=:key AND order_id=:order', params)
    if retained is not None and retained['receipt'] is not None:
        evidence = await reflections._proof(session, retained)
        command = evidence.native_evidence.command.original
        receipt = Reservation.model_validate(strict_json_loads(retained['receipt']))
        require(digest(receipt.model_dump(mode='json')) == retained['receipt_hash'] and receipt.status == 'REFLECTED'
                and receipt.execution_target == command.context == allocation.context
                and receipt.bound_legacy_order_id == str(allocation.order_id)
                and receipt.bound_order_group_id is None and receipt.reservation_id == evidence.query.reservation_id
                and receipt.claim_hash == evidence.native_evidence.command.original.intent.claim_hash
                and evidence.query.evidence_ref == stored['terminal_ref']
                and evidence.order_payload_hash == allocation.order_payload_hash
                and Decimal(evidence.native_evidence.state.filled_quantity) == stored['consumed_quantity']
                and evidence.native_evidence.state.query.side == allocation.side,
                'DELIVERY_CLOSE_INVALID', 'Delivery consumption differs from retained actual stock execution evidence.')
        return
    terminal = await row(session, 'SELECT * FROM order_cash_terminal WHERE account_key=:key AND order_id=:order AND evidence_hash=:ref',
        {**params, 'ref': stored['terminal_ref']})
    require(terminal is not None and stored['consumed_quantity'] == 0, 'DELIVERY_CLOSE_INVALID', 'Zero-consumption release needs native terminal proof.')
    evidence = StockControlEvidence.model_validate(strict_json_loads(terminal['evidence_payload'])).require_zero_terminal()
    original = await CashControlRepository(ExposureDispatchRepository(None))._original(session, evidence.command)
    require(evidence.evidence_hash == stored['terminal_ref'] == original.get('terminal_evidence_ref')
            and original.get('settlement') is not None and evidence.command.original.context == allocation.context
            and evidence.command.original.intent.order_id == allocation.order_id
            and evidence.command.original.intent.order_payload_hash == allocation.order_payload_hash
            and evidence.state.query.side == allocation.side,
            'DELIVERY_CLOSE_INVALID', 'Delivery release differs from its retained Risk terminal receipt.')
    await CashControlRepository(ExposureDispatchRepository(None))._no_fills(session, allocation.order_id)


class DeliveryCloseRepository:
    def __init__(self, dispatch):
        self.dispatch, self.sessions = dispatch, dispatch.sessions

    async def matches_callback_account(self, order_id, account_id, native_account):
        from src.broker_runner.account_security import account_ref_hash

        async with self.sessions() as session:
            stored = await row(session, 'SELECT * FROM order_delivery_close WHERE order_id=:order', {'order': order_id})
            if stored is None:
                return False
            context = self.request(stored).context
            if context.account_id != account_id:
                return False
            identity = await row(session, '''SELECT native_identity_hash FROM option_broker_account_identity
                WHERE account_id=:account AND broker=:broker AND environment=:environment''',
                {'account': account_id, 'broker': context.broker, 'environment': context.environment})
        return identity is not None and identity['native_identity_hash'] == account_ref_hash(
            f'options:{context.broker}:{context.environment}', native_account)

    @staticmethod
    def request(stored):
        require(stored is not None, 'DELIVERY_CLOSE_NOT_FOUND', 'Delivery exit request was not found.')
        request = DeliveryCloseRequest.model_validate(strict_json_loads(stored['request_payload']))
        require((request.request_ref, account_key(request.context), request.command_id, request.lot_id) ==
                (stored['request_ref'], stored['account_key'], stored['command_id'], stored['lot_id']),
                'DELIVERY_CLOSE_INVALID', 'Retained delivery request changed.')
        return request

    @classmethod
    def allocation(cls, stored):
        request = cls.request(stored)
        require(stored['allocation_payload'] is not None, 'DELIVERY_CLOSE_NOT_RESERVED', 'Delivery quantity is not reserved.')
        allocation = DeliveryCloseAllocation.model_validate(strict_json_loads(stored['allocation_payload']))
        require(allocation.request == request and allocation.reduction_ref == stored['reduction_ref']
                and allocation.order_id == stored['order_id'], 'DELIVERY_CLOSE_INVALID', 'Retained delivery allocation changed.')
        return allocation

    async def intent(self, request):
        request = DeliveryCloseRequest.model_validate(request.model_dump(mode='json'))
        async with self.sessions() as session:
            await lock_account(session, request.context)
            existing = await row(session, 'SELECT * FROM order_delivery_close WHERE account_key=:key AND command_id=:command',
                {'key': account_key(request.context), 'command': request.command_id})
            if existing:
                require(self.request(existing) == request, 'IDEMPOTENCY_CONFLICT', 'Delivery command already has another payload.')
                return
            lots = await delivery_balances(session, request.context)
            lot = next((item for item in lots if item.lot_id == request.lot_id), None)
            self.check_lot(request, lot)
            require(request.quantity <= lot.available_shares, 'DELIVERY_QUANTITY_EXCEEDED', 'Delivery quantity is already closed or reserved.')
            await session.execute('''INSERT INTO order_delivery_close
                (account_key,command_id,request_ref,lot_id,request_payload,phase,reserved_quantity,consumed_quantity)
                VALUES (:key,:command,:ref,:lot,:payload,'PENDING',0,0)''',
                {'key': account_key(request.context), 'command': request.command_id, 'ref': request.request_ref,
                 'lot': request.lot_id, 'payload': canonical_bytes(request.model_dump(mode='json')).decode()})

    @staticmethod
    def check_lot(request, lot):
        require(lot is not None and (request.basket_id, request.round_id, request.event_ref) ==
                (lot.basket_id, lot.round_id, lot.event_ref), 'DELIVERY_LOT_CHANGED', 'Review the latest delivery revision before exiting.')

    async def command(self, target, command_id):
        if not command_id:
            return None
        async with self.sessions() as session:
            stored = await row(session, 'SELECT * FROM order_delivery_close WHERE account_key=:key AND command_id=:command',
                {'key': account_key(target), 'command': command_id})
            return self.request(stored) if stored else None

    async def prepare(self, target, order, submission, instrument, payload_hash):
        from .exposure_planner import _value
        async with self.sessions() as session:
            await lock_account(session, target)
            stored = await row(session, 'SELECT * FROM order_delivery_close WHERE account_key=:key AND command_id=:command',
                {'key': account_key(target), 'command': submission.command_id})
            request = self.request(stored)
            require(request.context == target, 'EXECUTION_TARGET_CHANGED', 'Delivery request belongs to another context.')
            if stored['phase'] != 'PENDING':
                allocation = self.allocation(stored)
                require(stored['phase'] == 'RESERVED' and allocation.order_id == order.id
                        and allocation.order_payload_hash == payload_hash, 'DELIVERY_CLOSE_INVALID', 'Delivery order binding cannot change.')
                return allocation
            lots = await delivery_balances(session, target)
            lot = next((item for item in lots if item.lot_id == request.lot_id), None)
            self.check_lot(request, lot)
            require(request.quantity <= lot.available_shares, 'DELIVERY_QUANTITY_EXCEEDED', 'Delivery quantity is already closed or reserved.')
            side = 'SELL' if lot.signed_delivered_shares > 0 else 'BUY'
            require((submission.symbol, _value(submission.side), Decimal(str(submission.quantity)), submission.sec_type,
                     _value(submission.order_type), Decimal(str(submission.limit_price)), submission.currency,
                     _value(submission.position_effect), submission.reduce_only, _value(submission.order_source), submission.metrics_owner_id) ==
                    (lot.underlying, side, request.quantity, 'STK', 'LMT', Decimal(request.limit_price), 'USD', 'CLOSE', True,
                     'manual', 'delivery:' + request.round_id)
                    and instrument.symbol == lot.underlying and instrument.asset_class == 'US_EQUITY',
                    'DELIVERY_CLOSE_INVALID', 'Actual stock order must exactly match the approved delivery exit.')
            # The allocation pins the native attribution; balances are separately
            # recomputed under the same account lock before every authorization.
            original = OwnedDeliveryLot.model_validate({**lot.model_dump(mode='json'), 'closed_shares': 0, 'reserved_close_shares': 0})
            allocation = DeliveryCloseAllocation(request=request, lot=original, order_id=order.id,
                order_payload_hash=payload_hash, instrument_id=instrument.instrument_id, symbol=lot.underlying,
                owner_id='delivery:' + request.round_id)
            await session.execute('''UPDATE order_delivery_close SET order_id=:order,allocation_payload=:payload,
                reduction_ref=:ref,phase='RESERVED',reserved_quantity=:quantity,updated_at=UTC_TIMESTAMP(6)
                WHERE account_key=:key AND command_id=:command''', {'key': account_key(target), 'command': request.command_id,
                'order': order.id, 'payload': canonical_bytes(allocation.model_dump(mode='json')).decode(),
                'ref': allocation.reduction_ref, 'quantity': request.quantity})
            return allocation

    async def _proof(self, session, query):
        stored = await row(session, 'SELECT * FROM order_delivery_close WHERE account_key=:key AND reduction_ref=:ref',
            {'key': account_key(query.context), 'ref': query.reduction_ref})
        allocation = self.allocation(stored)
        require(stored['phase'] == 'RESERVED' and allocation.context == query.context
                and stored['reserved_quantity'] == allocation.quantity and stored['consumed_quantity'] == 0,
                'DELIVERY_CLOSE_INVALID', 'Only a currently reserved delivery exit can authorize dispatch.')
        lots = await delivery_balances(session, query.context)
        lot = next((item for item in lots if item.lot_id == allocation.request.lot_id), None)
        self.check_lot(allocation.request, lot)
        require(OwnedDeliveryLot.model_validate({**lot.model_dump(mode='json'), 'closed_shares': 0, 'reserved_close_shares': 0}) == allocation.lot,
                'DELIVERY_LOT_CHANGED', 'Native delivery attribution changed after stock reservation.')
        return DeliveryReductionEvidence(query=query, allocation=allocation, checked_at=utc_string(datetime.now(timezone.utc)))

    async def proof(self, query):
        async with self.sessions() as session:
            await lock_account(session, query.context)
            return await self._proof(session, query)

    async def settle(self, session, target, order_id, filled, evidence_ref):
        stored = await row(session, 'SELECT * FROM order_delivery_close WHERE account_key=:key AND order_id=:order',
            {'key': account_key(target), 'order': order_id})
        if stored is None:
            return
        allocation = self.allocation(stored)
        require(filled == filled.to_integral_value() and 0 <= filled <= allocation.quantity,
                'DELIVERY_CLOSE_INVALID', 'Actual terminal stock fills exceed the delivery reservation.')
        if stored['phase'] == 'SETTLED':
            require(stored['terminal_ref'] == evidence_ref and stored['consumed_quantity'] == filled,
                    'DELIVERY_CLOSE_INVALID', 'Delivery settlement cannot change its retained executions.')
            return
        require(account_key(allocation.context) == account_key(target), 'DELIVERY_CLOSE_INVALID',
                'Terminal delivery exit belongs to another financial account.')
        await self._proof(session, CashReductionQuery(context=allocation.context, reduction_ref=allocation.reduction_ref))
        await session.execute('''UPDATE order_delivery_close SET phase='SETTLED',reserved_quantity=0,
            consumed_quantity=:filled,terminal_ref=:ref,updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key AND order_id=:order''',
            {'key': account_key(target), 'order': order_id, 'filled': filled, 'ref': evidence_ref})
        from .options_ownership import project_ownership, group_event
        account = await row(session, 'SELECT account_sequence FROM option_order_account WHERE account_key=:key', {'key': account_key(target)})
        require(account['account_sequence'] < 2**53-1, 'SEQUENCE_EXHAUSTED', 'Delivery settlement sequence is exhausted.')
        sequence = account['account_sequence'] + 1
        await session.execute('UPDATE option_order_account SET account_sequence=:sequence,updated_at=UTC_TIMESTAMP(6) WHERE account_key=:key',
            {'key': account_key(target), 'sequence': sequence})
        await project_ownership(session, target)
        state = await row(session, '''SELECT g.* FROM option_order_group g JOIN option_owned_lot l ON l.group_id=g.group_id
            WHERE l.account_key=:key AND l.lot_id=:lot''', {'key': account_key(target), 'lot': allocation.lot.source_option_lot_id})
        require(state is not None and state['resource_version'] < 2**53-1, 'DELIVERY_CLOSE_INVALID', 'Delivery exit lost its original option round.')
        state['resource_version'] += 1
        await session.execute('UPDATE option_order_group SET resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:group',
            {'version': state['resource_version'], 'group': state['group_id']})
        await group_event(session, state, 'DELIVERY_STOCK_EXIT_SETTLED', dict(delivery_event_id=allocation.lot.delivery_event_id,
            delivery_lot_id=allocation.lot.lot_id, order_id=order_id, closed_shares=int(filled), terminal_ref=evidence_ref, financial_sequence=sequence))

    async def receipt(self, request):
        async with self.sessions() as session:
            stored = await row(session, 'SELECT * FROM order_delivery_close WHERE account_key=:key AND command_id=:command',
                {'key': account_key(request.context), 'command': request.command_id})
            require(self.request(stored) == request, 'DELIVERY_CLOSE_INVALID', 'Delivery result belongs to another request.')
            phase = stored['phase']
            if stored['order_id'] is not None and phase != 'SETTLED':
                dispatch = await row(session, 'SELECT phase FROM order_exposure_dispatch WHERE account_key=:key AND order_id=:order',
                    {'key': account_key(request.context), 'order': stored['order_id']})
                if dispatch and dispatch['phase'] in {'SENDING', 'ACKNOWLEDGED', 'UNKNOWN'}:
                    phase = dispatch['phase']
            return DeliveryCloseReceipt(request=request, order_id=stored['order_id'], phase=phase,
                closed_shares=stored['consumed_quantity'], reserved_shares=stored['reserved_quantity'], settlement_ref=stored['terminal_ref'])


async def submit_delivery_close(lifecycle, orders, request):
    from .models import OrderSide, OrderType, OrderSource, PositionEffect
    from .service import OrderSubmission
    from ati_shared_sdk.common.options.guarded_dispatch import broker_number
    require(orders._exposure_admission is not None, 'EXPOSURE_ADMISSION_UNAVAILABLE', 'Delivery exits require guarded stock admission.')
    await lifecycle.ownership.guard.guard(request.context)
    repository = DeliveryCloseRepository(orders._exposure_admission.repository)
    await repository.intent(request)
    result = await repository.receipt(request)
    if result.phase in {'SENDING', 'ACKNOWLEDGED', 'UNKNOWN', 'SETTLED'}:
        return result
    async with repository.sessions() as session:
        await lock_account(session, request.context)
        lot = next((item for item in await delivery_balances(session, request.context) if item.lot_id == request.lot_id), None)
        repository.check_lot(request, lot)
    submission = OrderSubmission(symbol=lot.underlying, side=OrderSide.SELL if lot.signed_delivered_shares > 0 else OrderSide.BUY,
        quantity=broker_number(str(request.quantity)), order_type=OrderType.LIMIT, limit_price=broker_number(request.limit_price),
        tif='DAY', exchange='SMART', currency='USD', sec_type='STK', command_id=request.command_id,
        client_order_id=str(uuid5(NAMESPACE_URL, request.request_ref)), order_source=OrderSource.MANUAL,
        position_effect=PositionEffect.CLOSE, reduce_only=True, account=request.context.account_id,
        metrics_owner_id='delivery:' + request.round_id,
        raw_payload={'reduce_only': True, 'delivery_event_id': lot.delivery_event_id, 'delivery_lot_id': lot.lot_id,
                     'delivery_request_ref': request.request_ref})
    await orders.submit_order(submission, resume_delivery=request)
    await lifecycle.ownership.guard.guard(request.context)
    return await repository.receipt(request)
