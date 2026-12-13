"""One durable account admission ledger for legacy, manual and option entries.

All mutations lock the same stable broker/environment/account row. No lock is
held across service or broker calls. This repository is internal to Risk;
Account/Orders evidence must be authenticated before calling it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Callable, Literal
from uuid import uuid4
from contextlib import asynccontextmanager
from copy import copy
from hashlib import sha256
from ati_shared_sdk.common.change_workers import notify_committed

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, model_serializer

from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.guarded_dispatch import DispatchAuthorization
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.exposure import AccountExposureClaim
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.entry_authorization import option_reservation_id
from ati_shared_sdk.common.options.delivery_close import DeliveryReductionEvidence, require_delivery_account


def retained_account_sequence(raw, expected_hash, target):
    """An old checkpoint supplies only its hash-bound sequence, never admission.

    Provider quality classifications can evolve after this immutable record was
    stored. The incoming account proof is still validated with the full current
    contract before this comparison; no old balance/permission is reused.
    """
    from ati_shared_sdk.common.options.models import ExecutionTarget
    require(isinstance(raw,dict) and digest(raw)==expected_hash,
        'ACCOUNT_BUDGET_EVIDENCE_MISMATCH','Retained Account proof changed.')
    old=ExecutionTarget.model_validate(raw['observation']['execution_target'])
    require(account_key(old)==account_key(target),
        'ACCOUNT_BUDGET_EVIDENCE_MISMATCH','Previous checkpoint belongs to another financial ledger.')
    sequence=raw.get('account_sequence')
    require(type(sequence) is int and sequence>=1,'ACCOUNT_BUDGET_EVIDENCE_MISMATCH','Previous account sequence is invalid.')
    return sequence


class AdmissionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class AccountScope(AdmissionModel):
    broker: str = Field(min_length=1, max_length=64, pattern=r"^[A-Z][A-Z0-9_]*$")
    environment: Literal["PAPER", "LIVE"]
    account_id: str = Field(min_length=1, max_length=128)

    @property
    def key(self) -> str:
        return digest([self.broker, self.environment, self.account_id])


class ExposureRequest(AdmissionModel):
    account: AccountScope
    profile_id: str = Field(min_length=1, max_length=128)
    expected_generation: int = Field(ge=1)
    command_id: str = Field(min_length=1, max_length=128)
    owner_domain: Literal["LEGACY", "OPTIONS", "MANUAL"]
    owner_id: str = Field(min_length=1, max_length=128)
    order_payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    required_bp_cash: str
    required_cash: str
    incremental_risk_cash: str
    estimation_source: str = Field(min_length=1, max_length=128)
    snapshot_id: str = Field(min_length=1, max_length=128)
    account_checkpoint: str = Field(min_length=1, max_length=128)
    source_claim: AccountExposureClaim | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_request(self, handler):
        result = handler(self)
        if self.source_claim is None:
            result.pop("source_claim", None)
        return result

    @field_validator("required_bp_cash", "required_cash", "incremental_risk_cash")
    @classmethod
    def exact_cash(cls, value):
        decimal = decimal_value(value)
        require(decimal >= 0, "EXPOSURE_ESTIMATE_INVALID", "Exposure estimates cannot be negative.")
        return decimal_string(decimal)

    @model_validator(mode="after")
    def nonzero_estimate(self):
        reducing = self.source_claim is not None and self.source_claim.opening_or_reducing == "REDUCING"
        require(reducing or any(decimal_value(getattr(self, name)) > 0 for name in
                    ("required_bp_cash", "required_cash", "incremental_risk_cash")),
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "Opening exposure cannot use an all-zero estimate.")
        if self.source_claim is not None:
            claim = self.source_claim
            require(not reducing or claim.reduction_ref is not None, "EXPOSURE_REDUCTION_REQUIRES_OWNERSHIP", "Reduction uses a verified owned-quantity path.")
            require((claim.execution_target.broker, claim.execution_target.environment, claim.execution_target.account_id,
                claim.execution_target.profile_id, claim.execution_target.expected_generation, claim.command_id,
                claim.owner_domain, claim.owner_id, claim.required_cash, claim.required_buying_power,
                claim.incremental_max_loss_cash, claim.estimation_source, claim.broker_snapshot_id) ==
                (self.account.broker, self.account.environment, self.account.account_id, self.profile_id, self.expected_generation,
                 self.command_id, self.owner_domain, self.owner_id, self.required_cash, self.required_bp_cash,
                 self.incremental_risk_cash, self.estimation_source, self.snapshot_id),
                "EXPOSURE_ESTIMATE_INVALID", "Retained claim differs from the budget request.")
        return self


class AccountBudgetSnapshot(AdmissionModel):
    account: AccountScope
    profile_id: str = Field(min_length=1, max_length=128)
    generation: int = Field(ge=1)
    snapshot_id: str = Field(min_length=1, max_length=128)
    broker_snapshot_id: str | None = Field(default=None, min_length=1, max_length=128)
    checkpoint: str = Field(min_length=1, max_length=128)
    as_of: datetime
    free_bp_cash: str
    cash_available: str
    open_risk_cash: str
    max_open_risk_cash: str
    bp_limit_cash: str
    complete: bool
    unresolved_orders: int = Field(ge=0)
    unallocated_positions: int = Field(ge=0)
    all_order_writers_admission_version: int = Field(ge=0)
    options_enabled: bool
    global_halt: bool

    @model_serializer(mode="wrap")
    def preserve_legacy_snapshot(self, handler):
        result = handler(self)
        if self.broker_snapshot_id is None:
            result.pop("broker_snapshot_id", None)
        return result

    @field_validator("free_bp_cash", "cash_available", "open_risk_cash", "max_open_risk_cash", "bp_limit_cash")
    @classmethod
    def exact_cash(cls, value):
        decimal = decimal_value(value)
        require(decimal >= 0, "ACCOUNT_SNAPSHOT_INVALID", "Budget fields must be nonnegative.")
        return decimal_string(decimal)

    @field_validator("as_of")
    @classmethod
    def aware_time(cls, value):
        require(value.tzinfo is not None, "TIME_INVALID", "Account time must be timezone aware.")
        return value.astimezone(timezone.utc)


class ExposureRepository:
    def __init__(self, session_factory: Callable, *, clock: Callable[[], datetime] | None = None):
        self.sessions = session_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.admission_policies = None

    def _now(self) -> datetime:
        now = self.clock()
        require(now.tzinfo is not None, "TIME_INVALID", "Admission clock must be timezone aware.")
        return now.astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    async def _row(session, sql, params):
        result = await session.execute(sql, params)
        row = result.mappings().first()
        return dict(row) if row is not None else None

    async def _lock(self, session, account_key):
        budget = await self._row(session, "SELECT * FROM account_exposure_budget WHERE account_key=:key FOR UPDATE", {"key": account_key})
        require(budget is not None, "ACCOUNT_ADMISSION_UNAVAILABLE", "Account budget has not been reconciled.")
        budget['_limits'] = await self._row(session, 'SELECT * FROM account_exposure_limits WHERE account_key=:key', {'key': account_key})
        return budget

    async def public_command(self, account, command_id, operation, request, callback):
        """Command receipt, financial mutation and outbox share one transaction.

        All remote proofs must be fetched before entering this boundary.
        A repeated command returns the original receipt, not a renewed permit.
        """
        request_hash = digest(request)
        async with self.sessions() as session:
            if operation == 'LIMITS':
                # Settings may precede reconciliation. This dormant lock row
                # grants no trading authority and never changes an existing
                # generation, certification, halt or admission proof.
                await session.execute("""INSERT INTO account_exposure_budget
                    (account_key,broker,environment,account_id)
                    VALUES (:key,:broker,:environment,:account_id)
                    ON DUPLICATE KEY UPDATE account_key=account_key""",
                    {"key": account.key, **account.model_dump()})
            await self._lock(session, account.key)
            previous = await self._row(session, """SELECT * FROM risk_exposure_command
                WHERE account_key=:key AND command_id=:command""", {"key": account.key, "command": command_id})
            if previous:
                require(previous["operation"] == operation and previous["request_hash"] == request_hash,
                        "IDEMPOTENCY_CONFLICT", "Exposure command is permanently bound to its original operation and contents.")
                result = strict_json_loads(previous["receipt"])
                require(digest(result) == previous["receipt_hash"], "EXPOSURE_RECEIPT_CONFLICT", "Exposure command receipt changed.")
                return result
            @asynccontextmanager
            async def same_session():
                yield session
            bound = copy(self)
            bound.sessions = same_session
            result = await callback(bound)
            await session.execute("""INSERT INTO risk_exposure_command
                (account_key,command_id,operation,request_hash,receipt_hash,receipt,created_at)
                VALUES (:key,:command,:operation,:request_hash,:receipt_hash,:receipt,:now)""",
                {"key": account.key, "command": command_id, "operation": operation, "request_hash": request_hash,
                 "receipt_hash": digest(result), "receipt": canonical_bytes(result).decode(), "now": self._now()})
            return result

    async def command_receipt(self, account, command_id, operation, request):
        async with self.sessions() as session:
            await self._lock(session, account.key)
            result = await self._row(session, "SELECT * FROM risk_exposure_command WHERE account_key=:key AND command_id=:command",
                                    {"key": account.key, "command": command_id})
            if result is None:
                return None
            require(result["operation"] == operation and result["request_hash"] == digest(request),
                    "IDEMPOTENCY_CONFLICT", "Exposure command has different contents.")
            receipt = strict_json_loads(result["receipt"])
            require(digest(receipt) == result["receipt_hash"], "EXPOSURE_RECEIPT_CONFLICT", "Exposure command receipt changed.")
            return receipt

    async def verify_account_evidence(self, evidence: AccountEvidenceSnapshot, *, reducing=False, delivery_evidence=None, options_only=False):
        """Compare a remotely collected proof inside the financial transaction.

        A caller in public_command uses the bound repository, so this check and
        the subsequent mutation hold the same account row lock. No remote I/O.
        """
        evidence = AccountEvidenceSnapshot.model_validate(evidence.model_dump(mode="json"))
        target = evidence.observation.execution_target
        scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
        async with self.sessions() as session:
            budget = await self._lock(session, scope.key)
            self._ready(budget, self._now(), reducing=reducing, delivery_evidence=delivery_evidence, options_only=options_only)
            evidence.require_fresh(self.clock())
            if isinstance(delivery_evidence, DeliveryReductionEvidence):
                require_delivery_account(evidence, delivery_evidence, now=self.clock())
            elif not options_only:
                require(evidence.complete, "ACCOUNT_RECONCILIATION_REQUIRED", "Account evidence has unresolved exposure or permissions.")
            observation = evidence.observation
            require((budget["account_checkpoint"], budget.get("broker_snapshot_id") or budget["snapshot_id"]) ==
                    (evidence.checkpoint, observation.snapshot_id),
                    "ACCOUNT_CHECKPOINT_CHANGED", "Installed budget and independent Account proof differ.")
            require(observation.option_buying_power is not None and
                    Decimal(str(budget["free_bp_cash"])) == decimal_value(observation.option_buying_power) and
                    Decimal(str(budget["cash_available"])) == decimal_value(observation.cash_available),
                    "ACCOUNT_BUDGET_EVIDENCE_MISMATCH", "Installed financial amounts differ from Account evidence.")

    async def _event(self, session, account_key, aggregate_id, event_type, payload):
        encoded = canonical_bytes(payload)
        await session.execute("""INSERT INTO risk_exposure_outbox
            (event_id,account_key,aggregate_id,event_type,payload_hash,payload,created_at)
            VALUES (:id,:key,:aggregate,:kind,:hash,:payload,:now)""",
            {"id": str(uuid4()), "key": account_key, "aggregate": aggregate_id, "kind": event_type,
             "hash": sha256(encoded).hexdigest(), "payload": encoded.decode(), "now": self._now()})
        if event_type == 'ACCOUNT_CHECKPOINT':
            notify_committed(session, 'risk.options.authority', account_key)

    async def authorize_dispatch(self, request, evidence, *, reduction_evidence=None):
        """Fresh read under the budget lock; never replay a claim-command receipt."""
        intent, target = request.intent, request.context
        scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
        async with self.sessions() as session:
            budget = await self._lock(session, scope.key)
            @asynccontextmanager
            async def same_session():
                yield session
            bound = copy(self)
            bound.sessions = same_session
            stored = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id",
                                     {"key": scope.key, "id": intent.reservation_id})
            require(stored is not None, "RESERVATION_NOT_FOUND", "Dispatch reservation is missing.")
            reducing = self._reduction(stored, reduction_evidence)
            await bound.verify_account_evidence(evidence, reducing=reducing, delivery_evidence=reduction_evidence)
            await self._stock_close_capacity(session, budget, self._read(stored)['source_claim'])
            await self._check_pending_limits(session, budget, reducing=reducing)
            stored = self._read(stored)
            claim = AccountExposureClaim.model_validate(stored["source_claim"])
            require(stored["status"] == "COMMITTED" and stored["owner_domain"] in {"LEGACY", "MANUAL"} and
                    stored["bound_legacy_order_id"] == str(intent.order_id) and stored["bound_order_group_id"] is None and
                    stored["resource_version"] == intent.reservation_version and
                    (claim.execution_target, claim.command_id, stored["claim_hash"], stored["order_payload_hash"], stored["account_checkpoint"], claim.expires_at) ==
                    (target, intent.command_id, intent.claim_hash, intent.order_payload_hash, intent.account_checkpoint, intent.expires_at),
                    "DISPATCH_AUTHORIZATION_INVALID", "Risk has not committed this exact order and claim.")
            require(evidence.checkpoint == intent.account_checkpoint, "ACCOUNT_CHECKPOINT_CHANGED", "Dispatch checkpoint is no longer current.")
            # Orders and Runner validate this short-lived proof against the
            # shared database clock. A different host clock can otherwise make
            # a just-issued authorization appear to be in the future.
            clock = await self._row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
            now = clock['now'].replace(tzinfo=timezone.utc)
            valid_until = min(now + timedelta(seconds=2), utc_datetime(intent.expires_at),
                budget["as_of"].replace(tzinfo=timezone.utc) + timedelta(seconds=5),
                utc_datetime(evidence.capabilities.valid_until),
                *(utc_datetime(value) + timedelta(seconds=5) for value in (
                    evidence.observation.as_of, evidence.ownership.as_of,
                    *(item.broker_as_of for item in evidence.observation.positions))))
            require(now < valid_until, "DISPATCH_AUTHORIZATION_EXPIRED", "No current account/estimate validity remains.")
            return DispatchAuthorization(authority="RISK", request_hash=request.request_hash,
                checked_at=utc_string(now), valid_until=utc_string(valid_until))

    @staticmethod
    def _read(row):
        result = dict(row)
        if result.get("source_claim") is not None:
            claim = AccountExposureClaim.model_validate(strict_json_loads(result["source_claim"]))
            source = claim.model_dump(mode="json")
            target = claim.execution_target
            require(digest(source) == result["claim_hash"] and
                    digest([target.broker, target.environment, target.account_id]) == result["account_key"] and
                    (target.profile_id, target.expected_generation, claim.command_id, claim.owner_domain, claim.owner_id) ==
                    (result["profile_id"], result["generation"], result["command_id"], result["owner_domain"], result["owner_id"]) and
                    all(decimal_value(getattr(claim, field)) == Decimal(str(result[column])) for field, column in (
                        ("required_buying_power", "held_bp_cash"), ("required_cash", "held_cash"),
                        ("incremental_max_loss_cash", "held_risk_cash"))),
                    "EXPOSURE_CLAIM_CONFLICT", "Retained exposure claim differs from its account or financial projection.")
            result["source_claim"] = source
        else:
            require(result.get("claim_hash") is None, "EXPOSURE_CLAIM_CONFLICT", "Hashed exposure claim is missing its source.")
        for key in ("held_bp_cash", "held_cash", "held_risk_cash", "remaining_bp_cash", "remaining_cash"):
            result[key] = decimal_string(Decimal(str(result[key])))
        for key in ("created_at", "expires_at"):
            if isinstance(result[key], datetime):
                result[key] = result[key].replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        return result

    async def install_snapshot(self, snapshot: AccountBudgetSnapshot) -> None:
        """Apply verified Account + policy evidence, never browser-provided balances."""
        key = snapshot.account.key
        async with self.sessions() as session:
            # Concurrent first installs also serialize on the unique account row.
            await session.execute("""INSERT INTO account_exposure_budget (account_key,broker,environment,account_id)
                VALUES (:key,:broker,:environment,:account_id) ON DUPLICATE KEY UPDATE account_key=VALUES(account_key)""",
                {"key": key, **snapshot.account.model_dump()})
            current = await self._lock(session, key)
            as_of = snapshot.as_of.replace(tzinfo=None)
            require(as_of <= self._now(), "ACCOUNT_SNAPSHOT_INVALID", "Account snapshot is in the future.")
            require(current["as_of"] is None or as_of >= current["as_of"], "ACCOUNT_SNAPSHOT_STALE", "Account checkpoint cannot move backwards.")
            if current["options_enabled"] and (not snapshot.options_enabled or snapshot.all_order_writers_admission_version < 1):
                active = await self._row(session, """SELECT COUNT(*) AS total FROM account_exposure_claims
                    WHERE account_key=:key AND status IN ('HELD','COMMITTED','REFLECTED')""", {"key": key})
                require(active["total"] == 0, "ACTIVE_EXPOSURE_REQUIRES_ADMISSION",
                        "Coordinated admission must remain enabled while claims or positions are active.")
            if current["snapshot_id"] == snapshot.snapshot_id:
                require(current["snapshot_hash"] == digest(snapshot.model_dump(mode="json")), "CONTENT_HASH_CONFLICT", "Snapshot ID has different contents.")
                return
            await session.execute("""UPDATE account_exposure_budget SET
                profile_id=:profile_id,generation=:generation,snapshot_id=:snapshot_id,broker_snapshot_id=:broker_snapshot_id,snapshot_hash=:snapshot_hash,
                account_checkpoint=:checkpoint,as_of=:as_of,free_bp_cash=:free_bp_cash,cash_available=:cash_available,
                open_risk_cash=:open_risk_cash,max_open_risk_cash=:max_open_risk_cash,bp_limit_cash=:bp_limit_cash,
                complete=:complete,unresolved_orders=:unresolved_orders,unallocated_positions=:unallocated_positions,
                all_order_writers_admission_version=:all_order_writers_admission_version,
                options_enabled=:options_enabled,global_halt=:global_halt,revision=revision+1 WHERE account_key=:key""",
                {**snapshot.model_dump(exclude={"account"}), "key": key, "as_of": as_of,
                 "snapshot_hash": digest(snapshot.model_dump(mode="json")),
                 "broker_snapshot_id": snapshot.broker_snapshot_id or snapshot.snapshot_id})
            await self._event(session, key, key, "ACCOUNT_CHECKPOINT", {"snapshot_id": snapshot.snapshot_id, "checkpoint": snapshot.checkpoint})
            if (bool(current['global_halt']) != snapshot.global_halt or bool(current['options_enabled']) != snapshot.options_enabled
                or any(Decimal(str(current[field])) != decimal_value(getattr(snapshot, field)) for field in
                       ('max_open_risk_cash', 'bp_limit_cash'))):
                notify_committed(session, 'risk.options.budget', key)

    async def refresh_account(self, evidence: AccountEvidenceSnapshot):
        """Refresh observed funds without changing account activation or limits."""
        evidence = AccountEvidenceSnapshot.model_validate(evidence.model_dump(mode="json"))
        target, observation = evidence.observation.execution_target, evidence.observation
        scope = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id)
        proof = evidence.model_dump(mode="json")
        proof_hash = digest(proof)
        async with self.sessions() as session:
            current = await self._lock(session, scope.key)
            evidence.require_fresh(self.clock())
            if current.get("account_evidence") is not None:
                previous_sequence = retained_account_sequence(strict_json_loads(current['account_evidence']),current['account_evidence_hash'],target)
                require(evidence.account_sequence >= previous_sequence,
                        "ACCOUNT_CHECKPOINT_CHANGED", "Account collection sequence cannot move backwards.")
                require(evidence.account_sequence != previous_sequence or proof_hash == current["account_evidence_hash"],
                        "ACCOUNT_BUDGET_EVIDENCE_MISMATCH", "One Account sequence cannot change its proof.")
            # This lock owns both the latest policy fields and the new Account
            # proof. A concurrent halt, limit edit or recovery cannot be lost.
            policy = {name: decimal_string(Decimal(str(current[name]))) for name in
                      ("open_risk_cash", "max_open_risk_cash", "bp_limit_cash")}
            policy.update(all_order_writers_admission_version=current["all_order_writers_admission_version"],
                          options_enabled=bool(current["options_enabled"]), global_halt=bool(current["global_halt"]))
            cash = decimal_value(observation.cash_available)
            bp = None if observation.option_buying_power is None else decimal_value(observation.option_buying_power)
            valid_funds = bp is not None and bp >= 0 and cash >= 0
            observed = min(utc_datetime(value) for value in (observation.as_of, evidence.ownership.as_of,
                *(position.broker_as_of for position in observation.positions)))
            snapshot = AccountBudgetSnapshot(account=scope, profile_id=target.profile_id, generation=target.expected_generation,
                snapshot_id="account_" + digest([proof_hash, policy]), broker_snapshot_id=observation.snapshot_id,
                checkpoint=evidence.checkpoint, as_of=observed,
                free_bp_cash=decimal_string(max(Decimal(0), bp)) if bp is not None else "0",
                cash_available=decimal_string(max(Decimal(0), cash)),
                complete=evidence.complete and valid_funds,
                unresolved_orders=len(evidence.unowned_order_refs),
                unallocated_positions=len(observation.unresolved_positions) + sum(bool(item.blocking_reasons) for item in evidence.position_diffs),
                **policy)
            @asynccontextmanager
            async def same_session():
                yield session
            bound = copy(self)
            bound.sessions = same_session
            await bound.install_snapshot(snapshot)
            await session.execute("""UPDATE account_exposure_budget SET account_evidence=:proof,account_evidence_hash=:hash
                WHERE account_key=:key""", {"key": scope.key, "proof": canonical_bytes(proof).decode(), "hash": proof_hash})
        return evidence

    def _ready(self, budget, now, *, reducing=False, delivery_evidence=None, options_only=False):
        if budget.get("admission_evidence") is not None:
            proof = strict_json_loads(budget["admission_evidence"])
            require(digest(proof) == budget["admission_evidence_hash"], "ADMISSION_EVIDENCE_INVALID", "Account activation proof changed.")
            policy = proof["policy"]
            from .account_settings_admission import is_settings_policy, ready as settings_ready
            if not reducing and is_settings_policy(policy):
                settings_ready(budget, proof, now)
            elif not reducing:
                require(utc_datetime(policy["as_of"]).replace(tzinfo=None) <= now < utc_datetime(policy["expires_at"]).replace(tzinfo=None),
                        "ADMISSION_POLICY_UNAVAILABLE", "Account risk policy needs renewal before new exposure.")
                require(self.admission_policies is not None, "ADMISSION_POLICY_UNAVAILABLE",
                        "New exposure requires the current server account allowlist.")
                scope = AccountScope(broker=budget["broker"], environment=budget["environment"], account_id=budget["account_id"])
                current = self.admission_policies.resolve(scope, now.replace(tzinfo=timezone.utc),
                    **(dict(paper_phase=policy['paper_phase']) if policy.get('paper_phase') else {}))
                require(current.model_dump(mode="json") == policy, "ADMISSION_POLICY_CONFLICT",
                        "The active account policy no longer matches the current server allowlist.")
        require(not budget.get("option_recovery_required", False), "ACCOUNT_RECOVERY_REQUIRED", "Late option exposure must be reconciled before new entry.")
        require(budget["options_enabled"], "ACCOUNT_OPTIONS_DISABLED", "Coordinated admission is not enabled for this account.")
        require(budget["all_order_writers_admission_version"] >= 1, "ADMISSION_WRITERS_INCOMPLETE", "Not all account order writers use admission.")
        delivery_review = False
        if isinstance(delivery_evidence, DeliveryReductionEvidence):
            evidence = ExposureRepository._installed_delivery_account(budget, delivery_evidence, now)
            delivery_review = evidence.observation.option_buying_power is not None and decimal_value(evidence.observation.option_buying_power) >= 0 \
                and decimal_value(evidence.observation.cash_available) >= 0
        if not options_only:
            require((budget["complete"] or delivery_review) and budget["unresolved_orders"] == 0 and budget["unallocated_positions"] == 0,
                    "ACCOUNT_RECONCILIATION_REQUIRED", "Unresolved account risk blocks new entry.")
        require(reducing or not budget["global_halt"], "ACCOUNT_HALTED", "Account has halted new exposure.")
        require(budget["as_of"] is not None and timedelta(0) <= now - budget["as_of"] <= timedelta(seconds=5),
                "ACCOUNT_SNAPSHOT_STALE", "Account snapshot must be at most five seconds old.")

    @staticmethod
    def _installed_delivery_account(budget, proof, now):
        require(budget.get('account_evidence') is not None, 'ACCOUNT_EVIDENCE_UNAVAILABLE', 'Delivery exit requires retained Account evidence.')
        wire = strict_json_loads(budget['account_evidence'])
        require(digest(wire) == budget['account_evidence_hash'], 'ACCOUNT_BUDGET_EVIDENCE_MISMATCH', 'Retained Account evidence changed.')
        evidence = AccountEvidenceSnapshot.model_validate(wire)
        require(evidence.checkpoint == budget['account_checkpoint'], 'ACCOUNT_CHECKPOINT_CHANGED', 'Installed Account evidence differs from the budget.')
        require_delivery_account(evidence, proof, now=now.replace(tzinfo=timezone.utc), inventory=False)
        return evidence

    async def _stock_close_capacity(self, session, budget, source):
        """Shared native-stock capacity includes other pending admitted closes."""
        claim = AccountExposureClaim.model_validate(source) if source else None
        if claim is None or claim.opening_or_reducing != 'REDUCING':
            return
        records = (await session.execute('''SELECT source_claim FROM account_exposure_claims WHERE account_key=:key
            AND (status='COMMITTED' OR (status='HELD' AND expires_at>:now)) LIMIT 10001''',
            {'key': budget['account_key'], 'now': self._now()})).mappings().all()
        require(len(records) <= 10000, 'OWNERSHIP_EVIDENCE_LIMIT', 'Admitted stock closes exceed their evidence bound.')
        claims = [AccountExposureClaim.model_validate(strict_json_loads(item['source_claim'])) for item in records if item['source_claim']]
        instrument = claim.contract_deltas[0].instrument_id
        closes = [item for item in claims if item.opening_or_reducing == 'REDUCING' and len(item.contract_deltas) == 1
                  and item.contract_deltas[0].instrument_id == instrument and item.command_id != claim.command_id]
        if claim.estimation_source != 'delivery-owned-close-v1' and not any(item.estimation_source == 'delivery-owned-close-v1' for item in closes):
            return
        wire = strict_json_loads(budget.get('account_evidence') or '{}')
        require(digest(wire) == budget.get('account_evidence_hash'), 'ACCOUNT_EVIDENCE_UNAVAILABLE', 'Stock capacity requires retained Account evidence.')
        evidence = AccountEvidenceSnapshot.model_validate(wire)
        stocks = evidence.observation.stock_inventory
        require(stocks is not None and stocks.complete and not stocks.reason_codes
                and 0 <= (self.clock() - utc_datetime(stocks.as_of)).total_seconds() <= 5,
                'STOCK_INVENTORY_UNAVAILABLE', 'Native stock capacity must be complete and current.')
        native = next((decimal_value(item.signed_quantity) for item in stocks.positions if item.instrument_id == instrument), Decimal(0))
        quantities = [decimal_value(item.contract_deltas[0].signed_quantity) for item in closes + [claim]]
        require(all(native * quantity < 0 for quantity in quantities) and sum(abs(quantity) for quantity in quantities) <= abs(native),
                'DELIVERY_REDUCE_ONLY_REQUIRED', 'Concurrent admitted stock exits exceed the current native inventory.')

    @staticmethod
    def _capacity(budget, totals, bp, cash, risk, *, reducing=False, options_only=False):
        limits = budget if reducing else budget.get('_limits') or budget
        maximum_risk = limits['max_open_risk_cash']
        maximum_bp = limits['bp_limit_cash']
        with localcontext() as context:
            context.prec = 160
            require(totals["bp"] + bp <= min(budget["free_bp_cash"], maximum_bp), "ACCOUNT_BP_EXCEEDED", "Shared account buying power is insufficient.")
            require(totals["cash"] + cash <= budget["cash_available"], "ACCOUNT_CASH_EXCEEDED", "Shared account cash is insufficient.")
            baseline = Decimal(0) if options_only else budget['open_risk_cash']
            require((reducing and risk == 0) or totals["risk"] + risk + baseline <= maximum_risk, "ACCOUNT_RISK_EXCEEDED", "Product risk budget is insufficient.")

    def _reduction(self, stored, proof):
        source = stored.get("source_claim")
        if isinstance(source, str):
            source = strict_json_loads(source)
        claim = AccountExposureClaim.model_validate(source) if source is not None else None
        if claim is None or claim.opening_or_reducing != "REDUCING":
            require(proof is None, "CASH_OWNERSHIP_INVALID", "Opening cannot use a closing proof.")
            return False
        require(proof is not None and proof.query.context == claim.execution_target
                and proof.query.reduction_ref == claim.reduction_ref
                and proof.allocation.order_payload_hash == stored["order_payload_hash"]
                and utc_datetime(proof.checked_at) <= self.clock() < utc_datetime(proof.checked_at) + timedelta(seconds=2),
                "CASH_OWNERSHIP_INVALID", "Reduction requires a current independent Orders allocation.")
        return True

    async def evaluate_requirements(self, evidence, metrics):
        """Collect the observed budget and check capacity under one account lock."""
        target = evidence.observation.execution_target
        key = AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id).key
        async with self.sessions() as session:
            budget = await self._lock(session, key)
            @asynccontextmanager
            async def bound_session():
                yield session
            repository = copy(self)
            repository.sessions = bound_session
            await repository.refresh_account(evidence)
            budget = await self._lock(session, key)
            await repository.verify_account_evidence(evidence, options_only=True)
            totals = await self._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
                COALESCE(SUM(remaining_cash),0) AS cash, COALESCE(SUM(held_risk_cash),0) AS risk
                FROM account_exposure_claims WHERE account_key=:key AND owner_domain='OPTIONS' AND
                (status IN ('COMMITTED','REFLECTED') OR (status='HELD' AND expires_at>:now))""", {"key": key, "now": self._now()})
            self._capacity(budget, totals, *(decimal_value(value) for value in
                (metrics.required_buying_power, metrics.required_cash, metrics.incremental_max_loss_cash)), options_only=True)

    async def account_limits(self, target):
        from .account_limits import read_limits
        return await read_limits(self, target)

    async def update_account_limits(self, request):
        from .account_limits import update_limits
        return await update_limits(self, request)

    async def _check_pending_limits(self, session, budget, *, reducing=False, options_only=False):
        if reducing or budget.get('_limits') is None:
            return
        totals = await self._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
            COALESCE(SUM(remaining_cash),0) AS cash, COALESCE(SUM(held_risk_cash),0) AS risk
            FROM account_exposure_claims WHERE account_key=:key AND (:domain IS NULL OR owner_domain=:domain) AND
            (status IN ('COMMITTED','REFLECTED') OR (status='HELD' AND expires_at>:now))""",
            {'key': budget['account_key'], 'now': self._now(), 'domain': 'OPTIONS' if options_only else None})
        self._capacity(budget, totals, Decimal(0), Decimal(0), Decimal(0), options_only=options_only)

    async def reserve(self, request: ExposureRequest, *, reduction_evidence=None) -> dict:
        request = ExposureRequest.model_validate(request.model_dump(mode="json"))
        key = request.account.key
        payload_hash = digest(request.model_dump(mode="json"))
        async with self.sessions() as session:
            budget = await self._lock(session, key)
            existing = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND command_id=:command",
                                       {"key": key, "command": request.command_id})
            if existing is not None:
                require(existing["request_hash"] == payload_hash, "IDEMPOTENCY_CONFLICT", "Command ID already has different admission input.")
                return self._read(existing)
            now = self._now()
            from .paper_option_phase import require_claim_phase
            require_claim_phase(budget,request)
            if request.source_claim is not None:
                require(timedelta(0) <= now - utc_datetime(request.source_claim.estimation_as_of).replace(tzinfo=None) <= timedelta(seconds=5) and
                        now < utc_datetime(request.source_claim.expires_at).replace(tzinfo=None),
                        "EXPOSURE_ESTIMATE_EXPIRED", "A fresh conservative estimate is required.")
            reducing = self._reduction(request.model_dump(mode="json"), reduction_evidence)
            self._ready(budget, now, reducing=reducing, delivery_evidence=reduction_evidence,
                        options_only=request.owner_domain == 'OPTIONS')
            await self._stock_close_capacity(session, budget, request.source_claim.model_dump(mode='json') if request.source_claim else None)
            require((budget.get("broker_snapshot_id") or budget["snapshot_id"]) == request.snapshot_id and budget["account_checkpoint"] == request.account_checkpoint,
                    "ACCOUNT_CHECKPOINT_CHANGED", "Re-evaluate against the current Account checkpoint.")
            # Only HELD, provably unclaimed rows can expire. COMMITTED/REFLECTED never do.
            result = await session.execute("""SELECT * FROM account_exposure_claims
                WHERE account_key=:key AND (:domain IS NULL OR owner_domain=:domain) AND status='HELD' AND expires_at<=:now""",
                {"key": key, "now": now, 'domain': 'OPTIONS' if request.owner_domain == 'OPTIONS' else None})
            for row in result.mappings().all():
                await session.execute("""UPDATE account_exposure_claims SET status='EXPIRED',remaining_bp_cash=0,
                    remaining_cash=0,resource_version=resource_version+1 WHERE reservation_id=:id""", {"id": row["reservation_id"]})
                await self._event(session, key, row["reservation_id"], "RESERVATION_EXPIRED", {"reservation_id": row["reservation_id"]})
            totals = await self._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
                COALESCE(SUM(remaining_cash),0) AS cash, COALESCE(SUM(held_risk_cash),0) AS risk
                FROM account_exposure_claims WHERE account_key=:key AND (:domain IS NULL OR owner_domain=:domain)
                AND status IN ('HELD','COMMITTED','REFLECTED')""",
                {"key": key, 'domain': 'OPTIONS' if request.owner_domain == 'OPTIONS' else None})
            self._capacity(budget, totals, *(decimal_value(getattr(request, field)) for field in
                ("required_bp_cash", "required_cash", "incremental_risk_cash")), reducing=reducing, options_only=request.owner_domain == 'OPTIONS')
            reservation_id = (option_reservation_id(request.source_claim.execution_target, request.command_id)
                if request.owner_domain == "OPTIONS" and request.source_claim is not None else str(uuid4()))
            await session.execute("""INSERT INTO account_exposure_claims
                (reservation_id,account_key,command_id,request_hash,order_payload_hash,owner_domain,owner_id,
                 profile_id,generation,status,held_bp_cash,held_cash,held_risk_cash,remaining_bp_cash,remaining_cash,
                 account_checkpoint,created_at,expires_at,resource_version,source_claim,claim_hash)
                VALUES (:id,:key,:command_id,:request_hash,:order_payload_hash,:owner_domain,:owner_id,
                 :profile_id,:expected_generation,'HELD',:required_bp_cash,:required_cash,:incremental_risk_cash,
                 :required_bp_cash,:required_cash,:account_checkpoint,:now,:expiry,1,:source_claim,:claim_hash)""",
                {**request.model_dump(exclude={"account"}), "id": reservation_id, "key": key,
                 "request_hash": payload_hash, "now": now, "expiry": min(now + timedelta(seconds=30),
                     utc_datetime(request.source_claim.expires_at).replace(tzinfo=None)) if request.source_claim else now + timedelta(seconds=30),
                 "source_claim": canonical_bytes(request.source_claim.model_dump(mode="json")).decode() if request.source_claim else None,
                 "claim_hash": digest(request.source_claim.model_dump(mode="json")) if request.source_claim else None})
            await self._event(session, key, reservation_id, "RESERVATION_HELD", {"reservation_id": reservation_id, "owner_domain": request.owner_domain, "command_id": request.command_id})
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE reservation_id=:id", {"id": reservation_id})
            return self._read(row)

    async def adjust_held(self, reservation_id, request, *, expected_version, previous_claim_hash):
        key = request.account.key
        async with self.sessions() as session:
            budget = await self._lock(session, key)
            now = self._now()
            stored = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id FOR UPDATE",
                {"key": key, "id": reservation_id})
            require(stored is not None, "RESERVATION_NOT_FOUND", "Reservation is not in this account.")
            original = self._read(stored)
            require(stored["status"] == "HELD" and stored["expires_at"] > now
                    and stored["bound_order_group_id"] is None and stored["bound_legacy_order_id"] is None,
                    "EXPOSURE_ADJUSTMENT_FORBIDDEN", "Only an unclaimed, unexpired reservation may be edited.")
            require(stored["resource_version"] == expected_version, "VERSION_CONFLICT", "Reservation version changed.")
            claim, previous = request.source_claim, AccountExposureClaim.model_validate(original["source_claim"])
            require(original["claim_hash"] == previous_claim_hash and previous.opening_or_reducing == "OPENING"
                    and (claim.execution_target, claim.command_id, claim.owner_domain, claim.owner_id, claim.estimation_source) ==
                        (previous.execution_target, previous.command_id, previous.owner_domain, previous.owner_id, previous.estimation_source)
                    and [(item.instrument_id, item.asset_class) for item in claim.contract_deltas] ==
                        [(item.instrument_id, item.asset_class) for item in previous.contract_deltas]
                    and all(decimal_value(item.signed_quantity) * decimal_value(before.signed_quantity) > 0
                            for item, before in zip(claim.contract_deltas, previous.contract_deltas)),
                    "EXPOSURE_ADJUSTMENT_INVALID", "Adjustment cannot change the original account, owner or instruments.")
            require(timedelta(0) <= now - utc_datetime(claim.estimation_as_of).replace(tzinfo=None) <= timedelta(seconds=5)
                    and now < utc_datetime(claim.expires_at).replace(tzinfo=None), "EXPOSURE_ESTIMATE_EXPIRED", "Adjustment needs a fresh estimate.")
            self._ready(budget, now, options_only=request.owner_domain == 'OPTIONS')
            require((budget["account_checkpoint"], budget.get("broker_snapshot_id") or budget["snapshot_id"]) ==
                    (request.account_checkpoint, request.snapshot_id),
                    "ACCOUNT_CHECKPOINT_CHANGED", "Adjustment differs from the current account context or checkpoint.")
            totals = await self._row(session, """SELECT COALESCE(SUM(remaining_bp_cash),0) AS bp,
                COALESCE(SUM(remaining_cash),0) AS cash, COALESCE(SUM(held_risk_cash),0) AS risk FROM account_exposure_claims
                WHERE account_key=:key AND reservation_id<>:id AND (:domain IS NULL OR owner_domain=:domain) AND
                    (status IN ('COMMITTED','REFLECTED') OR (status='HELD' AND expires_at>:now))""",
                {"key": key, "id": reservation_id, "now": now, 'domain': 'OPTIONS' if request.owner_domain == 'OPTIONS' else None})
            self._capacity(budget, totals, *(decimal_value(getattr(request, field)) for field in
                ("required_bp_cash", "required_cash", "incremental_risk_cash")), options_only=request.owner_domain == 'OPTIONS')
            await session.execute("""UPDATE account_exposure_claims SET request_hash=:request_hash,order_payload_hash=:order_hash,
                source_claim=:source,claim_hash=:claim_hash,held_bp_cash=:bp,remaining_bp_cash=:bp,
                held_cash=:cash,remaining_cash=:cash,held_risk_cash=:risk,account_checkpoint=:checkpoint,
                expires_at=:expiry,resource_version=resource_version+1 WHERE reservation_id=:id""",
                dict(id=reservation_id, request_hash=digest(request.model_dump(mode="json")), order_hash=request.order_payload_hash,
                    source=canonical_bytes(claim.model_dump(mode="json")).decode(), claim_hash=digest(claim.model_dump(mode="json")),
                    bp=claim.required_buying_power, cash=claim.required_cash, risk=claim.incremental_max_loss_cash,
                    checkpoint=request.account_checkpoint, expiry=min(now + timedelta(seconds=30), utc_datetime(claim.expires_at).replace(tzinfo=None))))
            await self._event(session, key, reservation_id, "RESERVATION_ADJUSTED",
                {"reservation_id": reservation_id, "previous_claim_hash": previous_claim_hash, "claim_hash": digest(claim.model_dump(mode="json"))})
            return self._read(await self._row(session, "SELECT * FROM account_exposure_claims WHERE reservation_id=:id", {"id": reservation_id}))

    async def get(self, account: AccountScope, reservation_id: str) -> dict | None:
        async with self.sessions() as session:
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id",
                                  {"key": account.key, "id": reservation_id})
            return self._read(row) if row is not None else None

    async def claim(self, account: AccountScope, reservation_id: str, *, expected_version: int,
                    order_id: str, order_payload_hash: str, profile_id: str, generation: int,
                    protection_ready: bool = False, reduction_evidence=None) -> dict:
        """Bind once before any send. OPTIONS requires authenticated PREPARED evidence."""
        require(type(expected_version) is int and expected_version >= 1, "VERSION_CONFLICT", "Expected version must be positive.")
        require(bool(order_id), "ORDER_AUTHORITY_INVALID", "Order identity is required.")
        async with self.sessions() as session:
            budget = await self._lock(session, account.key)
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id",
                                  {"key": account.key, "id": reservation_id})
            require(row is not None, "RESERVATION_NOT_FOUND", "Reservation is not in this account.")
            require(row["order_payload_hash"] == order_payload_hash, "CONTENT_HASH_CONFLICT", "Order differs from risk-approved payload.")
            reducing = self._reduction(row, reduction_evidence)
            column = "bound_order_group_id" if row["owner_domain"] == "OPTIONS" else "bound_legacy_order_id"
            if row["status"] in ("COMMITTED", "REFLECTED"):
                require(row[column] == order_id, "ORDER_AUTHORITY_INVALID", "Reservation is bound to another order.")
                return self._read(row)
            require(row["resource_version"] == expected_version, "VERSION_CONFLICT", "Reservation version changed.")
            require(row["status"] == "HELD" and row["expires_at"] > self._now(), "RESERVATION_EXPIRED", "Only an unexpired HELD claim can be committed.")
            self._ready(budget, self._now(), reducing=reducing, delivery_evidence=reduction_evidence,
                        options_only=row['owner_domain'] == 'OPTIONS')
            await self._stock_close_capacity(session, budget, self._read(row)['source_claim'])
            await self._check_pending_limits(session, budget, reducing=reducing, options_only=row['owner_domain'] == 'OPTIONS')
            require(row["owner_domain"] == "OPTIONS" or budget["account_checkpoint"] == row["account_checkpoint"], "ACCOUNT_CHECKPOINT_CHANGED",
                    "Account changed after reservation; obtain a new admission decision.")
            require(row["owner_domain"] != "OPTIONS" or protection_ready is True,
                    "PROTECTION_NOT_READY", "Option entry requires PREPARED Guardian evidence.")
            if row["owner_domain"] == "OPTIONS":
                await session.execute("UPDATE account_exposure_claims SET account_checkpoint=:checkpoint WHERE reservation_id=:id",
                    {"checkpoint": budget["account_checkpoint"], "id": reservation_id})
            await session.execute(f"""UPDATE account_exposure_claims SET status='COMMITTED', {column}=:order_id,
                expires_at=NULL,resource_version=resource_version+1 WHERE reservation_id=:id""", {"order_id": order_id, "id": reservation_id})
            await self._event(session, account.key, reservation_id, "RESERVATION_COMMITTED", {"reservation_id": reservation_id, "order_id": order_id})
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE reservation_id=:id", {"id": reservation_id})
            return self._read(row)

    async def mark_reflected(self, account: AccountScope, reservation_id: str, *, expected_version: int,
                             account_checkpoint: str, evidence_ref: str, reflection_evidence: dict | None = None,
                             delivery_evidence=None) -> dict:
        """Reduce duplicate BP/cash only with proof tied to the installed checkpoint.

        The held risk remains until terminal reconciliation. Counting it in
        addition to Account's risk is intentionally conservative.
        """
        require(type(expected_version) is int and expected_version >= 1, "VERSION_CONFLICT", "Expected version must be positive.")
        require(bool(evidence_ref), "RECONCILIATION_EVIDENCE_REQUIRED", "Reflection needs durable broker evidence.")
        async with self.sessions() as session:
            budget = await self._lock(session, account.key)
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id",
                                  {"key": account.key, "id": reservation_id})
            require(row is not None, "RESERVATION_NOT_FOUND", "Reservation is not in this account.")
            if row["status"] == "REFLECTED":
                require(row["reflection_evidence_ref"] == evidence_ref, "CONTENT_HASH_CONFLICT", "Reflection evidence differs.")
                return self._read(row)
            require(row["resource_version"] == expected_version, "VERSION_CONFLICT", "Reservation version changed.")
            require(row["status"] == "COMMITTED", "RESERVATION_STATE_INVALID", "Only a committed claim can be reflected.")
            delivery_review = False
            if isinstance(delivery_evidence, DeliveryReductionEvidence):
                self._installed_delivery_account(budget, delivery_evidence, self._now())
                require(delivery_evidence.allocation.order_id == int(row['bound_legacy_order_id'])
                        and delivery_evidence.allocation.order_payload_hash == row['order_payload_hash'],
                        'DELIVERY_CLOSE_INVALID', 'Reflection must retain the reserved delivery stock order.')
                delivery_review = True
            require((budget["complete"] or delivery_review) and budget["account_checkpoint"] == account_checkpoint and
                    budget["as_of"] >= row["created_at"], "ACCOUNT_CHECKPOINT_CHANGED", "Proof must match the complete installed Account checkpoint.")
            claim = self._read(row)['source_claim']
            # A broker's margin reflection does not earmark exercise cash.
            # Keep gross CSP cash until Orders proves option AND delivery flat.
            retained_cash = (claim or {}).get('cash_collateral') or '0'
            await session.execute("""UPDATE account_exposure_claims SET status='REFLECTED',remaining_bp_cash=0,
                remaining_cash=:cash,account_checkpoint=:checkpoint,reflection_evidence_ref=:evidence,
                resource_version=resource_version+1 WHERE reservation_id=:id""",
                {"checkpoint": account_checkpoint, "evidence": evidence_ref, "id": reservation_id, 'cash': retained_cash})
            await self._event(session, account.key, reservation_id, "RESERVATION_REFLECTED",
                              {"reservation_id": reservation_id, "account_checkpoint": account_checkpoint,
                               "evidence_ref": evidence_ref, "reflection_evidence": reflection_evidence})
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE reservation_id=:id", {"id": reservation_id})
            return self._read(row)

    async def reflect_cash_from_callbacks(self, account: AccountScope, reservation_id: str, *, expected_version: int, proof) -> dict:
        """Settle the order economics while reserving the original cash until the lot closes."""
        async with self.sessions() as session:
            await self._lock(session, account.key)
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id",
                                  {"key": account.key, "id": reservation_id})
            require(row is not None and row["bound_legacy_order_id"] == str(proof.query.order_id)
                    and row["order_payload_hash"] == proof.order_payload_hash
                    and row["claim_hash"] == proof.native_evidence.command.original.intent.claim_hash,
                    "EXPOSURE_TERMINAL_INVALID", "Cash callback proof changed the committed order binding.")
            if row["status"] == "REFLECTED":
                require(row["reflection_evidence_ref"] == proof.query.evidence_ref,
                        "CONTENT_HASH_CONFLICT", "Cash settlement proof changed.")
                return self._read(row)
            require(row["status"] == "COMMITTED" and row["resource_version"] == expected_version,
                    "VERSION_CONFLICT", "Cash reservation changed before callback settlement.")
            await session.execute("""UPDATE account_exposure_claims SET status='REFLECTED',
                reflection_evidence_ref=:proof,resource_version=resource_version+1 WHERE reservation_id=:id""",
                {"proof": proof.query.evidence_ref, "id": reservation_id})
            await self._event(session, account.key, reservation_id, "CASH_CALLBACK_SETTLED",
                {"reservation_id": reservation_id, "evidence_ref": proof.query.evidence_ref, "orders": proof.model_dump(mode="json")})
            return self._read(await self._row(session, "SELECT * FROM account_exposure_claims WHERE reservation_id=:id", {"id": reservation_id}))

    async def release(self, account: AccountScope, reservation_id: str, *, expected_version: int,
                      orders_evidence_ref: str | None = None, confirmed_no_exposure: bool = False,
                      terminal_evidence: dict | None = None) -> dict:
        """Trusted Orders reconciliation may release claims; a timeout is not evidence."""
        require(type(expected_version) is int and expected_version >= 1, "VERSION_CONFLICT", "Expected version must be positive.")
        async with self.sessions() as session:
            await self._lock(session, account.key)
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE account_key=:key AND reservation_id=:id",
                                  {"key": account.key, "id": reservation_id})
            require(row is not None, "RESERVATION_NOT_FOUND", "Reservation is not in this account.")
            if row["status"] in ("RELEASED", "EXPIRED"):
                return self._read(row)
            require(row["resource_version"] == expected_version, "VERSION_CONFLICT", "Reservation version changed.")
            require(row["status"] == "HELD" or (confirmed_no_exposure is True and bool(orders_evidence_ref)),
                    "EXPOSURE_UNRESOLVED", "Claimed exposure needs durable no-send or terminal-flat reconciliation evidence.")
            await session.execute("""UPDATE account_exposure_claims SET status='RELEASED',remaining_bp_cash=0,
                remaining_cash=0,resource_version=resource_version+1,release_evidence_ref=:evidence
                WHERE reservation_id=:id""", {"evidence": orders_evidence_ref, "id": reservation_id})
            await self._event(session, account.key, reservation_id, "RESERVATION_RELEASED",
                              {"reservation_id": reservation_id, "orders_evidence_ref": orders_evidence_ref, "terminal_evidence": terminal_evidence})
            row = await self._row(session, "SELECT * FROM account_exposure_claims WHERE reservation_id=:id", {"id": reservation_id})
            return self._read(row)


