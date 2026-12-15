"""Verify a retained Paper receipt observed after a connection reconnect."""

from types import SimpleNamespace

from algo_trader_broker_adapter_ibkr_paper.options_identity import native_json
from algo_trader_broker_adapter_ibkr_paper.options_orders import acknowledgement
from algo_trader_broker_sdk.options import OptionExecutionRequest, OptionScope, option_from_payload
from ati_shared_sdk.common.options.account_evidence import account_key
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
    require(request.expected_generation <= observed.expected_generation and
            raw['native_event_id'] == prepared.get('order_ref') == request.client_order_id, code,
            'Historical submission changed its original generation or native reference.')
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
    # A retained exit can keep its logical order identity while Runner sends
    # the exact native request on a newer connection to the same account.
    prepared_context = original.model_copy(update={'expected_generation': request.expected_generation})
    require(command.payload_hash == record['command_hash'] and
            account_key(original) == account_key(observed) and original.profile_id == observed.profile_id and
            market_scope(prepared_context) ==
            OptionScope(**{name: getattr(request, name) for name in OptionScope.__dataclass_fields__}), code,
            'Historical submission changed its prepared account or connection.')
    if prepared_context != original:
        require(original.environment == 'PAPER' and original.broker == 'IBKR'
                and request.expected_generation > original.expected_generation
                and group.action in {'CLOSE', 'REDUCE_RESIDUAL'}
                and all(leg.position_effect == 'CLOSE' for leg in request.legs), code,
                'A rebound historical submission must reduce the same IB Paper account.')
    receipt_payload = _payload(record['receipt_payload'])
    require(record['receipt_hash'] == digest(receipt_payload) and isinstance(prepared.get('order'), dict), code,
            'Historical submission lacks intact native acknowledgement evidence.')
    retained = OptionDispatchReceipt.model_validate(receipt_payload).check(command)
    return original, prepared_context, retained


async def original_submission_target(sessions, observed, raw):
    frame, prepared, request = submission_frame(raw)
    if request.expected_generation == observed.expected_generation:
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
    if frame.get('observations') != [] or request.expected_generation > target.expected_generation:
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
