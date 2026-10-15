"""Filters for the original round's reconciliation and lifecycle summaries."""
from datetime import date

from pydantic import Field

from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from .queries import ListOptions, validate_filters
from .repository import row


class RoundEvidenceQuery(ListOptions):
    limit: int = Field(default=50, ge=1, le=100)


async def frozen_round_metadata(repository, current, entry):
    async with repository.sessions() as session:
        plan = await row(session, 'SELECT plan_id FROM option_local_plan WHERE basket_id=:basket AND version=:version',
            dict(basket=current['basket_id'], version=entry.spec.plan_version))
        now = utc_string(await repository.now(session))
    return dict(round_id=current['round_id'], basket_id=current['basket_id'], execution_target=entry.context.model_dump(mode='json'),
        round_state=current['state'], trade_date=(current.get('grant') or {}).get('trade_date') or current['trade_date'],
        plan_id=plan['plan_id'] if plan else None, plan_version=entry.spec.plan_version,
        underlying=entry.spec.legs[0].contract.underlying, template_pins=[pin.model_dump(mode='json') for pin in entry.spec.template_pins], as_of=now)


def round_filters(query):
    validate_filters(query)
    return query.model_dump(mode='json', exclude={'cursor', 'limit'}, exclude_none=True)


def round_item_matches(metadata, query, item, kind):
    values = {**metadata, **metadata['execution_target']}
    for name in ('broker','environment','account_id','basket_id','plan_id','plan_version','underlying'):
        expected = getattr(query, name)
        if expected is not None and values.get(name) != expected:
            return False
    if query.template_id:
        pins = metadata['template_pins']
        custom = not pins and query.template_id == 'CUSTOM' and query.template_version is None
        if not custom and not any(pin['template_id'] == query.template_id and
                (query.template_version is None or pin['version'] == query.template_version) for pin in pins):
            return False
    if kind == 'reconciliation':
        state, item_date = item['kind'], date.fromisoformat(metadata['trade_date'])
    else:
        item_date = utc_datetime(item['effective_at']).date() if item.get('effective_at') else date.fromisoformat(item['effective_date']) if item.get('effective_date') else None
        state = ('OPEN' if item['signed_remaining_shares'] else 'CLOSED') if kind == 'deliveries' else (
            'REVERSED' if item['reversed'] else 'REVIEW_REQUIRED' if item['review_required'] else 'ATTRIBUTED')
    return (query.status is None or state == query.status) and (query.from_date is None or item_date is not None and item_date >= query.from_date) and (query.to_date is None or item_date is not None and item_date <= query.to_date)
