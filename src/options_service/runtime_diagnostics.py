"""Owner-scoped exception evidence without request data, locals or credentials."""

import asyncio
import logging
import re

from .repository import row


def exception_evidence(error):
    """Retain real call locations, never arbitrary exception messages/source text.

    Broker/client exceptions can embed complete headers, URLs or response bodies.
    A regex scrub of their str() output cannot reliably remove those credentials.
    Module/function/line locations and a validated domain code are sufficient to
    find the failed call without copying that untrusted content into the audit.
    """
    name = type(error).__name__
    code = getattr(error, 'code', None)
    code = code if isinstance(code, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code) else None
    chain, seen, current = [], set(), error
    while current is not None and id(current) not in seen and len(chain) < 5:
        seen.add(id(current))
        frames, trace = [], current.__traceback__
        while trace is not None:
            frame = trace.tb_frame
            module = str(frame.f_globals.get('__name__', '<unknown>'))
            module = re.sub(r'[^A-Za-z0-9_.<>]', '?', module)[:200]
            function = re.sub(r'[^A-Za-z0-9_.<>]', '?', frame.f_code.co_name)[:120]
            frames.append(f'  File "{module}", line {trace.tb_lineno}, in {function}')
            trace = trace.tb_next
        chain.append('\n'.join(['Traceback (most recent call last):', *frames[-40:], type(current).__name__]))
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return dict(type=name, message=code or name, code=code,
        stack_trace='\n\nCaused by:\n'.join(chain),
        capture_policy='CALL_LOCATIONS_ONLY')


async def record_runtime_error(repository, error, operation, *, subject=None,
                               basket_id=None, round_id=None, control_id=None, grant_id=None):
    """Best-effort immutable diagnostic; never alter execution/recovery outcomes.

    Resolve ownership from retained authority. Process-wide exceptions with no
    known owner are deliberately left in server logging, not shared across users.
    """
    evidence = exception_evidence(error)
    try:
        async with repository.sessions() as session:
            aggregate, identity = 'LocalRuntime', operation
            saved = None
            for value, table, key, kind in (
                    (control_id, 'option_local_control', 'control_id', 'LocalControl'),
                    (round_id, 'option_local_round', 'round_id', 'ExecutionRound'),
                    (grant_id, 'option_local_grant', 'grant_id', 'EntryGrant')):
                if value is not None:
                    saved = await row(session, f'SELECT b.subject,b.basket_id,t.resource_version FROM {table} t '
                        f'JOIN option_local_basket b ON b.basket_id=t.basket_id WHERE t.{key}=:id', dict(id=value))
                    aggregate, identity = kind, value
                    break
            else:
                if basket_id is not None:
                    saved = await row(session, 'SELECT subject,basket_id,resource_version FROM option_local_basket WHERE basket_id=:id', dict(id=basket_id))
                    aggregate, identity = 'LocalBasket', basket_id
            if aggregate != 'LocalRuntime':
                if saved is None or (subject is not None and subject != saved['subject']):
                    return False
                subject, basket_id = saved['subject'], saved['basket_id']
            if not subject:
                return False
            payload = dict(operation=operation, severity='ERROR', reasons=[evidence['code'] or 'LOCAL_RUNTIME_ERROR'], exception=evidence)
            payload.update({key: value for key, value in (('basket_id', basket_id), ('round_id', round_id),
                ('control_id', control_id)) if value is not None})
            await repository.events.append(session, subject=subject, aggregate_type=aggregate,
                aggregate_id=identity, aggregate_version=saved['resource_version'] if saved else 1,
                target=None, event_type='runtime.error', command_id=None, payload=payload)
            return True
    except asyncio.CancelledError:
        raise
    except Exception as capture_error:
        logging.getLogger(__name__).warning('Runtime diagnostic could not be retained: %s', type(capture_error).__name__)
        return False
