"""Owned lots derived transactionally from exact fills and allocated lifecycle facts."""

import asyncio
from decimal import Decimal
import logging
from time import perf_counter
from ati_shared_sdk.common.change_workers import notify_committed

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.ownership import project_owned_lots

from .options_store import row
from .options_progress import project_progress
from .options_retained_authority import retained_batches, retained_fill, retained_ownership_terms


def payload(value):
    return strict_json_loads(value) if isinstance(value, (str, bytes)) else value


async def rows(session, sql, params):
    return [dict(value) for value in (await session.execute(sql, params)).mappings().all()]


async def group_event(session, state, kind, value):
    await session.execute("""INSERT INTO option_order_outbox
        (event_id,account_key,group_id,resource_version,event_kind,payload,created_at)
        VALUES (:id,:key,:group,:version,:kind,:payload,UTC_TIMESTAMP(6))""",
        {"id": digest([state["group_id"], state["resource_version"], kind]), "key": state["account_key"],
         "group": state["group_id"], "version": state["resource_version"], "kind": kind,
         "payload": canonical_bytes(value).decode()})
    notify_committed(session, 'orders.options.state', state['account_key'])
    # Outputs such as DISPATCH_UNRESOLVED must not wake their own dispatcher.
    # New commands and independently changed facts have separate input topics.
    if kind in {'CLAIM_RESERVATION', 'CONFIRMED_OPEN_ACCEPTED', 'CONFIRMED_REPRICE_ACCEPTED',
                'VERIFY_CLOSE_PERMIT', 'CANCEL_REQUESTED'}:
        notify_committed(session, 'orders.options.dispatch', state['account_key'])
    if kind in {'OWNERSHIP_UPDATED', 'PROGRESS_UPDATED', 'ALLOCATION_RECONCILED', 'OPEN_REPRICE_SUPERSEDED',
                'CLOSE_RECONCILED', 'TERMINAL_RECONCILED', 'LIFECYCLE_ALLOCATED', 'DELIVERY_STOCK_EXIT_SETTLED'}:
        notify_committed(session, 'orders.options.facts', state['account_key'])
        if state.get('round_id'):
            notify_committed(session, 'orders.options.round', state['round_id'])


def _group_terms(states):
    return {state['group_id']: retained_ownership_terms(state['request']) for state in states}


def _financial_fills(facts, groups):
    fills, by_fill = [], {}
    for fact in facts:
        fill = retained_fill(fact['payload'], fact['payload_hash'])
        require(fact["quantity_decimal"] == Decimal(0 if fill.is_bust else fill.contracts) and
                fact["price_decimal"] == Decimal(fill.price) and fact["price_multiplier_decimal"] == Decimal(fill.multiplier),
                "FILL_AUTHORITY_CONFLICT", "Current financial row differs from its exact revision.")
        if fill.order_group_id in groups:
            require((fact["linked_group"], fact["linked_leg"]) == (fill.order_group_id, fill.leg_id),
                    "FILL_IDENTITY_CONFLICT", "Financial order is not the journal's immutable leg.")
        fills.append(fill)
        by_fill[fill.fill_id] = fact
    return fills, by_fill


async def ownership_projection(session, target, *, exclude_lifecycle_activity=None, updating_lots=False, states=None,
                               research_round=None):
    """Read the financial authority under the caller's stable account lock or read view."""
    started = perf_counter()
    key = account_key(target)
    account = await row(session, "SELECT * FROM option_order_account WHERE account_key=:key", {"key": key})
    if states is None:
        # Lot updates use the original command, group identity and outbox version.
        columns = "group_id,account_key,round_id,request,resource_version" if updating_lots else "*"
        states = await rows(session, f"SELECT {columns} FROM option_order_group WHERE account_key=:key", {"key": key})
    # Cold schema validation of the retained journal can occupy a CPU core.
    # Validate short batches so connection and health checks get scheduled.
    terms = {}
    for batch in retained_batches(states):
        terms.update(await asyncio.to_thread(_group_terms, batch))
    groups = {identity: group for identity, (group, _) in terms.items()}
    commands_done = perf_counter()
    scope = {'key': key}
    group_condition = ''
    scoped_limit = ''
    if research_round is not None:
        scope.update(round=research_round.round_id, basket=research_round.basket_id,
                     session=research_round.protection_session_id, plan=research_round.plan_hash)
        group_condition = ' AND g.round_id=:round AND g.basket_id=:basket AND g.session_id=:session AND g.plan_hash=:plan'
        scoped_limit = ' LIMIT 10001'
    facts = await rows(session, """SELECT e.payload,e.payload_hash,e.fill_id,e.order_fill_id,f.order_id,f.adapter_execution_id,
        f.quantity_decimal,f.price_decimal,f.price_multiplier_decimal,l.group_id AS linked_group,l.leg_id AS linked_leg
        FROM option_execution_identity e JOIN order_fills f ON f.id=e.order_fill_id
        LEFT JOIN option_order_leg l ON l.order_id=f.order_id
        """ + ('JOIN option_order_group g ON g.group_id=l.group_id AND g.account_key=e.account_key' if research_round else '') + """
        WHERE e.account_key=:key AND NOT EXISTS
        (SELECT 1 FROM option_execution_identity newer WHERE newer.order_fill_id=e.order_fill_id AND newer.revision>e.revision)"""
        + group_condition + scoped_limit, scope)
    require(research_round is None or len(facts) <= 10000,
            'RESEARCH_EVIDENCE_LIMIT', 'Execution history exceeds the requested round budget.')
    fills, by_fill = [], {}
    for batch in retained_batches(facts):
        verified, linked = await asyncio.to_thread(_financial_fills, batch, groups)
        fills.extend(verified)
        by_fill.update(linked)
    fills_done = perf_counter()
    allocation_rows = await rows(session, """SELECT a.* FROM option_close_allocation a
        JOIN option_order_group g ON g.group_id=a.group_id WHERE g.account_key=:key"""
        + group_condition + scoped_limit, scope)
    require(research_round is None or len(allocation_rows) <= 10000,
            'RESEARCH_EVIDENCE_LIMIT', 'Close allocations exceed the requested round budget.')
    from .options_allocation_reconciliation import verify_consumption
    allocations, released, released_consumed, receipts = {}, set(), {}, {}
    expected_allocations = {(identity, value.lot_id): value for identity, (_, requested) in terms.items() for value in requested}
    require({(value["group_id"], value["lot_id"]) for value in allocation_rows} == set(expected_allocations),
            "ALLOCATION_AUTHORITY_CONFLICT", "Stored close allocations differ from the immutable command.")
    for allocation in allocation_rows:
        expected = expected_allocations[(allocation["group_id"], allocation["lot_id"])]
        require((allocation["leg_id"], allocation["contracts"]) == (expected.leg_id, Decimal(expected.contracts)),
                "ALLOCATION_AUTHORITY_CONFLICT", "Stored close quantity differs from the immutable command.")
        allocations.setdefault(allocation["group_id"], []).append(expected)
        if allocation["released"]:
            released.add(allocation["group_id"])
            baseline = await verify_consumption(session, allocation, target=target, receipts=receipts)
            if baseline is not None:
                released_consumed[(allocation["group_id"], allocation["lot_id"])] = int(baseline)
    allocations_done = perf_counter()
    projection = await asyncio.to_thread(project_owned_lots, target, groups, fills, allocations=allocations,
        released_groups=frozenset(released), released_consumed=released_consumed)
    from .options_lifecycle_allocation import apply_lifecycle_projection
    await apply_lifecycle_projection(session, target, projection, exclude_activity=exclude_lifecycle_activity,
                                     research_round=research_round)
    from .options_external_close import apply_external_close_projection
    await apply_external_close_projection(session, target, projection, research_round=research_round)
    if perf_counter()-started > .3:
        from .options_retained_authority import _validated
        cache = _validated.cache_info()
        logging.getLogger(__name__).warning(
            "Option ownership projection timing groups=%s fills=%s allocations=%s commands_ms=%s fills_ms=%s allocations_ms=%s lifecycle_ms=%s cache_size=%s cache_hits=%s cache_misses=%s",
            len(states), len(fills), len(allocation_rows), int((commands_done-started)*1000),
            int((fills_done-commands_done)*1000), int((allocations_done-fills_done)*1000),
            int((perf_counter()-allocations_done)*1000), cache.currsize, cache.hits, cache.misses)
    return account, states, groups, projection, by_fill, allocation_rows


def lot_values(lot):
    return dict(open_contracts=lot.open_contracts, signed_open_contracts=lot.direction * lot.open_contracts,
        closed_contracts=lot.closed_contracts, reserved_close_contracts=lot.reserved_contracts,
        signed_remaining_contracts=lot.signed_remaining)


def check_lot_identity(previous, key, lot, fact):
    require((previous["account_key"], previous["group_id"], previous["leg_id"], previous["order_fill_id"], previous["fill_id"],
        previous["basket_id"], previous["round_id"], previous["contract_id"], previous["direction"], previous["source_ref"]) ==
        (key, lot.order_group_id, lot.leg_id, fact["order_fill_id"], lot.fill_id, lot.basket_id, lot.round_id,
         lot.contract_id, lot.direction, fact["adapter_execution_id"]), "OWNERSHIP_AUTHORITY_CONFLICT", "Owned-lot attribution differs from its execution authority.")


async def project_ownership(session, target):
    """Caller holds the account lock; projection and financial effect commit together.

    Preserve genuine corrections even when they exceed the previous reservation.
    """
    key = account_key(target)
    account, states, groups, projection, by_fill, allocation_rows = await ownership_projection(
        session, target, updating_lots=True)
    dirty = set()
    all_legs = await rows(session, """SELECT l.* FROM option_order_leg l
        JOIN option_order_group g ON g.group_id=l.group_id WHERE g.account_key=:key""", {'key':key})
    legs_by_group = {}
    for leg in all_legs:
        legs_by_group.setdefault(leg['group_id'], []).append(leg)
    for state in states:
        legs = legs_by_group.get(state['group_id'], [])
        expected_legs = {leg.leg_id: leg for leg in groups[state["group_id"]].legs}
        require({leg["leg_id"] for leg in legs} == set(expected_legs), "GROUP_LEG_AUTHORITY_CONFLICT", "Journal legs differ from the immutable command.")
        for leg in legs:
            expected_leg = expected_legs[leg["leg_id"]]
            require((leg["contract_id"], leg["side"], leg["ratio_qty"], leg["target_contracts"]) ==
                    (expected_leg.contract_id, expected_leg.side, expected_leg.ratio_qty,
                     groups[state["group_id"]].groups * expected_leg.ratio_qty),
                    "GROUP_LEG_AUTHORITY_CONFLICT", "Journal target quantities or economic identity changed.")
            actual = projection.leg_fills.get((leg["group_id"], leg["leg_id"]), 0)
            if leg["filled_contracts"] != actual:
                await session.execute("UPDATE option_order_leg SET filled_contracts=:quantity WHERE group_id=:group AND leg_id=:leg",
                    {"quantity": Decimal(actual), "group": leg["group_id"], "leg": leg["leg_id"]})
                dirty.add(leg["group_id"])
    previous_lots = {item['lot_id']: item for item in await rows(session,
        'SELECT * FROM option_owned_lot WHERE account_key=:key', {'key': key})}
    for lot in projection.lots.values():
        fact = by_fill[lot.fill_id]
        previous = previous_lots.get(lot.lot_id)
        values = lot_values(lot)
        if previous is None:
            await session.execute("""INSERT INTO option_owned_lot
                (lot_id,account_key,group_id,leg_id,order_fill_id,fill_id,basket_id,round_id,contract_id,direction,
                 open_contracts,signed_open_contracts,closed_contracts,reserved_close_contracts,signed_remaining_contracts,source_ref,updated_at)
                VALUES (:id,:key,:group,:leg,:financial,:fill,:basket,:round,:contract,:direction,
                 :open_contracts,:signed_open_contracts,:closed_contracts,:reserved_close_contracts,:signed_remaining_contracts,:source,UTC_TIMESTAMP(6))""",
                {"id": lot.lot_id, "key": key, "group": lot.order_group_id, "leg": lot.leg_id, "financial": fact["order_fill_id"],
                 "fill": lot.fill_id, "basket": lot.basket_id, "round": lot.round_id, "contract": lot.contract_id,
                 "direction": lot.direction, "source": fact["adapter_execution_id"], **{k: Decimal(v) for k, v in values.items()}})
            dirty.add(lot.order_group_id)
        else:
            check_lot_identity(previous, key, lot, fact)
        if previous is not None and any(previous[name] != value for name, value in values.items()):
            await session.execute("""UPDATE option_owned_lot SET open_contracts=:open_contracts,signed_open_contracts=:signed_open_contracts,
                closed_contracts=:closed_contracts,reserved_close_contracts=:reserved_close_contracts,
                signed_remaining_contracts=:signed_remaining_contracts,row_version=row_version+1,updated_at=UTC_TIMESTAMP(6) WHERE lot_id=:id""",
                {"id": lot.lot_id, **{k: Decimal(v) for k, v in values.items()}})
            dirty.add(lot.order_group_id)
    for allocation in allocation_rows:
        consumed = projection.consumed.get((allocation["group_id"], allocation["lot_id"]), 0)
        if allocation['consumed_contracts'] != Decimal(consumed):
            await session.execute("UPDATE option_close_allocation SET consumed_contracts=:quantity WHERE group_id=:group AND lot_id=:lot",
                {"quantity": Decimal(consumed), "group": allocation["group_id"], "lot": allocation["lot_id"]})
    for state in states:
        if state["group_id"] in dirty:
            require(state["resource_version"] < 2**53 - 1, "SEQUENCE_EXHAUSTED", "Group event version exhausted.")
            state["resource_version"] += 1
            await session.execute("UPDATE option_order_group SET resource_version=:version,updated_at=UTC_TIMESTAMP(6) WHERE group_id=:id",
                {"version": state["resource_version"], "id": state["group_id"]})
            await group_event(session, state, "OWNERSHIP_UPDATED", {"financial_sequence": account["account_sequence"],
                "group_id": state["group_id"], "quality_reasons": sorted(projection.reasons),
                "leg_fills": {leg.leg_id: str(projection.leg_fills.get((state["group_id"], leg.leg_id), 0)) for leg in groups[state["group_id"]].legs}})
    await session.execute("UPDATE option_order_account SET ownership_sequence=:sequence,ownership_reasons=:reasons WHERE account_key=:key",
        {"key": key, "sequence": account["account_sequence"], "reasons": canonical_bytes(sorted(projection.reasons)).decode()})
    await project_progress(session, target)
    from .options_recovery import discover
    await discover(session, target, account, groups, projection)
    return projection
