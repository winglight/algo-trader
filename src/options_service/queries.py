"""Owner-scoped workbench summaries; financial authority stays in its services."""

import base64
from datetime import date, datetime, timezone
from typing import Literal

from pydantic import Field

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import require

from .repository import checked, row, wire


class ListOptions(EvidenceModel):
    cursor: str | None = Field(default=None, max_length=2048)
    limit: int = Field(default=50, ge=1, le=200)
    broker: Identifier | None = None
    environment: Literal["PAPER", "LIVE"] | None = None
    account_id: Identifier | None = None
    basket_id: Identifier | None = None
    plan_id: Identifier | None = None
    plan_version: int | None = Field(default=None, ge=1)
    template_id: Identifier | None = None
    template_version: int | None = Field(default=None, ge=1)
    underlying: Literal["SPY", "QQQ"] | None = None
    status: str | None = Field(default=None, min_length=1, max_length=24)
    from_date: date | None = None
    to_date: date | None = None


class InboxOptions(ListOptions):
    limit: int = Field(default=10, ge=1, le=200)
    include_archived: bool = False


def validate_filters(query):
    require(query.from_date is None or query.to_date is None or query.from_date <= query.to_date,
            "QUERY_DATE_RANGE_INVALID", "The start date must not follow the end date.")
    require(query.template_version is None or query.template_id is not None,
            "QUERY_TEMPLATE_REQUIRED", "Template version requires a template ID.")


def template_filter(query, expression, conditions, params):
    if query.template_id is None:
        return
    pin = dict(template_id=query.template_id)
    if query.template_version is not None:
        pin['version'] = query.template_version
    clause = f"JSON_CONTAINS({expression},:template_pin)=1"
    if query.template_id == 'CUSTOM' and query.template_version is None:
        clause = f"({clause} OR JSON_LENGTH({expression})=0)"
    conditions.append(clause)
    params['template_pin'] = wire(pin)


class LocalQueries:
    def __init__(self, repository):
        self.repository = repository

    async def list(self, subject, query, *, rounds=False):
        filters = query.model_dump(mode="json", exclude={"cursor", "limit"})
        validate_filters(query)
        scope = digest([subject, "rounds" if rounds else "baskets", filters])
        alias, identity = ("r", "round_id") if rounds else ("b", "basket_id")
        conditions, params = ["b.subject=:subject"], {"subject": subject, "limit": query.limit + 1}
        if not rounds and query.status != 'ARCHIVED':
            conditions.append("b.status<>'ARCHIVED'")
        target = "JSON_EXTRACT(r.payload,'$.entry_request.context')" if rounds else "COALESCE(JSON_EXTRACT(d.payload,'$.spec.execution_target'),JSON_EXTRACT(p.payload,'$.spec.execution_target'))"
        for name in ("broker", "environment", "account_id"):
            if filters[name] is not None:
                conditions.append(f"JSON_UNQUOTE(JSON_EXTRACT({target},'$.{name}'))=:{name}")
                params[name] = filters[name]
        for name, column in (("basket_id", "b.basket_id"), ("plan_id", "p.plan_id"),
                ("plan_version", "p.version"), ("status", "r.state" if rounds else "b.status")):
            if filters[name] is not None:
                conditions.append(column + "=:" + name)
                params[name] = filters[name]
        underlying = "JSON_UNQUOTE(JSON_EXTRACT(p.payload,'$.spec.legs[0].contract.underlying'))"
        if not rounds:
            underlying = "COALESCE(" + underlying + ",JSON_UNQUOTE(JSON_EXTRACT(d.payload,'$.spec.legs[0].contract.underlying')),JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.selection.underlying')))"
        if query.underlying:
            conditions.append(underlying + "=:underlying")
            params["underlying"] = query.underlying
        pins = "JSON_EXTRACT(p.payload,'$.spec.template_pins')"
        if not rounds:
            pins = f"COALESCE({pins},JSON_EXTRACT(d.payload,'$.spec.template_pins'),JSON_EXTRACT(o.payload,'$.selection.template_pins'))"
        template_filter(query, pins, conditions, params)
        date_column = "r.trade_date" if rounds else "DATE(b.created_at)"
        for name, comparison in (("from_date", ">="), ("to_date", "<=")):
            if filters[name] is not None:
                conditions.append(f"{date_column}{comparison}:{name}")
                params[name] = filters[name]
        count_conditions = list(conditions)
        if query.cursor:
            try:
                value = strict_json_loads(base64.b64decode(query.cursor, altchars=b"-_", validate=True))
                require(isinstance(value, dict) and set(value) == {"scope", "created_at", "id"}
                        and value["scope"] == scope and isinstance(value["id"], str) and 0 < len(value["id"]) <= 128,
                        "QUERY_CURSOR_INVALID", "Cursor belongs to another query.")
                created = datetime.fromisoformat(value["created_at"])
                require(created.tzinfo is None, "QUERY_CURSOR_INVALID", "Cursor time must be a database UTC value.")
            except (ValueError, TypeError, KeyError):
                require(False, "QUERY_CURSOR_INVALID", "Invalid workbench cursor.")
            conditions.append(f"({alias}.created_at{'>' if rounds else '<'}:after_time OR ({alias}.created_at=:after_time AND {alias}.{identity}{'>' if rounds else '<'}:after_id))")
            params.update(after_time=created, after_id=value["id"])
        columns = "b.basket_id,b.status,b.resource_version,b.created_at,p.plan_id,p.version AS plan_version,COALESCE(d.payload,p.payload) AS target_payload,COALESCE(d.payload_hash,p.payload_hash) AS target_hash"
        if rounds:
            columns = "r.round_id,r.basket_id,r.trade_date,r.round_no,r.state,r.resource_version,r.entry_counted,r.created_at,r.payload,r.payload_hash,p.plan_id,p.version AS plan_version"
        if not rounds:
            columns += ",JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.selection.structure')) AS structure,COALESCE(JSON_EXTRACT(p.payload,'$.spec.legs'),JSON_EXTRACT(d.payload,'$.spec.legs'),JSON_EXTRACT(o.payload,'$.selection.legs')) AS legs,COALESCE(JSON_EXTRACT(p.payload,'$.spec.groups'),JSON_EXTRACT(d.payload,'$.spec.groups')) AS groups,COALESCE(JSON_UNQUOTE(JSON_EXTRACT(p.payload,'$.spec.order_policy.entry_signed_limit')),JSON_UNQUOTE(JSON_EXTRACT(d.payload,'$.spec.order_policy.entry_signed_limit'))) AS entry_signed_limit,JSON_EXTRACT(p.reference_snapshot,'$.legs') AS leg_references"
        join = " JOIN option_local_round r ON r.basket_id=b.basket_id" if rounds else ""
        # A round remains bound to its frozen plan even after a newer plan is confirmed.
        plan_join = "p.basket_id=b.basket_id AND p.version=JSON_EXTRACT(r.payload,'$.entry_request.spec.plan_version')" if rounds else "p.plan_id=b.current_plan_id"
        if not rounds:
            join += " LEFT JOIN option_local_draft d ON d.basket_id=b.basket_id LEFT JOIN option_local_origin o ON o.basket_id=b.basket_id"
        async with self.repository.sessions() as session:
            records = (await session.execute(f"SELECT {columns},{underlying} AS underlying,{pins} AS template_pins FROM option_local_basket b{join} LEFT JOIN option_local_plan p ON {plan_join} WHERE "
                + " AND ".join(conditions) + f" ORDER BY {alias}.created_at{'' if rounds else ' DESC'},{alias}.{identity}{'' if rounds else ' DESC'} LIMIT :limit", params)).mappings().all()
            counts = None
            if not rounds:
                counts = await row(session, "SELECT COUNT(*) AS total,SUM(b.status='DRAFT') AS draft,SUM(b.status='READY') AS ready,SUM(b.status='RUNNING') AS running FROM option_local_basket b" + join + " LEFT JOIN option_local_plan p ON " + plan_join + " WHERE " + " AND ".join(count_conditions), params)
            head = await row(session, "SELECT sequence FROM option_local_event_cursor WHERE subject=:subject", params)
            as_of = utc_string(await self.repository.now(session))
            if not rounds:
                from .basket_summaries import load_basket_summaries
                basket_summaries = await load_basket_summaries(session, subject, [record['basket_id'] for record in records[:query.limit]])
        items = []
        for record in records[:query.limit]:
            item = {name: record[name] for name in ("basket_id", "resource_version", "plan_id", "plan_version", "underlying")}
            retained = checked(record['payload'],record['payload_hash']) if rounds else (checked(record['target_payload'],record['target_hash']) if record['target_payload'] is not None else None)
            execution_target = retained['entry_request']['context'] if rounds else (retained['spec']['execution_target'] if retained else None)
            item.update(execution_target=execution_target,
                template_pins=strict_json_loads(record["template_pins"]) if record["template_pins"] is not None else [],
                created_at=utc_string(record["created_at"].replace(tzinfo=timezone.utc)))
            if rounds:
                from .events import round_summary
                item.update(round_summary(retained),
                    trade_date=record["trade_date"].isoformat(), round_no=record["round_no"], entry_counted=bool(record["entry_counted"]))
            else:
                item["status"] = record["status"]
                refs = strict_json_loads(record['leg_references']) if record['leg_references'] is not None else []
                legs = strict_json_loads(record['legs']) if record['legs'] is not None else []
                item.update(structure=record['structure'], groups=record['groups'], entry_signed_limit=record['entry_signed_limit'],
                    leg_summary=[dict(ratio=leg['ratio'],strike=leg['contract']['strike'],right=leg['contract']['right'],expiry=leg['contract']['expiry'],
                        reference_price=next((ref['entry_reference_price'] for ref in refs if ref['leg_id']==leg['leg_id']),None)) for leg in legs])
            if not rounds:
                from .basket_summaries import decorate_basket
                decorate_basket(item, retained, basket_summaries.get(item['basket_id'], []), as_of)
            items.append(item)
        next_cursor = None
        if len(records) > query.limit:
            last = records[query.limit - 1]
            next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope,
                created_at=last["created_at"].isoformat(timespec="microseconds"), id=last[identity]))).decode()
        return dict(items=items, next_cursor=next_cursor, as_of=as_of, projection_revision=head["sequence"] if head else 0, **({"counts":{key:int(value or 0) for key,value in counts.items()}} if counts is not None else {}))
