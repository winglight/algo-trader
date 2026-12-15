"""Verify a retained Paper receipt observed after a connection reconnect."""

from types import SimpleNamespace

from algo_trader_broker_adapter_ibkr_paper.options_identity import native_json
from algo_trader_broker_adapter_ibkr_paper.options_orders import acknowledgement
from algo_trader_broker_sdk.options import OptionExecutionRequest, option_from_payload
from ati_shared_sdk.common.broker.options_validation import scope_of
from ati_shared_sdk.common.options.account_evidence import account_key, execution_account_key
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchReceipt
from ati_shared_sdk.common.options.order_events import BrokerOrderLinkFact

from src.broker_runner.options_journal import _payload, _row


def submission_frame(raw):
    try:
        frame = native_json(raw['raw_payload'])
    except (ValueError, TypeError) as exc:
        raise OptionDomainError('DISPATCH_EVIDENCE_INVALID', 'Malformed historical submission frame.') from exc
    code = 'DISPATCH_EVIDENCE_INVALID'
    require(isinstance(frame, dict) and isinstance(frame.get('preparation'), str), code,
            'Submission lacks original native preparation.')
    prepared = strict_json_loads(frame['preparation'])
    require(isinstance(prepared, dict) and isinstance(prepared.get('request'), dict), code,
            'Submission lacks an exact native request.')
    request = option_from_payload(OptionExecutionRequest, prepared['request'])
    return frame, prepared, request


async def retained_submission(sessions, observed, raw, prepared, request):
    code = 'DISPATCH_EVIDENCE_INVALID'
    require(raw['native_event_id'] == prepared.get('order_ref') == request.client_order_id, code,
            'Historical submission changed its native reference.')
    async with sessions() as session:
        record = await _row(session, '''SELECT * FROM broker_option_dispatch
            WHERE account_key=:key AND client_order_id=:client''',
            {'key': account_key(observed), 'client': request.client_order_id})
    require(record is not None and record['phase'] == 'ACKNOWLEDGED' and
            record['prepared_native_hash'] == digest(prepared) and
            _payload(record['prepared_native_payload']) == prepared and
            _payload(record['native_payload']) == prepared['request'], code,
            'Historical submission differs from its acknowledged native preparation.')
    command = OptionOrderGroupCommand.model_validate(_payload(record['request_payload']))
    group = command.order_group
    original = group.execution_target
    # The decoder consumes the original wire scope. Order ownership follows
    # the stable account and the exact accepted command and native receipt.
    prepared_context = observed.model_copy(update={'expected_generation': request.expected_generation})
    require(command.payload_hash == record['command_hash'] and
            execution_account_key(original) == execution_account_key(observed) and
            market_scope(prepared_context) == scope_of(request), code,
            'Historical submission changed its prepared account or profile.')
    require((request.command_id, request.plan_hash, request.groups, request.signed_limit) ==
            (group.command_id, group.plan_hash, group.groups, group.signed_limit) and
            [(leg.leg_id, leg.binding.canonical_id, leg.side, leg.ratio, leg.position_effect) for leg in request.legs] ==
            [(leg.leg_id, leg.contract_id, leg.side, leg.ratio_qty, leg.position_intent.split('_TO_')[1])
             for leg in group.legs], code, 'Historical submission differs from the accepted order and legs.')
    receipt_payload = _payload(record['receipt_payload'])
    require(record['receipt_hash'] == digest(receipt_payload) and isinstance(prepared.get('order'), dict), code,
            'Historical submission lacks intact native acknowledgement evidence.')
    retained = OptionDispatchReceipt.model_validate(receipt_payload).check(command)
    return original, prepared_context, retained


async def original_submission_target(sessions, observed, raw):
    frame, prepared, request = submission_frame(raw)
    if scope_of(request) == market_scope(observed):
        return observed
    _, prepared_context, retained = await retained_submission(sessions, observed, raw, prepared, request)
    code = 'DISPATCH_EVIDENCE_INVALID'
    require(isinstance(frame.get('observations'), list) and frame['observations'], code,
            'Historical submission lacks intact native acknowledgement evidence.')
    try:
        decoded = acknowledgement(request, SimpleNamespace(**prepared['order']), frame['observations'])
    except (KeyError, AttributeError, ValueError, TypeError) as exc:
        raise OptionDomainError(code, 'Malformed historical acknowledgement observations.') from exc
    require(retained.parent_order_ref is not None and retained.parent_order_ref == decoded.parent_order_ref and
            decoded.status not in {'SUBMISSION_UNKNOWN', 'REJECTED'}, code,
            'Historical callback did not confirm the retained native parent.')
    return prepared_context


async def normalize_empty_historical_submission(journal, target, raw):
    frame, prepared, request = submission_frame(raw)
    if frame.get('observations') != []:
        return None
    original, _, retained = await retained_submission(journal.sessions, target, raw, prepared, request)
    parent = retained.parent_order_ref
    require(retained.status in {'ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'CANCEL_PENDING', 'CANCELED'}
            and parent is not None and parent.isascii() and parent.isdecimal() and int(parent) > 0,
            'DISPATCH_EVIDENCE_INVALID', 'Retained acknowledgement lacks a verified IB permanent order ID.')
    # The empty frame adds no status or fill. Only carry forward the exact
    # native order link already proven by the durable dispatch receipt.
    fact = BrokerOrderLinkFact(kind='LINK', leg_id=None, correlation=dict(
        client_order_ref=request.client_order_id, broker_order_id=parent, broker_order_session_key='IBKR_PERM_ID'))
    await journal.normalize(original, raw['receipt_id'], fact)
    return True
