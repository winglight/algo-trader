"""Paged, owner-scoped research delivery observations; no delivery side effects."""
import base64
import csv
import io
from datetime import date, datetime, timezone
from typing import Literal

from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.research_exchange import ResearchBatch, ResearchBatchAck
from .repository import checked, row, wire
from .queries import template_filter, validate_filters
from .list_exports import csv_cell


class ResearchBatchQuery(EvidenceModel):
    cursor: str | None = Field(default=None, max_length=2048)
    limit: int = Field(default=50, ge=1, le=100)
    state: Literal['PENDING','SENDING','SUPPRESSED','ACKED','CONFLICT','QUARANTINED'] | None = None
    broker: Identifier | None = None
    environment: Literal['PAPER', 'LIVE'] | None = None
    account_id: Identifier | None = None
    basket_id: Identifier | None = None
    round_id: Identifier | None = None
    plan_id: Identifier | None = None
    plan_version: int | None = Field(default=None, ge=1)
    template_id: Identifier | None = None
    template_version: int | None = Field(default=None, ge=1)
    underlying: Literal['SPY', 'QQQ'] | None = None
    from_date: date | None = None
    to_date: date | None = None


async def _batch_records(research, subject, query, limit):
    research.owner(subject)
    validate_filters(query)
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit'}, exclude_none=True)
    scope = digest([research.scope, subject, filters])
    conditions, params = ['o.scope_hash=:scope', 'b.subject=:subject'], dict(scope=research.scope, subject=subject, limit=limit)
    if query.state:
        conditions.append('o.state=:state')
        params['state'] = query.state
    for name in ('broker', 'environment', 'account_id'):
        if name in filters:
            conditions.append(f"JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.entry_request.context.{name}'))=:{name}")
            params[name] = filters[name]
    for name, column in (('basket_id', 'b.basket_id'), ('round_id', 'o.round_id'), ('plan_id', 'p.plan_id'), ('plan_version', 'p.version')):
        if name in filters:
            conditions.append(column+'=:'+name)
            params[name] = filters[name]
    underlying = "JSON_UNQUOTE(JSON_EXTRACT(p.payload,'$.spec.legs[0].contract.underlying'))"
    pins = "JSON_EXTRACT(p.payload,'$.spec.template_pins')"
    if query.underlying:
        conditions.append(underlying+'=:underlying')
        params['underlying'] = query.underlying
    template_filter(query, pins, conditions, params)
    for name, comparison in (('from_date', '>='), ('to_date', '<=')):
        if name in filters:
            conditions.append(f'DATE(o.created_at){comparison}:{name}')
            params[name] = filters[name]
    if query.cursor:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b'-_', validate=True))
            require(isinstance(cursor, dict) and set(cursor)=={'scope','created_at','id'} and cursor['scope']==scope
                and isinstance(cursor['id'],str) and 0 < len(cursor['id']) <= 128, 'QUERY_CURSOR_INVALID', 'Cursor belongs to another batch query.')
            created = datetime.fromisoformat(cursor['created_at'])
            require(created.tzinfo is None, 'QUERY_CURSOR_INVALID', 'Cursor must use database UTC.')
            params.update(before_time=created, before_id=cursor['id'])
        except (ValueError,TypeError,KeyError):
            require(False, 'QUERY_CURSOR_INVALID', 'Invalid research cursor.')
        conditions.append('(o.created_at<:before_time OR (o.created_at=:before_time AND o.batch_id<:before_id))')
    async with research.repository.sessions() as session:
        records = (await session.execute('SELECT o.batch_id,o.round_id,o.revision,o.consent_revision,o.state,o.created_at,o.next_attempt_at,o.last_error,'
            f'b.basket_id,r.payload AS round_payload,r.payload_hash AS round_hash,p.plan_id,p.version AS plan_version,{underlying} AS underlying,{pins} AS template_pins '
            'FROM option_local_research_outbox o JOIN option_local_round r ON r.round_id=o.round_id '
            'JOIN option_local_basket b ON b.basket_id=r.basket_id LEFT JOIN option_local_plan p '
            "ON p.basket_id=b.basket_id AND p.version=JSON_EXTRACT(r.payload,'$.entry_request.spec.plan_version') WHERE "
            +' AND '.join(conditions)+' ORDER BY o.created_at DESC,o.batch_id DESC LIMIT :limit',params)).mappings().all()
        now = utc_string(await research.repository.now(session))
    return records, now, scope


def _batch_summary(record):
    item = {name:record[name] for name in ('batch_id', 'round_id', 'revision', 'consent_revision', 'state', 'last_error',
        'basket_id', 'plan_id', 'plan_version', 'underlying')}
    frozen = checked(record['round_payload'], record['round_hash'])
    item['execution_target'] = frozen['entry_request']['context']
    item['round_no'] = frozen.get('round_no')
    item['leg_summary'] = [dict(contract=leg['contract'],ratio=leg.get('ratio')) for leg in frozen['entry_request']['spec'].get('legs',[])]
    item['template_pins'] = strict_json_loads(record['template_pins']) if record['template_pins'] is not None else []
    for name in ('created_at', 'next_attempt_at'):
        item[name] = utc_string(record[name].replace(tzinfo=timezone.utc))
    return item


async def batch_page(research, subject, query):
    records, now, scope = await _batch_records(research, subject, query, query.limit+1)
    items=[]
    for record in records[:query.limit]:
        items.append(_batch_summary(record))
    next_cursor=None
    if len(records)>query.limit:
        last=records[query.limit-1]
        next_cursor=base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope,created_at=last['created_at'].isoformat(timespec='microseconds'),id=last['batch_id']))).decode()
    return dict(items=items,next_cursor=next_cursor,as_of=now,environment=research.audience.environment)


async def batch_export(research, subject, query):
    require(query.cursor is None, 'EXPORT_CURSOR_UNSUPPORTED', 'Export uses the complete filter, without a page cursor.')
    # Outbox acknowledgements change independently of the workbench event cursor.
    # One bounded SELECT reads the export instead of stitching mutable pages.
    records, as_of, _ = await _batch_records(research, subject, query, 10001)
    require(len(records) <= 10000, 'EXPORT_TOO_LARGE', 'Narrow the export to at most 10000 records.')
    fields = ['batch_id', 'round_id', 'revision', 'consent_revision', 'state', 'basket_id', 'broker', 'environment',
        'account_id', 'underlying', 'plan_id', 'plan_version', 'template_pins', 'created_at', 'next_attempt_at', 'last_error']
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=['report_as_of', 'report_filters']+fields)
    writer.writeheader()
    filters = wire(query.model_dump(mode='json', exclude={'cursor', 'limit'}, exclude_none=True))
    for record in records:
        item = _batch_summary(record)
        values = {**item, **item['execution_target']}
        writer.writerow(dict(report_as_of=as_of, report_filters=filters, **{name:csv_cell(values.get(name)) for name in fields}))
    return output.getvalue(), {'Content-Disposition':'attachment; filename="options-research-batches.csv"',
        'Cache-Control':'no-store', 'X-Options-As-Of':as_of, 'X-Options-Row-Count':str(len(records))}


async def batch_detail(research, subject, identity):
    research.owner(subject)
    async with research.repository.sessions() as session:
        record=await row(session,'SELECT * FROM option_local_research_outbox WHERE scope_hash=:scope AND batch_id=:id',dict(scope=research.scope,id=identity))
    if record is None:
        raise OptionDomainError('RESEARCH_BATCH_NOT_FOUND','Research batch was not found.',status=404)
    batch=ResearchBatch.model_validate(checked(record['payload'],record['payload_hash']))
    require(batch.batch_id==identity and batch.consent_ref.revision==record['consent_revision']
        and all(event.sample.round_id==record['round_id'] and event.sample.revision==record['revision'] for event in batch.events),
        'RESEARCH_BATCH_CHANGED','Retained batch metadata differs from its contents.')
    ack=ResearchBatchAck.model_validate(checked(record['ack'],record['ack_hash'])).check(batch) if record['ack'] else None
    return dict(batch_id=identity,round_id=record['round_id'],revision=record['revision'],consent_revision=record['consent_revision'],
        state=record['state'],last_error=record['last_error'],batch=batch.model_dump(mode='json',by_alias=True),
        ack=ack.model_dump(mode='json',by_alias=True) if ack else None)
