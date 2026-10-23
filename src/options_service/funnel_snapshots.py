"""Durable report materializations. No broker reads, timers or client polling.

An explicit report read materializes settled historical facts once. Open sessions
remain refreshable on navigation. Unsettled close reports are reused until a new
committed local fact arrives; they never pretend pending cash/fees are final.
"""
from copy import deepcopy
from datetime import timezone
from zoneinfo import ZoneInfo
from ati_shared_sdk.common.options.canonical import digest, utc_string
from .repository import row, checked, wire

# Bump when changing the statistical interpretation, not the UI or AI prose.
REPORT_VERSION = 1


def snapshot_identity(subject, query, start, end):
    return digest([REPORT_VERSION, subject, query.environment, query.scope_id,
                   query.period, str(start), str(end)])


def settled_day(result):
    if not result.get('session', {}).get('status', '').startswith('ENDED_'):
        return False
    if not result.get('source_scope_recorded') or not result.get('source_complete') or result.get('unknown_execution_combinations'):
        return False
    for item in result['items']:
        if item.get('opening_unknown') or (item.get('opened') and not item.get('closed')):
            return False
        if any(r['state'] not in {'CLOSED', 'CANCELED', 'BLOCKED'} or r.get('financial_unknown') for r in item['rounds']):
            return False
        if any(p.get('state') != 'OBSERVED' or not p.get('closed_at') or p.get('fees_status') != 'FINAL'
               or p.get('net_pnl') is None for p in item['pnl']):
            return False
    return True


def with_snapshot(result, saved):
    result=deepcopy(result)
    result['statistics_snapshot']=dict(status=saved['status'],saved_at=utc_string(saved['saved_at'].replace(tzinfo=timezone.utc)))
    return result


async def load_final(repository, subject, query, start, end):
    async with repository.sessions() as session:
        saved=await row(session, """SELECT payload,payload_hash,status,saved_at FROM option_local_analysis_snapshot
            WHERE snapshot_key=:key AND subject=:subject AND status='SEALED'""",
            dict(key=snapshot_identity(subject,query,start,end),subject=subject))
    return with_snapshot(checked(saved['payload'],saved['payload_hash']),saved) if saved else None


async def materialize(repository, subject, query, start, end, build, *, input_hash=None):
    """Serialize only this report's builders; financial writers are never locked.

    The SQL row survives process restarts. AI results and presentation metadata
    are deliberately outside the saved facts and their evidence packet hash.
    """
    final=await load_final(repository,subject,query,start,end)
    if final is not None:return final
    identity = snapshot_identity(subject, query, start, end)
    params = dict(key=identity, subject=subject, environment=query.environment,
                  scope=query.scope_id, period=query.period, start=str(start), end=str(end))
    async with repository.sessions() as session:
        await session.execute('''INSERT IGNORE INTO option_local_analysis_snapshot
            (snapshot_key,subject,environment,scope_id,period,range_start,range_end,status)
            VALUES(:key,:subject,:environment,:scope,:period,:start,:end,'EMPTY')''', params)
        saved = await row(session, '''SELECT * FROM option_local_analysis_snapshot
            WHERE snapshot_key=:key AND subject=:subject FOR UPDATE''', params)
        now = await repository.now(session)
        sequence = await row(session, 'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject', params)
        sequence = sequence['sequence'] if sequence else 0
        period_ended=end < now.astimezone(ZoneInfo('America/New_York')).date()
        reusable = (saved['status'] == 'SEALED' or
                    (input_hash is not None and saved['input_hash'] == input_hash and not (saved['status']=='OPEN' and period_ended)) or
                    (query.period == 'DAY' and saved['status'] == 'PENDING' and saved['source_sequence'] == sequence))
        if saved['payload'] and reusable:
            result = checked(saved['payload'], saved['payload_hash'])
        else:
            result = await build()
            result.pop('external_analysis', None)
            result.pop('statistics_snapshot', None)
            is_day = query.period == 'DAY'
            ended = result.get('session', {}).get('status', '').startswith('ENDED_') if is_day else period_ended
            final = settled_day(result) if is_day else bool(result.pop('_children_sealed', False) and ended)
            # Empty historical ranges remain refreshable if research is recorded later.
            final = final and bool(result.get('source_scope_recorded'))
            state = 'SEALED' if final else 'PENDING' if ended else 'OPEN'
            await session.execute('''UPDATE option_local_analysis_snapshot SET status=:status,
                payload=:payload,payload_hash=:hash,input_hash=:input_hash,source_sequence=:sequence,saved_at=:now
                WHERE snapshot_key=:key AND subject=:subject''',
                dict(params, status=state, payload=wire(result), hash=digest(result),
                     input_hash=input_hash, sequence=sequence, now=now.replace(tzinfo=None)))
            saved = dict(status=state, saved_at=now)
        return with_snapshot(result,saved)


async def invalidate_scope(session, subject, query):
    """Explicitly corrected research scope rebuilds its day and enclosing ranges."""
    await session.execute('''DELETE FROM option_local_analysis_snapshot
        WHERE subject=:subject AND environment=:environment AND scope_id=:scope
        AND range_start<=:day AND range_end>=:day''',
        dict(subject=subject, environment=query.environment, scope=query.scope_id, day=str(query.trade_date)))
