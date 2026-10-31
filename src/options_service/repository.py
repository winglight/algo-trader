"""Local basket/plan/round authority; no writes to other services' tables."""

from datetime import timezone, timedelta
from uuid import uuid4
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.schedule import entry_day, entry_window, ny_date
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import EntryGrant, OptionExecutionSpec, PlanVersion


async def row(session, sql, params):
    value = (await session.execute(sql, params)).mappings().first()
    return dict(value) if value is not None else None


def wire(value):
    return canonical_bytes(value).decode()


_read_evidence = ContextVar('local_options_read_evidence', default=None)


@contextmanager
def verified_read_scope():
    """Deduplicate validation only within one read; never cache financial state."""
    token = _read_evidence.set({})
    try:
        yield
    finally:
        _read_evidence.reset(token)


def checked(value, expected_hash):
    cache = _read_evidence.get()
    key = (value, expected_hash)
    if cache is not None and key in cache:
        return deepcopy(cache[key])
    result = strict_json_loads(value)
    # wire() already stores canonical UTF-8. Strict decoding above still checks
    # the full domain; hash those exact bytes without canonicalizing twice.
    raw = value.encode('utf-8') if isinstance(value, str) else value
    require(sha256(raw).hexdigest() == expected_hash or digest(result) == expected_hash,
        "LOCAL_STATE_CONFLICT", "Retained Local evidence changed.")
    if cache is not None and len(cache) < 512 and len(raw) <= 128 * 1024:
        cache[key] = deepcopy(result)
    return result


def require_new_entry(enabled):
    if not enabled:
        raise OptionDomainError("OPTIONS_NEW_ENTRY_DISABLED", "New option entries are paused; protection and exits remain available.", status=503)


class LocalOptionsRepository:
    def __init__(self, sessions):
        self.sessions = sessions
        from .events import LocalEvents
        self.events = LocalEvents(self)

    async def basket(self, session, basket_id, subject, *, lock=False):
        item = await row(session, "SELECT * FROM option_local_basket WHERE basket_id=:id" +
                         (" FOR UPDATE" if lock else ""), {"id": basket_id})
        if item is None or item["subject"] != subject:
            raise OptionDomainError("BASKET_NOT_FOUND", "Basket was not found.", status=404)
        return item

    @staticmethod
    def operation_id(basket_id, subject, command_id):
        return digest([basket_id, subject, command_id])

    async def previous(self, session, basket_id, subject, command_id, kind, request):
        identity = self.operation_id(basket_id, subject, command_id)
        item = await row(session, "SELECT * FROM option_local_operation WHERE operation_id=:id", {"id": identity})
        if item:
            require(item["kind"] == kind and item["request_hash"] == digest(request),
                    "IDEMPOTENCY_CONFLICT", "Command already has another operation or payload.")
            return checked(item["receipt"], item["receipt_hash"])

    async def receipt(self, session, basket_id, subject, command_id, kind, request, result):
        await session.execute("""INSERT INTO option_local_operation
            (operation_id,basket_id,kind,request_hash,receipt,receipt_hash)
            VALUES (:id,:basket,:kind,:request,:receipt,:hash)""", {
            "id": self.operation_id(basket_id, subject, command_id), "basket": basket_id, "kind": kind,
            "request": digest(request), "receipt": wire(result), "hash": digest(result)})
        await self.events.basket(session, basket_id, "command." + kind.lower(), command_id,
            {"command_id": command_id, "kind": kind, "receipt": result})

    @staticmethod
    async def now(session):
        result = await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
        return result["now"].replace(tzinfo=timezone.utc)

    @staticmethod
    def version(basket, expected):
        require(basket.get('status') != 'ARCHIVED', 'BASKET_ARCHIVED', 'Restore this basket before editing or starting it.')
        if basket["resource_version"] != expected:
            raise OptionDomainError("RESOURCE_VERSION_CONFLICT", "Refresh the current basket version.", status=409)

    async def archive(self, basket_id, request, subject, command_id, *, automatic=False):
        """Remove a retired research basket without deleting financial history."""
        body = request.model_dump(mode='json')
        async with self.sessions() as session:
            basket = await self.basket(session, basket_id, subject, lock=True)
            prior = await self.previous(session, basket_id, subject, command_id, 'ARCHIVE', body)
            if prior:
                return prior
            if basket['resource_version'] != request.expected_version:
                raise OptionDomainError('RESOURCE_VERSION_CONFLICT', 'Refresh the current basket version.', status=409)
            active = await row(session, 'SELECT COUNT(*) AS n FROM option_local_round WHERE active_basket_id=:id', {'id': basket_id})
            require(active['n'] == 0, 'BASKET_ACTIVE', 'An active round must finish before removing its basket.')
            if automatic:
                from .auto_archive import financially_retired
                records = (await session.execute("""SELECT r.payload,r.payload_hash,p.payload AS performance,p.payload_hash AS performance_hash
                    FROM option_local_round r LEFT JOIN option_local_performance p ON p.round_id=r.round_id
                    WHERE r.basket_id=:id FOR UPDATE""",{'id':basket_id})).mappings().all()
                require(financially_retired([dict(round=checked(r['payload'],r['payload_hash']),
                    performance=checked(r['performance'],r['performance_hash']) if r['performance'] else None) for r in records]),
                    'ARCHIVE_RECONCILIATION_PENDING','Keep visible until every round is terminal and financial ownership is flat.')
            from .grants import DailyGrantRepository
            await DailyGrantRepository(self).revoke_available(session, basket_id, 'BASKET_ARCHIVED')
            status = ('READY' if basket['current_plan_id'] else 'DRAFT') if request.restore else 'ARCHIVED'
            await session.execute('UPDATE option_local_basket SET status=:status,resource_version=resource_version+1 WHERE basket_id=:id',
                {'id': basket_id, 'status': status})
            result = dict(basket_id=basket_id, status=status, resource_version=basket['resource_version']+1)
            await self.receipt(session, basket_id, subject, command_id, 'ARCHIVE', body, result)
            return result

    async def create(self, request, subject, command_id):
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            # INSERT serializes initial creation. The owner and economic basket
            # remain stable; execution contexts belong to versioned plans.
            await session.execute("""INSERT INTO option_local_basket
                (basket_id,subject,account_key,context,context_hash) VALUES (:id,:subject,:key,:context,:hash)
                ON DUPLICATE KEY UPDATE basket_id=basket_id""", {
                "id": request.basket_id, "subject": subject, "key": digest(['economic-basket',subject,request.basket_id]),
                "context": wire(None), "hash": digest(None)})
            basket = await self.basket(session, request.basket_id, subject, lock=True)
            # Creation has one economic parameter: the owned basket ID.
            # A legacy receipt can contain connection display metadata, which
            # must not turn recovery of that same creation into another action.
            prior=await row(session,'SELECT * FROM option_local_operation WHERE operation_id=:id',
                {'id':self.operation_id(request.basket_id,subject,command_id)})
            if prior:
                require(prior['kind']=='CREATE','IDEMPOTENCY_CONFLICT','Command already has another operation.')
                return checked(prior['receipt'],prior['receipt_hash'])
            result = {"basket_id": request.basket_id, "status": basket["status"],
                      "resource_version": basket["resource_version"], "execution_target": checked(basket["context"],basket["context_hash"])}
            await self.receipt(session, request.basket_id, subject, command_id, "CREATE", body, result)
            return result

    async def read(self, basket_id, subject):
        async with self.sessions() as session:
            head = await row(session, "SELECT sequence FROM option_local_event_cursor WHERE subject=:subject", {"subject": subject})
            item = await self.basket(session, basket_id, subject)
            observed_at = await self.now(session)
            trade_date = ny_date(observed_at)
            # Same occupancy predicate as start(): counted entries persist across
            # plan revisions; an uncounted active attempt reserves one round.
            occupancy = await row(session, """SELECT
                COALESCE(SUM(entry_counted=1),0) AS used,
                COALESCE(SUM(entry_counted=0 AND active_basket_id IS NOT NULL),0) AS reserved,
                COALESCE(SUM(entry_counted=1 AND trade_date=:day),0) AS daily_used,
                COALESCE(SUM(entry_counted=0 AND active_basket_id IS NOT NULL AND trade_date=:day),0) AS daily_reserved
                FROM option_local_round WHERE basket_id=:id""", {"id": basket_id, "day": trade_date})
            result = dict(basket_id=basket_id, status=item["status"], resource_version=item["resource_version"],
                          projection_revision=head["sequence"] if head else 0,
                          execution_target=checked(item["context"], item["context_hash"]), plan=None, origin=None, draft=None,
                          plan_reference_snapshot=None, current_round=None)
            result["round_occupancy"] = dict(trade_date=trade_date, as_of=utc_string(observed_at),
                **{key: int(value) for key, value in occupancy.items()})
            draft = await row(session, "SELECT * FROM option_local_draft WHERE basket_id=:id", {"id": basket_id})
            if draft is not None:
                result["draft"] = checked(draft["payload"], draft["payload_hash"])
            origin = await row(session, "SELECT * FROM option_local_origin WHERE basket_id=:id", {"id": basket_id})
            if origin is not None:
                result["origin"] = checked(origin["payload"], origin["payload_hash"])
            if item["current_plan_id"]:
                plan = await row(session, "SELECT * FROM option_local_plan WHERE plan_id=:id", {"id": item["current_plan_id"]})
                from .plan_binding import read_plan_version
                raw_plan = checked(plan['payload'], plan['payload_hash'])
                result["plan"] = read_plan_version(raw_plan).model_dump(mode="json")
                require((plan["reference_snapshot"] is None) == (plan["reference_snapshot_hash"] is None),
                        "PLAN_REFERENCE_CHANGED", "Display reference retention is incomplete.")
                if plan["reference_snapshot"] is not None:
                    from .plan_snapshot import project_references
                    result["plan_reference_snapshot"] = project_references(
                        checked(plan['reference_snapshot'], plan['reference_snapshot_hash']), raw_plan, result['plan'])
                # Only the saved plan's latest attempt describes its current lifecycle.
                # Read a narrow local summary; page startup must not call broker/Orders.
                latest = await row(session, """SELECT round_id,basket_id,round_no,state,trade_date,
                    entry_counted,resource_version,payload_hash=SHA2(payload,256) AS valid,
                    JSON_UNQUOTE(JSON_EXTRACT(payload,'$.round_id')) AS embedded_id
                    FROM option_local_round WHERE basket_id=:basket
                    AND JSON_EXTRACT(payload,'$.entry_request.spec.plan_version')=:version
                    ORDER BY round_no DESC LIMIT 1""", dict(basket=basket_id,version=plan['version']))
                if latest is not None:
                    require(latest['valid'] and latest['embedded_id']==latest['round_id'],
                        'LOCAL_STATE_CONFLICT','Current round integrity differs from its retained row.')
                    result['current_round'] = {key:latest[key] for key in
                        ('round_id','round_no','state','entry_counted','resource_version')}
                    result['current_round'].update(trade_date=str(latest['trade_date']),plan_version=plan['version'])
                spec = result["plan"]["spec"]
                from .plan_binding import plan_hash, plan_spec
                result["start_request"] = dict(expected_version=item["resource_version"],
                    plan_hash=plan_hash(spec), trade_date=entry_day(plan_spec(spec), observed_at))
            # Compatibility metadata in the basket row is not an execution binding.
            # A saved draft/plan carries its own explicitly selected target.
            selected_spec=(result['draft'] or result['plan'] or {}).get('spec')
            if selected_spec is not None and 'execution_target' in selected_spec:
                result['execution_target']=selected_spec['execution_target']
            return result

    async def save_review(self, request, subject, command_id, decision):
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            basket = await self.basket(session, request.spec.basket_id, subject, lock=True)
            prior = await self.previous(session, request.spec.basket_id, subject, command_id, "REVIEW", body)
            if prior:
                return prior
            self.version(basket, request.expected_version)
            result = {"review_id": self.operation_id(request.spec.basket_id, subject, command_id),
                      "request": body, "decision": decision.model_dump(mode="json")}
            # This is a user choice window, never execution authority. Entry
            # independently collects current quotes/account evidence at start.
            result["confirm_until"] = utc_string(min(await self.now(session) + timedelta(seconds=60),
                entry_window(request.spec, decision.evidence.calendar.query.trade_date if decision.evidence else entry_day(request.spec, await self.now(session), review=True))[1]))
            result["review_hash"] = digest(result)
            await self.receipt(session, request.spec.basket_id, subject, command_id, "REVIEW", body, result)
            return result

    async def confirm(self, basket_id, request, subject, command_id):
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            basket = await self.basket(session, basket_id, subject, lock=True)
            prior = await self.previous(session, basket_id, subject, command_id, "CONFIRM", body)
            if prior:
                return prior
            self.version(basket, request.expected_version)
            active = await row(session, "SELECT round_id FROM option_local_round WHERE active_basket_id=:id", {"id": basket_id})
            require(active is None, "ROUND_ACTIVE", "Next-round drafts may be saved now; finish the current round before reviewing and confirming the new plan.")
            saved = await row(session, "SELECT * FROM option_local_operation WHERE operation_id=:id AND basket_id=:basket AND kind='REVIEW'",
                              {"id": request.review_id, "basket": basket_id})
            require(saved is not None, "PLAN_REVIEW_REQUIRED", "A retained server review is required.")
            review = checked(saved["receipt"], saved["receipt_hash"])
            require(review["review_hash"] == request.review_hash and review["request"]["expected_version"] == request.expected_version,
                    "PLAN_REVIEW_CHANGED", "Confirmation differs from the reviewed basket version.")
            now = await self.now(session)
            if 'preparation' in review:
                from .plan_preparation import conditional_confirmation
                confirmation_evidence=conditional_confirmation(review,now)
            else:
                decision=review['decision']
                require(decision["allowed"] and decision["evidence"] is not None,
                        "PLAN_REVIEW_BLOCKED", "The reviewed plan is not eligible for confirmation.")
                require(now < utc_datetime(review.get("confirm_until", decision["evidence"]["expires_at"])),
                        "PLAN_REVIEW_EXPIRED", "Refresh the plan preview.")
                confirmation_evidence=dict(review_snapshot_hash=decision['evidence']['market']['snapshot_hash'],
                    quote_as_of=min(quote['as_of'] for quote in decision['evidence']['market']['quotes']))
            from copy import deepcopy
            reviewed_spec = review["request"]["spec"]
            from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
            require_execution_algorithm(reviewed_spec)
            spec = deepcopy(reviewed_spec)
            spec["confirmation"] = {**spec["confirmation"], "confirmed_by": subject, "confirmed_at": utc_string(now),
                **confirmation_evidence}
            from .plan_binding import plan_spec
            spec = plan_spec(spec)
            require(spec.plan_version == basket["plan_version"] + 1, "PLAN_VERSION_CONFLICT", "Plan version must advance once.")
            from .grants import DailyGrantRepository
            await DailyGrantRepository(self).revoke_available(session, basket_id, "PLAN_CHANGED")
            plan = dict(plan_id="plan_" + str(uuid4()), basket_id=basket_id, version=spec.plan_version,
                        spec=spec.model_dump(mode="json"), content_hash="0" * 64,
                        resource_version=basket["resource_version"] + 1, status="CONFIRMED")
            plan["content_hash"] = content_hash("PlanVersion", plan)
            result = PlanVersion.model_validate(plan).model_dump(mode="json")
            draft = await row(session, "SELECT * FROM option_local_draft WHERE basket_id=:id", {"id": basket_id})
            from .plan_snapshot import freeze_references
            references = freeze_references(result, reviewed_spec,
                checked(draft["payload"], draft["payload_hash"]) if draft is not None else None,review["request"].get("model_policy"),
                preparation_review_hash=review['review_hash'] if 'preparation' in review else None)
            await session.execute("""INSERT INTO option_local_plan
                (plan_id,basket_id,version,payload,payload_hash,reference_snapshot,reference_snapshot_hash)
                VALUES (:id,:basket,:version,:payload,:hash,:references,:references_hash)""", {
                "id": result["plan_id"], "basket": basket_id, "version": result["version"],
                "payload": wire(result), "hash": digest(result), "references": wire(references), "references_hash": digest(references)})
            await session.execute("""UPDATE option_local_basket SET current_plan_id=:plan,plan_version=:version,
                resource_version=resource_version+1,status='READY' WHERE basket_id=:id""",
                {"id": basket_id, "plan": result["plan_id"], "version": result["version"]})
            await self.receipt(session, basket_id, subject, command_id, "CONFIRM", body, result)
            return result

    async def start(self, basket_id, request, subject, command_id, *, execution_spec=None, daily_grant_id=None, daily_decision=None, daily_execution_request=None, new_entry_enabled=True):
        body = request.model_dump(mode="json")
        if daily_grant_id is not None:
            body = {**body, "daily_grant_id": daily_grant_id}
        async with self.sessions() as session:
            basket = await self.basket(session, basket_id, subject, lock=True)
            prior = await self.previous(session, basket_id, subject, command_id, "START", body)
            if prior:
                return prior
            require_new_entry(new_entry_enabled)
            self.version(basket, request.expected_version)
            require(basket["current_plan_id"] is not None, "PLAN_CONFIRMATION_REQUIRED", "Confirm a plan before starting.")
            saved = await row(session, "SELECT * FROM option_local_plan WHERE plan_id=:id", {"id": basket["current_plan_id"]})
            from .plan_binding import read_plan_version, plan_hash, plan_spec
            plan = read_plan_version(checked(saved["payload"], saved["payload_hash"]))
            require(execution_spec is not None, 'EXECUTION_BINDING_REQUIRED',
                'The execution adapter must resolve the current round before starting.')
            spec = OptionExecutionSpec.model_validate(execution_spec)
            from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
            require_execution_algorithm(spec)
            require(request.plan_hash == plan_hash(plan.spec) and plan_spec(spec) == plan.spec,
                    "PLAN_REVIEW_CHANGED", "Start must name the exact saved economic plan.")
            now = await self.now(session)
            window_start, window_end = entry_window(spec, request.trade_date)
            require(request.trade_date == ny_date(now) and now < window_end
                    and (spec.entry_policy.schedule is not None or window_start <= now),
                    "ENTRY_WINDOW_CLOSED", "Start requires the confirmed current trading date and entry window.")
            require(await row(session, "SELECT round_id FROM option_local_round WHERE active_basket_id=:id", {"id": basket_id}) is None,
                    "ROUND_ACTIVE", "This basket already has an unresolved round.")
            count = await row(session, """SELECT COUNT(*) AS attempts,
                COALESCE(SUM(entry_counted=1 OR active_basket_id IS NOT NULL),0) AS total,
                COALESCE(SUM(trade_date=:day),0) AS daily_attempts,
                COALESCE(SUM((entry_counted=1 OR active_basket_id IS NOT NULL) AND trade_date=:day),0) AS daily
                FROM option_local_round WHERE basket_id=:id""", {"id": basket_id, "day": request.trade_date})
            require(count["daily"] < spec.entry_policy.daily_round_limit and count["total"] < spec.entry_policy.total_round_limit,
                    "ROUND_LIMIT_REACHED", "The confirmed round limits have been reached.")
            identity = "round_" + str(uuid4())
            from .model_plan import policy_from_plan
            model_policy=policy_from_plan(saved,plan,execution_spec=spec)
            monitoring_end = min(window_end, max(now,window_start) + timedelta(minutes=spec.entry_policy.schedule.monitor_minutes)) if spec.entry_policy.schedule else window_end
            entry = OptionEntryRequest(entry_expires_at=utc_string(monitoring_end) if spec.entry_policy.schedule else None, context=spec.execution_target, spec=spec, round_id=identity,model_policy=model_policy,
                command_id="open_" + str(uuid4()), order_group_id="group_" + str(uuid4()), intent_id="intent_" + str(uuid4()))
            from .grants import DailyGrantRepository
            grants = DailyGrantRepository(self)
            if daily_grant_id is not None:
                require(count["daily_attempts"] == 0, "DAILY_FIRST_ALREADY_STARTED", "Further rounds require a new manual start.")
                grant = await grants.claim(session, basket, plan, daily_grant_id, identity, daily_decision, now, execution_request=daily_execution_request)
            else:
                # Explicit manual start supersedes an unused automatic permit.
                await grants.revoke_available(session, basket_id, "MANUAL_START")
                grant = EntryGrant(grant_id="grant_" + str(uuid4()), basket_id=basket_id, plan_hash=request.plan_hash,
                    execution_target=spec.execution_target, trade_date=request.trade_date, mode="MANUAL_SINGLE_ROUND", max_rounds=1,
                    approved_by=subject, approved_at=utc_string(now), expires_at=utc_string(monitoring_end), status="CLAIMED")
            payload = {"round_id": identity, "basket_id": basket_id, "round_no": count["attempts"] + 1,
                       "state": "PREPARING", "entry_request": entry.model_dump(mode="json"), "grant": grant.model_dump(mode="json"),
                       "source_plan": dict(plan_id=plan.plan_id, version=plan.version, plan_hash=plan_hash(plan.spec)),
                       "preparation": None, "accepted": None, "reasons": [], "resource_version": 1, "entry_counted": False,
                       "cancel_requested": None, "cancel_close_request": None}
            await session.execute("""INSERT INTO option_local_round
                (round_id,basket_id,trade_date,round_no,active_basket_id,entry_counted,payload,payload_hash)
                VALUES (:id,:basket,:day,:number,:basket,0,:payload,:hash)""", {"id": identity, "basket": basket_id,
                "day": request.trade_date, "number": count["attempts"] + 1, "payload": wire(payload), "hash": digest(payload)})
            await session.execute("UPDATE option_local_basket SET resource_version=resource_version+1,status='RUNNING' WHERE basket_id=:id", {"id": basket_id})
            result = {"round_id": identity, "state": "PREPARING", "resource_version": basket["resource_version"] + 1}
            await self.receipt(session, basket_id, subject, command_id, "START", body, result)
            return result

    async def workspace_round(self, basket_id, subject, plan_id):
        async with self.sessions() as session:
            basket = await self.basket(session, basket_id, subject)
            require(basket["current_plan_id"] == plan_id, "CHART_PLAN_CHANGED", "Refresh the confirmed workspace plan.")
            item = await row(session, """SELECT * FROM option_local_round WHERE basket_id=:id
                ORDER BY (active_basket_id IS NOT NULL) DESC,round_no DESC LIMIT 1""", {"id": basket_id})
            if item is None:
                return None
            result = checked(item["payload"], item["payload_hash"])
            require(result["basket_id"] == basket_id and result["round_id"] == item["round_id"],
                    "ROUND_CHANGED", "Workspace round identity differs from its retained row.")
            result.setdefault("resource_version", item["resource_version"])
            return result

    async def round(self, round_id, subject=None):
        async with self.sessions() as session:
            item = await row(session, "SELECT * FROM option_local_round WHERE round_id=:id", {"id": round_id})
            if item is None:
                raise OptionDomainError("ROUND_NOT_FOUND", "Round was not found.", status=404)
            if subject is not None:
                await self.basket(session, item["basket_id"], subject)
            result = checked(item["payload"], item["payload_hash"])
            result.setdefault("resource_version", item["resource_version"])
            result.setdefault("entry_counted", bool(item["entry_counted"]))
            result.setdefault("trade_date", item["trade_date"].isoformat())
            return result

    async def cancel(self, round_id, request, subject, command_id):
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            item = await row(session, "SELECT basket_id FROM option_local_round WHERE round_id=:id", {"id": round_id})
            if item is None:
                raise OptionDomainError("ROUND_NOT_FOUND", "Round was not found.", status=404)
            await self.basket(session, item["basket_id"], subject, lock=True)
            prior = await self.previous(session, item["basket_id"], subject, command_id, "CANCEL_ROUND", {"round_id": round_id, **body})
            if prior is not None:
                return prior
            saved = await row(session, "SELECT * FROM option_local_round WHERE round_id=:id FOR UPDATE", {"id": round_id})
            current = checked(saved["payload"], saved["payload_hash"])
            self.version(saved, request.expected_version)
            require(current["entry_request"]["context"] == body["context"], "EXECUTION_TARGET_CHANGED", "Cancel context differs from the frozen round.")
            require(current["state"] not in {"CLOSED", "CANCELED", "BLOCKED"}, "ROUND_FINISHED", "The round is already terminal.")
            require(not current.get("cancel_requested"), "ROUND_CANCEL_PENDING", "A cancellation is already pending.")
            current.update(resource_version=saved["resource_version"] + 1,
                cancel_requested={"command_id": "cancel_" + self.operation_id(item["basket_id"], subject, command_id),
                                  "approved_by": subject, "reason": request.reason})
            await session.execute("""UPDATE option_local_round SET resource_version=resource_version+1,payload=:payload,payload_hash=:hash
                WHERE round_id=:id""", {"id": round_id, "payload": wire(current), "hash": digest(current)})
            result = {"round_id": round_id, "state": current["state"], "cancel_requested": current["cancel_requested"],
                      "resource_version": current["resource_version"]}
            await self.receipt(session, item["basket_id"], subject, command_id, "CANCEL_ROUND", {"round_id": round_id, **body}, result)
            return result

    async def transition(self, round_id, expected_state, result):
        async with self.sessions() as session:
            item = await row(session, "SELECT basket_id FROM option_local_round WHERE round_id=:id", {"id": round_id})
            await row(session, "SELECT basket_id FROM option_local_basket WHERE basket_id=:id FOR UPDATE", {"id": item["basket_id"]})
            saved = await row(session, "SELECT * FROM option_local_round WHERE round_id=:id FOR UPDATE", {"id": round_id})
            previous = checked(saved["payload"], saved["payload_hash"])
            if saved["state"] != expected_state or saved["resource_version"] != result["resource_version"]:
                return False
            require(result["round_id"] == round_id and result["basket_id"] == item["basket_id"], "LOCAL_STATE_CONFLICT", "Round identity changed.")
            result = {**result, "resource_version": saved["resource_version"] + 1}
            from .grants import DailyGrantRepository
            await DailyGrantRepository(self).sync_round(session, result)
            await session.execute("""UPDATE option_local_round SET state=:state,payload=:payload,payload_hash=:hash,
                resource_version=resource_version+1,entry_counted=:counted,
                active_basket_id=:active WHERE round_id=:id""", {"id": round_id, "state": result["state"],
                "counted": bool(result["entry_counted"]),
                "payload": wire(result), "hash": digest(result), "active": None if result["state"] in {"BLOCKED", "CLOSED", "CANCELED"} else item["basket_id"]})
            if result["state"] in {"BLOCKED", "CLOSED", "CANCELED"} and expected_state != result["state"]:
                await session.execute("UPDATE option_local_basket SET status=IF(status='ARCHIVED','ARCHIVED','READY'),resource_version=resource_version+1 WHERE basket_id=:id", {"id": item["basket_id"]})
            from .events import round_summary
            if round_summary(previous) != round_summary(result):
                await self.events.basket(session, item["basket_id"], "round.state", result["entry_request"]["command_id"],
                    {**round_summary(result), "resource_version": result["resource_version"]},
                    aggregate_type="ExecutionRound", aggregate_id=round_id, version=result["resource_version"])
            from .events import financial_round_state
            if self.events.signals is not None and financial_round_state(previous) != financial_round_state(result):
                session.after_commit(lambda: self.events.signals.notify('options.performance', item['basket_id']))
                session.after_commit(lambda: self.events.signals.notify('options.exchange', item['basket_id']))
            return True

    async def pending(self, *, keys=None):
        from .pending import pending_ids
        return await pending_ids(self.sessions, """SELECT r.round_id AS identity,r.basket_id,b.subject,
            JSON_EXTRACT(r.payload,'$.entry_request.context') AS context FROM option_local_round r
            JOIN option_local_basket b ON b.basket_id=r.basket_id
            WHERE r.state NOT IN ('CLOSED','BLOCKED','CANCELED') AND r.round_id>:after AND r.created_at<=:as_of
            ORDER BY r.round_id LIMIT 100""", keys=keys)
