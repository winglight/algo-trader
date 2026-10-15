"""Activate shared admission from independent service proofs and Risk policy."""

from typing import Literal

from pydantic import Field, field_validator, model_validator

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier, account_key
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate, AccountAdmissionReceipt, OrdersAdmissionEvidence, RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require

from .exposure_repository import AccountScope


class AccountAdmissionPolicy(EvidenceModel):
    account: AccountScope
    policy_id: Identifier
    revision: int = Field(ge=1)
    source_ref: Identifier
    cash_estimator_certification: Literal["PAPER_CERTIFIED", "LIVE_CERTIFIED"] | None = None
    baseline_open_risk_cash: str
    max_open_risk_cash: str
    bp_limit_cash: str
    as_of: str
    expires_at: str

    @field_validator("baseline_open_risk_cash", "max_open_risk_cash", "bp_limit_cash")
    @classmethod
    def amounts(cls, value):
        require(decimal_value(value) >= 0, "ADMISSION_POLICY_INVALID", "Risk policy amounts must be explicit nonnegative bounds.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def bounded(self):
        require(decimal_value(self.max_open_risk_cash) >= decimal_value(self.baseline_open_risk_cash)
                and decimal_value(self.max_open_risk_cash) > 0 and decimal_value(self.bp_limit_cash) > 0
                and utc_datetime(self.as_of) < utc_datetime(self.expires_at),
                "ADMISSION_POLICY_INVALID", "Account policy needs valid limits and lifetime.")
        return self


class AccountAdmissionPolicies:
    def __init__(self, raw=None):
        values = strict_json_loads(raw) if raw is not None else []
        require(isinstance(values, list) and len(values) <= 1000, "ADMISSION_POLICY_INVALID", "Account policies must be a bounded list.")
        self.rules = tuple(AccountAdmissionPolicy.model_validate(value) for value in values)
        require(len({rule.account.key for rule in self.rules}) == len(self.rules), "ADMISSION_POLICY_INVALID", "One current policy per account is required.")

    def resolve(self, target, now):
        rules = [rule for rule in self.rules if rule.account.key == account_key(target)]
        require(len(rules) == 1 and utc_datetime(rules[0].as_of) <= now < utc_datetime(rules[0].expires_at),
                "ADMISSION_POLICY_UNAVAILABLE", "Risk has no current activation policy for this account.")
        return rules[0]


class AccountAdmissionActivation:
    def __init__(self, exposure, *, policies, orders=None, runner=None):
        self.exposure, self.policies, self.orders, self.runner = exposure, policies, orders, runner
        exposure.admission_policies = policies
        exposure.repository.admission_policies = policies

    async def activate(self, request):
        request = AccountAdmissionActivate.model_validate(request.model_dump(mode="json"))
        target, body = request.context, request.model_dump(mode="json")
        repo = self.exposure.repository
        scope = self.exposure.scope(target)
        # A dormant row grants no authority. It lets first activation and its
        # immutable retry receipt use the same lock as every financial claim.
        async with repo.sessions() as session:
            await session.execute("""INSERT INTO account_exposure_budget (account_key,broker,environment,account_id)
                VALUES (:key,:broker,:environment,:account_id) ON DUPLICATE KEY UPDATE account_key=account_key""",
                {"key": scope.key, **scope.model_dump()})
        previous = await repo.command_receipt(scope, request.command_id, "ACTIVATE", body)
        if previous is not None:
            return AccountAdmissionReceipt.model_validate(previous)
        policy = self.policies.resolve(target, repo.clock())
        require(self.orders is not None and self.runner is not None and self.exposure.account is not None,
                "ADMISSION_WRITERS_INCOMPLETE", "Activation requires independent Orders, Runner and Account clients.")
        orders = OrdersAdmissionEvidence.model_validate((await self.orders.admission_readiness(target)).model_dump(mode="json"))
        enforced_before = RunnerAdmissionFence.model_validate((await self.runner.admission_fence(target, enforce=True)).model_dump(mode="json"))
        account = AccountEvidenceSnapshot.model_validate((await self.exposure.account.snapshot(target, refresh=True)).model_dump(mode="json"))
        # Re-read coverage after draining ordinary writes and refreshing Account.
        orders = OrdersAdmissionEvidence.model_validate((await self.orders.admission_readiness(target)).model_dump(mode="json"))
        # Collection may outlast the five-second writer observation. Retain
        # proof enforcement preceded Account, then read its current state.
        fence = RunnerAdmissionFence.model_validate((await self.runner.admission_fence(target, enforce=False)).model_dump(mode="json"))
        self._check(target, orders, fence, account, repo.clock(), enforced_before=enforced_before)
        proof = dict(policy=policy.model_dump(mode="json"), orders=orders.model_dump(mode="json"),
            runner=fence.model_dump(mode="json"), runner_enforced_before=enforced_before.model_dump(mode="json"), account=account.model_dump(mode="json"))
        async def execute(bound):
            self._check(target, orders, fence, account, bound.clock(), enforced_before=enforced_before)
            require(self.policies.resolve(target, bound.clock()) == policy, "ADMISSION_POLICY_UNAVAILABLE", "Policy changed during activation.")
            async with bound.sessions() as session:
                current = await bound._lock(session, scope.key)
                require(not current["global_halt"] and not current.get("option_recovery_required", False),
                        "ACCOUNT_RECOVERY_REQUIRED", "Activation cannot clear halt or unresolved recovery.")
                if current["options_enabled"]:
                    retained = strict_json_loads(current["admission_evidence"]) if current.get("admission_evidence") else None
                    require(retained is not None and digest(retained) == current["admission_evidence_hash"]
                            and retained["policy"] == proof["policy"]
                            and current["profile_id"] == target.profile_id
                            and current["generation"] <= target.expected_generation,
                            "ADMISSION_POLICY_CONFLICT", "An active account cannot replace its policy or context through activation.")
                    evidence_hash = current["admission_evidence_hash"]
                    if current["generation"] != target.expected_generation:
                        claims = await bound._row(session, """SELECT COUNT(*) AS n FROM account_exposure_claims
                            WHERE account_key=:key AND status IN ('HELD','COMMITTED','REFLECTED')""", {"key": scope.key})
                        require(claims["n"] == 0, "ACCOUNT_RECOVERY_REQUIRED", "Reconnect must reconcile existing exposure first.")
                        evidence_hash = digest(proof)
                        await session.execute("""UPDATE account_exposure_budget SET generation=:generation,
                            admission_evidence=:proof,admission_evidence_hash=:hash WHERE account_key=:key""",
                            {"key": scope.key, "generation": target.expected_generation,
                             "proof": canonical_bytes(proof).decode(), "hash": evidence_hash})
                else:
                    claims = await bound._row(session, """SELECT COUNT(*) AS n FROM account_exposure_claims
                        WHERE account_key=:key AND status IN ('HELD','COMMITTED','REFLECTED')""", {"key": scope.key})
                    require(claims["n"] == 0 and current["generation"] <= target.expected_generation,
                            "ACTIVE_EXPOSURE_REQUIRES_ADMISSION", "Activation cannot reset existing claims or an older connection.")
                    evidence_hash = digest(proof)
                    await session.execute("""UPDATE account_exposure_budget SET profile_id=:profile,generation=:generation,
                        open_risk_cash=:baseline,max_open_risk_cash=:maximum,bp_limit_cash=:bp,
                        options_enabled=TRUE,all_order_writers_admission_version=1,
                        admission_evidence=:proof,admission_evidence_hash=:hash WHERE account_key=:key""",
                        {"key": scope.key, "profile": target.profile_id, "generation": target.expected_generation,
                         "baseline": policy.baseline_open_risk_cash, "maximum": policy.max_open_risk_cash, "bp": policy.bp_limit_cash,
                         "proof": canonical_bytes(proof).decode(), "hash": evidence_hash})
                await bound.refresh_account(account)
                budget = await bound._lock(session, scope.key)
                bound._ready(budget, bound._now())
                receipt = AccountAdmissionReceipt(context=target, command_id=request.command_id, request_hash=digest(body),
                    policy_id=policy.policy_id, policy_revision=policy.revision, evidence_hash=evidence_hash,
                    account_checkpoint=account.checkpoint, budget_revision=budget["revision"], options_enabled=True,
                    all_order_writers_admission_version=1, activated_at=utc_string(bound.clock()))
                await bound._event(session, scope.key, request.command_id, "ACCOUNT_ADMISSION_ACTIVATED", receipt.model_dump(mode="json"))
                return receipt.model_dump(mode="json")
        return AccountAdmissionReceipt.model_validate(await repo.public_command(scope, request.command_id, "ACTIVATE", body, execute))

    @staticmethod
    def _check(target, orders, fence, account, now, *, enforced_before=None):
        enforced_before = enforced_before or fence
        require(orders.context == fence.context == account.observation.execution_target == target and fence.required,
                "EXECUTION_TARGET_CHANGED", "Admission evidence does not cover this enforced account.")
        for proof in (orders, fence):
            require(utc_datetime(proof.checked_at) <= now < utc_datetime(proof.valid_until),
                    "ADMISSION_EVIDENCE_EXPIRED", "Writer evidence expired before activation.")
        account.require_fresh(now)
        require(enforced_before.context == target and enforced_before.required
                and utc_datetime(enforced_before.checked_at) <= utc_datetime(fence.checked_at),
                "EXECUTION_TARGET_CHANGED", "Initial writer enforcement differs from the current account.")
        require(account.complete and utc_datetime(account.observation.as_of) >= utc_datetime(enforced_before.checked_at),
                "ACCOUNT_RECONCILIATION_REQUIRED", "Activation requires complete Account evidence collected after Runner enforcement.")
