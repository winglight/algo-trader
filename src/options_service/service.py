"""Recoverable opening saga. Risk owns exits; Orders owns broker dispatch."""

import asyncio
import logging
from weakref import WeakValueDictionary
from datetime import datetime, timezone

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.entry_client import OptionEntryOutcome, OptionEntryPrepared
from ati_shared_sdk.common.options.schedule import entry_window
from ati_shared_sdk.common.options.entry_risk import OptionEntryDecision, OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import CommandAccepted

from .controls import LocalControlRepository
from .grants import DailyGrantRepository, entry_trigger
from .repository import require_new_entry


_BASKET_BINDING_LOOKUP_TIMEOUT_SECONDS = 2.0


class LocalOptionsService:
    def __init__(self, repository, *, risk, orders, guard, protection=None, imports=None, market=None, feed=None, exchange=None, exchange_subject=None, market_pubsub=None, account=None, new_entry_enabled=True, model_source=None):
        self.repository, self.risk, self.orders, self.guard = repository, risk, orders, guard
        self.new_entry_enabled = new_entry_enabled
        self.market_pubsub = market_pubsub
        self.account = account
        self.worker_locks = WeakValueDictionary()
        self.worker_slots = asyncio.Semaphore(4)
        self.protection = protection
        from .performance import LocalPerformance
        self.performance = LocalPerformance(self)
        self.controls = LocalControlRepository(repository)
        self.grants = DailyGrantRepository(repository, service=self)
        self.imports = imports
        from .proposals import LocalProposalService
        self.proposals = LocalProposalService(self, market=market, feed=feed, model_source=model_source) if market is not None else None
        from .events import LocalReceiptDelivery
        self.delivery = LocalReceiptDelivery(repository, exchange) if exchange is not None else None
        from .exchange_pull import LocalInboxPuller
        self.inbox_pull = LocalInboxPuller(repository, imports, exchange, exchange_subject) if (
            exchange is not None and imports is not None and exchange_subject is not None) else None
        from .research import LocalResearchService
        self.research = LocalResearchService(self, exchange, imports.reader.audience, exchange_subject) if self.inbox_pull is not None else None

    def worker_lock(self, identity):
        lock = self.worker_locks.get(identity)
        if lock is None:
            lock = asyncio.Lock()
            self.worker_locks[identity] = lock
        return lock

    async def create(self, request, subject, command_id):
        await self.guard.guard(request.execution_target)
        return await self.repository.create(request, subject, command_id)

    async def read(self,basket_id,subject):
        current=await self.repository.read(basket_id,subject)
        from .analysis_context import current_analysis_target
        try:
            # Current binding is optional display evidence. An unavailable
            # Runner/discovery must not hide the retained basket or plan.
            async with asyncio.timeout(_BASKET_BINDING_LOOKUP_TIMEOUT_SECONDS):
                target=await current_analysis_target(self)
            current['analysis_execution_target']=target.model_dump(mode='json')
            current['current_binding_unavailable']=False
            # Plans do not own an execution connection. This observation is
            # display-only; a round binds the current target when it starts.
            current['execution_context_changed']=False
            current['execution_connection_changed']=False
            if current['plan'] is None:
                current['execution_target']=current['analysis_execution_target']
        except Exception as exc:
            reason = ('CURRENT_BINDING_LOOKUP_TIMEOUT' if isinstance(exc, TimeoutError)
                else exc.code if isinstance(exc, OptionDomainError) else 'CURRENT_BINDING_LOOKUP_FAILED')
            current.update(current_binding_unavailable=True, analysis_execution_target=None,
                execution_context_changed=None, execution_connection_changed=None)
            current['analysis_context_error']={'code':'CURRENT_BINDING_UNAVAILABLE',
                'reason_code':reason,
                'message':'Current execution binding is unavailable; retained basket and plan data are unchanged.'}
            logging.getLogger(__name__).warning('Optional basket binding lookup unavailable: reason=%s error_type=%s',
                reason,type(exc).__name__)
        return current

    async def pending_fees(self, basket_id, subject, cursor, limit):
        from ati_shared_sdk.common.options.fee_allocation import PendingFeeQuery
        current = await self.repository.read(basket_id, subject)
        query = PendingFeeQuery(context=current["execution_target"], basket_id=basket_id, after_cursor=cursor, limit=limit)
        await self.guard.guard(query.context)
        return await self.orders.pending_fees(query)

    async def allocate_fee(self, basket_id, request, subject, command_id):
        from ati_shared_sdk.common.options.fee_allocation import FeeAllocationRequest
        current = await self.repository.read(basket_id, subject)
        command = FeeAllocationRequest(context=current["execution_target"], basket_id=basket_id,
            command_id="fee_review_" + self.repository.operation_id(basket_id, subject, command_id),
            reviewed_by=subject, **request.model_dump(mode="json"))
        await self.guard.guard(command.context)
        return await self.orders.allocate_fee(command)

    async def check_plan_source(self, spec, subject, *, model_policy=None, source_context=None):
        from .model_plan import check_policy
        check_policy(spec,model_policy)
        require(spec.confirmation.confirmed_by == subject,
                "CONFIRMATION_SUBJECT_CHANGED", "The plan must identify the authenticated user.")
        current = await self.repository.read(spec.basket_id, subject)
        if source_context is not None:
            require(current['execution_target']==source_context,'EXECUTION_TARGET_CHANGED','Execution preferences changed during save.')
        from ati_shared_sdk.common.options.models import OptionExecutionSpec
        execution_bound = isinstance(spec, OptionExecutionSpec)
        if execution_bound:
            await self.guard.guard(spec.execution_target)
        if current['origin'] is not None:
            origin=current['origin']
            require(spec.selection_hash==origin['selection']['content_hash']
                and [leg.model_dump(mode='json') for leg in spec.legs]==origin['selection']['legs'],
                'IMPORTED_SELECTION_CHANGED','An imported basket keeps its original economic legs.')
            if execution_bound:
                from .analysis_context import resolve_legs
                resolved=await resolve_legs(self,spec.legs,spec.execution_target)
                require(all((binding.provider_contract_id,binding.local_symbol,binding.exchange)==
                    (resolved[binding.contract_id].binding.broker_contract_id,resolved[binding.contract_id].binding.local_symbol,
                     resolved[binding.contract_id].binding.exchange) for binding in spec.bindings),
                    'CONTRACT_BINDING_CHANGED',"Execution must retain the current connection's exact mappings.")
        from .proposals import T01_PIN
        from ati_shared_sdk.common.options.plan_profiles import is_release_pin
        from .template_installation import installed_definition
        from ati_shared_sdk.common.options.policy_templates import require_execution_template
        for pin in spec.template_pins:
            wire_pin=pin.model_dump(mode='json')
            if wire_pin!=T01_PIN and not is_release_pin(wire_pin):
                package=await installed_definition(self.repository,subject,wire_pin)
                if pin.kind=="PRICING" and package.definition.algorithm_version=="model-pricing/1":
                    require((not execution_bound or package.environment==spec.execution_target.environment) and
                        {leg.contract.underlying for leg in spec.legs}<=set(package.definition.underlying_scope),
                        "TEMPLATE_SCOPE_MISMATCH","Model template does not cover this environment and underlying.")
                    require(model_policy is not None,"MODEL_POLICY_REQUIRED","Model templates need explicit frozen entry terms.")
                    require(model_policy.template_pin==pin and
                        model_policy.kind==package.definition.defaults.proposal_kind,
                        "MODEL_POLICY_CHANGED","Model policy differs from the installed pricing template.")
                else:
                    require_execution_template(package.definition)
        return current

    async def review(self, request, subject, command_id):
        from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
        require_execution_algorithm(request.spec)
        current = await self.check_plan_source(request.spec, subject,model_policy=request.model_policy)
        if current["draft"] is not None:
            require(current["draft"]["spec"] == request.spec.model_dump(mode="json"),
                    "PLAN_DRAFT_CHANGED", "Save edited preferences before requesting a new review.")
            require(current["draft"].get("model_policy")== (request.model_policy.model_dump(mode="json") if request.model_policy else None),
                "MODEL_POLICY_CHANGED","Save the exact model terms before plan review.")
        from .plan_binding import bind_execution_plan
        runtime_spec = await bind_execution_plan(self, request.spec)
        runtime_policy = request.model_policy
        if runtime_policy is not None:
            from ati_shared_sdk.common.options.contract import content_hash
            runtime_policy = runtime_policy.model_copy(update={'spec_hash':content_hash('OptionExecutionSpec',runtime_spec.model_dump(mode='json'))})
        identity = self.repository.operation_id(request.spec.basket_id, subject, command_id)
        entry = OptionEntryRequest(context=runtime_spec.execution_target, spec=runtime_spec,
            command_id="review_" + identity, round_id="preview_" + identity,
            order_group_id="preview_group_" + identity, intent_id="preview_intent_" + identity,
            model_policy=runtime_policy,assessment_phase="PLAN_REVIEW")
        decision = OptionEntryDecision.model_validate((await self.risk.evaluate(entry)).model_dump(mode="json"))
        require(decision.request_hash == digest(entry.model_dump(mode="json")), "ENTRY_RESPONSE_INVALID", "Risk reviewed another plan.")
        await self.guard.guard(runtime_spec.execution_target)
        return await self.repository.save_review(request, subject, command_id, decision)

    async def confirm(self, basket_id, request, subject, command_id):
        return await self.repository.confirm(basket_id, request, subject, command_id)

    async def start(self, basket_id, request, subject, command_id):
        # Recover the original receipt before consulting a connection which may
        # have reconnected since the original submission.
        body = request.model_dump(mode='json')
        async with self.repository.sessions() as session:
            await self.repository.basket(session, basket_id, subject)
            prior = await self.repository.previous(session, basket_id, subject, command_id, 'START', body)
        if prior is not None:
            return prior
        current = await self.repository.read(basket_id, subject)
        self.repository.version(current, request.expected_version)
        require(current['plan'] is not None, 'PLAN_CONFIRMATION_REQUIRED', 'Save a plan before starting.')
        from .plan_binding import bind_execution_plan, plan_hash
        require(request.plan_hash == plan_hash(current['plan']['spec']),
            'PLAN_REVIEW_CHANGED', 'Start must name the saved economic plan.')
        spec = await bind_execution_plan(self, current['plan']['spec'], expected_target=request.execution_target)
        return await self.repository.start(basket_id, request, subject, command_id,
            execution_spec=spec, new_entry_enabled=self.new_entry_enabled)

    async def approve_daily(self, basket_id, request, subject, command_id):
        async with self.repository.sessions() as session:
            await self.repository.basket(session, basket_id, subject)
            prior = await self.repository.previous(session, basket_id, subject, command_id,
                'APPROVE_DAILY', request.model_dump(mode='json'))
        if prior is not None:
            return prior
        current = await self.repository.read(basket_id, subject)
        require(current['plan'] is not None, 'PLAN_CONFIRMATION_REQUIRED', 'Save a plan before approving entries.')
        from .plan_binding import bind_execution_plan
        spec = await bind_execution_plan(self, current['plan']['spec'], expected_target=request.execution_target)
        return await self.grants.approve(basket_id, request, subject, command_id,
            execution_spec=spec, new_entry_enabled=self.new_entry_enabled)

    async def stop_entries(self, basket_id, request, subject, command_id):
        await self.repository.read(basket_id, subject)
        return await self.grants.stop(basket_id, request, subject, command_id)

    async def advance_daily(self, grant_id):
        from zoneinfo import ZoneInfo
        from ati_shared_sdk.common.options.canonical import utc_datetime
        from ati_shared_sdk.common.options.models import StartBasket
        async with self.worker_lock("grant:" + grant_id):
            saved = await self.grants.get(grant_id)
            grant = saved["grant"]
            if grant["status"] != "AVAILABLE":
                return
            entry = OptionEntryRequest.model_validate(saved["evaluation_request"])
            current = await self.repository.read(grant["basket_id"], grant["approved_by"])
            async with self.repository.sessions() as session:
                now = await self.repository.now(session)
            if now >= utc_datetime(grant["expires_at"]) or now.astimezone(ZoneInfo("America/New_York")).date().isoformat() > grant["trade_date"]:
                return await self.grants.record_check(grant_id, reason="GRANT_EXPIRED")
            if current["plan"] is None or current["plan"]["plan_id"] != saved["plan_id"]:
                return await self.grants.record_check(grant_id, reason="PLAN_CHANGED")
            if not self.new_entry_enabled:
                return await self.grants.record_check(grant_id, reason="OPTIONS_NEW_ENTRY_DISABLED")
            if now < entry_window(entry.spec, grant["trade_date"])[0]:
                return await self.grants.record_check(grant_id, reason="ENTRY_WINDOW_NOT_OPEN")
            from .plan_binding import bind_execution_plan
            from .model_plan import policy_from_plan
            from .repository import row
            from ati_shared_sdk.common.options.models import PlanVersion
            runtime_spec = await bind_execution_plan(self, current['plan']['spec'])
            async with self.repository.sessions() as session:
                retained_plan = await row(session, 'SELECT * FROM option_local_plan WHERE plan_id=:id',
                    {'id': current['plan']['plan_id']})
            policy = policy_from_plan(retained_plan, PlanVersion.model_validate(current['plan']), execution_spec=runtime_spec)
            entry = OptionEntryRequest.model_validate({**entry.model_dump(mode='json'),
                'context': runtime_spec.execution_target.model_dump(mode='json'),
                'spec': runtime_spec.model_dump(mode='json'),
                **({'model_policy': policy.model_dump(mode='json')} if policy is not None else {})})
            await self.guard.guard(entry.context)
            # This preflight is read-only. Blocking capability/price/data does
            # not consume the day's opportunity or allocate a round.
            decision = await self.risk.evaluate(entry)
            require(decision.request_hash == digest(entry.model_dump(mode="json")), "ENTRY_RESPONSE_INVALID", "Risk reviewed another daily-first entry.")
            if not decision.allowed:
                return await self.grants.record_check(grant_id, decision=decision)
            async with self.repository.sessions() as session:
                checked_at = await self.repository.now(session)
            if not entry_trigger(entry, decision.evidence, checked_at):
                return await self.grants.record_check(grant_id, reason="ENTRY_TRIGGER_UNMET")
            await self.guard.guard(entry.context)
            request = StartBasket(expected_version=current["resource_version"], plan_hash=grant["plan_hash"],
                trade_date=grant["trade_date"], execution_target=entry.context)
            return await self.repository.start(grant["basket_id"], request, grant["approved_by"], "auto_" + grant_id,
                execution_spec=entry.spec, daily_grant_id=grant_id, daily_decision=decision, new_entry_enabled=self.new_entry_enabled,
                daily_execution_request=entry)

    async def cancel(self, round_id, request, subject, command_id):
        await self.repository.round(round_id, subject)
        await self.guard.guard(request.context)
        return await self.repository.cancel(round_id, request, subject, command_id)

    async def writer(self, round_id, subject):
        current = await self.repository.round(round_id, subject)
        require(current.get("preparation") is not None, "ROUND_CONTROL_UNAVAILABLE", "The round must be prepared first.")
        entry = OptionEntryRequest.model_validate(current["entry_request"])
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        await self.guard.guard(entry.context)
        identity = prepared.protection.session.protection_session_id
        lease = await self.orders.writer_lease(identity, entry.context)
        emergency = await self.orders.emergency_status(identity, entry.context)
        from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
        async with self.repository.sessions() as session:
            now = await self.repository.now(session)
        return {"lease": lease.model_dump(mode="json"), "emergency": emergency.model_dump(mode="json") if emergency else None,
            "server_time": utc_string(now), "takeover_allowed": emergency is None and utc_datetime(lease.expires_at) <= now
                and current["state"] not in {"CLOSED", "CANCELED", "BLOCKED"},
            "control_request": dict(context=entry.context.model_dump(mode="json"), expected_version=current["resource_version"],
                expected_writer_version=lease.resource_version)}

    async def control(self, round_id, request, subject, command_id, kind):
        from ati_shared_sdk.common.options.protection import ProtectionCloseRequest, ProtectionTighten, ProtectionCarryApproval
        from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
        current = await self.repository.round(round_id, subject)
        require(kind == "EMERGENCY" or self.protection is not None, "PROTECTION_UNAVAILABLE", "Guardian controls are required.")
        await self.guard.guard(request.context)
        async with self.repository.sessions() as session:
            prior = await self.repository.previous(session, current["basket_id"], subject, command_id, kind,
                {"round_id": round_id, **request.model_dump(mode="json")})
        if prior is not None:
            return prior
        entry = OptionEntryRequest.model_validate(current["entry_request"])
        require(request.context == entry.context, "EXECUTION_TARGET_CHANGED", "Control context differs from the frozen round.")
        require(current.get("preparation") is not None, "ROUND_CONTROL_UNAVAILABLE", "The round must be prepared first.")
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        identity = prepared.protection.session.protection_session_id
        operation = self.repository.operation_id(current["basket_id"], subject, command_id)
        backend = {"session_id": identity}
        common = dict(context=entry.context, command_id="control_" + operation)
        if kind == "EMERGENCY":
            from ati_shared_sdk.common.options.canonical import utc_datetime
            from ati_shared_sdk.common.options.errors import OptionDomainError
            lease = await self.orders.writer_lease(identity, entry.context)
            if lease.resource_version != request.expected_writer_version:
                raise OptionDomainError("VERSION_CONFLICT", "Refresh the observed Orders writer version.", status=409)
            async with self.repository.sessions() as session:
                now = await self.repository.now(session)
            if utc_datetime(lease.expires_at) > now:
                raise OptionDomainError("WRITER_LEASE_BUSY", "Emergency takeover requires an expired Guardian lease.", status=409)
            backend["request"] = dict(context=entry.context.model_dump(mode="json"), command_id=common["command_id"],
                expected_version=request.expected_writer_version, audited_reason=request.reason)
            return await self.controls.enqueue(round_id, request, subject, command_id, kind, backend)
        if kind == "CLOSE":
            command = ProtectionCloseRequest(**common, expected_version=request.expected_protection_version,
                reason="USER", requested_groups=request.requested_groups)
        elif kind == "CARRY":
            command = ProtectionCarryApproval(**common, expected_version=request.expected_protection_version, review_hash=request.review_hash)
        elif kind in {"TIGHTEN", "REVISE_PRICES"}:
            if getattr(request,'price_algorithm_adoption',None) is not None:
                from .algorithm_pricing import validate_runtime_adoption
                await validate_runtime_adoption(self,current,entry,request,subject)
            command = ProtectionTighten(**common, expected_version=request.expected_protection_version,
                reason="USER", new_stop_value=request.new_stop_value, exit_policy=request.exit_policy,
                price_revision=kind == "REVISE_PRICES")
        else:
            require(kind == "REPRICE", "CONTROL_INVALID", "Unknown Local control.")
            details = await self.protection.get(identity, entry.context)
            require(details.session.round_id == round_id and details.spec == entry.spec,
                    "PROTECTION_SCOPE_CHANGED", "Risk returned another protected round.")
            snapshot = details.orders_evidence
            require(snapshot is not None, "ORDERS_EVIDENCE_UNAVAILABLE", "Guardian has not observed this round's groups yet.")
            group = next((item.order_group for item in snapshot.groups if item.order_group.order_group_id == request.group_id), None)
            require(group is not None and group.action in {"OPEN", "CLOSE"},
                    "REPRICE_SCOPE_CHANGED", "The specified OPEN/CLOSE group must belong to this round.")
            from .controls import validate_reprice_legs
            validate_reprice_legs(entry.spec, request)
            backend.update(group_id=request.group_id, action=group.action)
            if group.action == "OPEN":
                require_new_entry(self.new_entry_enabled)
            command = OptionReplaceRequest(**common, expected_version=request.expected_group_version,
                new_signed_limit=request.new_signed_limit, quote_snapshot_hash=request.quote_snapshot_hash)
        backend["request"] = command.model_dump(mode="json")
        return await self.controls.enqueue(round_id, request, subject, command_id, kind, backend)

    async def process_control(self, control_id):
        from ati_shared_sdk.common.options.models import ExecutionTarget
        from ati_shared_sdk.common.options.protection import ProtectionCloseRequest, ProtectionTighten, ProtectionCarryApproval
        from ati_shared_sdk.common.options.reprice import OptionEntryReplacementRequest, OptionReplaceRequest
        saved = await self.controls.get(control_id)
        async with self.worker_lock("round:" + saved["round_id"]):
            current = await self.controls.get(control_id)
            if current["phase"] in {"SUCCEEDED", "FAILED"}:
                return current
            current.pop("exception", None)
            backend, kind = current["backend"], current["kind"]
            target = ExecutionTarget.model_validate(backend["request"]["context"])
            await self.guard.guard(target)
            if kind == 'DELIVERY':
                from ati_shared_sdk.common.options.delivery_close import DeliveryCloseRequest
                command = DeliveryCloseRequest.model_validate(backend['request'])
                result = (await self.orders.delivery_close_result(command) if current['phase'] == 'OBSERVING'
                          else await self.orders.close_delivery(command))
                await self.guard.guard(target)
                current.update(phase='SUCCEEDED' if result.phase == 'SETTLED' else 'OBSERVING' if result.phase in
                    {'SENDING', 'ACKNOWLEDGED', 'UNKNOWN'} else 'PENDING', result=result.model_dump(mode='json'), reasons=[])
                await self.controls.save(current)
                return await self.controls.get(control_id)
            if kind == "LIFECYCLE":
                from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationRequest
                result = await self.orders.allocate_lifecycle(LifecycleAllocationRequest.model_validate(backend["request"]))
                await self.guard.guard(target)
                current.update(phase="SUCCEEDED",result=result.model_dump(mode="json"),reasons=[])
                await self.controls.save(current)
                return await self.controls.get(control_id)
            if kind == "EMERGENCY":
                from ati_shared_sdk.common.options.emergency import OptionEmergencyRequest
                result = await self.orders.emergency_close(backend["session_id"], OptionEmergencyRequest.model_validate(backend["request"]))
                current.update(phase="SUCCEEDED", result=result.model_dump(mode="json"), reasons=[])
                await self.controls.save(current)
                return await self.controls.get(control_id)
            if kind == "REPRICE" and backend["action"] == "OPEN":
                require_new_entry(self.new_entry_enabled)
                round_state = await self.repository.round(current["round_id"])
                require(not round_state.get("cancel_requested"), "ROUND_CANCEL_PENDING", "User cancellation prevents further opening.")
            if kind in {"CLOSE", "TIGHTEN", "CARRY", "REVISE_PRICES"}:
                if kind == "CLOSE":
                    result = await self.protection.request_close(backend["session_id"], ProtectionCloseRequest.model_validate(backend["request"]))
                elif kind == "CARRY":
                    result = await self.protection.approve_overnight(backend["session_id"], ProtectionCarryApproval.model_validate(backend["request"]))
                else:
                    result = await self.protection.tighten(backend["session_id"], ProtectionTighten.model_validate(backend["request"]))
                current.update(phase="SUCCEEDED", result=result.model_dump(mode="json"), reasons=[])
                await self.controls.save(current)
                return await self.controls.get(control_id)
            if current["phase"] == "PENDING":
                request = OptionReplaceRequest.model_validate(backend["request"])
                result = (await self.protection.replace_close(backend["session_id"], backend["group_id"], request)
                          if backend["action"] == "CLOSE" else await self.orders.replace_group(backend["group_id"], request))
                # CLOSE replacement is completed by Guardian's existing loop.
                current.update(phase="SUCCEEDED" if backend["action"] == "CLOSE" else "CANCEL_REQUESTED",
                    result=result.model_dump(mode="json"), reasons=[])
                if not await self.controls.save(current):
                    return await self.controls.get(control_id)
                current = await self.controls.get(control_id)
            prepared_command = None
            if current["phase"] == "CANCEL_REQUESTED":
                details = await self.protection.get(backend["session_id"], target)
                require(details.session.round_id == current["round_id"] and details.spec.basket_id == current["basket_id"],
                        "PROTECTION_SCOPE_CHANGED", "Risk returned another protected round.")
                snapshot = details.orders_evidence
                require(snapshot is not None, "ORDERS_EVIDENCE_UNAVAILABLE", "Guardian has not observed this round's groups yet.")
                previous = next((item for item in snapshot.groups if item.order_group.order_group_id == backend["group_id"]), None)
                require(previous is not None, "REPRICE_SCOPE_CHANGED", "Original opening is absent from its round.")
                if previous.order_group.status not in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
                    return current
                request = OptionEntryReplacementRequest(context=target, command_id="successor_" + control_id,
                    protection_session_id=backend["session_id"], previous_group_id=backend["group_id"])
                prepared = await self.risk.replace(request)
                # Persist the independently checked COMMITTED successor before
                # intake. Never validate it as the original HELD preparation.
                current.update(phase="REPLACEMENT_PREPARED", preparation=prepared.model_dump(mode="json"), reasons=[])
                if not await self.controls.save(current):
                    return await self.controls.get(control_id)
                # CAS committed exactly this payload at the next version. Keep
                # the already validated Risk proof on this path; reading and
                # parsing it again consumes the short native quote lifetime.
                current['resource_version'] += 1
                prepared_command = prepared.protection.entry_authorization.command
            if current["phase"] == "REPLACEMENT_PREPARED":
                command = prepared_command or OptionEntryPrepared.model_validate(current["preparation"]).protection.entry_authorization.command
                result = await self.orders.submit_group(command)
                require((result.command_id, result.resource_id) == (command.order_group.command_id, command.order_group.order_group_id),
                        "ORDERS_RESPONSE_INVALID", "Orders accepted another successor.")
                current.update(phase="SUCCEEDED", result=result.model_dump(mode="json"), reasons=[])
                await self.controls.save(current)
            return await self.controls.get(control_id)

    async def advance(self, round_id):
        async with self.worker_lock("round:" + round_id):
            current = await self.repository.round(round_id)
            entry = OptionEntryRequest.model_validate(current["entry_request"])
            try:
                await self.guard.guard(entry.context)
            except OptionDomainError as exc:
                if exc.code not in {'EXECUTION_TARGET_CHANGED', 'OPTION_CONTEXT_REQUIRED'} or current['state'] != 'PREPARING' or current.get('preparation') or current.get('accepted'):
                    raise
                return await self.cancel_unprepared_reconnect(current, entry)
            fresh_preparation = None
            if current["state"] == "PREPARING":
                if not current.get("cancel_requested"):
                    require_new_entry(self.new_entry_enabled)
                    if entry.spec.entry_policy.schedule:
                        starts,_=entry_window(entry.spec,current['grant']['trade_date'])
                        if datetime.now(timezone.utc)<starts:
                            if current.get('reasons')!=['WAITING_ENTRY_WINDOW']:
                                current.update(reasons=['WAITING_ENTRY_WINDOW'],entry_counted=False)
                                await self.repository.transition(round_id,'PREPARING',current)
                            return await self.repository.round(round_id)
                # Prepare recovers its original receipt before reassessing.
                # Re-evaluating first could reject a reservation whose response
                # was lost and incorrectly free this basket for another round.
                resolution = (await self.risk.cancel_preparation(entry) if current.get("cancel_requested")
                              else await self.risk.prepare_outcome(entry))
                # OptionEntryClient has just independently validated this full
                # response. Avoid serializing/revalidating its nested model
                # proof again before consuming the same short-lived command.
                require(isinstance(resolution, OptionEntryOutcome), "ENTRY_OUTCOME_INVALID", "Risk returned an untyped entry resolution.")
                require(resolution.request == entry, "ENTRY_OUTCOME_INVALID", "Risk resolved another round.")
                if resolution.state == "WAITING":
                    current.update(resolution=resolution.model_dump(mode="json"),reasons=resolution.reasons,entry_counted=False)
                    await self.repository.transition(round_id,"PREPARING",current)
                    return await self.repository.round(round_id)
                if resolution.state != "PREPARED":
                    current.update(state="BLOCKED" if resolution.state == "REJECTED" else "CANCELED",
                        resolution=resolution.model_dump(mode="json"), reasons=resolution.reasons, entry_counted=False)
                    current["grant"]["status"] = "REVOKED"
                    await self.repository.transition(round_id, "PREPARING", current)
                    return await self.repository.round(round_id)
                preparation = resolution.preparation.check(entry)
                fresh_preparation = preparation
                current.update(state="OPEN_REQUESTED", preparation=preparation.model_dump(mode="json"),entry_counted=False)
                current["grant"]["status"] = "CONSUMED"
                await self.repository.transition(round_id, "PREPARING", current)
                current = await self.repository.round(round_id)
            if current.get("cancel_requested") and current["state"] not in {"CLOSED", "BLOCKED", "CANCELED", "PREPARING"}:
                return await self._cancel_prepared(current, entry)
            if current["state"] == "OPEN_REQUESTED":
                preparation = (fresh_preparation if fresh_preparation is not None
                    and current["preparation"] == fresh_preparation.model_dump(mode="json")
                    else OptionEntryPrepared.model_validate(current["preparation"]).check(entry))
                if self.protection is not None:
                    details = await self.protection.get(preparation.protection.session.protection_session_id, entry.context)
                    if details.session.status == "CLOSED" or details.close_reason is not None:
                        current["state"] = "OPEN_CANCEL_REQUESTED"
                        await self.repository.transition(round_id, "OPEN_REQUESTED", current)
                        return await self.reconcile(round_id)
                command = preparation.protection.entry_authorization.command
                require_new_entry(self.new_entry_enabled)
                # Intake retries use exactly the retained command. This never
                # invokes native submit; Orders alone controls that boundary.
                accepted = CommandAccepted.model_validate((await self.orders.submit_group(command)).model_dump(mode="json"))
                require(accepted.command_id == command.order_group.command_id and accepted.resource_id == command.order_group.order_group_id,
                        "ORDERS_RESPONSE_INVALID", "Orders accepted another group.")
                current.update(state="OPEN_ACCEPTED", accepted=accepted.model_dump(mode="json"), reasons=[])
                await self.repository.transition(round_id, "OPEN_REQUESTED", current)
            return await self.repository.round(round_id)

    async def cancel_unprepared_reconnect(self, current, entry):
        """Retire a stale PAPER monitor only after Risk fences late prepare."""
        target = await self.guard.current()
        old = entry.context
        require(old.environment == target.environment == 'PAPER'
            and (old.account_id, old.broker, old.profile_id) == (target.account_id, target.broker, target.profile_id)
            and target.expected_generation > old.expected_generation,
            'EXECUTION_TARGET_CHANGED', 'Only the same PAPER connection may retire an unprepared old monitor.')
        require(current['state']=='PREPARING' and not current.get('preparation') and not current.get('accepted'),
            'ENTRY_RESOLUTION_REQUIRES_RECONCILIATION', 'Prepared rounds require their existing recovery path.')
        resolution = await self.risk.cancel_preparation(entry)
        require(isinstance(resolution, OptionEntryOutcome) and resolution.request == entry,
            'ENTRY_OUTCOME_INVALID', 'Risk must fence the exact original entry request.')
        require(resolution.state in {'CANCELED', 'REJECTED'},
            'ENTRY_RESOLUTION_REQUIRES_RECONCILIATION', 'Risk prepared this round; preserve all reservation and protection state.')
        current.update(state='CANCELED' if resolution.state=='CANCELED' else 'BLOCKED',
            resolution=resolution.model_dump(mode='json'), reasons=resolution.reasons, entry_counted=False)
        current['grant']['status']='REVOKED'
        await self.repository.transition(current['round_id'], 'PREPARING', current)
        return await self.repository.round(current['round_id'])

    async def _cancel_prepared(self, current, entry):
        from ati_shared_sdk.common.options.protection import ProtectionCloseRequest
        require(self.protection is not None, "PROTECTION_UNAVAILABLE", "Prepared cancellation requires Guardian controls.")
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        identity = prepared.protection.session.protection_session_id
        details = await self.protection.get(identity, entry.context)
        if details.session.status == "CLOSED":
            if current["state"] == "OPEN_REQUESTED":
                expected = current["state"]
                current["state"] = "OPEN_CANCEL_REQUESTED"
                await self.repository.transition(current["round_id"], expected, current)
            return await self.reconcile(current["round_id"])
        if not current.get("cancel_close_request"):
            request = ProtectionCloseRequest(context=entry.context, command_id=current["cancel_requested"]["command_id"],
                expected_version=details.session.resource_version, reason="USER")
            expected = current["state"]
            current.update(state="OPEN_CANCEL_REQUESTED", cancel_close_request=request.model_dump(mode="json"))
            if not await self.repository.transition(current["round_id"], expected, current):
                return await self.repository.round(current["round_id"])
            current = await self.repository.round(current["round_id"])
        request = ProtectionCloseRequest.model_validate(current["cancel_close_request"])
        try:
            await self.protection.request_close(identity, request)
        except Exception as exc:
            if getattr(exc, "code", None) == "VERSION_CONFLICT":
                # An explicit CAS rejection has no effect; only then may the
                # same user intent refresh its internally derived Risk version.
                details = await self.protection.get(identity, entry.context)
                current = await self.repository.round(current["round_id"])
                current["cancel_close_request"] = {**request.model_dump(mode="json"), "expected_version": details.session.resource_version}
                await self.repository.transition(current["round_id"], current["state"], current)
                return current
            raise
        # Guardian independently cancels/intake-fences, reconciles and releases.
        # Persisted close request IDs and versions survive response loss.
        return await self.reconcile(current["round_id"])

    async def run_once(self, *, include_exchange=True, keys=None):
        from .runtime_diagnostics import exception_evidence, record_runtime_error
        if self.imports is not None:
            await self.imports.run_once(keys=keys)
        if self.new_entry_enabled:
            await self.grants.schedule_confirmed(keys=keys)
        async def grant(identity):
            try:
                await self.advance_daily(identity)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = getattr(exc, "code", "DAILY_ENTRY_UNAVAILABLE")
                await record_runtime_error(self.repository, exc, 'daily_entry', grant_id=identity)
                await self.grants.record_check(identity, reason=code)
                logging.getLogger(__name__).warning("Daily-first grant %s remains pending: %s", identity, code)
        async def control(identity):
            try:
                await self.process_control(identity)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                current = await self.controls.get(identity)
                if current["phase"] in {"SUCCEEDED", "FAILED"}:
                    return
                code = getattr(exc, "code", "LOCAL_CONTROL_UNAVAILABLE")
                current["reasons"] = [code]
                current["exception"] = exception_evidence(exc)
                # Explicit input/CAS/policy rejections have no new send effect.
                # Unavailable or changed reconciliation retains the same IDs.
                if code in {"VERSION_CONFLICT", "PRICE_POLICY_EXCEEDED", "REPRICE_QUOTE_UNKNOWN",
                            "REPLACE_ALREADY_REQUESTED", "ORDER_ALREADY_TERMINAL", "ENTRY_ALREADY_FILLED",
                            "ENTRY_REPLACEMENT_BLOCKED", "PROTECTION_CLOSED", "STOP_LOOSENING_FORBIDDEN", "ROUND_CANCEL_PENDING",
                            "WRITER_LEASE_BUSY", "WRITER_LEASE_VERSION_CONFLICT",
                            "CONFIRMED_RISK_FLOOR", "TRAIL_CHECKPOINT_PROTECTED", "EXIT_OBJECT_CHANGED",
                            "EXIT_AMENDMENT_UNAVAILABLE", "EXIT_RULE_INVALID", "EXIT_RULE_REQUIRED",
                            "LIFECYCLE_REVISION_STALE", "LIFECYCLE_REVISION_CONFLICT", "LIFECYCLE_ALLOCATION_INVALID",
                            "LIFECYCLE_ALLOCATION_UNSUPPORTED", "LIFECYCLE_LOT_UNAVAILABLE"}:
                    current["phase"] = "FAILED"
                await self.controls.save(current)
                logging.getLogger(__name__).warning("Local control %s remains %s: %s", identity, current["phase"], code)
        async def round_(identity):
            try:
                await self.advance(identity)
                await self.reconcile(identity)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # One unavailable round must not stop other baskets. Never
                # reinterpret a lost preparation/intake response as no effect.
                code = getattr(exc, "code", "LOCAL_OPENING_UNAVAILABLE")
                current = await self.repository.round(identity)
                if current["state"] in {"PREPARING", "OPEN_REQUESTED"}:
                    current["reasons"] = [code]
                if current["state"] not in {"CLOSED", "CANCELED"}:
                    # Preserve Risk's last state and reasons. A failed read is
                    # a Local observation failure, not a new protection state.
                    current["local_observation"] = {**(current.get("local_observation") or {}),
                        "last_attempt_at": utc_string(datetime.now(timezone.utc)), "last_error": code,
                        "exception": exception_evidence(exc)}
                    await self.repository.transition(identity, current["state"], current)
                logging.getLogger(__name__).warning("Local round %s remains pending: %s", identity, code)

        async def limited(operation, identity):
            async with self.worker_slots:
                await operation(identity)

        # Pending round recovery and controls must not wait for every unrelated
        # daily grant's native Account/Market collection before making progress.
        jobs = [(round_, identity) for identity in await self.repository.pending(keys=keys)]
        jobs += [(control, identity) for identity in await self.controls.pending(keys=keys)]
        jobs += [(grant, identity) for identity in await self.grants.pending(keys=keys)]
        await asyncio.gather(*(limited(operation, identity) for operation, identity in jobs))
        if include_exchange:
            await self.run_exchange_once()

    async def run_exchange_once(self, *, include_inbox=True):
        if include_inbox and self.inbox_pull is not None:
            await self.inbox_pull.run_once()
        if self.delivery is not None:
            await self.delivery.run_once()
        if self.research is not None:
            await self.research.run_once()

    async def reconcile(self, round_id):
        from ati_shared_sdk.common.options.protection import ProtectionDetails
        current = await self.repository.round(round_id)
        if current["state"] in {"PREPARING", "OPEN_REQUESTED", "BLOCKED", "CLOSED", "CANCELED"} or self.protection is None:
            return current
        entry = OptionEntryRequest.model_validate(current["entry_request"])
        prepared = OptionEntryPrepared.model_validate(current["preparation"]).check(entry)
        identity = prepared.protection.session.protection_session_id
        await self.guard.guard(entry.context)
        details = ProtectionDetails.model_validate((await self.protection.get(identity, entry.context)).model_dump(mode="json"))
        require(details.spec == entry.spec and details.session.round_id == round_id
                and details.session.execution_target == entry.context and details.session.protection_session_id == identity,
                "PROTECTION_SCOPE_CHANGED", "Risk returned another protected round.")
        await self.guard.guard(entry.context)
        if details.orders_evidence is not None:
            current["entry_counted"] = any(not fill.is_bust and fill.contracts for fill in details.orders_evidence.opening_fills)
        state = "OPEN_ACCEPTED" if details.session.status == "PREPARED" else details.session.status
        if state == "CLOSED":
            require(details.terminal_receipt is not None and details.session.active_close_group_id is None,
                    "ROUND_TERMINAL_PROOF_REQUIRED", "Closure requires Risk's retained terminal reconciliation.")
            proof = details.terminal_receipt
            if not any(not fill.is_bust and fill.contracts for fill in proof.orders.opening_fills):
                current["entry_counted"] = False
                current["grant"]["status"] = "REVOKED"
        expected = current["state"]
        observed_at = utc_string(datetime.now(timezone.utc))
        current.update(state=state, protection=details.model_dump(mode="json"), reasons=details.health_reasons)
        current["local_observation"] = dict(last_attempt_at=observed_at, last_successful_at=observed_at, last_error=None)
        await self.repository.transition(round_id, expected, current)
        return await self.repository.round(round_id)

