"""Filtered signed-inbox summaries; opening a list never reviews a bundle."""
import base64
from datetime import datetime, timezone

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require
from .queries import template_filter, validate_filters
from .repository import checked, row


async def inbox_page(repository, subject, query):
    validate_filters(query)
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit'})
    filters.setdefault('include_archived', False)
    scope = digest([subject, 'imports-by-created/v3', filters])
    conditions, params = ['i.subject=:subject'], dict(subject=subject, limit=query.limit + 1)
    if not filters['include_archived']:
        # Hide a packet only when every selection belongs to an archived basket
        # owned by this user. Unaccepted and partially archived packets stay visible.
        conditions.append("""(JSON_LENGTH(i.payload,'$.bundle.selections')=0 OR EXISTS (
            SELECT 1 FROM JSON_TABLE(i.payload,'$.bundle.selections[*]'
                COLUMNS(selection_id VARCHAR(128) PATH '$.selection_id')) visible_selection
            WHERE NOT EXISTS (SELECT 1 FROM option_local_origin archived_origin
                JOIN option_local_basket archived_basket ON archived_basket.basket_id=archived_origin.basket_id
                WHERE archived_basket.subject=i.subject AND archived_basket.status='ARCHIVED'
                AND JSON_UNQUOTE(JSON_EXTRACT(archived_origin.payload,'$.issuer'))=JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.iss'))
                AND JSON_UNQUOTE(JSON_EXTRACT(archived_origin.payload,'$.selection.selection_id'))=visible_selection.selection_id)))""")
    for name in ('broker', 'account_id'):
        if filters[name] is not None:
            conditions.append(f"JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.context.{name}'))=:{name}")
            params[name] = filters[name]
    if query.environment:
        conditions.append("JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.environment'))=:environment")
        params['environment'] = query.environment
    if query.status:
        conditions.append('i.status=:status')
        params['status'] = query.status
    for name, comparison in (('from_date', '>='), ('to_date', '<=')):
        if filters[name] is not None:
            conditions.append(f'DATE(i.created_at){comparison}:{name}')
            params[name] = filters[name]
    selection_conditions = []
    if query.underlying:
        selection_conditions.append('s.underlying=:underlying')
        params['underlying'] = query.underlying
    template_filter(query, "COALESCE(JSON_EXTRACT(p.payload,'$.spec.template_pins'),JSON_EXTRACT(d.payload,'$.spec.template_pins'))", selection_conditions, params)
    for name, column in (('basket_id', 'b.basket_id'), ('plan_id', 'p.plan_id'), ('plan_version', 'p.version')):
        if filters[name] is not None:
            selection_conditions.append(column + '=:' + name)
            params[name] = filters[name]
    if selection_conditions:
        # All selection/plan conditions must match the same accepted selection.
        # A repeated bundle can reference the original basket without changing
        # the original import's immutable lineage.
        conditions.append("""EXISTS (SELECT 1 FROM JSON_TABLE(i.payload,'$.bundle.selections[*]'
            COLUMNS(selection_id VARCHAR(128) PATH '$.selection_id',
                underlying VARCHAR(16) PATH '$.underlying')) s
            LEFT JOIN option_local_origin o ON
                JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.selection.selection_id'))=s.selection_id
                AND JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.issuer'))=JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.iss'))
            LEFT JOIN option_local_basket b ON b.basket_id=o.basket_id AND b.subject=i.subject
            LEFT JOIN option_local_plan p ON p.plan_id=b.current_plan_id
            LEFT JOIN option_local_draft d ON d.basket_id=b.basket_id
            WHERE """ + ' AND '.join(selection_conditions) + ')')
    if query.cursor:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b'-_', validate=True))
            require(isinstance(cursor, dict) and set(cursor) == {'scope', 'created_at', 'id'} and cursor['scope'] == scope
                and isinstance(cursor['id'], str) and len(cursor['id']) == 64
                and all(c in '0123456789abcdef' for c in cursor['id']),
                'IMPORT_CURSOR_INVALID', 'Cursor belongs to another inbox query.')
            created = datetime.fromisoformat(cursor['created_at'])
            require(created.tzinfo is None, 'IMPORT_CURSOR_INVALID', 'Cursor time must be a database UTC value.')
        except (ValueError, TypeError, KeyError):
            require(False, 'IMPORT_CURSOR_INVALID', 'Invalid inbox cursor.')
        conditions.append('(i.created_at<:after_time OR (i.created_at=:after_time AND i.import_id<:after_id))')
        params.update(after_time=created, after_id=cursor['id'])
    async with repository.sessions() as session:
        records = (await session.execute('SELECT i.* FROM option_local_import i WHERE '
            + ' AND '.join(conditions) + ' ORDER BY i.created_at DESC,i.import_id DESC LIMIT :limit', params)).mappings().all()
        head = await row(session, 'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject', params)
        as_of = utc_string(await repository.now(session))
    items = []
    for record in records[:query.limit]:
        value = checked(record['payload'], record['payload_hash'])
        underlyings = sorted({s['underlying'] for s in value['bundle']['selections']})
        items.append(dict(import_id=record['import_id'], status=record['status'], resource_version=record['resource_version'],
            created_at=utc_string(record['created_at'].replace(tzinfo=timezone.utc)),
            environment=value['bundle']['environment'], execution_target=value['context'],
            underlying=', '.join(underlyings), bundle_id=value['bundle']['bundle_id'],
            selection_count=len(value['bundle']['selections']),
            selection_leg_counts=[len(selection.get('legs', [])) for selection in value['bundle']['selections']]))
    next_cursor = None
    if len(records) > query.limit:
        last = records[query.limit - 1]
        next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope,
            created_at=last['created_at'].isoformat(timespec='microseconds'), id=last['import_id']))).decode()
    return dict(items=items, next_cursor=next_cursor, as_of=as_of, projection_revision=head['sequence'] if head else 0)
