"""Read-only history for an owned, hash-checked import's exact review binding."""
import base64
from datetime import date, datetime
from zoneinfo import ZoneInfo

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerError
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionHistoryRequest
from pydantic import Field, ValidationError
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market_reads import market_scope, select_option_feed
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionSelection
from .import_acceptance import binding_identity


class ImportChartQuery(EvidenceModel):
    selection_id: Identifier
    contract_id: Identifier
    history_date: date
    timeframe: str = Field(default='1Min', pattern=r'^(1|5|15|30)Min$')
    cursor: str | None = Field(default=None, max_length=8192)
    limit: int = Field(default=200, ge=1, le=500)


async def import_history_page(service, importer, import_id, subject, query):
    current = await importer.get(import_id, subject)
    review = current.get('review')
    require(review is not None and current.get('context') is not None,
        'IMPORT_CHART_REVIEW_REQUIRED', 'Review this import with the current account before reading native history.')
    require(review.get('review_hash') == digest({k: v for k, v in review.items() if k != 'review_hash'})
        and review.get('context') == current['context'], 'IMPORT_CHART_REVIEW_INVALID', 'The retained review differs from its hash or account.')
    selections = [value for value in current['bundle']['selections'] if value['selection_id'] == query.selection_id]
    require(len(selections) == 1, 'IMPORT_CHART_CONTRACT_INVALID', 'Choose one contract from this owned import.')
    try:
        selection = OptionSelection.model_validate(selections[0])
    except ValidationError:
        raise OptionDomainError('IMPORT_CHART_REVIEW_INVALID', 'Retained selection failed immutable contract validation.') from None
    require(content_hash('OptionSelection', selection.model_dump(mode='json', by_alias=True)) == selection.content_hash,
        'IMPORT_CHART_REVIEW_INVALID', 'Selection differs from its immutable content hash.')
    retained = [value for value in review['items'] if value['selection_id'] == query.selection_id]
    require(len(retained) == 1 and retained[0]['status'] == 'REVIEWED' and retained[0]['selection_hash'] == selection.content_hash,
        'IMPORT_CHART_REVIEW_REQUIRED', 'This exact selection has not passed local contract review.')
    require(sum(leg.contract.contract_id == query.contract_id for leg in selection.legs) == 1,
        'IMPORT_CHART_CONTRACT_INVALID', 'Choose a contract from the reviewed selection.')
    matched = [value for value in retained[0]['bindings'] if value['canonical_id'] == query.contract_id]
    require(len(matched) == 1, 'IMPORT_CHART_REVIEW_REQUIRED', 'The contract requires one exact reviewed native binding.')
    binding = BrokerOptionBinding(**matched[0])
    target = ExecutionTarget.model_validate(current['context'])
    require(binding.account_scope == target.account_id and binding.environment == target.environment.lower(),
        'EXECUTION_TARGET_CHANGED', 'Reviewed binding belongs to another account or environment.')
    await service.guard.guard(target)
    require(await service.guard.current() == target, 'EXECUTION_TARGET_CHANGED', 'Review with the current connection before reading history.')
    now = datetime.now(ZoneInfo('America/New_York'))
    start = datetime.combine(query.history_date, datetime.min.time(), tzinfo=now.tzinfo).replace(hour=9, minute=30)
    require(start < now, 'CHART_WINDOW_INVALID', 'Choose a historical New York date.')
    time_from, time_to = utc_string(start), utc_string(min(start.replace(hour=16, minute=15), now))
    native_cursor = None
    cursor = None
    if query.cursor:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b'-_', validate=True))
            require(isinstance(cursor, dict) and set(cursor) == {'scope', 'native', 'time_to'}
                and isinstance(cursor['native'], str) and 0 < len(cursor['native']) <= 4096,
                'QUERY_CURSOR_INVALID', 'Invalid import history cursor.')
            frozen_end = utc_datetime(cursor['time_to'])
            require(utc_datetime(time_from) < frozen_end <= utc_datetime(time_to),
                'QUERY_CURSOR_INVALID', 'Cursor history window is outside the selected date.')
            time_to = cursor['time_to']
            native_cursor = cursor['native']
        except (ValueError, TypeError, KeyError):
            raise OptionDomainError('QUERY_CURSOR_INVALID', 'Invalid history cursor.') from None
    scope = digest([subject, import_id, review['review_hash'], query.selection_id, query.contract_id,
        target.model_dump(mode='json'), time_from, time_to, query.timeframe, query.limit])
    require(cursor is None or cursor['scope'] == scope, 'QUERY_CURSOR_INVALID',
        'Cursor belongs to another import, review or history window.')
    require(importer.market is not None, 'OPTION_MARKET_UNAVAILABLE', 'Local Market is unavailable.')
    try:
        # Qualification freshness belongs to this explicit history request. The
        # retained review is immutable; every economic/native identity must match.
        qualified = await importer.qualify(selection, target)
        actual = [dataclass_to_payload(result.binding) for result in qualified.results if result.binding is not None]
        expected = retained[0]['bindings']
        contracts = {leg.contract.contract_id for leg in selection.legs}
        require(len(qualified.results) == len(actual) == len(expected) == len(contracts)
            and all(result.status == 'EXACT' and result.binding is not None
                and result.canonical_id == result.binding.canonical_id for result in qualified.results)
            and len({value['canonical_id'] for value in actual}) == len(actual)
            and {value['canonical_id'] for value in actual} == contracts
            and {value['canonical_id']: binding_identity(value) for value in actual}
                == {value['canonical_id']: binding_identity(value) for value in expected},
            'CONTRACT_BINDING_CHANGED', 'Current native qualification differs from the exact retained review.')
        binding = next(result.binding for result in qualified.results if result.canonical_id == query.contract_id)
        await service.guard.guard(target)
        require(await service.guard.current() == target, 'EXECUTION_TARGET_CHANGED', 'Current connection changed during qualification.')
        feed = select_option_feed(await importer.market.capabilities(target), importer.feed, history=True)
        request = OptionHistoryRequest(**dataclass_to_payload(market_scope(target)), bindings=(binding,), feed=feed,
            purpose='RESEARCH', max_age_ms=3000, max_leg_skew_ms=1000, data_kind='BAR', time_from=time_from,
            time_to=time_to, timeframe=query.timeframe, adjustment='raw', cursor=native_cursor, limit=query.limit)
        page = await importer.market.history(target, request)
    except BrokerError as exc:
        raise OptionDomainError(exc.code, str(exc), status=502) from exc
    await service.guard.guard(target)
    require(await service.guard.current() == target, 'EXECUTION_TARGET_CHANGED', 'Current connection changed during the history read.')
    bars = [dataclass_to_payload(bar) for bar in page.bars]
    require(all(bar['canonical_id'] == query.contract_id for bar in bars),
        'IMPORT_CHART_CONTRACT_INVALID', 'Native history returned another contract.')
    next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, native=page.next_cursor, time_to=time_to))).decode() if page.next_cursor else None
    return dict(import_id=import_id, selection_id=query.selection_id, contract_id=query.contract_id,
        review_hash=review['review_hash'], timeframe=query.timeframe, time_from=time_from, time_to=time_to,
        bars=bars, next_cursor=next_cursor, coverage=page.coverage, source=page.source, complete=page.complete, as_of=utc_string(datetime.now(now.tzinfo)), display_only=True)
