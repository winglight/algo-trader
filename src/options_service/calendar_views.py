"""Local action times and explicitly requested, scoped broker calendar reads."""

import base64
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec

from .queries import ListOptions, template_filter, validate_filters
from .repository import checked, row

EVENTS = {"ENTRY_OPEN": "允许开始入场", "ENTRY_DEADLINE": "停止本轮入场", "EXIT_DUE": "必须退出", "EXPIRY": "合约到期日"}
PATHS = {"ENTRY_OPEN": "entry_policy.valid_from", "ENTRY_DEADLINE": "entry_policy.entry_deadline", "EXIT_DUE": "exit_policy.due_at"}


class CalendarQuery(ListOptions):
    kind: Literal["ACTION", "EXPIRY"] | None = None


async def calendar_page(repository, subject, query):
    filters = query.model_dump(mode="json", exclude={"cursor", "limit"})
    scope = digest([subject, "calendar", filters])
    validate_filters(query)
    conditions, params = ["b.subject=:subject"], dict(subject=subject, limit=query.limit + 1)
    for field in ("broker", "environment", "account_id"):
        if filters[field] is not None:
            # Account filters select actual rounds. Economic plan events have
            # no account identity and remain visible under any execution view.
            target = "JSON_EXTRACT(r.payload,'$.entry_request.context')"
            conditions.append(f"(r.round_id IS NULL OR JSON_UNQUOTE(JSON_EXTRACT({target},'$.{field}'))=:{field})")
            params[field] = filters[field]
    for field in ("basket_id", "status"):
        if filters[field] is not None:
            conditions.append(f"b.{field}=:{field}")
            params[field] = filters[field]
    source = "CASE WHEN r.round_id IS NOT NULL THEN r.payload WHEN p.plan_id IS NOT NULL THEN p.payload ELSE d.payload END"
    spec = "CASE WHEN r.round_id IS NOT NULL THEN JSON_EXTRACT(r.payload,'$.entry_request.spec') WHEN p.plan_id IS NOT NULL THEN JSON_EXTRACT(p.payload,'$.spec') ELSE JSON_EXTRACT(d.payload,'$.spec') END"
    base = f"""SELECT b.basket_id,b.status,b.resource_version,p.plan_id,r.round_id,
        {spec} AS spec_json,{source} AS source_payload,
        CASE WHEN r.round_id IS NOT NULL THEN r.payload_hash WHEN p.plan_id IS NOT NULL THEN p.payload_hash ELSE d.payload_hash END AS source_hash,
        CASE WHEN r.round_id IS NOT NULL THEN 'ROUND' WHEN p.plan_id IS NOT NULL THEN 'CONFIRMED' ELSE 'DRAFT' END AS source_kind,
        o.payload AS origin_payload,o.payload_hash AS origin_hash FROM option_local_basket b
        LEFT JOIN option_local_round r ON r.active_basket_id=b.basket_id
        LEFT JOIN option_local_plan p ON p.basket_id=b.basket_id AND
            ((r.round_id IS NOT NULL AND p.version=JSON_EXTRACT(r.payload,'$.entry_request.spec.plan_version'))
             OR (r.round_id IS NULL AND p.plan_id=b.current_plan_id))
        LEFT JOIN option_local_draft d ON d.basket_id=b.basket_id
        LEFT JOIN option_local_origin o ON o.basket_id=b.basket_id WHERE {' AND '.join(conditions)}"""
    events = [f"SELECT base.*,'{kind}' AS kind,JSON_UNQUOTE(JSON_EXTRACT(spec_json,'$.{path}')) AS event_at FROM base WHERE spec_json IS NOT NULL" for kind, path in PATHS.items()]
    events.append("SELECT base.*,'EXPIRY' AS kind,NULL AS event_at FROM base WHERE spec_json IS NOT NULL OR origin_payload IS NOT NULL")
    projected = """SELECT events.*,
        COALESCE(JSON_UNQUOTE(JSON_EXTRACT(spec_json,'$.legs[0].contract.underlying')),JSON_UNQUOTE(JSON_EXTRACT(origin_payload,'$.selection.underlying'))) AS underlying,
        COALESCE(JSON_UNQUOTE(JSON_EXTRACT(spec_json,'$.legs[0].contract.expiry')),JSON_UNQUOTE(JSON_EXTRACT(origin_payload,'$.selection.legs[0].contract.expiry'))) AS expiry_date,
        JSON_UNQUOTE(JSON_EXTRACT(spec_json,'$.entry_policy.trade_date')) AS trade_date,
        JSON_EXTRACT(spec_json,'$.plan_version') AS plan_version,
        CASE WHEN event_at IS NULL THEN 1 ELSE 0 END AS unknown_rank,
        CAST(REPLACE(REPLACE(event_at,'T',' '),'Z','') AS DATETIME(6)) AS event_time FROM events"""
    conditions = []
    for field in ("underlying", "plan_id", "plan_version"):
        if filters[field] is not None:
            conditions.append(f"{field}=:{field}")
            params[field] = filters[field]
    template_filter(query, "COALESCE(JSON_EXTRACT(spec_json,'$.template_pins'),JSON_EXTRACT(origin_payload,'$.selection.template_pins'))", conditions, params)
    if query.kind:
        conditions.append("kind='EXPIRY'" if query.kind == "EXPIRY" else "kind<>'EXPIRY'")
    for field, operator in (("from_date", ">="), ("to_date", "<=")):
        if filters[field] is not None:
            conditions.append(f"COALESCE(trade_date,expiry_date){operator}:{field}")
            params[field] = filters[field]
    # Date-only expiry rows follow exact instants. Their midnight is only a sort
    # key within the date-only section, never an asserted trading deadline.
    ordering = "SELECT projected.*,COALESCE(event_time,CAST(expiry_date AS DATETIME(6))) AS sort_time FROM projected"
    if query.cursor:
        try:
            value = strict_json_loads(base64.b64decode(query.cursor, altchars=b"-_", validate=True))
            require(isinstance(value, dict) and set(value) == {"scope", "rank", "at", "basket", "kind"}
                and value["scope"] == scope and type(value["rank"]) is int and value["rank"] in {0, 1}
                and isinstance(value["basket"], str) and 0 < len(value["basket"]) <= 128 and value["kind"] in EVENTS,
                "QUERY_CURSOR_INVALID", "Cursor belongs to another calendar query.")
            at = datetime.fromisoformat(value["at"])
            require(at.tzinfo is None, "QUERY_CURSOR_INVALID", "Cursor time must be a UTC database value.")
            params.update(rank=value["rank"], at=at, basket=value["basket"], kind=value["kind"])
        except (ValueError, KeyError, TypeError):
            require(False, "QUERY_CURSOR_INVALID", "Invalid calendar cursor.")
        conditions.append("(unknown_rank>:rank OR (unknown_rank=:rank AND (sort_time>:at OR (sort_time=:at AND (basket_id>:basket OR (basket_id=:basket AND kind>:kind))))))")
    sql = f"WITH base AS ({base}), events AS ({' UNION ALL '.join(events)}), projected AS ({projected}), ordered AS ({ordering}) SELECT * FROM ordered"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY unknown_rank,sort_time,basket_id,kind LIMIT :limit"
    async with repository.sessions() as session:
        records = (await session.execute(sql, params)).mappings().all()
        now = utc_string(await repository.now(session))
        head = await row(session, "SELECT sequence FROM option_local_event_cursor WHERE subject=:subject", params)
    items = []
    for record in records[:query.limit]:
        spec = None
        if record["source_payload"] is not None:
            saved = checked(record["source_payload"], record["source_hash"])
            if record['source_kind']=='ROUND':
                spec=OptionExecutionSpec.model_validate(saved['entry_request']['spec'])
            else:
                from .plan_binding import read_plan_version, plan_spec
                spec=read_plan_version(saved).spec if record['source_kind']=='CONFIRMED' else plan_spec(saved['spec'])
        elif record["origin_payload"] is not None:
            checked(record["origin_payload"], record["origin_hash"])
        items.append(dict(event_id=digest([record["basket_id"], record["kind"]]), basket_id=record["basket_id"],
            round_id=record["round_id"], status=record["status"], resource_version=record["resource_version"],
            execution_target=spec.execution_target.model_dump(mode='json') if isinstance(spec,OptionExecutionSpec) else None, underlying=record["underlying"],
            kind=record["kind"], label=EVENTS[record["kind"]], at=record["event_at"], expiry_date=record["expiry_date"],
            trade_date=record["trade_date"], plan_version=spec.plan_version if spec else None,
            plan_id=record["plan_id"], template_pins=[pin.model_dump(mode='json') for pin in spec.template_pins] if spec else [],
            source=record["source_kind"] if spec else "SELECTION", overnight=spec.exit_policy.overnight if spec else None))
    cursor = None
    if len(records) > query.limit:
        last = records[query.limit - 1]
        cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, rank=last["unknown_rank"],
            at=last["sort_time"].isoformat(timespec="microseconds"), basket=last["basket_id"], kind=last["kind"]))).decode()
    return dict(items=items, next_cursor=cursor, as_of=now, projection_revision=head["sequence"] if head else 0)


async def calendar_details(service, basket_id, subject, trade_date=None):
    basket = await service.repository.read(basket_id, subject)
    async with service.repository.sessions() as session:
        active = await row(session, "SELECT round_id FROM option_local_round WHERE active_basket_id=:id", {"id": basket_id})
    if active:
        current = await service.repository.round(active["round_id"], subject)
        raw, source = current["entry_request"]["spec"], "ROUND"
    else:
        plan = basket["plan"] or basket["draft"]
        require(plan is not None, "CALENDAR_PLAN_REQUIRED", "Save a local plan before reading bound broker sessions.")
        raw, source = plan["spec"], "CONFIRMED" if basket["plan"] else "DRAFT"
    require(service.proposals is not None and service.proposals.market is not None,
        "CALENDAR_UNAVAILABLE", "Local Market calendar is unavailable.")
    if active:
        spec=OptionExecutionSpec.model_validate(raw)
    else:
        from .plan_binding import bind_execution_plan
        spec=await bind_execution_plan(service,raw)
    query = OptionMarketCalendarQuery(context=spec.execution_target, legs=spec.legs, bindings=spec.bindings,
        trade_date=trade_date.isoformat() if trade_date else (min(max(datetime.now(timezone.utc).astimezone(ZoneInfo('America/New_York')).date().isoformat(),spec.entry_policy.schedule.valid_from),spec.entry_policy.schedule.valid_to) if spec.entry_policy.schedule else spec.entry_policy.trade_date))
    await service.guard.guard(query.context)
    evidence = await service.proposals.market.calendar(query)
    await service.guard.guard(query.context)
    require(evidence.query == query, "CALENDAR_SCOPE_CHANGED", "Market returned another calendar scope.")
    return dict(basket_id=basket_id, round_id=active["round_id"] if active else None, source=source,
        execution_target=spec.execution_target.model_dump(mode="json"), plan_version=spec.plan_version,
        policy=dict(entry_deadline=spec.entry_policy.entry_deadline, due_at=spec.exit_policy.due_at, overnight=spec.exit_policy.overnight),
        evidence=evidence.model_dump(mode="json"))
