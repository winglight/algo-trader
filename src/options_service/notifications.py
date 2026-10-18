"""Owner-scoped read state over immutable Local events, without execution writes."""
import base64
from pydantic import Field

from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from .repository import checked, row


READ_STATE_SCHEMA = '''CREATE TABLE IF NOT EXISTS option_local_notification_read (
    subject VARCHAR(128) NOT NULL,
    sequence BIGINT NOT NULL,
    through_sequence BIGINT NOT NULL DEFAULT 0,
    read_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (subject,sequence)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4'''


class NotificationQuery(EvidenceModel):
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=2048)
    unread_only: bool = False


class ReadAllNotifications(EvidenceModel):
    through_sequence: int = Field(ge=0, le=2**53-1)


async def notifications_page(repository, subject, query):
    scope = digest(['options-notifications/v1',subject,query.unread_only])
    position = None
    if query.cursor:
        try:
            position = strict_json_loads(base64.b64decode(query.cursor,altchars=b'-_',validate=True))
            require(isinstance(position,dict) and set(position)=={'scope','head','before'} and position['scope']==scope
                and all(type(position[k]) is int and 0<position[k]<=2**53-1 for k in ['head','before'])
                and position['before']<=position['head'],'NOTIFICATION_CURSOR_INVALID','Cursor belongs to another notification query.')
        except (ValueError,TypeError,KeyError):
            require(False,'NOTIFICATION_CURSOR_INVALID','Invalid notification cursor.')
    async with repository.sessions() as session:
        current = await row(session,'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject',dict(subject=subject))
        head = position['head'] if position else (current['sequence'] if current else 0)
        params = dict(subject=subject,head=head,before=position['before'] if position else head+1,limit=query.limit+1)
        joins = '''LEFT JOIN option_local_notification_read a ON a.subject=e.subject AND a.sequence=0
            LEFT JOIN option_local_notification_read r ON r.subject=e.subject AND r.sequence=e.sequence'''
        unread = 'e.sequence>COALESCE(a.through_sequence,0) AND r.sequence IS NULL'
        count = await row(session,'SELECT COUNT(*) AS n FROM option_local_event e '+joins+
            ' WHERE e.subject=:subject AND e.sequence<=:head AND '+unread,params)
        records = (await session.execute('SELECT e.sequence,e.payload,e.payload_hash,NOT('+unread+') AS is_read FROM option_local_event e '+joins+
            ' WHERE e.subject=:subject AND e.sequence<=:head AND e.sequence<:before'+
            (' AND '+unread if query.unread_only else '')+' ORDER BY e.sequence DESC LIMIT :limit',params)).mappings().all()
        now = utc_string(await repository.now(session))
    items=[]
    for saved in records[:query.limit]:
        event=checked(saved['payload'],saved['payload_hash'])
        require(event['payload_hash']==digest(event['payload']),'LOCAL_EVENT_CHANGED','Notification source event changed.')
        items.append(dict(sequence=saved['sequence'],is_read=bool(saved['is_read']),
            **{key:event[key] for key in ['event_type','event_time','aggregate_type','aggregate_id','execution_target']}))
    cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope,head=head,before=items[-1]['sequence']))).decode() if len(records)>query.limit else None
    return dict(items=items,next_cursor=cursor,as_of=now,projection_revision=current['sequence'] if current else 0,
        head_sequence=head,unread_count=count['n'],unread_only=query.unread_only)


async def mark_read(repository, subject, sequence=None, *, through=None):
    async with repository.sessions() as session:
        head=await row(session,'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject',dict(subject=subject))
        if through is not None:
            require(0<=through<=(head['sequence'] if head else 0),'NOTIFICATION_CURSOR_INVALID','Read-all must use an observed owner event head.')
            await session.execute('''INSERT INTO option_local_notification_read (subject,sequence,through_sequence)
                VALUES (:subject,0,:through) ON DUPLICATE KEY UPDATE
                through_sequence=GREATEST(through_sequence,VALUES(through_sequence)),read_at=UTC_TIMESTAMP(6)''',dict(subject=subject,through=through))
        else:
            exists=await row(session,'SELECT sequence FROM option_local_event WHERE subject=:subject AND sequence=:sequence',dict(subject=subject,sequence=sequence))
            if exists is None:
                raise OptionDomainError('NOTIFICATION_NOT_FOUND','Notification was not found.',status=404)
            await session.execute('''INSERT IGNORE INTO option_local_notification_read (subject,sequence)
                VALUES (:subject,:sequence)''',dict(subject=subject,sequence=sequence))
    return dict(status='READ',sequence=sequence,through_sequence=through)
