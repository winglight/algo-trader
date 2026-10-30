"""Explicit daily-first approval and durable basket/day opportunity gate."""

from datetime import date
from copy import deepcopy
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator

from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import decimal_value, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.schedule import entry_window, ny_date, automatic_day_eligible
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import EntryGrant, ExecutionTarget

from .repository import checked, row, wire, require_new_entry


def project_grant(payload):
    """Expose an old grant's verified economic approval without its old pin."""
    from .plan_binding import plan_hash
    result=deepcopy(payload)
    grant=EntryGrant.model_validate(result['grant'])
    evaluation=OptionEntryRequest.model_validate(result['evaluation_request'])
    economic_hash=plan_hash(evaluation.spec)
    if grant.plan_hash!=economic_hash:
        require(grant.plan_hash==content_hash('OptionExecutionSpec',evaluation.spec.model_dump(mode='json')),
            'DAILY_GRANT_CHANGED','Retained approval differs from its original verified plan.')
        result['grant']['plan_hash']=economic_hash
    return result


def entry_trigger(request, evidence, now):
    from ati_shared_sdk.common.options.economics import quote_value
    spec, market = request.spec, evidence.market
    require(evidence.request == request, "DAILY_REVIEW_CHANGED", "Risk evaluated another daily-first plan.")
    quoted = quote_value(spec.legs, market.quotes, now=now, purpose="ENTRY",
        max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
        allowed_sources=frozenset({(request.context.broker, market.feed)}), execution_target=request.context)
    require(quoted.value is not None and not quoted.reasons, "ENTRY_QUOTE_INVALID", "A current executable quote is required.")
    value, limit, trigger = quoted.value, decimal_value(spec.order_policy.entry_signed_limit), spec.entry_policy.trigger
    if trigger == "IMMEDIATE_WHEN_ELIGIBLE":
        return True
    if trigger == "NET_DEBIT_AT_OR_BELOW":
        return value >= 0 and limit >= 0 and value <= limit
    return value <= 0 and limit <= 0 and value.copy_negate() >= limit.copy_negate()


class StopEntries(EvidenceModel):
    # Deprecated input accepted for old clients; a plan stop is account-free.
    execution_target: ExecutionTarget | None = None
    expected_version: int = Field(ge=1)
    trade_date: str
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("trade_date")
    @classmethod
    def day(cls, value):
        require(date.fromisoformat(value).isoformat() == value, "TRADE_DATE_INVALID", "A canonical trading date is required.")
        return value


class DailyGrantRepository:
    def __init__(self, rounds, *, service=None):
        self.rounds, self.sessions = rounds, rounds.sessions
        self.service=service

    @staticmethod
    async def day(session, basket_id, trade_date):
        await session.execute("""INSERT INTO option_local_day (basket_id,trade_date)
            VALUES (:basket,:day) ON DUPLICATE KEY UPDATE basket_id=basket_id""", dict(basket=basket_id, day=trade_date))
        return await row(session, "SELECT * FROM option_local_day WHERE basket_id=:basket AND trade_date=:day FOR UPDATE",
            dict(basket=basket_id, day=trade_date))

    async def approve(self, basket_id, request, subject, command_id, *, new_entry_enabled=True, execution_spec=None):
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            basket = await self.rounds.basket(session, basket_id, subject, lock=True)
            prior = await self.rounds.previous(session, basket_id, subject, command_id, "APPROVE_DAILY", body)
            if prior is not None:
                return prior
            require_new_entry(new_entry_enabled)
            self.rounds.version(basket, request.expected_version)
            require(basket["current_plan_id"] is not None, "PLAN_CONFIRMATION_REQUIRED", "Confirm a plan before approving its daily-first grant.")
            saved = await row(session, "SELECT * FROM option_local_plan WHERE plan_id=:id", {"id": basket["current_plan_id"]})
            from .plan_binding import read_plan_version, plan_hash
            plan = read_plan_version(checked(saved["payload"], saved["payload_hash"]))
            spec, now = plan.spec, await self.rounds.now(session)
            from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
            require_execution_algorithm(spec)
            require(request.plan_hash == plan_hash(spec),
                    "PLAN_REVIEW_CHANGED", "Approval requires the exact confirmed economic plan.")
            require(execution_spec is not None and plan_hash(execution_spec)==plan_hash(spec),
                    'EXECUTION_CONTEXT_REQUIRED','Daily execution needs a freshly resolved round context.')
            from .plan_binding import require_requested_target
            require_requested_target(request.execution_target, execution_spec.execution_target)
            require(spec.entry_policy.mode == "DAILY_FIRST_APPROVED", "DAILY_MODE_REQUIRED", "The confirmed plan must request daily-first mode.")
            start, end = entry_window(spec, request.trade_date)
            require(request.trade_date >= ny_date(now) and now < end, "ENTRY_WINDOW_CLOSED", "Approval must name an unexpired trading day.")
            if spec.entry_policy.schedule:
                require(automatic_day_eligible(spec, request.trade_date, now), 'DAILY_APPROVAL_TOO_LATE',
                        'Automatic first rounds require confirmation before that day opens; otherwise use manual start.')
            gate = await self.day(session, basket_id, request.trade_date)
            require(not gate["auto_claimed"] and not gate["suppressed_by_user"], "DAILY_OPPORTUNITY_FINISHED", "Today's automatic opportunity has been consumed or stopped.")
            require(gate["active_grant_id"] is None, "DAILY_GRANT_EXISTS", "A daily-first grant is already available.")
            previous_round = await row(session, "SELECT round_id FROM option_local_round WHERE basket_id=:basket AND trade_date=:day LIMIT 1",
                dict(basket=basket_id, day=request.trade_date))
            require(previous_round is None, "DAILY_FIRST_ALREADY_STARTED", "Further rounds require a new manual start.")
            require(await row(session, "SELECT round_id FROM option_local_round WHERE active_basket_id=:basket", {"basket": basket_id}) is None,
                    "ROUND_ACTIVE", "Finish the active round before approving another entry.")
            identity = "grant_" + self.rounds.operation_id(basket_id, subject, command_id)
            grant = EntryGrant(grant_id=identity, basket_id=basket_id, plan_hash=request.plan_hash,
                execution_target=execution_spec.execution_target, trade_date=request.trade_date, mode="DAILY_FIRST_APPROVED", max_rounds=1,
                approved_by=subject, approved_at=utc_string(now), expires_at=utc_string(end), status="AVAILABLE")
            from .model_plan import policy_from_plan
            model_policy=policy_from_plan(saved,plan,execution_spec=execution_spec)
            evaluation = OptionEntryRequest(context=execution_spec.execution_target, spec=execution_spec, model_policy=model_policy,command_id="check_" + identity,
                round_id="check_round_" + identity, order_group_id="check_group_" + identity, intent_id="check_intent_" + identity)
            payload = dict(grant=grant.model_dump(mode="json"), plan_id=plan.plan_id, resource_version=1,
                round_id=None, reasons=[], evaluation_request=evaluation.model_dump(mode="json"), last_decision=None)
            await session.execute("""INSERT INTO option_local_grant
                (grant_id,basket_id,trade_date,plan_id,payload,payload_hash)
                VALUES (:id,:basket,:day,:plan,:payload,:hash)""", dict(id=identity, basket=basket_id, day=request.trade_date,
                plan=plan.plan_id, payload=wire(payload), hash=digest(payload)))
            await session.execute("UPDATE option_local_day SET active_grant_id=:id WHERE basket_id=:basket AND trade_date=:day",
                dict(id=identity, basket=basket_id, day=request.trade_date))
            await session.execute("UPDATE option_local_basket SET resource_version=resource_version+1 WHERE basket_id=:id", {"id": basket_id})
            result = {**payload, "basket_resource_version": basket["resource_version"] + 1,
                "status_url": "/options-api/v1/grants/" + identity}
            await self.rounds.receipt(session, basket_id, subject, command_id, "APPROVE_DAILY", body, result)
            return result

    async def get(self, identity, subject=None):
        async with self.sessions() as session:
            saved = await row(session, "SELECT * FROM option_local_grant WHERE grant_id=:id", {"id": identity})
            if saved is None:
                raise OptionDomainError("GRANT_NOT_FOUND", "Grant was not found.", status=404)
            if subject is not None:
                await self.rounds.basket(session, saved["basket_id"], subject)
            return project_grant(checked(saved["payload"], saved["payload_hash"]))

    async def save(self, session, payload):
        saved = await row(session, "SELECT * FROM option_local_grant WHERE grant_id=:id", {"id": payload["grant"]["grant_id"]})
        previous = checked(saved["payload"], saved["payload_hash"])
        payload = {**payload, "resource_version": payload["resource_version"] + 1}
        await session.execute("""UPDATE option_local_grant SET status=:status,resource_version=:version,
            payload=:payload,payload_hash=:hash WHERE grant_id=:id""", dict(id=payload["grant"]["grant_id"],
            status=payload["grant"]["status"], version=payload["resource_version"], payload=wire(payload), hash=digest(payload)))
        if (previous["grant"]["status"], previous["reasons"]) != (payload["grant"]["status"], payload["reasons"]):
            await self.rounds.events.basket(session, payload["grant"]["basket_id"], "grant.state", None,
                {"grant": payload["grant"], "reasons": payload["reasons"], "resource_version": payload["resource_version"]},
                aggregate_type="EntryGrant", aggregate_id=payload["grant"]["grant_id"], version=payload["resource_version"])

    async def revoke_available(self, session, basket_id, reason):
        values = (await session.execute("SELECT * FROM option_local_grant WHERE basket_id=:basket AND status='AVAILABLE' FOR UPDATE",
            {"basket": basket_id})).mappings().all()
        for saved in values:
            payload = checked(saved["payload"], saved["payload_hash"])
            payload["grant"]["status"] = "REVOKED"
            payload["reasons"] = [reason]
            await self.save(session, payload)
            await session.execute("UPDATE option_local_day SET active_grant_id=NULL WHERE active_grant_id=:id", {"id": saved["grant_id"]})
        return [saved["grant_id"] for saved in values]

    async def stop(self, basket_id, request, subject, command_id):
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            basket = await self.rounds.basket(session, basket_id, subject, lock=True)
            prior = await self.rounds.previous(session, basket_id, subject, command_id, "STOP_ENTRIES", body)
            if prior is not None:
                return prior
            self.rounds.version(basket, request.expected_version)
            now = await self.rounds.now(session)
            require(request.trade_date == now.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
                    "TRADE_DATE_CHANGED", "Stop names the current New York trading date.")
            await self.day(session, basket_id, request.trade_date)
            revoked = await self.revoke_available(session, basket_id, "USER_STOPPED")
            await session.execute("UPDATE option_local_day SET suppressed_by_user=1 WHERE basket_id=:basket AND trade_date=:day",
                dict(basket=basket_id, day=request.trade_date))
            await session.execute("UPDATE option_local_basket SET resource_version=resource_version+1 WHERE basket_id=:id", {"id": basket_id})
            result = dict(basket_id=basket_id, trade_date=request.trade_date, revoked_grants=revoked,
                approved_by=subject, stopped_at=utc_string(now), reason=request.reason, resource_version=basket["resource_version"] + 1)
            await self.rounds.receipt(session, basket_id, subject, command_id, "STOP_ENTRIES", body, result)
            return result

    async def record_check(self, identity, decision=None, reason=None):
        async with self.sessions() as session:
            saved = await row(session, "SELECT basket_id FROM option_local_grant WHERE grant_id=:id", {"id": identity})
            await row(session, "SELECT basket_id FROM option_local_basket WHERE basket_id=:id FOR UPDATE", {"id": saved["basket_id"]})
            saved = await row(session, "SELECT * FROM option_local_grant WHERE grant_id=:id FOR UPDATE", {"id": identity})
            payload = checked(saved["payload"], saved["payload_hash"])
            if payload["grant"]["status"] != "AVAILABLE":
                return
            payload["last_decision"] = decision.model_dump(mode="json") if decision else None
            payload["reasons"] = decision.reasons if decision else [reason]
            if reason in {"GRANT_EXPIRED", "PLAN_CHANGED"}:
                payload["grant"]["status"] = "EXPIRED" if reason == "GRANT_EXPIRED" else "REVOKED"
                await session.execute("UPDATE option_local_day SET active_grant_id=NULL WHERE active_grant_id=:id", {"id": identity})
            await self.save(session, payload)

    async def claim(self, session, basket, plan, identity, round_id, decision, now, *, execution_request=None):
        saved = await row(session, "SELECT * FROM option_local_grant WHERE grant_id=:id AND basket_id=:basket FOR UPDATE",
            dict(id=identity, basket=basket["basket_id"]))
        require(saved is not None and saved["status"] == "AVAILABLE", "DAILY_GRANT_UNAVAILABLE", "The exact daily-first approval must still be available.")
        payload = project_grant(checked(saved["payload"], saved["payload_hash"]))
        grant = EntryGrant.model_validate(payload["grant"])
        gate = await self.day(session, basket["basket_id"], grant.trade_date)
        require(not gate["auto_claimed"] and not gate["suppressed_by_user"] and gate["active_grant_id"] == identity,
                "DAILY_OPPORTUNITY_FINISHED", "Today's opportunity has been consumed or stopped.")
        from .plan_binding import plan_hash
        require(payload["plan_id"] == plan.plan_id and grant.plan_hash == plan_hash(plan.spec)
                and now < utc_datetime(grant.expires_at),
                "DAILY_GRANT_CHANGED", "The daily approval is no longer current for this frozen plan.")
        evaluation=execution_request or OptionEntryRequest.model_validate(payload['evaluation_request'])
        require(plan_hash(evaluation.spec)==plan_hash(plan.spec),
                'DAILY_GRANT_CHANGED','The execution context must retain the approved economic plan.')
        require(decision is not None and decision.allowed and decision.evidence is not None
                and decision.request_hash == digest(evaluation.model_dump(mode='json')) and now < utc_datetime(decision.evidence.expires_at),
                "DAILY_REVIEW_REQUIRED", "A fresh independent Risk preflight is required before claiming the opportunity.")
        require(entry_trigger(evaluation, decision.evidence, now),
                "ENTRY_TRIGGER_UNMET", "The confirmed entry trigger must still be satisfied.")
        payload.update(round_id=round_id, last_decision=decision.model_dump(mode="json"), reasons=[],
            evaluation_request=evaluation.model_dump(mode='json'))
        payload['grant']['execution_target']=evaluation.context.model_dump(mode='json')
        payload["grant"]["status"] = "CLAIMED"
        await self.save(session, payload)
        await session.execute("UPDATE option_local_day SET auto_claimed=1,active_grant_id=NULL WHERE basket_id=:basket AND trade_date=:day",
            dict(basket=basket["basket_id"], day=grant.trade_date))
        return EntryGrant.model_validate(payload["grant"])

    async def sync_round(self, session, result):
        if result["grant"]["mode"] != "DAILY_FIRST_APPROVED":
            return
        saved = await row(session, "SELECT * FROM option_local_grant WHERE grant_id=:id FOR UPDATE", {"id": result["grant"]["grant_id"]})
        payload = checked(saved["payload"], saved["payload_hash"])
        require(payload["round_id"] == result["round_id"], "DAILY_GRANT_CHANGED", "Daily grant belongs to another round.")
        if payload["grant"]["status"] != result["grant"]["status"]:
            payload["grant"] = result["grant"]
            await self.save(session, payload)

    async def schedule_confirmed(self, *, keys=None):
        """Rebuild only today's grant from explicit, frozen multi-day permission.

        Basket locks, day gates and deterministic command IDs make concurrent
        workers/restarts harmless. Older plans without a schedule remain manual.
        Native calendar eligibility is checked by Risk before claiming a round.
        """
        from ati_shared_sdk.common.options.models import StartBasket
        async with self.sessions() as session:
            now = await self.rounds.now(session)
            candidates = (await session.execute("""SELECT b.basket_id,b.subject,b.resource_version,p.payload,p.payload_hash
                FROM option_local_basket b JOIN option_local_plan p ON p.plan_id=b.current_plan_id
                WHERE b.status IN ('READY','CLOSED','RUNNING')""")).mappings().all()
        for item in candidates:
            from .plan_binding import read_plan_version, plan_hash, bind_execution_plan
            plan = read_plan_version(checked(item['payload'], item['payload_hash']))
            # Plans have no account key. Recheck the bounded candidate list on
            # any source wake; basket/day CAS gates deduplicate actual work.
            spec, day = plan.spec, ny_date(now)
            if spec.entry_policy.schedule is None or spec.entry_policy.mode != 'DAILY_FIRST_APPROVED': continue
            try:
                if not automatic_day_eligible(spec, day, now): continue
                async with self.sessions() as session:
                    await self.rounds.basket(session,item['basket_id'],item['subject'],lock=True)
                    existing = await row(session,'SELECT active_grant_id,auto_claimed,suppressed_by_user FROM option_local_day WHERE basket_id=:basket AND trade_date=:day',dict(basket=item['basket_id'],day=day))
                    if existing and (existing['active_grant_id'] or existing['auto_claimed'] or existing['suppressed_by_user']): continue
                    prior = await row(session,'SELECT round_id FROM option_local_round WHERE active_basket_id=:basket AND trade_date<:day',dict(basket=item['basket_id'],day=day))
                    if prior and now >= entry_window(spec,day)[0]:
                        gate = await self.day(session,item['basket_id'],day)
                        if not gate['auto_claimed']:
                            await session.execute('UPDATE option_local_day SET auto_claimed=1 WHERE basket_id=:basket AND trade_date=:day',dict(basket=item['basket_id'],day=day))
                        continue
                require(self.service is not None,'EXECUTION_CONTEXT_REQUIRED','Schedule execution needs the Local service context.')
                execution=await bind_execution_plan(self.service,spec)
                request = StartBasket(expected_version=item['resource_version'],
                    plan_hash=plan_hash(spec), trade_date=day)
                await self.approve(item['basket_id'], request, item['subject'], 'schedule_'+plan.plan_id+'_'+day,
                    execution_spec=execution)
            except OptionDomainError as exc:
                if exc.code not in {'ENTRY_WINDOW_CLOSED','DAILY_OPPORTUNITY_FINISHED','DAILY_GRANT_EXISTS',
                        'DAILY_FIRST_ALREADY_STARTED','ROUND_ACTIVE','VERSION_CONFLICT','RESOURCE_VERSION_CONFLICT','ROUND_LIMIT_REACHED'}: raise

    async def pending(self, *, keys=None):
        from .pending import pending_ids
        return await pending_ids(self.sessions, """SELECT g.grant_id AS identity,g.basket_id,b.subject,
            JSON_EXTRACT(g.payload,'$.evaluation_request.context') AS context FROM option_local_grant g
            JOIN option_local_basket b ON b.basket_id=g.basket_id WHERE g.status='AVAILABLE' AND g.grant_id>:after AND g.created_at<=:as_of
            ORDER BY g.grant_id LIMIT 100""", keys=keys)

