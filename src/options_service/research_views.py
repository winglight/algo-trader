"""Paged, owner-scoped research delivery observations; no delivery side effects."""
import base64
from datetime import datetime, timezone
from typing import Literal

from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.research_exchange import ResearchBatch, ResearchBatchAck
from .repository import checked, row


class ResearchBatchQuery(EvidenceModel):
    cursor: str | None = Field(default=None, max_length=2048)
    limit: int = Field(default=50, ge=1, le=100)
    state: Literal['PENDING','SENDING','SUPPRESSED','ACKED','CONFLICT','QUARANTINED'] | None = None


async def batch_page(research, subject, query):
    research.owner(subject)
    scope = digest([research.scope, subject, query.state])
    conditions, params = ['scope_hash=:scope'], dict(scope=research.scope, limit=query.limit+1)
    if query.state:
        conditions.append('state=:state')
        params['state'] = query.state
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
        conditions.append('(created_at<:before_time OR (created_at=:before_time AND batch_id<:before_id))')
    async with research.repository.sessions() as session:
        records = (await session.execute('SELECT batch_id,round_id,revision,consent_revision,state,created_at,next_attempt_at,last_error '
            'FROM option_local_research_outbox WHERE '+' AND '.join(conditions)+' ORDER BY created_at DESC,batch_id DESC LIMIT :limit',params)).mappings().all()
        now = utc_string(await research.repository.now(session))
    items=[]
    for record in records[:query.limit]:
        item=dict(record)
        for name in ('created_at','next_attempt_at'):
            item[name]=utc_string(item[name].replace(tzinfo=timezone.utc))
        items.append(item)
    next_cursor=None
    if len(records)>query.limit:
        last=records[query.limit-1]
        next_cursor=base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope,created_at=last['created_at'].isoformat(timespec='microseconds'),id=last['batch_id']))).decode()
    return dict(items=items,next_cursor=next_cursor,as_of=now,environment=research.audience.environment)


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
