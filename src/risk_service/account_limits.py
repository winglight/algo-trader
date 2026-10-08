"""Account settings share the admission lock and permanent command receipts."""
from decimal import Decimal
from datetime import timezone

from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate, AccountLimitsView
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, utc_string
from ati_shared_sdk.common.options.errors import require
from .exposure_repository import AccountScope


def scope_for(target):
    return AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)


def check_context(budget, target):
    require((budget['profile_id'], budget['generation']) == (target.profile_id, target.expected_generation),
        'EXECUTION_TARGET_CHANGED', 'Account limit context changed; refresh the current account.')


async def view(repository, session, budget, target):
    check_context(budget, target)
    limits = budget.get('_limits')
    effective = limits or budget
    totals = await repository._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
        COALESCE(SUM(held_risk_cash),0) AS risk FROM account_exposure_claims WHERE account_key=:key AND
        (status IN ('COMMITTED','REFLECTED') OR (status='HELD' AND expires_at>:now))""",
        {'key': budget['account_key'], 'now': repository._now()})
    cash = lambda value: decimal_string(Decimal(str(value)))
    return AccountLimitsView(context=target, resource_version=limits['resource_version'] if limits else 0,
        configured=limits is not None,
        max_open_risk_cash=cash(min(budget['max_open_risk_cash'], effective['max_open_risk_cash'])),
        bp_limit_cash=cash(min(budget['bp_limit_cash'], effective['bp_limit_cash'])),
        server_max_open_risk_cash=cash(budget['max_open_risk_cash']), server_bp_limit_cash=cash(budget['bp_limit_cash']),
        open_risk_cash=cash(budget['open_risk_cash']), claimed_risk_cash=cash(totals['risk']), claimed_bp_cash=cash(totals['bp']),
        updated_by=limits['updated_by'] if limits else None,
        updated_at=utc_string(limits['updated_at'].replace(tzinfo=timezone.utc)) if limits else None,
        as_of=utc_string(repository.clock()))


async def read_limits(repository, target):
    async with repository.sessions() as session:
        return await view(repository, session, await repository._lock(session, scope_for(target).key), target)


async def update_limits(repository, request):
    request = AccountLimitsUpdate.model_validate(request.model_dump(mode='json'))
    scope = scope_for(request.context)
    async def execute(bound):
        async with bound.sessions() as session:
            current = await bound._lock(session, scope.key)
            check_context(current, request.context)
            limits = current.get('_limits')
            require(request.expected_version == (limits['resource_version'] if limits else 0),
                'VERSION_CONFLICT', 'Account limits changed; refresh before saving.')
            require(decimal_value(request.max_open_risk_cash) <= current['max_open_risk_cash']
                    and decimal_value(request.bp_limit_cash) <= current['bp_limit_cash'],
                'ACCOUNT_LIMIT_EXCEEDS_POLICY', 'User limits cannot exceed the Risk server policy.')
            now = bound._now()
            await session.execute("""INSERT INTO account_exposure_limits
                (account_key,max_open_risk_cash,bp_limit_cash,resource_version,updated_by,updated_at)
                VALUES (:key,:risk,:bp,:version,:actor,:now) ON DUPLICATE KEY UPDATE
                max_open_risk_cash=VALUES(max_open_risk_cash),bp_limit_cash=VALUES(bp_limit_cash),
                resource_version=VALUES(resource_version),updated_by=VALUES(updated_by),updated_at=VALUES(updated_at)""",
                dict(key=scope.key, risk=request.max_open_risk_cash, bp=request.bp_limit_cash,
                    version=request.expected_version+1, actor=request.actor, now=now))
            result = await view(bound, session, await bound._lock(session, scope.key), request.context)
            await bound._event(session, scope.key, request.command_id, 'ACCOUNT_LIMITS_UPDATED', result.model_dump(mode='json'))
            return result.model_dump(mode='json')
    return AccountLimitsView.model_validate(await repository.public_command(scope, request.command_id,
        'LIMITS', request.model_dump(mode='json'), execute))
