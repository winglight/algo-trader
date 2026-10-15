"""Original account-capability gate with explicitly synthetic reviewed evidence."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from algo_trader_broker_sdk.errors import BrokerCapabilityError

from algo_trader_broker_sdk.options_capabilities import OptionCapabilities, OptionCapability, OptionShapeCapability
from algo_trader_broker_sdk.options_account import OptionAccountPermissions
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from src.broker_runner.options_certification import AccountCertificate, OptionCertificates


def native(scope, *, broker="ALPACA"):
    now = datetime.now(timezone.utc)
    implemented = OptionCapability("IMPLEMENTED", ("ACCOUNT_CERTIFICATION_REQUIRED",), ())
    missing = OptionCapability("IMPLEMENTED", ("GREEKS_UNITS_UNVERIFIED",), ())
    unsupported = OptionCapability("UNSUPPORTED", ("NOT_IMPLEMENTED",), ())
    return OptionCapabilities(scope, "alpaca_paper" if broker == "ALPACA" else "ibkr_paper", "fixture-version",
        "fixture-native-revision", utc_string(now), utc_string(now + timedelta(seconds=30)),
        implemented, implemented, missing, implemented, unsupported, implemented, implemented,
        unsupported, unsupported, implemented, implemented, ("OPRA",),
        (OptionShapeCapability('LONG_CALL','NATIVE',implemented,1,1,'0.01',False,False,False,False),))


def certificate(caps, *, broker="ALPACA", **overrides):
    now = datetime.now(timezone.utc)
    record = dict(schema_version="option-account-certificate/1", broker=broker, environment="PAPER",
        account_id=caps.scope.account, adapter_id=caps.adapter_id, adapter_version=caps.adapter_version,
        native_revision=caps.revision, ib_server_version=180 if broker == "IBKR" else None,
        evidence_kind="ENGINEERING_FIXTURE", reviewed_by="synthetic-operator", reviewed_at=utc_string(now - timedelta(seconds=1)),
        expires_at=utc_string(now + timedelta(minutes=5)), features={"quotes": ["a" * 64], "greeks": ["b" * 64],
            "account_permissions": ["c" * 64]}, feeds=["OPRA"], shapes=[], approval_level="fixture-approval",
        permitted_structures=["LONG_CALL"], trading_entitlement="ALLOWED")
    record.update(overrides)
    record["certificate_hash"] = digest(record)
    return record


def test_review_metadata_accepts_independent_provider_and_adapter_id_with_stable_legacy_wire():
    from algo_trader_broker_sdk.options import OptionScope
    scope=OptionScope('options/1.0','d'*64,'profile',1,'account','live')
    caps=replace(native(scope),adapter_id='third-adapter')
    wire=certificate(caps,broker='provider-v3',environment='LIVE')
    record=AccountCertificate.model_validate(wire)
    assert record.model_dump(mode='json')==wire
    records=OptionCertificates([wire])
    assert records.select(scope,'provider-v3',caps)==record
    assert records.select(scope,'other-provider',caps) is None
    assert records.select(scope,'provider-v3',replace(caps,adapter_id='other-adapter')) is None
    assert not records.capabilities(replace(caps,shapes=()),record).shapes


def test_original_capability_gate_preserves_fixture_level_runtime_gaps_and_scope():
    from algo_trader_broker_sdk.options import OptionScope
    scope = OptionScope("options/1.0", "d" * 64, "profile-a", 1, "fixture-account", "paper")
    caps = native(scope, broker="IBKR")
    wire = certificate(caps, broker="IBKR", shapes=[dict(structure="LONG_CALL", net_tick="0.01",
        zero_net_price=False, evidence_refs=["d" * 64])])
    records = OptionCertificates.from_json(canonical_bytes([wire]).decode())
    record = records.select(scope, "IBKR", caps, server_version=180)
    observed = records.capabilities(caps, record)
    assert observed.quotes.status == observed.shapes[0].capability.status == "FIXTURE_VERIFIED"
    assert observed.greeks == caps.greeks and observed.exercise == caps.exercise
    assert observed.revision == digest([caps.revision, record.certificate_hash])
    assert records.select(replace(scope, account="another-account"), "IBKR", caps, server_version=180) is None
    assert records.select(scope, "IBKR", caps, server_version=181) is None
    assert records.select(scope, "IBKR", replace(caps, revision="new-code"), server_version=180) is None
    assert observed.require_entry(scope=scope, structure="LONG_CALL", route="NATIVE", feed="OPRA",
        now=datetime.now(timezone.utc)) == observed.shapes[0]
    changed = {**wire, "reviewed_by": "changed"}
    with pytest.raises(ValidationError, match="CERTIFICATE_INVALID"):
        AccountCertificate.model_validate(changed)


def test_reviewed_permission_input_preserves_native_denial_and_data_unknown():
    from algo_trader_broker_sdk.options import OptionScope
    scope = OptionScope("options/1.0", "d" * 64, "profile-a", 1, "fixture-account", "paper")
    caps = native(scope)
    # BROKER_PAPER is an explicit test input, never installed in runtime config.
    record = AccountCertificate.model_validate(certificate(caps, evidence_kind="BROKER_PAPER"))
    value = OptionAccountPermissions(scope, "UNKNOWN", None, (), "DENIED", "UNKNOWN", "UNKNOWN", "AVAILABLE_FUNDS",
        caps.observed_at, caps.expires_at, "native-read", ("IB_CONNECTION_READ_ONLY", "IB_OPTION_APPROVAL_UNOBSERVED"))
    observed = OptionCertificates.permissions(value, record)
    assert observed == value
    assert observed.approval_status == "UNKNOWN" and observed.permitted_structures == ()
    assert observed.trading_entitlement == "DENIED" and observed.data_entitlement == "UNKNOWN"
    assert observed.lifecycle_support == "UNKNOWN" and observed.reason_codes == value.reason_codes
    assert OptionCertificates.permissions(replace(value, approval_status="DENIED"), record).approval_status == "DENIED"
    expired = certificate(caps, reviewed_at="2026-01-01T00:00:00Z", expires_at="2026-01-02T00:00:00Z")
    assert OptionCertificates([expired]).select(scope, "ALPACA", caps) is None


def test_typed_http_certificate_read_and_durable_archive_use_verified_account():
    from tests.broker_runner.test_options_context_mariadb import database, runtime, http_client, ROOT
    from src.broker_runner.options_journal import RunnerOptionJournal
    async def scenario():
        async with database() as (repo, native_hash, sessions):
            context, selection, adapter, *_ = runtime(repo, native_hash)
            connection = await context.establish(selection)
            scope = connection.scope
            caps = native(scope)
            wire = certificate(caps)
            context.certificates = OptionCertificates([wire])
            context.journal = RunnerOptionJournal(sessions)
            adapter.option_capabilities = AsyncMock(return_value=caps)
            adapter.option_account_permissions = AsyncMock(return_value=OptionAccountPermissions(scope,
                "UNKNOWN", None, (), "UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN", caps.observed_at, caps.expires_at, "native-read", ()))
            sql = (ROOT / "data/algo_trader.sql").read_text().split("-- ATI_OPTIONS_V9_LIFECYCLE_EVIDENCE_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_LIFECYCLE_EVIDENCE_END", 1)[0]
            async with sessions() as session:
                for statement in sql.split(";"):
                    if statement.strip(): await session.execute(statement)
            try:
                async with http_client(context) as (client, _, _):
                    result = await client.option_capabilities(scope)
                    assert result == caps
                    assert result == await context.capability_read(scope)
                    permission = await client.option_account_permissions(scope)
                    assert permission.approval_status == "UNKNOWN"  # fixture cannot grant approval
                    async with sessions() as session:
                        row = (await session.execute("""SELECT raw_payload FROM broker_option_lifecycle_evidence
                            WHERE account_key=:key AND raw_hash=:hash""", {"key": scope.execution_target, "hash": wire["certificate_hash"]})).mappings().first()
                    assert row is None  # No certificate is read or stored on this route.
            finally:
                async with sessions() as session:
                    await session.execute("DELETE FROM broker_option_lifecycle_evidence WHERE account_key=:key", {"key": scope.execution_target})
    asyncio.run(scenario())
