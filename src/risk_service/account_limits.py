"""Account-owned settings; admission evidence is optional read-only context."""
from decimal import Decimal
from datetime import timezone

from ati_shared_sdk.common.change_workers import notify_committed
from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate, AccountLimitsView
from ati_shared_sdk.common.options.canonical import decimal_string, utc_string
from ati_shared_sdk.common.options.errors import require
from .exposure_repository import AccountScope


def scope_for(target):
    return AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)


async def view(repository, session, target):
    key = scope_for(target).key
    limits = await repository._row(session,
        'SELECT * FROM account_exposure_limits WHERE account_key=:key', {'key': key})
    budget = await repository._row(session,
        'SELECT * FROM account_exposure_budget WHERE account_key=:key', {'key': key})
    # User configuration belongs to the stable account, not a connection. Never
    # present old-generation funding facts as observations of the current target.
    available = bool(budget and (budget['profile_id'], budget['generation']) ==
        (target.profile_id, target.expected_generation))
    totals = None
    if available:
        totals = await repository._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
            COALESCE(SUM(held_risk_cash),0) AS risk FROM account_exposure_claims WHERE account_key=:key AND owner_domain='OPTIONS' AND
            (status IN ('COMMITTED','REFLECTED') OR (status='HELD' AND expires_at>:now))""",
            {'key': key, 'now': repository._now()})
    cash = lambda value: decimal_string(Decimal(str(value)))
    return AccountLimitsView(context=target, resource_version=limits['resource_version'] if limits else 0,
        configured=limits is not None, budget_available=available,
        max_open_risk_cash=cash(limits['max_open_risk_cash']) if limits else None,
        bp_limit_cash=cash(limits['bp_limit_cash']) if limits else None,
        # Deprecated policy ceilings are not user settings or editing bounds.
        server_max_open_risk_cash=None, server_bp_limit_cash=None,
        # Owned option positions retain their risk in OPTIONS claims; an old
        # ordinary-product baseline is not option exposure.
        open_risk_cash='0' if available else None,
        claimed_risk_cash=cash(totals['risk']) if totals else None,
        claimed_bp_cash=cash(totals['bp']) if totals else None,
        updated_by=limits['updated_by'] if limits else None,
        updated_at=utc_string(limits['updated_at'].replace(tzinfo=timezone.utc)) if limits else None,
        as_of=utc_string(repository.clock()))


async def read_limits(repository, target):
    async with repository.sessions() as session:
        return await view(repository, session, target)


async def update_limits(repository, request):
    request = AccountLimitsUpdate.model_validate(request.model_dump(mode='json'))
    scope = scope_for(request.context)
    async def execute(bound):
        async with bound.sessions() as session:
            current = await bound._lock(session, scope.key)
            limits = current.get('_limits')
            require(request.expected_version == (limits['resource_version'] if limits else 0),
                'VERSION_CONFLICT', 'Account limits changed; refresh before saving.')
            now = bound._now()
            await session.execute("""INSERT INTO account_exposure_limits
                (account_key,max_open_risk_cash,bp_limit_cash,resource_version,updated_by,updated_at)
                VALUES (:key,:risk,:bp,:version,:actor,:now) ON DUPLICATE KEY UPDATE
                max_open_risk_cash=VALUES(max_open_risk_cash),bp_limit_cash=VALUES(bp_limit_cash),
                resource_version=VALUES(resource_version),updated_by=VALUES(updated_by),updated_at=VALUES(updated_at)""",
                dict(key=scope.key, risk=request.max_open_risk_cash, bp=request.bp_limit_cash,
                    version=request.expected_version+1, actor=request.actor, now=now))
            result = await view(bound, session, request.context)
            await bound._event(session, scope.key, request.command_id, 'ACCOUNT_LIMITS_UPDATED', result.model_dump(mode='json'))
            notify_committed(session, 'risk.options.budget', scope.key)
            return result.model_dump(mode='json')
    return AccountLimitsView.model_validate(await repository.public_command(scope, request.command_id,
        'LIMITS', request.model_dump(mode='json'), execute))
