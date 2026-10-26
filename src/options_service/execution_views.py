"""Owner-scoped, paged views of current Orders facts; no trading mutation."""

import base64
import csv
import io
from datetime import date
from typing import Literal

from pydantic import Field

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from .retained_preparation import round_preparation_session
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from .queries import ListOptions, validate_filters
from .repository import row, wire
from .list_exports import csv_cell


class ExecutionQuery(ListOptions):
    kind: Literal['groups', 'fills', 'lots'] = 'groups'
    limit: int = Field(default=50, ge=1, le=100)


async def round_orders_evidence(service, round_id, subject):
    current = await service.repository.round(round_id, subject)
    entry = OptionEntryRequest.model_validate(current["entry_request"])
    evidence = None
    if current.get("preparation"):
        prepared_session = round_preparation_session(current, entry)
        query = ProtectionOrdersQuery(context=entry.context,
            protection_session_id=prepared_session.protection_session_id,
            basket_id=current["basket_id"], round_id=round_id,
            plan_hash=content_hash("OptionExecutionSpec", entry.spec.model_dump(mode="json")))
        if current["state"] != "CLOSED":
            await service.guard.guard(entry.context)
        evidence = await service.orders.research_snapshot(query)
        if current["state"] != "CLOSED":
            await service.guard.guard(entry.context)
        require(evidence.protection.query == query, "EXECUTION_SCOPE_CHANGED", "Orders returned another round.")
    return current, entry, evidence


async def execution_page(service, round_id, subject, query, *, export=False):
    validate_filters(query)
    kind, cursor, limit = query.kind, query.cursor, query.limit
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit', 'kind'}, exclude_none=True)
    current, entry, evidence = await round_orders_evidence(service, round_id, subject)
    async with service.repository.sessions() as session:
        plan = await row(session, 'SELECT plan_id FROM option_local_plan WHERE basket_id=:basket AND version=:version',
            dict(basket=current['basket_id'], version=entry.spec.plan_version))
        as_of = utc_string(await service.repository.now(session))
    metadata = dict(round_id=round_id, basket_id=current['basket_id'], execution_target=entry.context.model_dump(mode='json'),
        close_reason=(current.get('protection') or {}).get('close_reason'),
        fee_basis='ALPACA_PAPER_ZERO_FEES' if entry.context.broker=='ALPACA' and entry.context.environment=='PAPER' else 'BROKER_FEES',
        round_state=current['state'], trade_date=current['grant']['trade_date'],
        plan_id=plan['plan_id'] if plan else None, plan_version=entry.spec.plan_version,
        underlying=entry.spec.legs[0].contract.underlying, template_pins=[pin.model_dump(mode='json') for pin in entry.spec.template_pins])
    values = {**metadata, **metadata['execution_target']}
    matches = all(values.get(name) == filters[name] for name in ('broker', 'environment', 'account_id', 'basket_id', 'plan_id', 'plan_version', 'underlying') if name in filters)
    if query.template_id:
        matches = matches and (not metadata['template_pins'] and query.template_id == 'CUSTOM' and query.template_version is None or
            any(pin['template_id'] == query.template_id and (query.template_version is None or pin['version'] == query.template_version) for pin in metadata['template_pins']))
    scope = digest([subject, round_id, kind, filters])
    items, offset, reconciliation = [], 0, None
    if evidence is not None:
        protection = evidence.protection
        as_of = protection.ownership.as_of
        reconciliation = dict(complete=protection.ownership.complete, as_of=protection.ownership.as_of,
            quality_reasons=protection.ownership.quality_reasons,
            financial_sequence=protection.financial_sequence, raw_sequence=protection.raw_sequence)
        if kind == "groups":
            quantities = {}
            for fill in evidence.fills:
                if not fill.is_bust:
                    key = (fill.order_group_id, fill.leg_id)
                    quantities[key] = quantities.get(key, 0) + fill.contracts
            for observed in protection.groups:
                group = observed.order_group
                legs = []
                for leg in group.legs:
                    filled = quantities.get((group.order_group_id, leg.leg_id), 0)
                    legs.append(dict(leg.model_dump(mode='json'), planned_contracts=group.groups*leg.ratio_qty,
                        filled_contracts=filled, remaining_contracts=group.groups*leg.ratio_qty-filled))
                items.append(dict(group_id=group.order_group_id, intent_id=group.intent_id, command_id=group.command_id,
                    action=group.action, status=group.status, groups=group.groups, signed_limit=group.signed_limit,
                    resource_version=observed.resource_version, progress_reasons=observed.progress_reasons,
                    active_close=observed.active_close, dispatch_attempted=observed.dispatch_attempted,
                    reprice_pending=observed.reprice_request is not None, legs=legs))
                if getattr(observed, 'rejection_reason', None):
                    items[-1]['rejection_reason'] = observed.rejection_reason
            items.sort(key=lambda item: item["group_id"])
        elif kind == "fills":
            fees = {fee.fill_id: fee for fee in evidence.fee_revisions}
            for fill in evidence.fills:
                fee = fees.get(fill.fill_id)
                items.append({**fill.model_dump(mode="json"), "fee_cash": fee.fee_cash if fee else None,
                    "fee_status": fee.status if fee else None, "fee_revision": fee.revision if fee else None})
            items.sort(key=lambda item: (item["effective_at"], item["fill_id"]))
        else:
            items = sorted((lot.model_dump(mode="json") for lot in protection.lots), key=lambda item: item["lot_id"])
        # Observation time changes on every read. Only changed facts invalidate
        # pagination; a new timestamp alone cannot make page two unreachable.
        checkpoint = digest(dict(items=items, financial_sequence=protection.financial_sequence,
            raw_sequence=protection.raw_sequence, complete=protection.ownership.complete,
            quality_reasons=protection.ownership.quality_reasons))
    else:
        checkpoint = digest([round_id, current["resource_version"], "NOT_PREPARED"])
    def selected(item):
        item_date = utc_datetime(item['effective_at']).date() if kind == 'fills' else date.fromisoformat(metadata['trade_date'])
        status = item['status'] if kind == 'groups' else ('BUST' if item['is_bust'] else 'FILLED') if kind == 'fills' else ('OPEN' if item['signed_remaining_contracts'] else 'CLOSED')
        return matches and (query.status is None or query.status == status) and (query.from_date is None or item_date >= query.from_date) and (query.to_date is None or item_date <= query.to_date)
    items = [item for item in items if selected(item)]
    if cursor:
        try:
            value = strict_json_loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            require(isinstance(value, dict) and set(value) == {"scope", "checkpoint", "offset"}
                and value["scope"] == scope and type(value["offset"]) is int and value["offset"] > 0,
                "EXECUTION_CURSOR_INVALID", "Cursor belongs to another view.")
            if value["checkpoint"] != checkpoint:
                raise OptionDomainError("EXECUTION_PAGE_CHANGED", "Orders facts changed; refresh the first page.", status=409)
            offset = value["offset"]
            require(offset < len(items), "EXECUTION_CURSOR_INVALID", "Cursor exceeds the current view.")
        except (ValueError, TypeError, KeyError):
            require(False, "EXECUTION_CURSOR_INVALID", "Invalid execution cursor.")
    next_cursor = None
    if export:
        require(cursor is None, 'EXPORT_CURSOR_UNSUPPORTED', 'Export uses the complete filter, without a page cursor.')
        require(len(items) <= 10000, 'EXPORT_TOO_LARGE', 'Narrow the export to at most 10000 records.')
        limit = len(items)
    if offset + limit < len(items):
        next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, checkpoint=checkpoint, offset=offset + limit))).decode()
    return dict(**metadata, as_of=as_of, kind=kind, items=items[offset:offset + limit], next_cursor=next_cursor,
        checkpoint=checkpoint, reconciliation=reconciliation,
        source_state="ORDERS" if reconciliation is not None else "NOT_PREPARED")


async def execution_export(service, round_id, subject, query):
    require(query.cursor is None, 'EXPORT_CURSOR_UNSUPPORTED', 'Export uses the complete filter, without a page cursor.')
    page = await execution_page(service, round_id, subject, query, export=True)
    fields = {
        'groups':['group_id','intent_id','command_id','action','status','groups','signed_limit','legs','resource_version',
            'progress_reasons','active_close','dispatch_attempted','reprice_pending'],
        'fills':['fill_id','broker_execution_id','revision','order_group_id','leg_id','contract_id','side','contracts',
            'price','multiplier','effective_at','source','is_bust','fee_cash','fee_status','fee_revision'],
        'lots':['lot_id','leg_id','contract_id','signed_remaining_contracts','reserved_close_contracts'],
    }[query.kind]
    common = ['report_as_of','report_filters','checkpoint','financial_sequence','raw_sequence','source_state',
        'round_id','basket_id','broker','environment','account_id','round_state','trade_date','underlying','plan_id','plan_version','template_pins']
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=common+fields)
    writer.writeheader()
    values = {**page, **page['execution_target'], **(page['reconciliation'] or {}), 'report_as_of':page['as_of'],
        'report_filters':wire(query.model_dump(mode='json', exclude={'cursor','limit'}, exclude_none=True))}
    for item in page['items']:
        cells = {**values, **item}
        writer.writerow({name:csv_cell(cells.get(name)) for name in common+fields})
    return output.getvalue(), {'Content-Disposition':f'attachment; filename="options-execution-{query.kind}.csv"',
        'Cache-Control':'no-store', 'X-Options-As-Of':page['as_of'], 'X-Options-Row-Count':str(len(page['items'])),
        'X-Options-Checkpoint':page['checkpoint']}


async def execution_identity(service, round_id, subject, group_id):
    from ati_shared_sdk.common.options.order_identity import OrderIdentityQuery
    current = await service.repository.round(round_id, subject)
    entry = OptionEntryRequest.model_validate(current['entry_request'])
    require(current.get('preparation') is not None, 'ORDER_GROUP_NOT_FOUND', 'This round has no prepared order group.')
    prepared = round_preparation_session(current, entry)
    query=OrderIdentityQuery(context=entry.context,protection_session_id=prepared.protection_session_id,
        basket_id=current['basket_id'],round_id=round_id,
        plan_hash=content_hash('OptionExecutionSpec',entry.spec.model_dump(mode='json')),order_group_id=group_id)
    identity=await service.orders.order_identity(query)
    require(identity.query == query and all(link.leg_id is None or any(leg.leg_id == link.leg_id for leg in entry.spec.legs)
        for link in identity.links),'ORDER_IDENTITY_SCOPE_CHANGED','Orders returned another original group or leg.')
    return dict(round_id=round_id,basket_id=current['basket_id'],group_id=group_id,client_order_ref=identity.client_order_ref,
        links=[link.model_dump(mode='json') for link in identity.links],as_of=identity.as_of,checkpoint=identity.checkpoint)
