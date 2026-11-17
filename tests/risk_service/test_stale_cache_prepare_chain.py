"""Synthetic Local/Risk prepare chain; no broker, credentials or real inventory.

Production Local start/advance, admission, policy, entry math, prepare/reserve and resolution run.
Only SQL storage, clock, Account/Market inputs, writer lease and Orders intake are fixtures.
This is not an InnoDB concurrency, native broker or production acceptance test.
"""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import json
from weakref import WeakValueDictionary
import pytest

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_calendar import (
    OptionCalendar,
    OptionCalendarSource,
    OptionTradingSession,
)
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.market_calendar import (
    OptionMarketCalendarEvidence,
    calendar_deadlines,
)
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.orders_control import WriterLease
from src.risk_service.exposure_repository import ExposureRepository
from src.risk_service.options_entry_policies import OptionEntryPolicies
from src.risk_service.options_entry_service import OptionEntryService
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_protection import OptionProtectionRepository
from tests.risk_service.test_settings_backed_admission import (
    setup,
    snapshot,
    command,
    NOW,
    TARGET,
)


def result(value=None, rows=None):
    return N(
        mappings=lambda: N(
            first=lambda: deepcopy(value), all=lambda: deepcopy(rows or [])
        )
    )


def extra_sql(db, moment):
    original = db.execute
    db.claims = {}
    db.protection = {}
    db.protection_commands = {}
    db.resolutions = {}

    async def execute(sql, p):
        sql = " ".join(sql.split())
        key = p.get("key")
        if sql == "SELECT UTC_TIMESTAMP(6) AS now":
            return result(dict(now=moment[0].replace(tzinfo=None)))
        if sql.startswith("UPDATE account_exposure_budget SET profile_id=:profile_id"):
            row = db.budgets[key]
            row.update({k: v for k, v in p.items() if k not in {"key", "checkpoint"}})
            row.update(account_checkpoint=p["checkpoint"], revision=row["revision"] + 1)
            for k in (
                "free_bp_cash",
                "cash_available",
                "open_risk_cash",
                "max_open_risk_cash",
                "bp_limit_cash",
            ):
                row[k] = D(row[k])
            return result()
        if sql.startswith("UPDATE account_exposure_budget SET account_evidence="):
            db.budgets[key].update(
                account_evidence=p["proof"], account_evidence_hash=p["hash"]
            )
            return result()
        if sql.startswith("SELECT * FROM option_entry_resolution"):
            return result(db.resolutions.get((key, p["id"])))
        if sql.startswith("SELECT * FROM option_protection_command"):
            return result(
                db.protection_commands.get((key, p.get("id", p.get("command"))))
            )
        if sql.startswith("SELECT session_id FROM option_protection_session"):
            return result(
                next(
                    (
                        x
                        for x in db.protection.values()
                        if x["round_id"] == p.get("round")
                        or x["session_id"] == p.get("id")
                    ),
                    None,
                )
            )
        if sql.startswith("SELECT * FROM option_protection_session"):
            return result(db.protection.get(p["id"]))
        if sql.startswith("INSERT INTO option_protection_session"):
            db.protection[p["id"]] = dict(
                session_id=p["id"],
                account_key=key,
                round_id=p["round"],
                resource_version=p["version"],
                status=p["status"],
                payload=p["payload"],
                payload_hash=p["hash"],
            )
            return result()
        if sql.startswith("INSERT INTO option_protection_command"):
            db.protection_commands[key, p["command"]] = dict(p)
            return result()
        if sql.startswith("SELECT * FROM account_exposure_claims"):
            if "expires_at<=" in sql:
                return result(rows=[])
            return result(
                next(
                    (
                        v
                        for v in db.claims.values()
                        if v["reservation_id"] == p.get("id")
                        or (
                            v["account_key"] == key
                            and v["command_id"] == p.get("command")
                        )
                    ),
                    None,
                )
            )
        if sql.startswith("SELECT reservation_id FROM account_exposure_claims"):
            return result()
        if "SUM(remaining_bp_cash)" in sql:
            return result(dict(bp=D(0), cash=D(0), risk=D(0)))
        if sql.startswith("INSERT INTO account_exposure_claims"):
            db.claims[p["id"]] = dict(
                reservation_id=p["id"],
                account_key=key,
                command_id=p["command_id"],
                request_hash=p["request_hash"],
                order_payload_hash=p["order_payload_hash"],
                owner_domain=p["owner_domain"],
                owner_id=p["owner_id"],
                profile_id=p["profile_id"],
                generation=p["expected_generation"],
                status="HELD",
                held_bp_cash=D(p["required_bp_cash"]),
                held_cash=D(p["required_cash"]),
                held_risk_cash=D(p["incremental_risk_cash"]),
                remaining_bp_cash=D(p["required_bp_cash"]),
                remaining_cash=D(p["required_cash"]),
                account_checkpoint=p["account_checkpoint"],
                created_at=p["now"],
                expires_at=p["expiry"],
                resource_version=1,
                source_claim=p["source_claim"],
                claim_hash=p["claim_hash"],
                bound_order_group_id=None,
                bound_legacy_order_id=None,
            )
            return result()
        if sql.startswith("INSERT INTO option_entry_resolution"):
            db.resolutions[key, p["id"]] = dict(
                account_key=key,
                command_id=p["id"],
                round_id=p["round"],
                request_hash=p["request"],
                payload=p["payload"],
                payload_hash=p["hash"],
            )
            return result()
        return await original(sql, p)

    db.execute = execute


def spec_for(now):
    from ati_shared_sdk.common.options.plan_profiles import profile_pin

    data = json.loads(
        (Path(__file__).parents[1] / "orders/fixtures/options-journal.json").read_text()
    )["spec"]
    data.update(plan_profile="T09", template_pins=[profile_pin("T09")])
    data["execution_target"] = TARGET.model_dump(mode="json")
    for leg, binding in zip(data["legs"], data["bindings"]):
        contract = leg["contract"]
        contract["expiry"] = "2026-11-20"
        contract["contract_id"] = "opt_" + content_hash("CanonicalContract", contract)
        binding.update(
            contract_id=contract["contract_id"],
            broker=TARGET.broker,
            environment=TARGET.environment,
            profile_id=TARGET.profile_id,
            generation=TARGET.expected_generation,
            qualified_at=utc_string(now),
            metadata_hash=digest(contract),
        )
    data["entry_policy"].update(
        valid_from=utc_string(now - timedelta(minutes=1)),
        entry_deadline=utc_string(now + timedelta(hours=1)),
        trade_date=now.date().isoformat(),
    )
    data["exit_policy"]["due_at"] = utc_string(now + timedelta(hours=2))
    data["confirmation"].update(
        quote_as_of=utc_string(now), confirmed_at=utc_string(now)
    )
    return OptionExecutionSpec.model_validate(data)


class Market:
    def __init__(self, now, target=TARGET):
        self.now = now
        self.calls = []
        self.target = target

    async def resolve(self, target, query):
        from algo_trader_broker_sdk.options import (BrokerOptionBinding, OptionContract,
            OptionContractKey, QualificationResult, QualificationBatch)
        assert target == self.target
        rows = []
        for leg, binding in zip(self.spec.legs, self.spec.bindings):
            native = BrokerOptionBinding('synthetic-adapter', 'synthetic', target.environment.lower(),
                target.account_id, leg.contract.contract_id, binding.provider_contract_id,
                binding.local_symbol, binding.exchange, binding.qualified_at, 'synthetic')
            contract = OptionContract(leg.contract.contract_id,
                OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})), None, None, None, 'UNKNOWN')
            rows.append(QualificationResult(leg.contract.contract_id, 'EXACT', native, contract, ()))
        return QualificationBatch(tuple(rows), utc_string(self.now))

    async def capabilities(self, target):
        return N(adapter_id='synthetic-adapter', adapter_version='synthetic',
            observed_at=utc_string(self.now), expires_at=utc_string(self.now+timedelta(minutes=1)),
            shapes=[N(structure=family, max_legs=1, native_combo=False,
                      capability=N(status='IMPLEMENTED'), net_tick='0.01')
                    for family in ('LONG_CALL', 'LONG_PUT')])

    async def snapshot(self, query):
        self.calls.append("quote")
        now = utc_string(self.now)
        quotes = [
            dict(
                contract_id=leg.contract.contract_id,
                bid="2" if leg.ratio > 0 else "1",
                ask="2.2" if leg.ratio > 0 else "1.2",
                bid_size=100,
                ask_size=100,
                as_of=now,
                received_at=now,
                provider=self.target.broker,
                feed="OPRA",
                quality="EXECUTABLE",
                delta="0.5",
                gamma="0.01",
                vega_per_vol_point="0.1",
                theta_per_day="-0.01",
                iv_decimal="0.2",
                greeks_source="SYNTHETIC",
                greeks_as_of=now,
                oi=None,
                oi_date=None,
            )
            for leg in query.legs
        ]
        body = dict(
            query=query.model_dump(mode="json"),
            snapshot_id="synthetic-market",
            feed="OPRA",
            quotes=quotes,
            missing_contract_ids=[],
            observed_at=now,
            expires_at=utc_string(self.now + timedelta(seconds=3)),
            capability_revision="fixture",
            capability_status="IMPLEMENTED",
            executable=True,
            quality_reasons=[],
            execution_shape=dict(
                structure="CALL_DEBIT_VERTICAL",
                route="NATIVE",
                capability=dict(
                    status="IMPLEMENTED", reason_codes=[], evidence_refs=[]
                ),
                max_legs=2,
                max_ratio=1,
                net_tick="0.01",
                zero_net_price=False,
                native_combo=True,
                native_replace=False,
                mixed_open_close=False,
            ),
        )
        return OptionMarketEvidence.model_validate(
            dict(**body, snapshot_hash=digest(body))
        )

    async def calendar(self, query):
        self.calls.append("calendar")
        now = self.now
        native = OptionCalendar(
            scope=market_scope(self.target),
            trade_date=now.date().isoformat(),
            timezone="America/New_York",
            observed_at=utc_string(now),
            expires_at=utc_string(now + timedelta(minutes=5)),
            revision="synthetic",
            sources=(
                OptionCalendarSource(
                    "https://example.invalid/synthetic",
                    utc_string(now),
                    utc_string(now - timedelta(days=1)),
                    utc_string(now + timedelta(days=1)),
                    "fixture",
                ),
            ),
            sessions=tuple(
                OptionTradingSession(
                    leg.contract.contract_id,
                    now.date().isoformat(),
                    True,
                    utc_string(now - timedelta(hours=1)),
                    utc_string(now + timedelta(hours=3)),
                    utc_string(now + timedelta(hours=3)),
                    utc_string(now + timedelta(hours=3)),
                    None,
                    (),
                )
                for leg in query.legs
            ),
        )
        due, entry, reasons = calendar_deadlines(query, native, "IMPLEMENTED")
        body = dict(
            query=query.model_dump(mode="json"),
            calendar=dataclass_to_payload(native),
            due_at=due,
            entry_deadline=entry,
            capability_status="IMPLEMENTED",
            expires_at=native.expires_at,
            reason_codes=reasons,
        )
        return OptionMarketCalendarEvidence.model_validate(
            dict(**body, evidence_hash=digest(body))
        )


async def start_and_advance(service, spec, moment):
    """Real Local start/advance and Risk outcome; fixture only storage/Orders intake."""
    from ati_shared_sdk.common.options.entry_client import OptionEntryOutcome
    from ati_shared_sdk.common.options.models import (
        PlanVersion,
        StartBasket,
        CommandAccepted,
    )
    from ati_options.repository import LocalOptionsRepository
    from ati_options.service import LocalOptionsService
    from ati_options.plan_binding import plan_spec, plan_hash

    class LocalDB(LocalOptionsRepository):
        def __init__(self):
            self.current = None
            self.saved_receipts = {}
            self.basket_row = dict(
                basket_id=spec.basket_id,
                subject="synthetic-user",
                resource_version=1,
                status="READY",
                current_plan_id="synthetic-plan",
            )
            plan = PlanVersion(
                plan_id="synthetic-plan",
                basket_id=spec.basket_id,
                version=1,
                spec=plan_spec(spec),
                content_hash=plan_hash(spec),
                resource_version=1,
                status="CONFIRMED",
            )
            self.plan = dict(
                payload=canonical_bytes(plan.model_dump(mode="json")).decode(),
                payload_hash=digest(plan.model_dump(mode="json")),
                reference_snapshot=None,
                reference_snapshot_hash=None,
            )
            self.plan_document = plan.model_dump(mode='json')

        async def read(self, basket_id, subject):
            assert basket_id == spec.basket_id and subject == 'synthetic-user'
            return {**self.basket_row, 'plan': deepcopy(self.plan_document)}

        @asynccontextmanager
        async def sessions(self):
            yield self

        async def execute(self, sql, p):
            sql = " ".join(sql.split())
            if sql == "SELECT UTC_TIMESTAMP(6) AS now":
                return result(dict(now=moment.replace(tzinfo=None)))
            if sql.startswith("SELECT * FROM option_local_plan"):
                return result(self.plan)
            if sql.startswith("SELECT round_id FROM option_local_round"):
                return result()
            if sql.startswith("SELECT COUNT(*) AS attempts"):
                return result(dict(attempts=0, total=0, daily_attempts=0, daily=0))
            if sql.startswith("SELECT * FROM option_local_grant"):
                return result(rows=[])
            if sql.startswith("INSERT INTO option_local_round"):
                self.current = json.loads(p["payload"])
                return result()
            if sql.startswith("UPDATE option_local_basket"):
                self.basket_row.update(resource_version=2, status="RUNNING")
                return result()
            raise AssertionError(sql)

        async def basket(self, *args, **kwargs):
            return deepcopy(self.basket_row)

        async def previous(self, *args, **kwargs):
            return None

        async def receipt(self, *args, **kwargs):
            pass

        async def round(self, identity, *args):
            assert self.current["round_id"] == identity
            return deepcopy(self.current)

        async def transition(self, identity, prior, current):
            assert (
                self.current["round_id"] == identity and self.current["state"] == prior
            )
            self.current = deepcopy(current)

    repository = LocalDB()
    outcomes = []

    async def outcome(request):
        raw = await service.outcome(request)
        outcomes.append(raw)
        return OptionEntryOutcome.model_validate(raw)

    async def accepted(cmd):
        return CommandAccepted(
            command_id=cmd.order_group.command_id,
            status="ACCEPTED",
            resource_id=cmd.order_group.order_group_id,
            resource_version=1,
            status_url="/synthetic-only",
            correlation_id="synthetic-intake",
        )

    intake = AsyncMock(side_effect=accepted)
    local = LocalOptionsService.__new__(LocalOptionsService)
    local.product_access = None
    local.repository = repository
    local.risk = N(prepare_outcome=outcome)
    local.orders = N(submit_group=intake)
    async def bind_fixed_plan(plan):
        assert plan.protocol == 'option-plan/1.0' and plan.legs == spec.legs
        # Synthetic native binding boundary: the production Local round now
        # sends a neutral plan to Guard, rather than selecting an account.
        return spec
    local.guard = N(guard=AsyncMock(), current=AsyncMock(return_value=spec.execution_target),
        bind_plan=AsyncMock(side_effect=bind_fixed_plan))
    service.guardian.market.spec = spec
    local.proposals = N(market=service.guardian.market)
    local.protection = None
    local.new_entry_enabled = True
    local.worker_locks = WeakValueDictionary()
    started = await local.start(
        spec.basket_id,
        StartBasket(
            expected_version=1,
            plan_hash=plan_hash(spec),
            trade_date=moment.date().isoformat(),
            execution_target=spec.execution_target,
        ),
        "synthetic-user",
        "start-only",
    )
    assert started["state"] == "PREPARING" and not outcomes and not intake.await_count
    advanced = await local.advance(started["round_id"])
    return outcomes[0], advanced, intake


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "missing_policy",
        "fresh",
        "stale_stock_input",
        "missing_closing_fee",
        "saved_limit",
    ],
)
async def test_stale_readiness_does_not_preempt_fresh_prepare(scenario):
    db, _, activation = await setup()
    await activation.activate(command())
    moment = [NOW + timedelta(seconds=6)]
    extra_sql(db, moment)
    repo = ExposureRepository(db.sessions, clock=lambda: moment[0])
    repo.admission_policies = activation.policies
    activation.exposure.repository = repo
    current = next(iter(db.budgets.values()))
    current.setdefault("snapshot_id", "initial")
    current.setdefault("snapshot_hash", "initial")
    assert (await activation.readiness(TARGET)).reason_codes == [
        "ACCOUNT_SNAPSHOT_STALE"
    ]
    spec = spec_for(moment[0])
    fresh = snapshot(
        now=moment[0], sequence=2, stock_age=6 if scenario == "stale_stock_input" else 0
    )
    if scenario == "saved_limit":
        next(iter(db.limits.values()))["max_open_risk_cash"] = D("100")
    account = N(snapshot=AsyncMock(return_value=fresh))
    market = Market(moment[0])
    protection = OptionProtectionRepository(repo)
    orders = N(
        claim_writer=AsyncMock(
            side_effect=lambda identity, claim: WriterLease(
                execution_target=TARGET,
                protection_session_id=identity,
                guardian_instance_id=claim.guardian_instance_id,
                guardian_epoch=1,
                expires_at=utc_string(moment[0] + timedelta(seconds=15)),
                resource_version=1,
            )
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
    policy = OptionEntryPolicyEvidence(
        context=TARGET,
        plan_hash=content_hash("OptionExecutionSpec", spec.model_dump(mode="json")),
        policy_id="synthetic-bounds",
        revision=1,
        source_ref="SYNTHETIC_TEST_ONLY",
        method="CERTIFIED_CONSERVATIVE",
        required_cash_bound="265.2",
        required_buying_power_bound="265.2",
        incremental_risk_cash_bound="265.2",
        assignment_cash_requirement="0",
        opening_fee_cash="2.6",
        closing_fee_cash="2.6",
        as_of=utc_string(moment[0]),
        expires_at=utc_string(moment[0] + timedelta(minutes=5)),
    )
    if scenario == "missing_closing_fee":
        policy = policy.model_copy(update=dict(closing_fee_cash=None))
    service = OptionEntryService(
        guardian,
        policies=OptionEntryPolicies([] if scenario == "missing_policy" else [policy]),
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment[0] if tz else moment[0].replace(tzinfo=None)

    with patch("src.risk_service.options_entry_service.datetime", Clock), patch("src.risk_service.options_entry_resolution.datetime", Clock):
        receipt, local, intake = await start_and_advance(service, spec, moment[0])
    if scenario == "missing_policy":
        assert receipt["state"] == "REJECTED" and receipt["reasons"] == [
            "EXPOSURE_POLICY_UNAVAILABLE"
        ]
        assert not db.claims and not db.protection
        account.snapshot.assert_awaited_once_with(TARGET, refresh=True)
        orders.claim_writer.assert_not_awaited()
        assert market.calls == ['calendar','quote']
        assert local["state"] == "BLOCKED" and not local["entry_counted"]
        intake.assert_not_awaited()
    elif scenario in {"fresh", "stale_stock_input"}:
        assert receipt["state"] == "PREPARED"
        assert len(db.claims) == len(db.protection) == 1
        assert next(iter(db.claims.values()))["status"] == "HELD"
        assert strict_current(db)["observation"]["as_of"] == utc_string(moment[0])
        assert (await activation.readiness(TARGET)).reason_codes == []
        account.snapshot.assert_awaited_once_with(TARGET, refresh=True)
        orders.claim_writer.assert_awaited_once()
        assert market.calls == ["calendar", "quote"]
        assert local["state"] == "OPEN_ACCEPTED" and not local["entry_counted"]
        intake.assert_awaited_once()
    else:
        code = {
            "missing_closing_fee": "FEE_ESTIMATE_UNAVAILABLE",
            "saved_limit": "ACCOUNT_RISK_EXCEEDED",
        }[scenario]
        assert receipt["state"] == ('WAITING' if scenario == 'missing_closing_fee' else 'REJECTED') and receipt["reasons"] == [code]
        assert not db.claims and not db.protection
        assert next(iter(db.limits.values()))["max_open_risk_cash"] == (
            D("100") if scenario == "saved_limit" else D("500")
        )
        assert local["state"] == ('PREPARING' if scenario == 'missing_closing_fee' else 'BLOCKED') and not local["entry_counted"]
        intake.assert_not_awaited()


def strict_current(db):
    return json.loads(next(iter(db.budgets.values()))["account_evidence"])
