"""Read option exposure from the Orders journal and the Risk reservation ledger."""

from datetime import timedelta, timezone
from decimal import Decimal, localcontext

from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.economics import expiry_risk, split_inventory
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.order_events import native_order_reference
from ati_shared_sdk.common.options.premium_income import cash_secured_put_collateral
from ati_shared_sdk.common.options.semantics import validate_command_for_spec


TERMINAL_STATUSES = {'FILLED', 'CANCELED', 'REJECTED', 'EXPIRED'}
OPEN_FUNDING_REFUSALS = frozenset({'ACCOUNT_CASH_EXCEEDED', 'ACCOUNT_BP_EXCEEDED',
                                  'ACCOUNT_FUNDING_UNAVAILABLE', 'ACCOUNT_SNAPSHOT_STALE'})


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


def retained_opening(row, target):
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
    return spec, group


def opening_risk(row, target, remaining):
    spec, group = retained_opening(row, target)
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


def opening_funds(spec, group):
    with localcontext() as context:
        context.prec = 160
        premium = max(Decimal(0), Decimal(group.signed_limit)) * group.groups * spec.legs[0].contract.multiplier
        delivery = cash_secured_put_collateral(spec.legs, group.groups)
        return premium + delivery, max(bounded_risk(spec, group), delivery)


async def check_confirmed_open_funding(session, spec, group, now, *, queued=False):
    """Use the current Account balance and reserve the locally unreflected sends."""
    target = group.execution_target
    key = account_key(target)
    snapshot = (await session.execute("""SELECT s.as_of,s.cash_available,s.option_buying_power,s.payload
        FROM option_account_cursor c JOIN option_account_snapshot s
            ON s.account_key=c.account_key AND s.account_sequence=c.account_sequence
        WHERE c.account_key=:key AND s.profile_id=:profile AND s.generation=:generation""",
        dict(key=key, profile=target.profile_id, generation=target.expected_generation))).mappings().first()
    require(snapshot is not None and snapshot['option_buying_power'] is not None, 'ACCOUNT_FUNDING_UNAVAILABLE',
            'The bound account must report its current option buying power.')
    captured = snapshot['as_of'].replace(tzinfo=timezone.utc)
    expires = captured + timedelta(milliseconds=min(spec.risk_policy.account_snapshot_max_age_ms, 5000))
    require(captured <= now.replace(tzinfo=timezone.utc) < expires, 'ACCOUNT_SNAPSHOT_STALE',
            'A current broker balance is required before an opening can be sent.')
    observed = strict_json_loads(snapshot['payload'])
    native_orders = set(observed.get('observation', {}).get('open_order_refs', ()))
    opts = (await session.execute("""SELECT g.group_id,g.status,g.request,g.frozen_spec,g.payload_hash,
            g.updated_at,l.broker_order_session_key,l.broker_order_id
        FROM option_order_group g LEFT JOIN option_broker_order_link l
            ON l.group_id=g.group_id AND l.account_key=g.account_key AND l.leg_id IS NULL
        WHERE g.account_key=:key AND g.action='OPEN' AND (
            g.status NOT IN ('FILLED','CANCELED','REJECTED','EXPIRED') OR EXISTS (
                SELECT 1 FROM option_owned_lot f WHERE f.group_id=g.group_id
                    AND f.account_key=g.account_key AND f.updated_at>=:captured))
        AND NOT EXISTS (SELECT 1 FROM account_exposure_claims c WHERE c.account_key=g.account_key
            AND c.owner_domain='OPTIONS' AND c.bound_order_group_id=g.group_id
            AND c.status IN ('COMMITTED','REFLECTED'))
        LIMIT 40001""", dict(key=key, captured=snapshot['as_of']))).mappings().all()
    require(len(opts) <= 40000, 'ACCOUNT_RISK_USAGE_UNAVAILABLE', 'Option funding evidence exceeds its bound.')
    reserved = {}
    reflected = set()
    for item in opts:
        identity = item['group_id']
        reserved[identity] = item
        if (item['status'] not in TERMINAL_STATUSES | {'PENDING', 'SENDING', 'SUBMISSION_UNKNOWN'}
                and item['updated_at'] < snapshot['as_of']
                and item['broker_order_id'] is not None
                and native_order_reference(target, item['broker_order_session_key'], item['broker_order_id']) in native_orders):
            reflected.add(identity)
    claims = (await session.execute("""SELECT held_cash,held_bp_cash FROM account_exposure_claims
        WHERE account_key=:key AND owner_domain='OPTIONS'
            AND (status='COMMITTED' OR (status='HELD' AND expires_at>UTC_TIMESTAMP(6))) FOR UPDATE""",
        dict(key=key))).mappings().all()
    limit = (await session.execute("""SELECT bp_limit_cash FROM account_exposure_limits
        WHERE account_key=:key FOR UPDATE""", dict(key=key))).mappings().first()
    require(limit is not None, 'ACCOUNT_RISK_NOT_CONFIGURED', 'Account risk limits must be configured.')
    with localcontext() as context:
        context.prec = 160
        cash = sum((item['held_cash'] for item in claims), Decimal(0))
        bp = sum((item['held_bp_cash'] for item in claims), Decimal(0))
        if not queued:
            request_cash, request_bp = opening_funds(spec, group)
            cash += request_cash
            bp += request_bp
        for identity, item in reserved.items():
            if identity in reflected:
                continue
            opening_cash, opening_bp = opening_funds(*retained_opening(item, target))
            cash += opening_cash
            bp += opening_bp
        require(cash <= snapshot['cash_available'], 'ACCOUNT_CASH_EXCEEDED',
                'Current broker cash cannot cover outstanding option openings.')
        require(bp <= min(snapshot['option_buying_power'], limit['bp_limit_cash']), 'ACCOUNT_BP_EXCEEDED',
                'Current option buying power cannot cover outstanding openings.')
    return expires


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
