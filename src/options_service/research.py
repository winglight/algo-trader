"""User consent, authoritative round samples and recoverable research delivery."""

import asyncio
from dataclasses import asdict
from uuid import uuid4

from ati_shared_sdk.common.options.canonical import decimal_string, digest, exact_sum, decimal_value as D, utc_string, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from .retained_preparation import round_preparation_session
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.ledger import project_cashflows
from ati_shared_sdk.common.options.economics import split_inventory
from ati_shared_sdk.common.options.models import CommandAccepted, IngestExecutionSample, OptionSelection
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from ati_shared_sdk.common.options.research_exchange import ResearchConsent, ResearchConsentAck, ResearchBatch, sample_projection

from .repository import checked, row, wire
from .runtime_diagnostics import record_runtime_error


class LocalResearchService:
    def __init__(self, service, transport, audience, subject):
        self.service, self.repository, self.transport = service, service.repository, transport
        self.audience, self.subject = audience, subject
        self.scope = digest([transport.base_url, asdict(audience), subject])

    def owner(self, subject):
        if subject != self.subject:
            raise OptionDomainError("RESEARCH_OWNER_REQUIRED", "Research consent belongs to the paired Local user.", status=403)

    async def head(self, session, *, lock=False):
        return await row(session, "SELECT * FROM option_local_research_consent WHERE scope_hash=:scope" + (" FOR UPDATE" if lock else ""), {"scope": self.scope})

    async def get(self, subject):
        self.owner(subject)
        async with self.repository.sessions() as session:
            current = await self.head(session)
            count = await row(session, """SELECT COUNT(*) AS n FROM option_local_research_outbox
                WHERE scope_hash=:scope AND state IN ('PENDING','SENDING')""", {"scope": self.scope})
            return dict(resource_version=current["resource_version"] if current else 0,
                consent=checked(current["payload"], current["payload_hash"]) if current and current["payload"] else None,
                delivery_ack=checked(current["ack"], current["ack_hash"]) if current and current["ack"] else None,
                last_error=current["last_error"] if current else None, pending_count=count["n"],
                retention_policy="RETAIN_ACKNOWLEDGED_FACTS",
                pairing=dict(instance_id=self.audience.instance_id, environment=self.audience.environment, connection_status="NOT_PROBED"),
                as_of=utc_string(await self.repository.now(session)))

    async def update(self, request, subject, command_id):
        self.owner(subject)
        body, operation = request.model_dump(mode="json"), digest([self.scope, command_id])
        async with self.repository.sessions() as session:
            await session.execute("""INSERT INTO option_local_research_consent (scope_hash,subject)
                VALUES (:scope,:subject) ON DUPLICATE KEY UPDATE scope_hash=scope_hash""", dict(scope=self.scope, subject=subject))
            current = await self.head(session, lock=True)
            previous = await row(session, "SELECT * FROM option_local_research_consent_version WHERE operation_id=:id", {"id": operation})
            if previous:
                require(previous["request_hash"] == digest(body), "IDEMPOTENCY_CONFLICT", "Consent command already has another payload.")
                return checked(previous["receipt"], previous["receipt_hash"])
            self.repository.version(current, request.expected_version)
            consent = ResearchConsent(instance_id=self.audience.instance_id, environment=self.audience.environment,
                revision=current["resource_version"] + 1, enabled=request.enabled, scopes=request.scopes,
                updated_at=utc_string(await self.repository.now(session)), retention_policy="RETAIN_ACKNOWLEDGED_FACTS")
            value = consent.model_dump(mode="json")
            result = CommandAccepted(command_id="consent_" + operation[:32], status="SUCCEEDED", resource_id=self.scope,
                resource_version=consent.revision, status_url="/options-api/v1/consent", correlation_id=operation).model_dump(mode="json", by_alias=True)
            await session.execute("""INSERT INTO option_local_research_consent_version
                (operation_id,scope_hash,revision,request_hash,payload,payload_hash,receipt,receipt_hash)
                VALUES (:id,:scope,:revision,:request,:payload,:hash,:receipt,:receipt_hash)""",
                dict(id=operation, scope=self.scope, revision=consent.revision, request=digest(body), payload=wire(value), hash=digest(value),
                    receipt=wire(result), receipt_hash=digest(result)))
            await session.execute("""UPDATE option_local_research_consent SET resource_version=:revision,payload=:payload,
                payload_hash=:hash,ack=NULL,ack_hash=NULL,last_error=NULL,next_attempt_at=UTC_TIMESTAMP(6) WHERE scope_hash=:scope""",
                dict(scope=self.scope, revision=consent.revision, payload=wire(value), hash=digest(value)))
            # A changed grant stops further retries. An already in-flight
            # request may still record its exact committed peer ACK.
            await session.execute("""UPDATE option_local_research_outbox SET state='SUPPRESSED',last_error='CONSENT_CHANGED'
                WHERE scope_hash=:scope AND consent_revision<:revision AND state IN ('PENDING','SENDING')""", dict(scope=self.scope, revision=consent.revision))
            await self.repository.events.append(session, subject=subject, aggregate_type="ResearchConsent", aggregate_id=self.scope,
                aggregate_version=consent.revision, target=None, event_type="research.consent", command_id=command_id,
                payload=dict(revision=consent.revision, enabled=consent.enabled, scopes=consent.scopes))
            return result

    async def run_once(self, *, drain=False):
        token = str(uuid4())
        async with self.repository.sessions() as session:
            claimed = await session.execute("""UPDATE option_local_research_consent
                SET lease_token=:token,lease_until=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 60 SECOND)
                WHERE scope_hash=:scope AND payload IS NOT NULL AND """ + ('TRUE' if drain else 'next_attempt_at<=UTC_TIMESTAMP(6)') +
                ' AND (lease_until IS NULL OR lease_until<=UTC_TIMESTAMP(6))', dict(scope=self.scope, token=token))
            if claimed.rowcount != 1:
                current = await self.head(session)
                if current and current['payload'] and current['lease_until']:
                    from datetime import timezone
                    return current['lease_until'].replace(tzinfo=timezone.utc)
                return
        error = None
        try:
            if drain:
                await self.exchange(drain=True, lease_token=token)
            else:
                async with asyncio.timeout(25):
                    await self.exchange()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = getattr(exc, "code", "RESEARCH_DELIVERY_UNAVAILABLE")
            await record_runtime_error(self.repository, exc, 'research_exchange', subject=self.subject)
        finally:
            async with self.repository.sessions() as session:
                await session.execute("""UPDATE option_local_research_consent SET lease_token=NULL,lease_until=NULL,
                    last_error=:error,next_attempt_at=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 30 SECOND)
                    WHERE scope_hash=:scope AND lease_token=:token""", dict(scope=self.scope, token=token, error=error))

    async def keepalive(self, token):
        if token is None:
            return
        async with self.repository.sessions() as session:
            result = await session.execute("""UPDATE option_local_research_consent
                SET lease_until=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 60 SECOND)
                WHERE scope_hash=:scope AND lease_token=:token AND lease_until>UTC_TIMESTAMP(6)""", dict(scope=self.scope, token=token))
            require(result.rowcount == 1, 'RESEARCH_LEASE_LOST', 'Research projection ownership changed.')

    async def exchange(self, *, drain=False, lease_token=None):
        async with self.repository.sessions() as session:
            current = await self.head(session)
        consent = ResearchConsent.model_validate(checked(current["payload"], current["payload_hash"]))
        if current["ack"] is None:
            ack = await self.transport.research_consent(consent)
            payload = ack.model_dump(mode="json")
            async with self.repository.sessions() as session:
                await session.execute("""UPDATE option_local_research_consent_version SET ack=:ack,ack_hash=:hash
                    WHERE scope_hash=:scope AND revision=:revision""", dict(scope=self.scope, revision=consent.revision, ack=wire(payload), hash=digest(payload)))
                await session.execute("""UPDATE option_local_research_consent SET ack=:ack,ack_hash=:hash
                    WHERE scope_hash=:scope AND resource_version=:revision""", dict(scope=self.scope, revision=consent.revision, ack=wire(payload), hash=digest(payload)))
        else:
            ack = ResearchConsentAck.model_validate(checked(current["ack"], current["ack_hash"]))
        require(ack.status in {"ACCEPTED", "DUPLICATE"}, "RESEARCH_CONSENT_CONFLICT", "Cloud retained another consent payload.")
        if not consent.enabled:
            return
        if not drain:
            await self.collect(consent)
            await self.deliver(consent)
            return
        async with self.repository.sessions() as session:
            as_of = (await self.repository.now(session)).replace(tzinfo=None)
        # Each saved identity is visited once, including failures. These are
        # finite keyset pages, never repeated reads waiting for a state change.
        after = ''
        while True:
            await self.keepalive(lease_token)
            identity = await self.collect(consent, after=after, force=True, as_of=as_of)
            if identity is None:
                break
            after = identity
        after = ''
        while True:
            await self.keepalive(lease_token)
            identity = await self.deliver(consent, after=after, force=True)
            if identity is None:
                break
            after = identity

    async def collect(self, consent, *, after='', force=False, as_of=None):
        async with self.repository.sessions() as session:
            head = await self.head(session)
            if head is None or head['resource_version'] != consent.revision:
                return
            candidate = await row(session, """SELECT r.round_id FROM option_local_round r
                JOIN option_local_basket b ON b.basket_id=r.basket_id
                JOIN option_local_origin o ON o.basket_id=b.basket_id
                LEFT JOIN option_local_research_round p ON p.scope_hash=:scope AND p.round_id=r.round_id
                WHERE b.subject=:subject AND JSON_TYPE(JSON_EXTRACT(r.payload,'$.preparation'))='OBJECT'
                  AND r.round_id>:after AND (:as_of IS NULL OR r.created_at<=:as_of)
                  AND """ + ('TRUE' if force else '(p.round_id IS NULL OR p.next_attempt_at<=UTC_TIMESTAMP(6))') +
                ' ORDER BY ' + ('r.round_id' if force else 'COALESCE(p.next_attempt_at,r.created_at),r.round_id') + ' LIMIT 1',
                dict(scope=self.scope, subject=self.subject, after=after, as_of=as_of))
            if candidate is None:
                return
            identity = candidate["round_id"]
            await session.execute("""INSERT INTO option_local_research_round (scope_hash,round_id)
                VALUES (:scope,:round) ON DUPLICATE KEY UPDATE round_id=round_id""", dict(scope=self.scope, round=identity))
            await session.execute("""UPDATE option_local_research_round SET next_attempt_at=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 30 SECOND)
                WHERE scope_hash=:scope AND round_id=:round""", dict(scope=self.scope, round=identity))
        try:
            event, fingerprint = await self.produce(identity, consent)
            if event is None:
                return identity
            async with self.repository.sessions() as session:
                head = await self.head(session, lock=True)
                if head["resource_version"] != consent.revision:
                    return
                previous = await row(session, "SELECT * FROM option_local_research_round WHERE scope_hash=:scope AND round_id=:round FOR UPDATE",
                    dict(scope=self.scope, round=identity))
                if previous["evidence_hash"] == fingerprint:
                    return identity
                event["sample"]["revision"] = previous["revision"] + 1
                event["sample"]["content_hash"] = content_hash("OptionExecutionSampleV2" if event["sample"]["schema"] == "option.execution-sample/v2" else "OptionExecutionSample", event["sample"])
                event["details"]["sample_ref"] = {key: event["sample"][key] for key in ("instance_id", "source_event_id", "revision", "content_hash")}
                typed = IngestExecutionSample.model_validate(event)
                data = dict(events=[typed.model_dump(mode="json", by_alias=True)], consent_ref=dict(revision=consent.revision, content_hash=digest(consent.model_dump(mode="json"))))
                batch = ResearchBatch.model_validate(dict(batch_id=digest([self.scope, identity, typed.sample.revision]), digest=digest(data), **data))
                payload = batch.model_dump(mode="json", by_alias=True)
                await session.execute("""INSERT INTO option_local_research_outbox
                    (batch_id,scope_hash,round_id,revision,consent_revision,payload,payload_hash)
                    VALUES (:id,:scope,:round,:revision,:consent,:payload,:hash)""", dict(id=batch.batch_id, scope=self.scope, round=identity,
                        revision=typed.sample.revision, consent=consent.revision, payload=wire(payload), hash=digest(payload)))
                await session.execute("""UPDATE option_local_research_round SET revision=:revision,evidence_hash=:hash,last_error=NULL
                    WHERE scope_hash=:scope AND round_id=:round""", dict(scope=self.scope, round=identity, revision=typed.sample.revision, hash=fingerprint))
                await self.repository.events.append(session, subject=self.subject, aggregate_type="ExecutionResearch", aggregate_id=identity,
                    aggregate_version=typed.sample.revision, target=None, event_type="research.queued", command_id=None,
                    payload=dict(batch_id=batch.batch_id, round_id=identity, revision=typed.sample.revision))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await record_runtime_error(self.repository, exc, 'research_evidence', subject=self.subject, round_id=identity)
            async with self.repository.sessions() as session:
                await session.execute("""UPDATE option_local_research_round SET last_error=:error
                    WHERE scope_hash=:scope AND round_id=:round""", dict(scope=self.scope, round=identity, error=getattr(exc, "code", "RESEARCH_EVIDENCE_UNAVAILABLE")))
        return identity

    async def produce(self, identity, consent):
        current = await self.repository.round(identity, self.subject)
        entry = OptionEntryRequest.model_validate(current["entry_request"])
        require(entry.context.environment == self.audience.environment, "EXCHANGE_AUDIENCE_MISMATCH", "Research environment differs from pairing.")
        prepared = round_preparation_session(current, entry)
        basket = await self.repository.read(current["basket_id"], self.subject)
        origin = basket["origin"]
        selection = OptionSelection.model_validate(origin["selection"])
        query = ProtectionOrdersQuery(context=entry.context, protection_session_id=prepared.protection_session_id,
            basket_id=current["basket_id"], round_id=identity, plan_hash=content_hash("OptionExecutionSpec", entry.spec.model_dump(mode="json")))
        evidence = await self.service.orders.research_snapshot(query)
        if not evidence.fills:
            return None, None
        actions = {item.order_group.order_group_id: item.order_group.action for item in evidence.protection.groups}
        fees = evidence.fee_revisions if "FEES" in consent.scopes else []
        lifecycle = bool(evidence.lifecycle_effects or evidence.delivery_exits or evidence.delivery_lots)
        lifecycle_facts = {}
        if lifecycle:
            from .research_lifecycle import research_lifecycle
            projection, lifecycle_facts = research_lifecycle(evidence, scope=self.scope,
                include_fees='FEES' in consent.scopes, actions=actions)
        else:
            projection = project_cashflows(evidence.fills, fees, group_actions=actions)
        flat = not any(projection.quantities.values())
        if lifecycle:
            flat &= projection.delivery_flat and projection.quantities_agree and evidence.protection.ownership.complete
            flat &= not any(lot.reserved_close_contracts for lot in evidence.protection.lots)
            flat &= all(item.order_group.status in {'FILLED','CANCELED','REJECTED','EXPIRED'} for item in evidence.protection.groups)
        inventory = split_inventory(selection.legs, {leg.leg_id: projection.quantities.get(leg.contract.contract_id, 0) for leg in selection.legs})
        aligned = not inventory.residual and (not lifecycle or projection.delivery_flat)
        status = "CLOSED" if flat and current["state"] == "CLOSED" else ("OPEN" if aligned else "RESIDUAL_EXPOSURE")
        opening = [fill.effective_at for fill in evidence.fills if not fill.is_bust and actions[fill.order_group_id] == "OPEN"]
        require(bool(opening), "RESEARCH_OPENING_REQUIRED", "Actual research requires an opening execution.")
        sample = dict(schema="option.execution-sample/v2" if lifecycle else "option.execution-sample/v1", instance_id=self.audience.instance_id, environment=self.audience.environment,
            source_event_id="sample_" + digest([self.scope, identity]), revision=1, selection_id=selection.selection_id, round_id=identity,
            plan_hash=query.plan_hash, status=status, opened_at=min(opening, key=utc_datetime), closed_at=(projection.closing_at if lifecycle else max((fill.effective_at for fill in evidence.fills), key=utc_datetime)) if status == "CLOSED" else None,
            entry_cashflow=decimal_string(projection.entry_cashflow), exit_cashflow=decimal_string(projection.exit_cashflow),
            fees_cash=decimal_string(projection.known_fees_cash if lifecycle else exact_sum(D(fee.fee_cash) for fee in fees)),
            net_pnl=decimal_string(projection.net_cashflow) if status == "CLOSED" and projection.net_cashflow is not None else None,
            fees_status="FINAL" if projection.fees_final else "PROVISIONAL", consent_revision=consent.revision, content_hash="0" * 64)
        interventions = []
        if "EXECUTION_QUALITY" in consent.scopes:
            async with self.repository.sessions() as session:
                rows = (await session.execute("SELECT control_id,payload,payload_hash,created_at FROM option_local_control WHERE round_id=:round ORDER BY control_id", {"round": identity})).mappings().all()
            kinds = {"CLOSE": "MANUAL_CLOSE", "TIGHTEN": "STOP_TIGHTEN", "EMERGENCY": "RECOVERY"}
            for item in rows:
                value = checked(item["payload"], item["payload_hash"])
                if value["kind"] in kinds and value["phase"] == "SUCCEEDED":
                    from datetime import timezone
                    interventions.append(dict(event_id=item["control_id"], kind=kinds[value["kind"]],
                        effective_at=utc_string(item["created_at"].replace(tzinfo=timezone.utc)), reason=value["request"]["reason"]))
        if lifecycle:
            sample.update(closed_ny_date=projection.closing_ny_date if status == 'CLOSED' else None,
                option_exit_cashflow=decimal_string(projection.option_exit_cashflow), lifecycle_cashflow=decimal_string(projection.lifecycle_cashflow),
                delivery_exit_cashflow=decimal_string(projection.delivery_exit_cashflow), stock_fill_count=projection.stock_fill_count,
                closed_stock_shares=projection.closed_stock_shares)
        sample["content_hash"] = content_hash('OptionExecutionSampleV2' if lifecycle else 'OptionExecutionSample', sample)
        details = dict(sample_ref={key: sample[key] for key in ("instance_id", "source_event_id", "revision", "content_hash")},
            actual_fills=[fill.model_dump(mode="json") for fill in evidence.fills], fee_revisions=[fee.model_dump(mode="json") for fee in fees], interventions=interventions, **lifecycle_facts)
        event = dict(sample=sample, details=details)
        sample_projection(IngestExecutionSample.model_validate(event), selection)
        return event, digest(event)

    async def deliver(self, consent, *, after='', force=False):
        async with self.repository.sessions() as session:
            head = await self.head(session, lock=True)
            if head["resource_version"] != consent.revision:
                return
            item = await row(session, """SELECT * FROM option_local_research_outbox
                WHERE scope_hash=:scope AND consent_revision=:revision AND state IN ('PENDING','SENDING')
                  AND batch_id>:after AND """ + ('TRUE' if force else 'next_attempt_at<=UTC_TIMESTAMP(6)') +
                ' ORDER BY ' + ('batch_id' if force else 'created_at,batch_id') + ' LIMIT 1 FOR UPDATE',
                dict(scope=self.scope, revision=consent.revision, after=after))
            if item is None:
                return
            await session.execute("UPDATE option_local_research_outbox SET state='SENDING' WHERE batch_id=:id", {"id": item["batch_id"]})
        try:
            batch = ResearchBatch.model_validate(checked(item["payload"], item["payload_hash"]))
            ack = (await self.transport.deliver_research(batch)).check(batch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await record_runtime_error(self.repository, exc, 'research_delivery', subject=self.subject, round_id=item['round_id'])
            async with self.repository.sessions() as session:
                head = await self.head(session, lock=True)
                await session.execute("""UPDATE option_local_research_outbox SET state=:state,last_error=:error,
                    next_attempt_at=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 30 SECOND) WHERE batch_id=:id""",
                    dict(id=item["batch_id"], state="PENDING" if head["resource_version"] == consent.revision else "SUPPRESSED",
                        error=getattr(exc, "code", "RESEARCH_DELIVERY_UNAVAILABLE")))
            return item['batch_id']
        states = {result.status for result in ack.results}
        state = "CONFLICT" if "CONFLICT" in states else ("QUARANTINED" if "QUARANTINED" in states else "ACKED")
        payload = ack.model_dump(mode="json", by_alias=True)
        async with self.repository.sessions() as session:
            await session.execute("UPDATE option_local_research_outbox SET state=:state,ack=:ack,ack_hash=:hash,last_error=NULL WHERE batch_id=:id",
                dict(id=item["batch_id"], state=state, ack=wire(payload), hash=digest(payload)))
            await self.repository.events.append(session, subject=self.subject, aggregate_type="ExecutionResearch", aggregate_id=item["round_id"],
                aggregate_version=item["revision"], target=None, event_type="research.delivery", command_id=None,
                payload=dict(batch_id=item["batch_id"], state=state, revision=item["revision"]))
        return item['batch_id']
