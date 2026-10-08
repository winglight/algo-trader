"""Owner-scoped operational observations and bounded audit summaries."""
import base64
from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from .queries import LocalQueries
from .repository import checked, row


class AuditQuery(EvidenceModel):
    cursor: str | None = Field(default=None, max_length=2048)
    limit: int = Field(default=50, ge=1, le=100)
    event_type: str | None = Field(default=None, min_length=1, max_length=128)
    aggregate_id: Identifier | None = None
    basket_id: Identifier | None = None


async def audit_page(repository, subject, query, *, include_trace=False):
    scope = digest([subject, query.event_type, query.aggregate_id, query.basket_id])
    conditions, params = ["subject=:subject"], dict(subject=subject, limit=query.limit + 1)
    for name in ("event_type", "aggregate_id"):
        value = getattr(query, name)
        if value is not None:
            conditions.append(f"JSON_UNQUOTE(JSON_EXTRACT(payload,'$.{name}'))=:{name}")
            params[name] = value
    if query.cursor:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b"-_", validate=True))
            require(isinstance(cursor, dict) and set(cursor) == {"scope", "sequence"} and cursor["scope"] == scope
                and type(cursor["sequence"]) is int and 0 < cursor["sequence"] <= 2**53 - 1,
                "QUERY_CURSOR_INVALID", "Cursor belongs to another audit query.")
            params["before"] = cursor["sequence"]
        except (ValueError, TypeError, KeyError):
            require(False, "QUERY_CURSOR_INVALID", "Invalid audit cursor.")
        conditions.append("sequence<:before")
    async with repository.sessions() as session:
        if query.basket_id is not None:
            await repository.basket(session, query.basket_id, subject)
            params["basket"] = query.basket_id
            # The existing feed includes basket commands and independently
            # versioned rounds, grants and controls. Keep their exact identity.
            conditions.append("""(
                (JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_type'))='LocalBasket'
                    AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id'))=:basket)
                OR (JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_type')) IN ('ExecutionRound','ExecutionResearch')
                    AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id')) IN
                        (SELECT round_id FROM option_local_round WHERE basket_id=:basket))
                OR (JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_type'))='EntryGrant'
                    AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id')) IN
                        (SELECT grant_id FROM option_local_grant WHERE basket_id=:basket))
                OR (JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_type'))='LocalControl'
                    AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id')) IN
                        (SELECT control_id FROM option_local_control WHERE basket_id=:basket)))""")
        records = (await session.execute("SELECT sequence,payload,payload_hash FROM option_local_event WHERE "
            + " AND ".join(conditions) + " ORDER BY sequence DESC LIMIT :limit", params)).mappings().all()
        now = utc_string(await repository.now(session))
    items = []
    for record in records[:query.limit]:
        event = checked(record["payload"], record["payload_hash"])
        require(event["payload_hash"] == digest(event["payload"]), "LOCAL_EVENT_CHANGED", "Audit event payload changed.")
        items.append({"sequence": record["sequence"], **{key: event[key] for key in (
            "event_id", "event_type", "event_time", "aggregate_type", "aggregate_id", "aggregate_version", "execution_target")}})
        if include_trace:
            items[-1].update(causation_command_id=event.get('causation_command_id'), payload_hash=event['payload_hash'])
    next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope, sequence=records[query.limit - 1]["sequence"]))).decode() if len(records) > query.limit else None
    return dict(items=items, next_cursor=next_cursor, as_of=now)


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
    return dict(as_of=now, database_status="READABLE", workers={key: dict(value) for key, value in workers.items()},
        round_states={item["state"]: item["n"] for item in states},
        controls=dict(pending_count=controls["pending"], oldest_pending_at=time(controls["oldest"])),
        research_outbox=[dict(state=item["state"], count=item["n"], oldest_at=time(item["oldest"])) for item in research],
        research_consent=consent, dependencies=dependencies, rounds=rounds,
        observation_basis="LOCAL_RETAINED_FACTS_AND_CURRENT_PROCESS")
