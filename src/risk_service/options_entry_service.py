"""Read-only entry assessment and atomic preparation using Risk-owned policies."""

from datetime import datetime, timezone, timedelta
from uuid import uuid4
import logging

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_authorization import ProtectionEntryAuthorization, option_reservation_id
from ati_shared_sdk.common.options.entry_risk import (
    OptionEntryDecision, OptionEntryEvidence, OptionEntryPolicyEvidence, OptionEntryRequest, assess_entry, entry_evidence_expiry,
)
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exposure import AccountExposureClaim
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim

from .exposure_repository import ExposureRequest
from .exposure_service import ExposureService
from .options_entry_policies import OptionEntryPolicies


class OptionEntryService:
    def __init__(self, guardian, *, policies):
        self.guardian, self.policies = guardian, policies
        guardian.entry_policy_provider = policies

    @property
    def repository(self):
        return self.guardian.repository

    async def evidence(self, request):
        self.guardian.require_new_entry()
        target, spec = request.context, request.spec
        activation = getattr(self.guardian, "admission_activation", None)
        if activation is not None:
            from .exposure_repository import AccountScope
            scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
            async with self.repository.exposure.sessions() as session:
                budget = await self.repository.exposure._row(session,
                    "SELECT profile_id,generation,options_enabled FROM account_exposure_budget WHERE account_key=:key", {"key": scope.key})
            if budget is None or not budget["options_enabled"] or (budget["profile_id"], budget["generation"]) != (target.profile_id, target.expected_generation):
                from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
                await activation.activate(AccountAdmissionActivate(context=target, command_id="option-account-" + digest(target.model_dump(mode="json"))))
        require(self.guardian.account is not None and self.guardian.market is not None,
                "ENTRY_INPUTS_UNAVAILABLE", "Independent Account and Market services are required.")
        policy = OptionEntryPolicyEvidence.model_validate((await self.policies.policy(request)).model_dump(mode="json"))
        calendar = await self.guardian.market.calendar(OptionMarketCalendarQuery(context=target, legs=spec.legs,
            bindings=spec.bindings, trade_date=spec.entry_policy.trade_date))
        model = None
        if request.model_policy is not None:
            from .options_model_entry import collect_model_evidence
            model = await collect_model_evidence(self,request,policy)
            market = model.inputs.market
        else:
            market = await self.guardian.market.snapshot(OptionMarketQuery(context=target, legs=spec.legs, bindings=spec.bindings,
                purpose="ENTRY", max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms))
        # Qualification may exceed the account freshness window. Collect the
        # account after the quote snapshot, immediately before assessment.
        account = await self.guardian.account.snapshot(target, refresh=True)
        self.guardian.require_new_entry()
        now = datetime.now(timezone.utc)
        metrics = assess_entry(request, account, market, calendar, policy, now=now,model=model)
        expiry = entry_evidence_expiry(request, account, market, calendar, policy,model)
        wire = dict(request=request.model_dump(mode="json"), account=account.model_dump(mode="json"), market=market.model_dump(mode="json"),
            calendar=calendar.model_dump(mode="json"), policy=policy.model_dump(mode="json"), metrics=metrics.model_dump(mode="json"),
            evaluated_at=utc_string(now), expires_at=utc_string(expiry))
        if model is not None:
            wire["model"]=model.model_dump(mode="json")
        return OptionEntryEvidence.model_validate({**wire, "evidence_hash": digest(wire)})

    async def replace(self, request):
        from .options_entry_replacement import replace_entry
        return await replace_entry(self, request)

    async def evaluate(self, request):
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        require(request.replacement is None, "ENTRY_REPLACEMENT_PROOF_REQUIRED", "Replacement terms are derived by Risk from Orders reconciliation.")
        try:
            evidence = await self.evidence(request)
            await self.repository.exposure.evaluate_requirements(evidence.account, evidence.metrics)
            return OptionEntryDecision(request_hash=digest(request.model_dump(mode="json")), allowed=True, reasons=[], evidence=evidence)
        except OptionDomainError as exc:
            logging.getLogger(__name__).warning("Option entry assessment blocked: %s: %s", exc.code, str(exc))
            return OptionEntryDecision(request_hash=digest(request.model_dump(mode="json")), allowed=False, reasons=[exc.code], evidence=None)

    def public_receipt(self, request, receipt):
        return dict(request_hash=digest(request.model_dump(mode="json")),
            reservation=ExposureService.wire(receipt["reservation"], request.context), protection=receipt["protection"])

    async def previous(self, request):
        async with self.repository.sessions() as session:
            saved = await self.repository.exposure._row(session, """SELECT * FROM option_protection_command
                WHERE account_key=:key AND command_id=:id""", {"key": account_key(request.context), "id": request.command_id})
        if saved is None:
            return None
        payload = strict_json_loads(saved["request_payload"])
        require(saved["operation"] == "PREPARE" and payload.get("entry_request") == request.model_dump(mode="json")
                and saved["request_hash"] == digest(request.model_dump(mode="json")),
                "IDEMPOTENCY_CONFLICT", "This command already prepared another entry.")
        receipt = strict_json_loads(saved["receipt"])
        require(saved["receipt_hash"] == digest(receipt), "PROTECTION_STATE_CONFLICT", "The preparation receipt changed.")
        return self.public_receipt(request, receipt)

    async def prepare(self, request):
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        require(request.assessment_phase=="ENTRY","PLAN_REVIEW_READ_ONLY","Plan review cannot prepare an opening.")
        require(request.replacement is None, "ENTRY_REPLACEMENT_PROOF_REQUIRED", "Replacement terms are derived by Risk from Orders reconciliation.")
        previous = await self.previous(request)
        if previous is not None:
            return previous
        self.guardian.require_new_entry()
        target, spec, guardian = request.context, request.spec, self.guardian
        identity = self.repository.session_id(target, request.round_id)
        evidence = await self.evidence(request) if request.model_policy is not None else None
        lease = await guardian._orders().claim_writer(identity, WriterLeaseClaim(context=target,
            guardian_instance_id=guardian.instance_id, command_id="prepare-" + str(uuid4())))
        if evidence is None:
            evidence = await self.evidence(request)
        metrics, account, market = evidence.metrics, evidence.account, evidence.market
        expires = utc_string(min(utc_datetime(evidence.evaluated_at) + timedelta(seconds=30),
            utc_datetime(spec.entry_policy.entry_deadline), utc_datetime(evidence.calendar.entry_deadline),
            utc_datetime(evidence.policy.expires_at), utc_datetime(lease.expires_at)))
        group = dict(order_group_id=request.order_group_id, intent_id=request.intent_id, command_id=request.command_id,
            basket_id=spec.basket_id, round_id=request.round_id, plan_hash=content_hash("OptionExecutionSpec", spec.model_dump(mode="json")),
            execution_target=target.model_dump(mode="json"), action="OPEN", groups=spec.groups,
            legs=[dict(leg_id=leg.leg_id, contract_id=leg.contract.contract_id, ratio_qty=abs(leg.ratio), side="BUY" if leg.ratio > 0 else "SELL",
                position_intent="BUY_TO_OPEN" if leg.ratio > 0 else "SELL_TO_OPEN") for leg in spec.legs],
            signed_limit=metrics.signed_entry_price, time_in_force=spec.order_policy.time_in_force,
            reservation_id=option_reservation_id(target, request.command_id), protection_session_id=identity,
            guardian_epoch=lease.guardian_epoch, close_permit_id=None, status="PENDING")
        wire = dict(order_group=group, bindings=[binding.model_dump(mode="json") for binding in spec.bindings],
            quote_snapshot_hash=market.snapshot_hash, expires_at=expires, closing_lot_allocations=[], payload_hash="0" * 64)
        wire["payload_hash"] = content_hash("OptionOrderGroupCommand", wire)
        command = OptionOrderGroupCommand.model_validate(wire)
        claim = AccountExposureClaim(execution_target=target, owner_domain="OPTIONS", owner_id=request.round_id,
            command_id=request.command_id, opening_or_reducing="OPENING", required_cash=metrics.required_cash,
            required_buying_power=metrics.required_buying_power, incremental_max_loss_cash=metrics.incremental_max_loss_cash,
            contract_deltas=[dict(instrument_id=leg.contract.contract_id, asset_class="US_OPTION", signed_quantity=str(spec.groups * leg.ratio))
                for leg in spec.legs], estimation_source="option-entry-bounds-v1", estimation_as_of=evidence.evaluated_at,
            broker_snapshot_id=account.observation.snapshot_id, expires_at=expires)
        estimate = ExposureRequest(account=ExposureService.scope(target), profile_id=target.profile_id, expected_generation=target.expected_generation,
            command_id=request.command_id, owner_domain="OPTIONS", owner_id=request.round_id, order_payload_hash=command.payload_hash,
            required_bp_cash=metrics.required_buying_power, required_cash=metrics.required_cash, incremental_risk_cash=metrics.incremental_max_loss_cash,
            estimation_source=claim.estimation_source, snapshot_id=account.observation.snapshot_id, account_checkpoint=account.checkpoint, source_claim=claim)
        authority = ProtectionEntryAuthorization(command=command, claim_hash=digest(claim.model_dump(mode="json")), market=market, risk_evidence=evidence)
        receipt = await self.repository.prepare(estimate, spec, orders_checkpoint=account.ownership.checkpoint, lease=lease,
            entry_authorization=authority, account_evidence=account, entry_request=request)
        return self.public_receipt(request, receipt)

    async def outcome(self, request, *, cancel=False):
        from .options_entry_resolution import outcome
        request = OptionEntryRequest.model_validate(request.model_dump(mode="json"))
        require(request.replacement is None, "ENTRY_REPLACEMENT_PROOF_REQUIRED", "Only original entries use preparation resolution.")
        require(request.assessment_phase=="ENTRY","PLAN_REVIEW_READ_ONLY","Only an entry request can resolve preparation.")
        return (await outcome(self, request, cancel=cancel)).model_dump(mode="json")
