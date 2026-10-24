"""Owner-scoped operational observations and bounded audit summaries."""
from ati_shared_sdk.common.options.canonical import utc_string
from .audit_queries import AuditQuery, audit_page, audit_detail
from .queries import LocalQueries
from .repository import row


__all__ = ['AuditQuery', 'audit_page', 'audit_detail', 'health_view']


async def health_view(service, subject, query, workers, *, include_rounds=True):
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
    rounds = await LocalQueries(repository).list(subject, query, rounds=True) if include_rounds else None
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
