"""Synthetic SQL/native sources exercise the real replacement transaction."""
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence, ProtectionReplacementReceipt
from ati_shared_sdk.common.options.reprice import OptionEntryReplacementRequest
from tests.risk_service.test_paper_native_prepare_chain import harness, TARGET
from tests.risk_service.test_stale_cache_prepare_chain import result, start_and_advance


@pytest.mark.asyncio
async def test_actual_replace_preserves_unknown_fee_receipt_and_claim_send_authority():
    h = await harness('fees_none')
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return h.moment[0] if tz else h.moment[0].replace(tzinfo=None)
    with patch('src.risk_service.options_entry_service.datetime', Clock):
        receipt, _, intake = await start_and_advance(h.service, h.spec, h.moment[0])
    assert receipt['state'] == 'PREPARED'
    original = intake.await_args.args[0]
    identity = original.order_group.protection_session_id
    prior_sql = h.db.execute
    receipts = {}
    async def storage(statement, p):
        sql = ' '.join(statement.split())
        if sql.startswith('SELECT * FROM option_entry_replacement'):
            return result(receipts.get(p['id']))
        if sql.startswith('SELECT command_id FROM option_protection_command'):
            return result()
        if sql.startswith('INSERT INTO option_entry_replacement'):
            receipts[p['id']] = {'request_hash': p['hash'], 'receipt': p['receipt'], 'receipt_hash': p['receipt_hash']}
            return result()
        if sql.startswith('UPDATE account_exposure_claims SET command_id='):
            row = h.db.claims[p['id']]
            row.update(command_id=p['command'], request_hash=p['request_hash'], order_payload_hash=p['payload_hash'],
                source_claim=p['claim'], claim_hash=p['claim_hash'], status='COMMITTED',
                held_bp_cash=Decimal(p['bp']), held_cash=Decimal(p['cash']), held_risk_cash=Decimal(p['risk']),
                remaining_bp_cash=Decimal(p['bp']), remaining_cash=Decimal(p['cash']), bound_order_group_id=p['group_id'],
                account_checkpoint=p['checkpoint'], expires_at=None, resource_version=row['resource_version']+1)
            return result()
        if 'SUM(remaining_bp_cash)' in sql and 'reservation_id<>:id' in sql:
            return result(dict(bp=Decimal(0), cash=Decimal(0), risk=Decimal(0)))
        return await prior_sql(statement, p)
    h.db.execute = storage
    async def orders(query):
        body = dict(query=query.model_dump(mode='json'), ownership=h.account.snapshot.return_value.ownership.model_dump(mode='json'),
            financial_sequence=2, raw_sequence=2, groups=[dict(order_group=original.order_group.model_copy(
                update={'status':'CANCELED'}).model_dump(mode='json'), resource_version=2,
                active_close=False, progress_reasons=[], dispatch_attempted=True,
                reprice_request=dict(context=TARGET.model_dump(mode='json'), command_id='synthetic-price-change',
                    expected_version=2, new_signed_limit='2.4', quote_snapshot_hash=original.quote_snapshot_hash))], lots=[])
        return ProtectionOrdersEvidence.model_validate({**body, 'checkpoint':digest(body)})
    async def reconcile(request):
        current = await orders(request.query)
        body = dict(request=request.model_dump(mode='json'), orders=current.model_dump(mode='json'),
            account=h.account.snapshot.return_value.model_dump(mode='json'), terminal_groups=[dict(
                group_id=original.order_group.order_group_id, status='CANCELED', effective_at=utc_string(h.moment[0]),
                raw_receipt_id='synthetic-native-cancel')], allocations=[], checked_at=utc_string(h.moment[0]),
            reprice_request=dict(context=TARGET.model_dump(mode='json'), command_id='synthetic-price-change',
                expected_version=2, new_signed_limit='2.4', quote_snapshot_hash=original.quote_snapshot_hash))
        return ProtectionReplacementReceipt.model_validate({**body, 'receipt_hash':digest(body)})
    h.orders.protection_snapshot = AsyncMock(side_effect=orders)
    h.orders.reconcile_replacement = AsyncMock(side_effect=reconcile)
    h.orders.sync_events = AsyncMock()
    # Lease transport is synthetic; the transaction still checks durable writer/epoch.
    h.guardian.heartbeat = AsyncMock(side_effect=lambda details: details)
    request = OptionEntryReplacementRequest(context=TARGET, command_id='synthetic-replace',
        protection_session_id=identity, previous_group_id=original.order_group.order_group_id)
    with patch('src.risk_service.options_entry_service.datetime', Clock), patch('src.risk_service.options_guardian.datetime', Clock):
        replacement = await h.service.replace(request)
        repeated = await h.service.replace(request)
    assert repeated == replacement and len(receipts) == 1
    assert h.orders.reconcile_replacement.await_count == 1 and len(h.runner.previews) == 2
    # Use the real SDK HTTP boundary validator, including receipt-derived terms.
    client = object.__new__(OptionEntryClient)
    client._response = AsyncMock(return_value=replacement)
    checked = await client.replace(request)
    evidence = checked.protection.entry_authorization.risk_evidence
    assert evidence.request.replacement.prior_fee_bound_cash is None
    assert evidence.metrics.total_fee_bound_cash is None
    assert evidence.policy.opening_fee_cash is None and evidence.policy.closing_fee_cash is None
    command = checked.protection.entry_authorization.command
    assert command.order_group.signed_limit == '2.4'
    # Source facts remain OPEN-only; no reverse naked what-if precedes entry.
    assert all(all(leg.position_effect == 'OPEN' for leg in r.legs) for r in h.runner.previews)
    with patch('src.risk_service.options_guardian.datetime', Clock):
        approval = await h.guardian.entry_authority(command)
    approval.check(command, h.moment[0])
    assert len(h.runner.previews) == 2
    h.runner.send.assert_not_awaited()
