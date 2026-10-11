"""Owner-scoped operational observations and bounded audit summaries."""
import base64
from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from .queries import ListOptions, LocalQueries, template_filter, validate_filters
from .repository import checked, row


class AuditQuery(ListOptions):
    limit: int = Field(default=50, ge=1, le=100)
    event_type: str | None = Field(default=None, min_length=1, max_length=128)
    aggregate_id: Identifier | None = None


async def audit_page(repository, subject, query, *, include_trace=False):
    validate_filters(query)
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit'})
    scope = digest([subject, 'audit', filters])
    conditions, params = ["e.subject=:subject"], dict(subject=subject, limit=query.limit + 1)
    for name in ("event_type", "aggregate_id"):
        value = getattr(query, name)
        if value is not None:
            conditions.append(f"JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.{name}'))=:{name}")
            params[name] = value
    for name in ('broker', 'environment', 'account_id'):
        if filters[name] is not None:
            conditions.append(f"JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.execution_target.{name}'))=:{name}")
            params[name] = filters[name]
    for name, operator in (('from_date', '>='), ('to_date', '<=')):
        if filters[name] is not None:
            # Audit dates are UTC event dates, independent of a round's trade date.
            conditions.append(f"LEFT(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.event_time')),10){operator}:{name}")
            params[name] = filters[name]
    event_type = "JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.aggregate_type'))"
    event_id = "JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.aggregate_id'))"
    join = f"""LEFT JOIN option_local_grant g ON {event_type}='EntryGrant' AND g.grant_id={event_id}
        LEFT JOIN option_local_control c ON {event_type}='LocalControl' AND c.control_id={event_id}
        LEFT JOIN option_local_round r ON r.round_id=CASE
            WHEN {event_type} IN ('ExecutionRound','ExecutionResearch') THEN {event_id}
            WHEN {event_type}='LocalControl' THEN c.round_id ELSE NULL END
        LEFT JOIN option_local_basket b ON b.subject=e.subject AND b.basket_id=COALESCE(r.basket_id,g.basket_id,c.basket_id,
            CASE WHEN {event_type}='LocalBasket' THEN {event_id} ELSE NULL END)
        LEFT JOIN option_local_plan p ON p.basket_id=b.basket_id AND
            ((r.round_id IS NOT NULL AND p.version=JSON_EXTRACT(r.payload,'$.entry_request.spec.plan_version'))
             OR (r.round_id IS NULL AND p.plan_id=COALESCE(g.plan_id,JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.payload.receipt.plan_id')))))
        LEFT JOIN option_local_origin o ON o.basket_id=b.basket_id"""
    frozen = "COALESCE(JSON_EXTRACT(r.payload,'$.entry_request.spec'),JSON_EXTRACT(p.payload,'$.spec'))"
    underlying = f"COALESCE(JSON_UNQUOTE(JSON_EXTRACT({frozen},'$.legs[0].contract.underlying')),JSON_UNQUOTE(JSON_EXTRACT(o.payload,'$.selection.underlying')))"
    for name, column in (('basket_id','b.basket_id'), ('plan_id','p.plan_id'), ('plan_version','p.version'),
            ('underlying',underlying), ('status',"COALESCE(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.payload.state')),JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.payload.receipt.status')))")):
        if filters[name] is not None:
            conditions.append(column+'=:'+name)
            params[name] = filters[name]
    template_filter(query, f"JSON_EXTRACT({frozen},'$.template_pins')", conditions, params)
    if query.cursor:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b"-_", validate=True))
            require(isinstance(cursor, dict) and set(cursor) == {"scope", "sequence"} and cursor["scope"] == scope
                and type(cursor["sequence"]) is int and 0 < cursor["sequence"] <= 2**53 - 1,
                "QUERY_CURSOR_INVALID", "Cursor belongs to another audit query.")
            params["before"] = cursor["sequence"]
        except (ValueError, TypeError, KeyError):
            require(False, "QUERY_CURSOR_INVALID", "Invalid audit cursor.")
        conditions.append("e.sequence<:before")
    async with repository.sessions() as session:
        if query.basket_id is not None:
            await repository.basket(session, query.basket_id, subject)
        records = (await session.execute(f"SELECT e.sequence,e.payload,e.payload_hash,b.basket_id,p.plan_id,p.version AS plan_version,{underlying} AS underlying FROM option_local_event e {join} WHERE "
            + " AND ".join(conditions) + " ORDER BY e.sequence DESC LIMIT :limit", params)).mappings().all()
        now = utc_string(await repository.now(session))
        head = await row(session, 'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject', params)
    items = []
    for record in records[:query.limit]:
        event = checked(record["payload"], record["payload_hash"])
        require(event["payload_hash"] == digest(event["payload"]), "LOCAL_EVENT_CHANGED", "Audit event payload changed.")
        items.append({"sequence": record["sequence"], **{key: event[key] for key in (
            "event_id", "event_type", "event_time", "aggregate_type", "aggregate_id", "aggregate_version", "execution_target")}})
        items[-1].update({key:record[key] for key in ('basket_id','plan_id','plan_version','underlying')})
        if include_trace:
            items[-1].update(causation_command_id=event.get('causation_command_id'), payload_hash=event['payload_hash'])
    next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, sequence=records[query.limit - 1]["sequence"]))).decode() if len(records) > query.limit else None
    return dict(items=items, next_cursor=next_cursor, as_of=now, projection_revision=head['sequence'] if head else 0)


async def audit_detail(repository, subject, sequence):
    async with repository.sessions() as session:
        saved = await row(session, "SELECT * FROM option_local_event WHERE subject=:subject AND sequence=:sequence",
            dict(subject=subject, sequence=sequence))
    if saved is None:
        raise OptionDomainError("AUDIT_EVENT_NOT_FOUND", "Audit event was not found.", status=404)
    event = checked(saved["payload"], saved["payload_hash"])
    require(event["payload_hash"] == digest(event["payload"]), "LOCAL_EVENT_CHANGED", "Audit event payload changed.")
    return dict(sequence=sequence, event=event)


async def health_view(service, subject, query, workers):
    repository = service.repository
    async with repository.sessions() as session:
        states = (await session.execute("""SELECT r.state,COUNT(*) AS n FROM option_local_round r
            JOIN option_local_basket b ON b.basket_id=r.basket_id WHERE b.subject=:subject GROUP BY r.state""", {"subject": subject})).mappings().all()
        controls = await row(session, """SELECT COUNT(*) AS pending,MIN(c.created_at) AS oldest
            FROM option_local_control c JOIN option_local_basket b ON b.basket_id=c.basket_id
            WHERE b.subject=:subject AND c.phase NOT IN ('SUCCEEDED','FAILED')""", {"subject": subject})
        research = (await session.execute("""SELECT o.state,COUNT(*) AS n,MIN(o.created_at) AS oldest
            FROM option_local_research_outbox o JOIN option_local_research_consent c ON c.scope_hash=o.scope_hash
            WHERE c.subject=:subject GROUP BY o.state""", {"subject": subject})).mappings().all()
        now = utc_string(await repository.now(session))
    rounds = await LocalQueries(repository).list(subject, query, rounds=True)
    consent = None
    if service.research is not None and service.research.subject == subject:
        consent = await service.research.get(subject)
    dependencies = [dict(name=name, status="CONFIGURED" if configured else "UNCONFIGURED", connection_status="NOT_PROBED") for name, configured in (
        ("Risk / Guardian", service.protection is not None), ("Orders", service.orders is not None),
        ("Market", service.proposals is not None), ("Runner", service.guard is not None), ("Studio 交换", service.delivery is not None))]
    from datetime import timezone
    def time(value):
        return utc_string(value.replace(tzinfo=timezone.utc)) if value else None
    return dict(as_of=now, database_status="READABLE", new_entry_enabled=service.new_entry_enabled,
        workers={key: dict(value) for key, value in workers.items()},
        round_states={item["state"]: item["n"] for item in states},
        controls=dict(pending_count=controls["pending"], oldest_pending_at=time(controls["oldest"])),
        research_outbox=[dict(state=item["state"], count=item["n"], oldest_at=time(item["oldest"])) for item in research],
        research_consent=consent, dependencies=dependencies, rounds=rounds,
        summary_scope="ALL_OWNED_ROUNDS_AND_CURRENT_PROCESS",
        round_filters=query.model_dump(mode="json", exclude={"cursor", "limit"}, exclude_none=True),
        observation_basis="LOCAL_RETAINED_FACTS_AND_CURRENT_PROCESS")
