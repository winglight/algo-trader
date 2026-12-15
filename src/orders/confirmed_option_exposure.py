"""Read option exposure from the Orders journal and the Risk reservation ledger."""

from decimal import Decimal, localcontext

from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.economics import expiry_risk, split_inventory
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.semantics import validate_command_for_spec


TERMINAL_STATUSES = {'FILLED', 'CANCELED', 'REJECTED', 'EXPIRED'}


async def read_usage(session, target):
    """Return the risk bound for option openings and holdings without a live claim."""
    key = account_key(target)
    checkpoint = (await session.execute("""SELECT s.profile_id,
        JSON_UNQUOTE(JSON_EXTRACT(s.payload,'$.complete'))='true' AS complete
        FROM option_account_cursor c JOIN option_account_snapshot s
            ON s.account_key=c.account_key AND s.account_sequence=c.account_sequence
            AND s.profile_id=c.profile_id
        WHERE c.account_key=:key""", {'key': key})).mappings().first()
    if checkpoint is None or not checkpoint['complete'] or checkpoint['profile_id'] != target.profile_id:
        return None

    openings = (await session.execute("""SELECT g.group_id,g.status,g.request,g.frozen_spec,g.payload_hash,
        l.leg_id,l.quantity
        FROM option_order_group g LEFT JOIN (
            SELECT l.group_id,l.leg_id,SUM(l.signed_remaining_contracts) AS quantity
            FROM option_owned_lot l WHERE l.account_key=:key AND l.signed_remaining_contracts<>0
            GROUP BY l.group_id,l.leg_id
        ) l ON l.group_id=g.group_id
        WHERE g.account_key=:key AND g.action='OPEN'
            AND (g.status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED') OR l.leg_id IS NOT NULL)
            AND NOT EXISTS (SELECT 1 FROM account_exposure_claims c WHERE c.account_key=g.account_key
                AND c.owner_domain='OPTIONS' AND c.bound_order_group_id=g.group_id
                AND c.status IN ('COMMITTED','REFLECTED'))
        ORDER BY g.group_id,l.leg_id LIMIT 40001""", {'key': key})).mappings().all()
    if not openings:
        return Decimal(0)
    require(len(openings) <= 40000, 'ACCOUNT_RISK_USAGE_UNAVAILABLE', 'Too many active option legs to verify risk.')
    groups = {}
    for row in openings:
        _, remaining = groups.setdefault(row['group_id'], (row, {}))
        if row['leg_id'] is not None:
            require(row['quantity'] == int(row['quantity']), 'ACCOUNT_RISK_USAGE_UNAVAILABLE',
                    'Option holdings must reconcile to whole contracts.')
            remaining[row['leg_id']] = int(row['quantity'])
    with localcontext() as context:
        context.prec = 160
        return sum((opening_risk(row, target, remaining) for row, remaining in groups.values()), Decimal(0))


def opening_risk(row, target, remaining):
    try:
        command = OptionOrderGroupCommand.model_validate(strict_json_loads(row['request']))
        spec = OptionExecutionSpec.model_validate(strict_json_loads(row['frozen_spec']))
        validate_command_for_spec(command.model_dump(mode='json'), spec.model_dump(mode='json'))
    except (OptionDomainError, ValidationError, ValueError) as exc:
        raise OptionDomainError('ACCOUNT_RISK_USAGE_UNAVAILABLE', 'An opening journal cannot verify its retained risk.') from exc
    group = command.order_group
    require((group.order_group_id, group.action, command.payload_hash) ==
            (row['group_id'], 'OPEN', row['payload_hash'])
            and account_key(group.execution_target) == account_key(target),
            'ACCOUNT_RISK_USAGE_UNAVAILABLE', 'The opening journal does not match this option account.')
    inventory = split_inventory(spec.legs, remaining)
    require(not inventory.residual and inventory.matched_groups <= group.groups,
            'ACCOUNT_RISK_USAGE_UNAVAILABLE', 'Residual option legs need reconciliation before opening more risk.')
    # A live order can still fill its full authorized quantity. After it is
    # terminal, count only the complete combination groups remaining open.
    groups = inventory.matched_groups if row['status'] in TERMINAL_STATUSES else group.groups
    return bounded_risk(spec, group, groups=groups) if groups else Decimal(0)


def bounded_risk(spec, group, *, groups=None):
    result = expiry_risk(spec.legs, entry_signed_price=group.signed_limit, groups=group.groups if groups is None else groups)
    require(not result.unbounded and result.max_loss_cash is not None,
            'ACCOUNT_RISK_EXCEEDED', 'An opening without a finite loss bound cannot be admitted.')
    return result.max_loss_cash


async def check_confirmed_open_capacity(session, target, *, additional_risk):
    """Orders holds its account lock before accepting or dispatching an opening."""
    key = account_key(target)
    budget = (await session.execute("""SELECT global_halt,option_recovery_required FROM account_exposure_budget
        WHERE account_key=:key FOR UPDATE""", {'key': key})).mappings().first()
    require(not budget or not budget['global_halt'], 'ACCOUNT_HALTED', 'The account has halted new exposure.')
    require(not budget or not budget['option_recovery_required'],
            'ACCOUNT_RECOVERY_REQUIRED', 'The account has unresolved option exposure.')
    limits = (await session.execute("""SELECT max_open_risk_cash FROM account_exposure_limits
        WHERE account_key=:key FOR UPDATE""", {'key': key})).mappings().first()
    require(limits is not None, 'ACCOUNT_RISK_NOT_CONFIGURED', 'Account risk limits must be configured.')
    open_risk = await read_usage(session, target)
    require(open_risk is not None, 'ACCOUNT_RISK_USAGE_UNAVAILABLE',
            'The current account snapshot cannot verify option exposure.')
    claims = (await session.execute("""SELECT held_risk_cash FROM account_exposure_claims
        WHERE account_key=:key AND owner_domain='OPTIONS'
            AND (status IN ('COMMITTED','REFLECTED') OR (status='HELD' AND expires_at>UTC_TIMESTAMP(6)))
        FOR UPDATE""", {'key': key})).mappings().all()
    with localcontext() as context:
        context.prec = 160
        occupied = open_risk + sum(claim['held_risk_cash'] for claim in claims)
        require(occupied + additional_risk <= limits['max_open_risk_cash'],
                'ACCOUNT_RISK_EXCEEDED', 'The opening exceeds the account option-risk limit.')
