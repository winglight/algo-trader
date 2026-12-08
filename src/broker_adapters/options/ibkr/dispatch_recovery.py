"""IB current-day native observations for an exact API submission."""

import json
import re
from dataclasses import asdict, replace
from datetime import timedelta
from hashlib import sha256

from algo_trader_broker_sdk import BrokerContractError
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget


def matches_order(row, native, prepared):
    order = row['order']
    return (order.get('orderRef') == native.client_order_id or
        order.get('clientId') == prepared['client_id'] and row.get('order_id', order.get('orderId')) == prepared['order_id'])


def matches_execution(row, native, prepared):
    execution = row['execution']
    return (execution.get('orderRef') == native.client_order_id or
        (execution.get('clientId'), execution.get('orderId')) == (prepared['client_id'], prepared['order_id']))


async def retained_order(sessions, target, native, prepared, created):
    """Recover a positive receipt from the exact Paper callback journal."""
    from algo_trader_broker_adapter_ibkr_paper.options_reconciliation import order_state
    from src.broker_runner.options_journal import _payload

    async with sessions() as session:
        rows = (await session.execute('''SELECT raw_payload, raw_hash, observed_target
            FROM broker_option_raw_event
            WHERE account_key=:key AND source='IB_OPTION_CALLBACK' AND normalized_hash IS NOT NULL
              AND received_at>=:created AND :reference IN (
                JSON_UNQUOTE(JSON_EXTRACT(raw_payload,'$.order.orderRef')),
                JSON_UNQUOTE(JSON_EXTRACT(raw_payload,'$.execution.orderRef')))
            ORDER BY received_at,receipt_id LIMIT 1001''',
            {'key': account_key(target), 'created': created, 'reference': native.client_order_id})).mappings().all()
    require(len(rows) <= 1000, 'NATIVE_ORDER_HISTORY_LIMIT', 'Receipt recovery exceeded its callback bound.')
    parents, fills = [], []
    account = prepared['native_account_ref']
    for row in rows:
        require(sha256(row['raw_payload']).hexdigest() == row['raw_hash'], 'RAW_AUTHORITY_CONFLICT',
                'Retained receipt callback bytes changed.')
        observed = ExecutionTarget.model_validate(_payload(row['observed_target']))
        # A callback can be archived under the rebound connection even
        # though its orderRef and API client/order IDs belong to the original send.
        if (observed.model_copy(update={'expected_generation': target.expected_generation}) != target
                or not native.expected_generation <= observed.expected_generation <= target.expected_generation):
            continue
        frame = json.loads(row['raw_payload'])
        require(frame.get('native_account_ref') == account, 'DISPATCH_EVIDENCE_INVALID',
                'Retained receipt changed its original native account.')
        if frame.get('kind') in {'openOrder', 'orderStatus'}:
            original = frame['order']
            if (original.get('clientId'), original.get('orderId')) == (prepared['client_id'], prepared['order_id']):
                parents.append(frame)
        elif frame.get('kind') == 'execDetails':
            execution = frame['execution']
            require((execution.get('clientId'), execution.get('orderId')) ==
                    (prepared['client_id'], prepared['order_id']), 'DISPATCH_EVIDENCE_INVALID',
                    'Retained fill changed the original native API order.')
            fills.append(frame)

    permanent_ids = {frame['order']['permId'] for frame in parents if frame['order']['permId'] > 0}
    permanent_ids.update(frame['execution']['permId'] for frame in fills if frame['execution']['permId'] > 0)
    require(len(permanent_ids) <= 1,
            'NATIVE_ORDER_CONFLICT', 'Retained callbacks disagree about the original native parent.')
    if not parents:
        return None
    latest = next((frame for frame in reversed(parents) if frame['state']['status'] == 'Filled'), parents[-1])
    if latest['state']['status'] not in {'Submitted', 'PreSubmitted', 'Filled'}:
        return None
    try:
        return order_state(native, dict(latest, received_at=latest['observed_at']), fills, account)
    except BrokerContractError:
        # The ordinary native recovery may have a later complete observation.
        return None


async def observe(adapter, scope, native, prepared, retain):
    if prepared is None:
        return None
    sources = {}
    async def archive(raw):
        reference = sha256(raw).hexdigest()
        require(await retain(raw) == reference, 'NATIVE_NO_EFFECT_INVALID', 'Native archive changed original bytes.')
        sources[reference] = raw
        return reference
    state = await adapter.option_account_state(scope, retain_lifecycle=archive)
    require(state.scope == scope and state.source_checkpoint in sources,
        'NATIVE_NO_EFFECT_INVALID', 'Native recovery changed account scope or omitted its source.')
    raw = sources[state.source_checkpoint]
    # This is the adapter's archived native JSON, not a canonical wire DTO.
    # IB can include 64-bit unset values in unrelated fields. Decoding them
    # losslessly lets the exact order/economics checks below use the fields
    # they need without changing the retained bytes.
    snapshot = json.loads(raw)
    completed = snapshot.get('completed_orders')
    require(completed is not None, 'NATIVE_HISTORY_UNAVAILABLE', 'Exact submission recovery needs the native completed-order end marker.')
    rows = snapshot['orders']['orders'] + completed['orders']
    matched = [row for row in rows if matches_order(row, native, prepared)]
    # A terminal observation following the working-order download supersedes
    # that earlier observation of the same permanent parent.
    by_parent = {row['order']['permId']: row for row in matched}
    require(len(by_parent) <= 1, 'NATIVE_ORDER_CONFLICT', 'More than one native parent matches the original request.')
    order = None
    if by_parent:
        from algo_trader_broker_adapter_ibkr_paper.options_reconciliation import order_state
        row = next(iter(by_parent.values()))
        order = order_state(native, row, snapshot['executions']['executions'], prepared['native_account_ref'])
        completed_status = row['state'].get('completedStatus')
        if (order.status == 'CANCELED' and not any(leg.filled_contracts for leg in order.legs)
                and isinstance(completed_status, str)):
            marker, separator, reason = completed_status.partition(':')
            if marker.strip().casefold() == 'rejected by system' and separator:
                message = ' '.join(re.sub(r'<br\s*/?>', ' ', reason, flags=re.IGNORECASE).split())
                if message:
                    # The completed-order callback also publishes CANCELED.
                    # Add the rejection explanation to that same native outcome.
                    order = replace(order, rejection_reason=message[:4096])
    return dict(snapshot_raw=raw.decode(), snapshot_ref=state.source_checkpoint, order=order)


def verify(proof, command, native, prepared, created):
    require(proof.source == 'BROKER_RETIRED_CONNECTION_ABSENCE_V1' and prepared is not None,
        'NATIVE_NO_EFFECT_INVALID', 'IB absence needs its exact retained native preparation.')
    evidence = proof.evidence
    raw = evidence.get('snapshot_raw')
    require(type(raw) is str and 0 < len(raw.encode()) <= 1024*1024
        and sha256(raw.encode()).hexdigest() == evidence.get('snapshot_ref'),
        'NATIVE_NO_EFFECT_INVALID', 'The native snapshot bytes/hash differ.')
    snapshot = strict_json_loads(raw)
    current = ExecutionTarget.model_validate(evidence.get('current_context'))
    original = command.order_group.execution_target
    require(original.broker == current.broker == 'IBKR' and original.environment == current.environment == 'PAPER'
        and (original.account_id, original.profile_id) == (current.account_id, current.profile_id)
        and current.expected_generation > original.expected_generation,
        'NATIVE_NO_EFFECT_INVALID', 'Absence recovery requires a retired connection of the same IB PAPER account.')
    from ati_shared_sdk.common.options.market_reads import market_scope
    require(snapshot.get('source') == 'IB_ACCOUNT_SNAPSHOT'
        and snapshot.get('native_scope') == asdict(market_scope(current))
        and snapshot.get('native_client_id') == prepared['client_id'],
        'NATIVE_NO_EFFECT_INVALID', 'The original API client must be observed on the current verified connection.')
    connected = utc_datetime(snapshot.get('native_connected_at'))
    observed = utc_datetime(proof.observed_at)
    require(created < connected <= observed and utc_datetime(command.expires_at) < observed,
        'NATIVE_NO_EFFECT_INVALID', 'The old connection and command must be retired before recovery.')
    account = prepared['native_account_ref']
    expected = {'orders': 'IB_ALL_OPEN_ORDERS', 'completed_orders': 'IB_COMPLETED_ORDERS', 'executions': 'IB_EXECUTIONS'}
    for key, source in expected.items():
        page = snapshot.get(key)
        require(type(page) is dict and page.get('source') == source and page.get('account') == account,
            'NATIVE_HISTORY_UNAVAILABLE', 'Complete native working/completed/execution pages are required.')
        start, end = utc_datetime(page['started_at']), utc_datetime(page['completed_at'])
        require(connected <= start <= end <= observed and observed-start <= timedelta(minutes=2),
            'NATIVE_HISTORY_UNAVAILABLE', 'Native recovery pages must finish on the current connection.')
    rows = snapshot['orders']['orders'] + snapshot['completed_orders']['orders']
    executions = snapshot['executions']['executions']
    require(not any(matches_order(row, native, prepared) for row in rows)
        and not any(matches_execution(row, native, prepared) for row in executions),
        'ORDER_MAY_HAVE_BEEN_SENT', 'Native order or execution evidence prevents an absence certificate.')
    # IB completed orders cover the current broker day. Do not assume its
    # midnight/timezone, or turn an empty page into historical completeness.
    # A completed parent with an independently returned earlier execution is
    # a native overlap witness placing this exact request inside that day.
    parents = {row['order']['permId']: row for row in snapshot['completed_orders']['orders']
        if row['order'].get('account') == account and row['order'].get('permId', 0) > 0
        and row['order'].get('whatIf') is False and row['order'].get('orderRef')}
    witnesses = []
    for row in executions:
        execution = row['execution']
        parent = parents.get(execution.get('permId'))
        if (parent and execution.get('acctNumber') == account and execution.get('clientId') == prepared['client_id']
                and execution.get('orderRef') == parent['order']['orderRef']):
            at = utc_datetime(execution['time'])
            if created-timedelta(hours=24) < at <= created:
                witnesses.append(at)
    require(bool(witnesses), 'NATIVE_HISTORY_WINDOW_UNPROVEN',
        'The completed-order window has no native overlap witness before this exact attempt.')
    # An unidentified native order with the same economic vector is ambiguous,
    # even if the expected orderRef is absent. Never infer absence from it.
    expected_ids = sorted(leg.binding.broker_contract_id for leg in native.legs)
    for row in rows:
        if row['order'].get('orderRef') or row['order'].get('whatIf'):
            continue
        contract = row['contract']
        ids = sorted(str(leg['conId']) for leg in contract.get('comboLegs', [])) if contract.get('secType') == 'BAG' else [str(contract.get('conId'))]
        require(ids != expected_ids, 'NATIVE_ORDER_CONFLICT', 'An unidentified native order could match the original economics.')
