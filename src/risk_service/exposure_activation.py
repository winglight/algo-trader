"""Activate shared admission from independent service proofs and Risk policy."""

from typing import Literal
from decimal import Decimal

from pydantic import Field, field_validator, model_validator, model_serializer

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier, account_key
from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate, AccountAdmissionReceipt, OrdersAdmissionEvidence, RunnerAdmissionFence
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require

from .exposure_repository import AccountScope


class AccountAdmissionPolicy(EvidenceModel):
    paper_phase: Literal['S19_CASH_SECURED_PUT'] | None = None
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

    @model_serializer(mode='wrap')
    def preserve_existing_policy(self,handler):
        result=handler(self)
        if self.paper_phase is None:result.pop('paper_phase',None)
        return result

    @field_validator("baseline_open_risk_cash", "max_open_risk_cash", "bp_limit_cash")
    @classmethod
    def amounts(cls, value):
        require(decimal_value(value) >= 0, "ADMISSION_POLICY_INVALID", "Risk policy amounts must be explicit nonnegative bounds.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def bounded(self):
        require(self.paper_phase is None or self.account.environment=='PAPER',
            'ADMISSION_POLICY_INVALID','Separate phases are restricted to PAPER.')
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
        require(len({(rule.account.key,rule.paper_phase) for rule in self.rules}) == len(self.rules), "ADMISSION_POLICY_INVALID", "One current policy per account and phase is required.")

    def resolve(self, target, now, *, paper_phase=None):
        rules = [rule for rule in self.rules if rule.account.key == account_key(target) and rule.paper_phase==paper_phase]
        require(len(rules) == 1 and utc_datetime(rules[0].as_of) <= now < utc_datetime(rules[0].expires_at),
                "ADMISSION_POLICY_UNAVAILABLE", "Risk has no current activation policy for this account.")
        return rules[0]


class AccountAdmissionActivation:
    def __init__(self, exposure, *, policies, orders=None, runner=None):
        self.exposure, self.policies, self.orders, self.runner = exposure, policies, orders, runner
        exposure.admission_policies = policies
        exposure.repository.admission_policies = policies

    def missing_clients(self):
        """Logical names only: no endpoints, credentials or account data."""
        return tuple(name for name, client in (
            ('ORDERS', self.orders), ('RUNNER', self.runner),
            ('ACCOUNT', self.exposure.account)) if client is None)

    async def check_entry_phase(self,spec):
        from .paper_option_phase import require_entry_phase
        repo=self.exposure.repository
        async with repo.sessions() as session:
            require_entry_phase(await repo._lock(session,account_key(spec.execution_target)),spec)

    def _current_legacy_policy(self, target, budget):
        """Saving user amounts does not invalidate an existing baseline proof."""
        from .account_settings_admission import is_settings_policy
        if (not budget or not budget['options_enabled'] or
                (budget['profile_id'],budget['generation']) != (target.profile_id,target.expected_generation)
                or not budget.get('admission_evidence')):
            return None
        proof = strict_json_loads(budget['admission_evidence'])
        require(digest(proof)==budget['admission_evidence_hash'],
            'ADMISSION_EVIDENCE_INVALID', 'Retained admission evidence changed.')
        retained = proof['policy']
        if is_settings_policy(retained):
            return None
        try:
            policy = self.policies.resolve(target,self.exposure.repository.clock(),paper_phase=retained.get('paper_phase'))
        except OptionDomainError as exc:
            if exc.code != 'ADMISSION_POLICY_UNAVAILABLE':
                raise
            return None
        return policy if policy.model_dump(mode='json') == retained else None

    def _resolve_policy(self, target, *, paper_phase=None, settings=None):
        try:
            return self.policies.resolve(target,self.exposure.repository.clock(),paper_phase=paper_phase)
        except OptionDomainError as exc:
            if exc.code == 'ADMISSION_POLICY_UNAVAILABLE' and settings is None and paper_phase is None:
                raise OptionDomainError('ACCOUNT_RISK_SETTINGS_REQUIRED',
                    'Save this account user risk settings; no duplicate environment amount policy is required.') from exc
            raise

    async def ensure_current(self, target):
        """Adopt only a valid configured policy through ordinary admission guards."""
        repo, scope = self.exposure.repository, self.exposure.scope(target)
        async with repo.sessions() as session:
            budget = await repo._row(session, """SELECT profile_id,generation,options_enabled,
                admission_evidence,admission_evidence_hash FROM account_exposure_budget
                WHERE account_key=:key""", {'key': scope.key})
        retained = None
        if budget and budget.get('admission_evidence'):
            evidence = strict_json_loads(budget['admission_evidence'])
            require(digest(evidence) == budget['admission_evidence_hash'],
                'ADMISSION_EVIDENCE_INVALID', 'Retained admission evidence changed.')
            retained = evidence.get('policy')
        from .account_settings_admission import settings_for, is_settings_policy
        settings = await settings_for(repo, target)
        if settings is not None and not (retained or {}).get('paper_phase'):
            if self._current_legacy_policy(target,budget) is not None:
                return
            if (budget and budget['options_enabled'] and is_settings_policy(retained)
                    and (budget['profile_id'],budget['generation']) == (target.profile_id,target.expected_generation)):
                return
            return await self.activate(AccountAdmissionActivate(context=target,
                command_id='option-account-' + digest(['user-settings',target.model_dump(mode='json'),settings['resource_version']])))
        require(not is_settings_policy(retained), 'ACCOUNT_RISK_SETTINGS_REQUIRED',
            'Account user limits must remain configured.')
        policy = self._resolve_policy(target,paper_phase=(retained or {}).get('paper_phase'),settings=settings)
        definition = policy.model_dump(mode='json')
        if (budget is None or not budget['options_enabled']
                or (budget['profile_id'], budget['generation']) != (target.profile_id, target.expected_generation)
                or retained != definition):
            # A new policy revision at the same connection must not replay a
            # previous day's successful activation receipt.
            return await self.activate(AccountAdmissionActivate(context=target,
                command_id='option-account-' + digest([target.model_dump(mode='json'), definition]),
                paper_phase=policy.paper_phase))

    async def readiness(self, target):
        from ati_shared_sdk.common.options.admission_activation import AccountAdmissionState
        from ati_shared_sdk.common.options.models import ExecutionTarget
        repo, scope = self.exposure.repository, self.exposure.scope(target)
        reasons = {'ADMISSION_CLIENT_' + name + '_UNAVAILABLE' for name in self.missing_clients()}
        try:
            async with repo.sessions() as session:
                budget = await repo._lock(session,scope.key)
        except OptionDomainError as exc:
            if exc.code != 'ACCOUNT_ADMISSION_UNAVAILABLE':
                raise
            # Before the first save/activation there is no budget row. This
            # read-only diagnostic must describe the blocked state, not create
            # a dormant row or turn missing configuration into an HTTP outage.
            reasons.add(exc.code)
            try:
                self._resolve_policy(target)
            except OptionDomainError as policy_error:
                reasons.add(policy_error.code)
            return AccountAdmissionState(context=target,retained_context=None,reason_codes=sorted(reasons),
                policy_id=None,policy_expires_at=None,as_of=utc_string(repo.clock()))
        retained = (ExecutionTarget(**scope.model_dump(),profile_id=budget['profile_id'],expected_generation=budget['generation'])
            if budget['profile_id'] and budget['generation'] > 0 else None)
        if retained != target:
            reasons.add('EXECUTION_TARGET_CHANGED')
        policy = None
        if budget.get('admission_evidence'):
            evidence = strict_json_loads(budget['admission_evidence'])
            require(digest(evidence) == budget['admission_evidence_hash'],'ADMISSION_EVIDENCE_INVALID','Admission evidence changed.')
            policy = evidence.get('policy')
        # User amounts are not a second environment-policy prerequisite.
        if budget.get('_limits') is None or (policy or {}).get('paper_phase'):
            try:
                self._resolve_policy(target,paper_phase=(policy or {}).get('paper_phase'),settings=budget.get('_limits'))
            except OptionDomainError as exc:
                reasons.add(exc.code)
        try:
            repo._ready(budget,repo._now())
        except OptionDomainError as exc:
            reasons.add(exc.code)
        return AccountAdmissionState(context=target,retained_context=retained,reason_codes=sorted(reasons),
            policy_id=policy.get('policy_id') if policy else None,policy_expires_at=policy.get('expires_at') if policy else None,
            as_of=utc_string(repo.clock()))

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
        from .account_settings_admission import settings_for, activate as activate_settings
        settings = await settings_for(repo, target)
        if settings is not None and request.paper_phase is None:
            async with repo.sessions() as session:
                current = await repo._row(session,'SELECT * FROM account_exposure_budget WHERE account_key=:key',{'key':scope.key})
            legacy = self._current_legacy_policy(target,current)
            if legacy is None or legacy.paper_phase is not None:
                return await activate_settings(self, request, settings)
        policy = self._resolve_policy(target,paper_phase=request.paper_phase,settings=settings)
        orders, fence, account, enforced_before = await self._collect(target)
        proof = dict(policy=policy.model_dump(mode="json"), orders=orders.model_dump(mode="json"),
            runner=fence.model_dump(mode="json"), runner_enforced_before=enforced_before.model_dump(mode="json"), account=account.model_dump(mode="json"))
        async def execute(bound):
            self._check(target, orders, fence, account, bound.clock(), enforced_before=enforced_before)
            require(self.policies.resolve(target, bound.clock(),paper_phase=request.paper_phase) == policy, "ADMISSION_POLICY_UNAVAILABLE", "Policy changed during activation.")
            async with bound.sessions() as session:
                current = await bound._lock(session, scope.key)
                require(not current["global_halt"] and not current.get("option_recovery_required", False),
                        "ACCOUNT_RECOVERY_REQUIRED", "Activation cannot clear halt or unresolved recovery.")
                if current["options_enabled"]:
                    retained = strict_json_loads(current["admission_evidence"]) if current.get("admission_evidence") else None
                    require(retained is not None and digest(retained) == current["admission_evidence_hash"]
                            and current["profile_id"] == target.profile_id
                            and current["generation"] <= target.expected_generation,
                            "ADMISSION_POLICY_CONFLICT", "An active account cannot replace its policy or context through activation.")
                    renewal = retained['policy'] != proof['policy']
                    if renewal:
                        if retained['policy'].get('paper_phase')!=policy.paper_phase:
                            self._flat_paper_phase_change(current,retained['policy'],policy,account)
                        elif (retained['policy']['policy_id']==policy.policy_id
                                and policy.revision>retained['policy']['revision']):
                            self._flat_paper_revision(current,retained['policy'],policy,account)
                        else:
                            self._flat_paper_renewal(current, retained['policy'], policy, account, bound.clock())
                        claims = await bound._row(session, """SELECT COUNT(*) AS n FROM account_exposure_claims
                            WHERE account_key=:key AND status IN ('HELD','COMMITTED','REFLECTED')""", {'key':scope.key})
                        require(claims['n']==0,'ACCOUNT_RECOVERY_REQUIRED','Policy renewal cannot replace active exposure claims.')
                        evidence_hash=digest(proof)
                        await session.execute("""UPDATE account_exposure_budget SET generation=:generation,
                            max_open_risk_cash=:maximum,bp_limit_cash=:bp,admission_evidence=:proof,
                            admission_evidence_hash=:hash WHERE account_key=:key""",
                            dict(key=scope.key,generation=target.expected_generation,maximum=policy.max_open_risk_cash,
                                bp=policy.bp_limit_cash,proof=canonical_bytes(proof).decode(),hash=evidence_hash))
                    evidence_hash = current["admission_evidence_hash"]
                    if renewal:
                        evidence_hash=digest(proof)
                    elif current["generation"] != target.expected_generation:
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

    async def _collect(self, target):
        repo = self.exposure.repository
        missing = self.missing_clients()
        require(not missing, "ADMISSION_WRITERS_INCOMPLETE",
                "Admission clients not bound: " + ', '.join(missing) + ".")
        orders = OrdersAdmissionEvidence.model_validate((await self.orders.admission_readiness(target)).model_dump(mode="json"))
        enforced_before = RunnerAdmissionFence.model_validate((await self.runner.admission_fence(target, enforce=True)).model_dump(mode="json"))
        account = AccountEvidenceSnapshot.model_validate((await self.exposure.account.snapshot(target, refresh=True)).model_dump(mode="json"))
        # Re-read coverage after draining ordinary writes and refreshing Account.
        orders = OrdersAdmissionEvidence.model_validate((await self.orders.admission_readiness(target)).model_dump(mode="json"))
        # Collection may outlast the five-second writer observation. Retain
        # proof enforcement preceded Account, then read its current state.
        fence = RunnerAdmissionFence.model_validate((await self.runner.admission_fence(target, enforce=False)).model_dump(mode="json"))
        self._check(target, orders, fence, account, repo.clock(), enforced_before=enforced_before)
        return orders, fence, account, enforced_before

    @staticmethod
    def _flat_paper_phase_change(current,old,policy,account):
        observation=account.observation
        stocks=observation.stock_inventory
        require(observation.execution_target.environment=='PAPER' and policy.account.environment=='PAPER'
            and old['account']==policy.account.model_dump(mode='json')
            and old.get('cash_estimator_certification')==policy.cash_estimator_certification
            and old.get('paper_phase')!=policy.paper_phase
            and decimal_value(policy.baseline_open_risk_cash)==Decimal(str(current['open_risk_cash']))==0
            and not observation.positions and not observation.unresolved_positions and not observation.open_order_refs
            and stocks is not None and stocks.complete and not stocks.positions,
            'ADMISSION_POLICY_CONFLICT','A configured PAPER phase change needs independent flatness and the same account. Active claims are never replaced.')

    @staticmethod
    def _flat_paper_revision(current, old, policy, account):
        """Apply a newer configured PAPER budget without inventing a new phase."""
        observation=account.observation
        stocks=observation.stock_inventory
        require(observation.execution_target.environment==policy.account.environment=='PAPER'
            and old['account']==policy.account.model_dump(mode='json')
            and old['policy_id']==policy.policy_id and policy.revision>old['revision']
            and old.get('paper_phase')==policy.paper_phase
            and old.get('cash_estimator_certification')==policy.cash_estimator_certification
            and decimal_value(policy.baseline_open_risk_cash)==Decimal(str(current['open_risk_cash']))==0
            and not observation.positions and not observation.unresolved_positions and not observation.open_order_refs
            and stocks is not None and stocks.complete and not stocks.positions,
            'ADMISSION_POLICY_CONFLICT','A newer configured PAPER budget revision requires the same flat account and phase.')

    @staticmethod
    def _flat_paper_renewal(current, old, policy, account, now):
        """Renew proof for a flat PAPER account without overriding user settings."""
        observation=account.observation
        stocks=observation.stock_inventory
        require(observation.execution_target.environment=='PAPER'
            and utc_datetime(old['expires_at'])<=now
            and old['account']==policy.account.model_dump(mode='json')
            and old.get('cash_estimator_certification')==policy.cash_estimator_certification
            and decimal_value(policy.baseline_open_risk_cash)==Decimal(str(current['open_risk_cash']))==0
            and (current.get('_limits') is not None or
                (decimal_value(policy.max_open_risk_cash)<=Decimal(str(current['max_open_risk_cash']))
                 and decimal_value(policy.bp_limit_cash)<=Decimal(str(current['bp_limit_cash']))))
            and not observation.positions and not observation.unresolved_positions and not observation.open_order_refs
            and stocks is not None and stocks.complete and not stocks.positions,
            'ADMISSION_POLICY_CONFLICT','Renewal requires an expired policy and independently flat PAPER account; unconfigured accounts retain non-increasing policy limits.')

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
        require(account.complete, 'ACCOUNT_RECONCILIATION_REQUIRED',
                'Account evidence is incomplete: '+', '.join(account.blocking_reasons))
        require(utc_datetime(account.observation.as_of) >= utc_datetime(enforced_before.checked_at),
                "ACCOUNT_RECONCILIATION_REQUIRED", "Account evidence must be collected after Runner enforcement.")


