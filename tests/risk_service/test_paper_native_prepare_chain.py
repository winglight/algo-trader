"""Synthetic-only IBKR S13 prepare/claim/authorization integration.

No transport, broker, credentials, real holdings or native order send is present.
Production Local/Risk/Shared classes run against SQL and native-read fixtures.
The SQL fixture is not a substitute for the separate MariaDB race suite.
"""

from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest

from algo_trader_broker_sdk.options import (
    BrokerOptionBinding,
    NativeOptionCostObservation,
    OptionContract,
    OptionContractKey,
    QualificationResult,
    QualificationBatch,
    OrderPreview,
    option_request_hash,
)
from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot
from ati_shared_sdk.common.options.account_evidence import (
    BrokerPositionEvidence,
    OwnedLotEvidence,
    reconcile_account,
)
from ati_shared_sdk.common.options.admission_activation import (
    AccountAdmissionActivate,
    OrdersAdmissionEvidence,
    RunnerAdmissionFence,
)
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExecutionSpec
from ati_shared_sdk.common.options.semantics import structure_family
from ati_shared_sdk.common.options.orders_control import WriterLease
from ati_shared_sdk.common.options.protection import (
    ProtectionOrdersEvidence,
    ProtectionOrdersQuery,
    ProtectionCloseRequest,
)
from src.risk_service.exposure_repository import ExposureRepository
from src.risk_service.exposure_service import ExposureService
from src.risk_service.exposure_activation import (
    AccountAdmissionActivation,
    AccountAdmissionPolicies,
)
from src.risk_service.options_entry_policies import OptionEntryPolicies
from src.risk_service.options_entry_service import OptionEntryService
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_protection import OptionProtectionRepository
from src.risk_service.paper_entry_policy import PaperNativeEntryPolicies
from tests.risk_service.test_settings_backed_admission import (
    AdmissionDB,
    Repository,
    snapshot,
    NOW,
)
from tests.risk_service.test_stale_cache_prepare_chain import (
    Market,
    spec_for,
    extra_sql,
    result,
    start_and_advance,
)

TARGET = ExecutionTarget(
    broker="IBKR",
    environment="PAPER",
    account_id="synthetic-only-account",
    profile_id="synthetic-paper",
    expected_generation=52,
)


def strangle(now, scenario="fresh"):
    data = spec_for(now).model_dump(mode="json")
    target = (
        TARGET.model_copy(update={"environment": "LIVE"})
        if scenario == "live"
        else TARGET
    )
    data["execution_target"] = target.model_dump(mode="json")
    data["groups"] = 1
    for i, (leg, binding) in enumerate(zip(data["legs"], data["bindings"])):
        leg.update(
            leg_id="long-call" if i == 0 else "long-put",
            ratio=-1 if scenario == "short_leg" and i == 1 else 1,
        )
        leg["contract"].update(
            right="P" if scenario == "short_leg" else ("C" if i == 0 else "P"),
            strike="610" if i == 0 else "590",
            expiry=now.date().isoformat()
            if scenario == "expiry_today"
            else "2026-11-20",
        )
        leg["contract"]["contract_id"] = "opt_" + content_hash(
            "CanonicalContract", leg["contract"]
        )
        binding.update(
            leg_id=leg["leg_id"],
            contract_id=leg["contract"]["contract_id"],
            broker=target.broker,
            environment=target.environment,
            profile_id=target.profile_id,
            generation=target.expected_generation,
            provider_contract_id=str(990001 + i),
            local_symbol="SPY SYNTHETIC " + str(i),
            exchange="SMART",
            metadata_hash=digest(leg["contract"]),
        )
    if scenario in {'long_call', 'vertical', 'butterfly'}:
        from copy import deepcopy
        pattern = {'long_call': [(1, '600')], 'vertical': [(1, '600'), (-1, '601')],
                   'butterfly': [(1, '600'), (-2, '601'), (1, '602')]}[scenario]
        prototype_leg, prototype_binding = data['legs'][0], data['bindings'][0]
        data['legs'], data['bindings'] = [], []
        for i, (ratio, strike) in enumerate(pattern):
            leg, binding = deepcopy(prototype_leg), deepcopy(prototype_binding)
            leg.update(leg_id='leg-' + str(i), ratio=ratio)
            leg['contract'].update(right='C', strike=strike)
            leg['contract']['contract_id'] = 'opt_' + content_hash('CanonicalContract', leg['contract'])
            binding.update(leg_id=leg['leg_id'], contract_id=leg['contract']['contract_id'],
                provider_contract_id=str(990001+i), local_symbol='SPY SYNTHETIC '+str(i),
                metadata_hash=digest(leg['contract']))
            data['legs'].append(leg)
            data['bindings'].append(binding)
    data["order_policy"].update(
        entry_signed_limit="2.5", max_adverse_slippage="0", max_attempts=3
    )
    data["risk_policy"].update(
        max_loss_cash="500",
        max_bp_claim="90000",
        max_contracts=sum(abs(leg['ratio']) for leg in data['legs']),
        assignment_cash_bound="0",
    )
    data["exit_policy"].update(initial_stop_value="1", take_profit_value="3.2")
    if scenario in {'vertical', 'butterfly'}:
        data['order_policy']['entry_signed_limit'] = '0.5'
        data['exit_policy'].update(initial_stop_value='0.2', take_profit_value='0.8')
    return OptionExecutionSpec.model_validate(data)


class NativeMarket(Market):
    def __init__(self, now, spec):
        super().__init__(now, spec.execution_target)
        self.spec = spec
        self.native = []
        self.shape = N(
            structure=structure_family([leg.model_dump(mode='json') for leg in spec.legs]),
            route="NATIVE",
            capability=N(status="IMPLEMENTED"),
            net_tick="0.01",
            max_legs=len(spec.legs),
            max_ratio=max(abs(leg.ratio) for leg in spec.legs),
            native_combo=len(spec.legs)>1,
        )

    async def snapshot(self, query):
        source = await super().snapshot(query)
        body = source.model_dump(mode="json", exclude={"snapshot_hash"})
        for q in body["quotes"]:
            q.update(bid="1.1", ask="1.2", delta="0.1")
        body['execution_shape'].update(structure=self.shape.structure, max_legs=self.shape.max_legs,
            max_ratio=self.shape.max_ratio, native_combo=self.shape.native_combo)
        return OptionMarketEvidence.model_validate(
            dict(**body, snapshot_hash=digest(body))
        )

    async def capabilities(self, target):
        assert target == self.target
        return N(
            adapter_id='ibkr_paper',
            adapter_version='synthetic',
            scope=market_scope(target),
            observed_at=utc_string(self.now),
            expires_at=utc_string(self.now + timedelta(minutes=1)),
            revision="fixture",
            shapes=[self.shape, *(N(structure=family, route='NATIVE', capability=N(status='IMPLEMENTED'),
                net_tick='0.01', max_legs=1, max_ratio=1, native_combo=False) for family in ('LONG_CALL','LONG_PUT'))],
            feeds=["OPRA"],
            quotes=N(status="IMPLEMENTED"),
        )

    async def resolve(self, target, query):
        assert target == self.target
        rows = []
        for leg, b in zip(self.spec.legs, self.spec.bindings):
            native = BrokerOptionBinding(
                adapter_id="ibkr_paper",
                adapter_version="synthetic",
                environment="paper",
                account_scope=target.account_id,
                canonical_id=leg.contract.contract_id,
                broker_contract_id=b.provider_contract_id,
                local_symbol=b.local_symbol,
                exchange="SMART",
                qualified_at=b.qualified_at,
                metadata_version="synthetic",
            )
            contract = OptionContract(
                leg.contract.contract_id,
                OptionContractKey(**leg.contract.model_dump(exclude={"contract_id"})),
                None,
                None,
                None,
                "UNKNOWN",
            )
            rows.append(
                QualificationResult(
                    leg.contract.contract_id, "EXACT", native, contract, ()
                )
            )
        self.native = rows
        return QualificationBatch(tuple(rows), utc_string(self.now))


class NativeRunner:
    def __init__(self, moment, scenario):
        self.moment = moment
        self.scenario = scenario
        self.previews = []
        self.send = AsyncMock(side_effect=AssertionError("NO NATIVE SEND ALLOWED"))

    async def admission_fence(self, target, enforce):
        return RunnerAdmissionFence(
            context=target,
            enforcement_version=1,
            generation_guard=True,
            required=True,
            checked_at=utc_string(
                self.moment[0] - timedelta(milliseconds=100)
                if enforce
                else self.moment[0]
            ),
            valid_until=utc_string(self.moment[0] + timedelta(seconds=4)),
        )

    async def preview_option_order(self, request):
        self.previews.append(request)
        fields = {
            "commission": "1.3",
            "minCommission": "1",
            "maxCommission": "1.5",
            "commissionCurrency": "USD",
        }
        if self.scenario == "fees_none":
            fields = {}
        elif self.scenario == "currency":
            fields["commissionCurrency"] = "EUR"
        elif self.scenario == "sentinel":
            fields["maxCommission"] = "1.7976931348623157E+308"
        hashed = (
            option_request_hash(request) if self.scenario != "mismatch" else "a" * 64
        )
        observed = (
            self.moment[0] + timedelta(seconds=31)
            if self.scenario == "expired_native_request"
            else self.moment[0]
        )
        native = NativeOptionCostObservation.from_native(
            scope=market_scope(TARGET),
            request_hash=hashed,
            observed_at=utc_string(observed),
            api_version="synthetic/only",
            native_fields=fields,
        )
        return OrderPreview(
            "BROKER_WHAT_IF",
            '100' if self.scenario in {'vertical', 'butterfly'} else None,
            native.estimate_cash,
            "USD",
            (),
            native.observed_at,
            native,
        )


async def harness(scenario="fresh"):
    moment = [NOW]
    db = AdmissionDB()
    initial = Repository(db.sessions, clock=lambda: moment[0])
    target = (
        TARGET.model_copy(update={"environment": "LIVE"})
        if scenario == "live"
        else TARGET
    )
    await initial.update_account_limits(
        AccountLimitsUpdate(
            context=target,
            actor="synthetic-user",
            command_id="saved",
            expected_version=0,
            max_open_risk_cash="100" if scenario == "limits" else "500",
            bp_limit_cash="90000",
        )
    )
    runner = NativeRunner(moment, scenario)
    account = N(snapshot=AsyncMock(return_value=snapshot(target=target)))
    exposure = ExposureService(initial, account=account, certified_sources={})
    orders = N(
        admission_readiness=AsyncMock(
            return_value=OrdersAdmissionEvidence(
                context=target,
                all_order_writers_admission_version=1,
                generation_guard=True,
                cash_policy_hashes=[],
                checked_at=utc_string(NOW),
                valid_until=utc_string(NOW + timedelta(seconds=4)),
            )
        )
    )
    activation = AccountAdmissionActivation(
        exposure, policies=AccountAdmissionPolicies(), orders=orders, runner=runner
    )
    await activation.activate(
        AccountAdmissionActivate(context=target, command_id="activate")
    )
    moment[0] += timedelta(seconds=6)
    extra_sql(db, moment)
    sql = db.execute

    async def storage(statement, p):
        normalized = " ".join(statement.split())
        if normalized.startswith("UPDATE option_protection_session SET"):
            db.protection[p["id"]].update(
                resource_version=p["version"],
                status=p["status"],
                payload=p["payload"],
                payload_hash=p["hash"],
            )
            return result()
        if normalized.startswith(
            "UPDATE account_exposure_claims SET account_checkpoint="
        ):
            db.claims[p["id"]]["account_checkpoint"] = p["checkpoint"]
            return result()
        if normalized.startswith(
            "UPDATE account_exposure_claims SET status='COMMITTED'"
        ):
            claim = db.claims[p["id"]]
            claim.update(
                status="COMMITTED",
                bound_order_group_id=p["order_id"],
                expires_at=None,
                resource_version=claim["resource_version"] + 1,
            )
            return result()
        if "SUM(remaining_bp_cash)" in normalized:
            rows = [
                v for v in db.claims.values() if v["status"] in {"HELD", "COMMITTED"}
            ]
            return result(
                dict(
                    bp=sum(v["remaining_bp_cash"] for v in rows),
                    cash=sum(v["remaining_cash"] for v in rows),
                    risk=sum(v["held_risk_cash"] for v in rows),
                )
            )
        return await sql(statement, p)

    db.execute = storage
    current = next(iter(db.budgets.values()))
    current.setdefault("snapshot_id", "initial")
    current.setdefault("snapshot_hash", "initial")
    repo = ExposureRepository(db.sessions, clock=lambda: moment[0])
    repo.admission_policies = activation.policies
    activation.exposure.repository = repo
    assert (await activation.readiness(target)).reason_codes == [
        "BASELINE_RISK_EVIDENCE_STALE"
    ]
    spec = strangle(moment[0], scenario)
    market = NativeMarket(moment[0], spec)
    account.snapshot.reset_mock()
    account.snapshot.return_value = snapshot(target=target, now=moment[0], sequence=2)
    protection = OptionProtectionRepository(repo)
    orders.claim_writer = AsyncMock(
        side_effect=lambda identity, claim: WriterLease(
            execution_target=target,
            protection_session_id=identity,
            guardian_instance_id=claim.guardian_instance_id,
            guardian_epoch=1,
            expires_at=utc_string(moment[0] + timedelta(seconds=15)),
            resource_version=1,
        )
    )
    guardian = OptionGuardian(
        protection,
        account=account,
        market=market,
        orders=orders,
        instance_id="synthetic-guardian",
    )
    guardian.admission_activation = activation
    policies = OptionEntryPolicies(
        [], fallback=PaperNativeEntryPolicies(guardian, clock=lambda: moment[0])
    )
    service = OptionEntryService(guardian, policies=policies)
    return N(
        moment=moment,
        db=db,
        repo=repo,
        activation=activation,
        spec=spec,
        market=market,
        runner=runner,
        account=account,
        orders=orders,
        guardian=guardian,
        policies=policies,
        service=service,
        protection=protection,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_delay", [0, 6])
async def test_native_paper_strangle_reaches_preparation_without_second_amount_policy(
    claim_delay,
):
    h = await harness()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return h.moment[0] if tz else h.moment[0].replace(tzinfo=None)

    with patch("src.risk_service.options_entry_service.datetime", Clock):
        receipt, local, intake = await start_and_advance(h.service, h.spec, h.moment[0])
    assert receipt["state"] == "PREPARED", receipt
    assert local["state"] == "OPEN_ACCEPTED" and not local["entry_counted"]
    assert len(h.runner.previews) == 2 and len(h.db.claims) == 1
    assert (await h.activation.readiness(TARGET)).reason_codes == []
    assert next(iter(h.db.limits.values()))["max_open_risk_cash"] == D("500")
    assert next(iter(h.db.limits.values()))["bp_limit_cash"] == D("90000")
    command = intake.await_args.args[0]
    details = await h.protection.get(command.order_group.protection_session_id, TARGET)
    policy = details.entry_authorization.risk_evidence.policy
    assert policy.method == "BROKER_WHAT_IF" and policy.certification is None
    assert policy.required_cash_bound == policy.incremental_risk_cash_bound == "253"
    assert policy.opening_fee_cash == policy.closing_fee_cash == "1.5"
    assert policy.paper_model is None
    if claim_delay:
        h.moment[0] += timedelta(seconds=claim_delay)
        assert (await h.activation.readiness(TARGET)).reason_codes == [
            "BASELINE_RISK_EVIDENCE_STALE"
        ]
        h.account.snapshot.return_value = snapshot(
            target=TARGET, now=h.moment[0], sequence=3
        )

    async def current_orders(query):
        body = dict(
            query=query.model_dump(mode="json"),
            ownership=h.account.snapshot.return_value.ownership.model_dump(mode="json"),
            financial_sequence=1,
            raw_sequence=1,
            groups=[],
            lots=[],
        )
        return ProtectionOrdersEvidence.model_validate(
            dict(**body, checkpoint=digest(body))
        )

    h.orders.protection_snapshot = AsyncMock(side_effect=current_orders)
    # Fixed LMT handoff remains valid under the original native request and
    # writer lease. Delayed claim uses independently refreshed funds above;
    # it must not rerun what-if or relabel the expired acquisition snapshot.
    reservation = await h.guardian.entry_authority(command, expected_version=1)
    assert reservation["status"] == "COMMITTED"
    assert (
        next(iter(h.db.claims.values()))["bound_order_group_id"]
        == command.order_group.order_group_id
    )
    approval = await h.guardian.entry_authority(command)
    approval.check(command, h.moment[0])
    assert (
        approval.spec == h.spec
        and approval.spec.execution_target.environment == "PAPER"
    )
    assert approval.command_hash == command.payload_hash
    assert (await h.activation.readiness(TARGET)).reason_codes == []
    assert (
        len(h.runner.previews) == 2
    )  # claim/send never refresh or extend cost evidence
    assert h.account.snapshot.await_args_list[-1].kwargs == {"refresh": False}
    # A process restart still validates the original retained proof, never mints a new TTL.
    restored = PaperNativeEntryPolicies(h.guardian, clock=lambda: h.moment[0])
    await restored.validate_current(
        details.entry_authorization.risk_evidence.request, policy
    )
    h.moment[0] += timedelta(seconds=31)
    with pytest.raises(OptionDomainError) as error:
        await h.guardian.entry_authority(command)
    assert error.value.code == "EXPOSURE_ESTIMATE_EXPIRED"
    assert len(h.runner.previews) == 2
    h.runner.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ['long_call', 'vertical', 'butterfly', 'sentinel', 'expiry_today'])
async def test_native_rth_routes_reach_guarded_orders_intake_with_actual_fee_estimates(scenario):
    h = await harness(scenario)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return h.moment[0] if tz else h.moment[0].replace(tzinfo=None)
    with patch('src.risk_service.options_entry_service.datetime', Clock):
        receipt, local, intake = await start_and_advance(h.service, h.spec, h.moment[0])
    assert receipt['state'] == 'PREPARED', receipt
    assert local['state'] == 'OPEN_ACCEPTED' and not local['entry_counted']
    command = intake.await_args.args[0]
    details = await h.protection.get(command.order_group.protection_session_id, TARGET)
    policy = details.entry_authorization.risk_evidence.policy
    assert policy.method == 'BROKER_WHAT_IF' and policy.paper_model is None
    assert policy.opening_fee_cash == policy.closing_fee_cash == ('1.3' if scenario == 'sentinel' else '1.5')
    assert policy.certification is None
    async def current_orders(query):
        body = dict(query=query.model_dump(mode='json'),
            ownership=h.account.snapshot.return_value.ownership.model_dump(mode='json'),
            financial_sequence=1, raw_sequence=1, groups=[], lots=[])
        return ProtectionOrdersEvidence.model_validate({**body, 'checkpoint': digest(body)})
    h.orders.protection_snapshot = AsyncMock(side_effect=current_orders)
    reservation = await h.guardian.entry_authority(command, expected_version=1)
    assert reservation['status'] == 'COMMITTED'
    approval = await h.guardian.entry_authority(command)
    approval.check(command, h.moment[0])
    assert len(command.order_group.legs) == len(h.spec.legs)
    assert len(h.runner.previews) == 2
    h.runner.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("fees_none", "FEE_ESTIMATE_UNAVAILABLE"),
        ("currency", "NATIVE_ENTRY_COST_INVALID"),
        ("mismatch", "NATIVE_ENTRY_COST_INVALID"),
        ("expired_native_request", "NATIVE_ENTRY_COST_INVALID"),
        ("live", "PAPER_MODEL_SCOPE_UNSUPPORTED"),
        ("short_leg", "NATIVE_MARGIN_UNAVAILABLE"),
        ("limits", "ACCOUNT_RISK_EXCEEDED"),
    ],
)
async def test_native_paper_chain_remains_fail_closed(scenario, expected):
    h = await harness(scenario)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return h.moment[0] if tz else h.moment[0].replace(tzinfo=None)

    with patch("src.risk_service.options_entry_service.datetime", Clock), \
         patch("src.risk_service.options_entry_resolution.datetime", Clock):
        receipt, local, intake = await start_and_advance(h.service, h.spec, h.moment[0])
    assert receipt["state"] == ("WAITING" if scenario == 'fees_none' else "REJECTED") and receipt["reasons"] == [expected], receipt
    assert local["state"] == ("PREPARING" if scenario == 'fees_none' else "BLOCKED") and not local["entry_counted"]
    assert not h.db.claims and not h.db.protection
    intake.assert_not_awaited()
    h.runner.send.assert_not_awaited()
    assert next(iter(h.db.limits.values()))["max_open_risk_cash"] == D(
        "100" if scenario == "limits" else "500"
    )
    assert next(iter(h.db.limits.values()))["bp_limit_cash"] == D("90000")
    if scenario == 'live':
        assert not h.runner.previews


def filled_observations(h, command):
    """Independent matched synthetic native positions and journal fills/lots."""
    base = snapshot(target=TARGET, now=h.moment[0], sequence=3)
    group = command.order_group
    positions = []
    owned = []
    lots = []
    fills = []
    fees = []
    for leg, binding in zip(h.spec.legs, h.spec.bindings):
        identity = "synthetic-lot-" + leg.leg_id
        fill_id = "synthetic-fill-" + leg.leg_id
        positions.append(
            BrokerPositionEvidence(
                contract=leg.contract,
                broker_binding_id=binding.provider_contract_id,
                broker_position_ref="synthetic-position-" + leg.leg_id,
                signed_contracts=1,
                cost_basis_cash="120",
                cost_basis_unit="CASH_TOTAL",
                average_premium_per_unit="1.2",
                deliverable_hash=digest("standard"),
                raw_cost_ref="synthetic-cost",
                broker_as_of=utc_string(h.moment[0]),
                received_at=utc_string(h.moment[0]),
            )
        )
        owned.append(
            OwnedLotEvidence(
                lot_id=identity,
                basket_id=h.spec.basket_id,
                round_id=group.round_id,
                contract_id=leg.contract.contract_id,
                signed_remaining_contracts=1,
                source_ref=fill_id,
            )
        )
        lots.append(
            dict(
                lot_id=identity,
                leg_id=leg.leg_id,
                contract_id=leg.contract.contract_id,
                signed_remaining_contracts=1,
                reserved_close_contracts=0,
            )
        )
        fills.append(
            dict(
                fill_id=fill_id,
                broker_execution_id=fill_id,
                revision=1,
                order_group_id=group.order_group_id,
                leg_id=leg.leg_id,
                contract_id=leg.contract.contract_id,
                side="BUY",
                contracts=1,
                price="1.2",
                multiplier=100,
                effective_at=utc_string(h.moment[0]),
                source="SYNTHETIC_ONLY",
                is_bust=False,
            )
        )
        fees.append(
            dict(
                fill_id=fill_id,
                revision=1,
                fee_cash="0.65",
                currency="USD",
                status="FINAL",
                effective_at=utc_string(h.moment[0]),
            )
        )
    observed = base.observation.model_copy(update=dict(positions=positions))
    ownership = base.ownership.model_copy(update=dict(lots=owned))
    reconciled = reconcile_account(observed, ownership)
    account = AccountEvidenceSnapshot(
        **(
            reconciled.model_dump(mode="json")
            | dict(
                capabilities=base.capabilities,
                account_sequence=3,
                recorded_at=utc_string(h.moment[0]),
                checkpoint=digest(
                    dict(
                        evidence=reconciled.checkpoint,
                        capabilities=base.capabilities.model_dump(mode="json"),
                        account_sequence=3,
                        blocking_reasons=[],
                    )
                ),
            )
        )
    )
    query = ProtectionOrdersQuery(
        context=TARGET,
        protection_session_id=group.protection_session_id,
        basket_id=h.spec.basket_id,
        round_id=group.round_id,
        plan_hash=group.plan_hash,
    )
    body = dict(
        query=query.model_dump(mode="json"),
        ownership=ownership.model_dump(mode="json"),
        financial_sequence=2,
        raw_sequence=2,
        groups=[
            dict(
                order_group=group.model_copy(update={"status": "FILLED"}).model_dump(
                    mode="json"
                ),
                resource_version=2,
                active_close=False,
                progress_reasons=[],
                dispatch_attempted=True,
            )
        ],
        lots=lots,
        opening_fills=fills,
        opening_fee_revisions=fees,
    )
    orders = ProtectionOrdersEvidence.model_validate(
        dict(**body, checkpoint=digest(body))
    )
    return account, orders


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,exhausted", [("USER", False), ("GLOBAL_HALT", False), ("USER", True)]
)
async def test_mock_filled_paid_longs_keep_close_authority_and_attempt_limits(
    reason, exhausted
):
    h = await harness()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return h.moment[0] if tz else h.moment[0].replace(tzinfo=None)

    with patch("src.risk_service.options_entry_service.datetime", Clock):
        receipt, _, intake = await start_and_advance(h.service, h.spec, h.moment[0])
    assert receipt["state"] == "PREPARED"
    command = intake.await_args.args[0]
    identity = command.order_group.protection_session_id
    original = await h.protection.get(identity, TARGET)

    async def empty_orders(query):
        body = dict(
            query=query.model_dump(mode="json"),
            ownership=h.account.snapshot.return_value.ownership.model_dump(mode="json"),
            financial_sequence=1,
            raw_sequence=1,
            groups=[],
            lots=[],
        )
        return ProtectionOrdersEvidence.model_validate(
            dict(**body, checkpoint=digest(body))
        )

    h.orders.protection_snapshot = AsyncMock(side_effect=empty_orders)
    assert (await h.guardian.entry_authority(command, expected_version=1))[
        "status"
    ] == "COMMITTED"
    account, orders = filled_observations(h, command)
    held = await h.protection.record_inputs(
        orders, account, owner=h.guardian.instance_id, epoch=1
    )
    assert held.session.status == "ARMED" and [
        leg.signed_contracts for leg in held.session.actual_legs
    ] == [1, 1]
    close_request = ProtectionCloseRequest(
        context=TARGET,
        command_id="synthetic-close",
        expected_version=held.session.resource_version,
        reason=reason,
    )
    requested = await h.protection.change(identity, close_request)
    assert (
        await h.protection.change(identity, close_request)
    ) == requested  # retained intent receipt
    if exhausted:
        body = orders.model_dump(mode="json", exclude={"checkpoint"})
        for i in range(3):
            group = command.order_group.model_dump(mode="json")
            group.update(
                order_group_id="synthetic-canceled-" + str(i),
                command_id="synthetic-close-" + str(i),
                intent_id=requested.active_close_intent_id,
                action="CLOSE",
                status="CANCELED",
                reservation_id=None,
                close_permit_id="synthetic-old-permit-" + str(i),
                signed_limit="-1",
            )
            for leg in group["legs"]:
                leg.update(side="SELL", position_intent="SELL_TO_CLOSE")
            body["groups"].append(
                dict(
                    order_group=group,
                    resource_version=2,
                    active_close=False,
                    progress_reasons=[],
                    dispatch_attempted=True,
                )
            )
        orders = ProtectionOrdersEvidence.model_validate(
            dict(**body, checkpoint=digest(body))
        )
    h.account.snapshot.return_value = account
    h.orders.protection_snapshot = AsyncMock(return_value=orders)
    h.orders.submit_group = AsyncMock(return_value="SYNTHETIC_ORDERS_INTAKE_ONLY")
    with patch("src.risk_service.options_guardian.datetime", Clock), patch(
        "ati_shared_sdk.common.options.account_client.datetime", Clock
    ):
        if exhausted:
            with pytest.raises(OptionDomainError) as error:
                await h.guardian.close(requested)
            assert error.value.code == "MAX_ORDER_ATTEMPTS"
            h.orders.submit_group.assert_not_awaited()
        else:
            assert await h.guardian.close(requested) == "SYNTHETIC_ORDERS_INTAKE_ONLY"
            retained = await h.protection.get(identity, TARGET)
            authority = retained.close_authorization
            assert authority.command.order_group.action == "CLOSE"
            assert [leg.side for leg in authority.command.order_group.legs] == [
                "SELL",
                "SELL",
            ]
            assert (
                sum(
                    item.contracts for item in authority.command.closing_lot_allocations
                )
                == 2
            )
            assert authority.command.order_group.reservation_id is None
            assert (
                authority.command.order_group.close_permit_id
                == authority.permit.permit_id
            )
            assert (
                retained.entry_authorization.risk_evidence.policy
                == original.entry_authorization.risk_evidence.policy
            )
            assert (
                retained.entry_authorization.risk_evidence.policy.closing_fee_cash
                == "1.5"
            )
            assert (
                retained.entry_authorization.risk_evidence.policy.certification is None
            )
            assert await h.guardian.close(retained) == "SYNTHETIC_ORDERS_INTAKE_ONLY"
            assert (
                h.orders.submit_group.await_args_list[0]
                == h.orders.submit_group.await_args_list[1]
            )
            assert (
                await h.protection.get(identity, TARGET)
            ).close_authorization == authority
    assert len(h.runner.previews) == 2
    h.runner.send.assert_not_awaited()
