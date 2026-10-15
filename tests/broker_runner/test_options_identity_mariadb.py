"""Historical facts keep exact hashes while native adapters supply identity proofs."""
import asyncio
from types import SimpleNamespace

import pytest

from algo_trader_broker_adapter_alpaca_paper.options_identity import execution_identity
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.options_identity import identity_page
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_ownership import payload
from src.orders.options_store import row
from tests.broker_runner.test_options_journal_mariadb import database, query, runner_http
from tests.orders.test_options_groups_mariadb import database as orders_database, prepare, lots
from tests.orders.test_options_alias_mariadb import bound_inputs, fact

pytestmark = pytest.mark.integration


def test_legacy_identity_is_backfilled_on_replay_without_rewriting_event_or_fact_hashes():
    async def scenario():
        async with database() as (journal, target, _, context, _), orders_database(target) as (groups, _, sessions, _):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            legacy = fact(target, command, "ALPACA_ACTIVITY_FILL")
            for name in ("provider_id", "order_namespace", "match_candidate"):
                legacy["native_evidence"].pop(name)
            raw = await journal.receive(target, source=legacy["native_evidence"]["source"], raw_payload=b"fixture original activity")
            await journal.normalize(target, raw.raw.receipt_id, legacy)
            original = await journal.page(query(target))
            context.active_adapter().normalize_option_execution_identity = execution_identity
            async with runner_http(journal, context) as (client, _, _):
                collector = OptionJournalCollector(sessions, client, None)
                await collector.ingest(original)  # Previous software already consumed this exact page.
                results = await collector.replay(target)
                assert len(results) == 1 and results[0]["processing_state"] == "APPLIED"
                supplemented = await client.option_journal_events(query(target))
                assert len(supplemented.identity_evidence) == 1
                assert original.events == supplemented.events
                assert digest((await journal.page(query(target))).model_dump(mode="json")) == digest(original.model_dump(mode="json"))
                async with sessions() as session:
                    record = await row(session, "SELECT * FROM option_order_raw_inbox WHERE account_key=:key", {"key": account_key(target)})
                    assert payload(record["normalized"]) == legacy
                    assert record["normalized_hash"] == digest(legacy)
                    assert len(payload(record["native_identity_evidence"])) == 1
                assert len(await lots(sessions, target)) == 1
                await collector.ingest(supplemented)
                assert await collector.replay(target) == []
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["provider", "contract", "order", "namespace"])
def test_legacy_supplement_cannot_change_original_provider_or_execution(change):
    async def scenario():
        async with database() as (journal, target, _, _, _):
            _, command = bound_inputs(target)
            legacy = fact(target, command, "ALPACA_ACTIVITY_FILL")
            for name in ("provider_id", "order_namespace", "match_candidate"):
                legacy["native_evidence"].pop(name)
            raw = await journal.receive(target, source=legacy["native_evidence"]["source"], raw_payload=b"original")
            await journal.normalize(target, raw.raw.receipt_id, legacy)
            page = await journal.page(query(target))
            def forged(origin, execution, namespace):
                from dataclasses import replace
                value = execution_identity(origin, execution, namespace)
                return replace(value, **{dict(provider="provider_id", contract="native_contract_id", order="order_id", namespace="order_namespace")[change]:
                    "00000000-0000-4000-8000-000000000007"})
            adapter = SimpleNamespace(manifest=lambda: SimpleNamespace(provider_id=target.broker), normalize_option_execution_identity=forged)
            with pytest.raises(OptionDomainError):
                await identity_page(journal, adapter, page)
    asyncio.run(scenario())
