"""Scoped Local option quote reads through the existing Runner connection."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import asyncio

from algo_trader_broker_sdk.options import OptionContract, OptionContractKey, OptionMarketSnapshot, OptionScope, QualificationRequest, SnapshotRequest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_calendar import OptionCalendarQuery
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.broker.options_validation import scope_of
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.economics import quote_value
from ati_shared_sdk.common.options.errors import require, OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence, OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery, OptionMarketCalendarEvidence, calendar_deadlines
from ati_shared_sdk.common.options.models import Quote
from ati_shared_sdk.common.options.residual import execution_structure
from ati_shared_sdk.common.options.semantics import execution_status_available


class OptionMarketService:
    def __init__(self, runner, *, model_source=None):
        from .option_read_cache import OptionReadCache, NativeReadCohorts
        self.runner = runner
        self.model_source = model_source
        self.read_cache = OptionReadCache()
        self.chain_observations = OptionReadCache(limit=4096)
        self.snapshot_slots = asyncio.Semaphore(8)
        self.qualifications = NativeReadCohorts(self._qualify_cohort,
            lambda request: (c.canonical_id for c in request.contracts))
        self.research_quotes = NativeReadCohorts(self._research_cohort,
            lambda query: (leg.contract.contract_id for leg in query.legs))

    async def aclose(self):
        await self.qualifications.aclose()
        await self.research_quotes.aclose()
        await self.read_cache.aclose()
        await self.chain_observations.aclose()

    @staticmethod
    def _qualification_current(value):
        now=datetime.now(timezone.utc)
        return all(item.status == 'EXACT' and item.binding is not None
            and 0 <= (now-utc_datetime(item.binding.qualified_at)).total_seconds() < (
                240 if getattr(item.binding, 'adapter_id', None) == 'alpaca_paper' else 28)
            for item in value.results)

    async def _native_cached(self, method, request, *, owned=False):
        require(not self.read_cache.closed,'OPTION_MARKET_UNAVAILABLE','Native read service is shutting down.')
        # Keys include the entire account/profile/generation, feed, contracts
        # and requested quality bounds. A hit never renews broker timestamps.
        key = (method, digest(dataclass_to_payload(request)))
        now = lambda: datetime.now(timezone.utc)
        if method == "option_capabilities":
            # Metadata may remain valid for 30s, but handing a nearly expired
            # cached copy to qualification + Account collection exhausts it.
            # Re-read the native source; never extend its original clocks.
            ttl = 5
            valid = lambda value: utc_datetime(value.observed_at) <= now() < utc_datetime(value.expires_at) and (now()-utc_datetime(value.observed_at)).total_seconds()<5
        elif method == "qualify_option_contracts":
            # Static Alpaca contract metadata has a native five-minute bound.
            # Keep its original clock and leave a full minute for admission.
            # Other adapters retain their shorter qualification window.
            ttl = 240
            valid = self._qualification_current
        elif method == "option_snapshot":
            ttl = min(1, request.max_age_ms / 1000)
            valid = lambda value: value.complete and bool(value.quotes) and all(
                0 <= (now() - utc_datetime(item.quote_at)).total_seconds() <= ttl
                for item in value.quotes)
        else:
            return await getattr(self.runner, method)(request)
        async def load():
            if method == 'option_snapshot':
                # The actual cache-fill task owns the slot, including after
                # a waiter disconnects. Native BBO I/O needs no catalog lease
                # once its exact immutable contract bindings are captured.
                async with self.snapshot_slots:
                    return await getattr(self.runner, method)(request)
            return await getattr(self.runner, method)(request)
        if owned:
            # Called by the actual catalog-lock owner: no shielded child may
            # continue mutating qualification after this owner leaves its lock.
            value = self.read_cache.cached(key, valid=valid)
            if value is None:
                value = await load()
                self.read_cache.remember(key, value, ttl=ttl, valid=valid)
            return value
        return await self.read_cache.read(key, load, ttl=ttl, valid=valid)

    async def model_inputs(self, query):
        require(self.model_source is not None, "MODEL_SOURCE_UNCONFIGURED", "Market model references are not configured.")
        return await self.model_source.read(self, query)

    async def chain_model_inputs(self, query):
        require(query.purpose=='RESEARCH','MARKET_REQUEST_INVALID','Chain model estimates are for research display only.')
        require(self.model_source is not None,'MODEL_SOURCE_UNCONFIGURED','Market model references are not configured.')
        return await self.model_source.read(self,query,chain_display=True)

    @staticmethod
    def _chain_observation_key(scope, feed, binding):
        return (scope, feed, binding.canonical_id, binding.broker_contract_id, binding.metadata_version)

    @staticmethod
    def _frozen_model_key(scope, contract_id, provider_id, local_symbol, exchange, qualified_at):
        return (scope, 'frozen-model', contract_id, provider_id, local_symbol, exchange, utc_datetime(qualified_at))

    def _remember_chain_observations(self, scope, request, snapshot):
        if request.purpose != 'RESEARCH' or request.feed not in {'IBKR_LIVE', 'IBKR_FROZEN'}:
            return
        bindings = {binding.canonical_id: binding for binding in request.bindings}
        for quote in snapshot.quotes:
            require(quote.canonical_id in bindings and quote.feed == request.feed,
                    'CONTRACT_SCOPE_MISMATCH', 'Native quote is outside the chain read.')
            if request.feed == 'IBKR_FROZEN':
                if (quote.quality != 'RESEARCH_ONLY' or quote.reference_pricing_allowed is not False
                        or quote.iv_decimal is None or Decimal(quote.iv_decimal) <= 0 or quote.native_greeks is None
                        or not quote.greeks_as_of):
                    continue
                # Preserve broker IV for chain-only research. Frozen sides
                # have no exchange clock and cannot become pricing evidence.
                quote = replace(quote, bid=None, ask=None, bid_size=None, ask_size=None, quote_at=quote.received_at)
            binding = bindings[quote.canonical_id]
            key = self._chain_observation_key(scope, request.feed, binding)
            existing = self.chain_observations.cached(key, valid=lambda _: True)
            if existing and existing[0].iv_decimal is not None and quote.iv_decimal is None:
                continue
            record = (quote, snapshot.snapshot_id, snapshot.observed_at)
            self.chain_observations.remember(key, record,
                ttl=30, valid=lambda record: record[0].iv_decimal is not None
                or (record[0].bid is not None and record[0].ask is not None))
            if request.feed == 'IBKR_FROZEN':
                key = self._frozen_model_key(scope, binding.canonical_id, binding.broker_contract_id,
                    binding.local_symbol, binding.exchange, binding.qualified_at)
                self.chain_observations.remember(key, (*record, binding.adapter_id, binding.adapter_version),
                    ttl=28, valid=lambda _: True)

    async def chain_model_snapshot(self, query):
        from ati_shared_sdk.common.options.market_reads import market_scope, select_option_feed

        require(query.purpose == 'RESEARCH', 'MARKET_REQUEST_INVALID', 'Retained chain quotes are research-only.')
        if query.context.broker != 'IBKR':
            return await self.snapshot(query)
        frozen_only = query.feed == 'IBKR_FROZEN'
        guard = market_scope(query.context)
        if frozen_only:
            # Runner already fenced these exact bindings on the frozen read.
            # Repeat the account and adapter checks without reopening the catalog.
            records = [self.chain_observations.cached(self._frozen_model_key(guard, binding.contract_id,
                binding.provider_contract_id, binding.local_symbol, binding.exchange, binding.qualified_at),
                valid=lambda _: True) for binding in query.bindings]
            if all(records):
                await self.runner.guard_option_context(guard)
                capabilities = await self._native_cached('option_capabilities', guard)
                now = datetime.now(timezone.utc)
                require(utc_datetime(capabilities.observed_at) <= now < utc_datetime(capabilities.expires_at),
                        'CAPABILITY_EXPIRED', 'Market capabilities need refresh.')
                require(all(record[3:] == (capabilities.adapter_id, capabilities.adapter_version) for record in records),
                        'CONTRACT_BINDING_CHANGED', 'Current adapter differs from the frozen observation.')
                await self.runner.guard_option_context(guard)
                return self._chain_snapshot_evidence(query, capabilities, 'IBKR_FROZEN', records, ())
        guard, capabilities, bindings = await self._qualified(query)
        feed = 'IBKR_FROZEN' if frozen_only else select_option_feed(capabilities, query.feed)
        records = [self.chain_observations.cached(self._chain_observation_key(guard, feed, binding), valid=lambda _: True)
                   for binding in bindings]
        if frozen_only:
            require(all(records), 'MODEL_IV_MISSING', 'The frozen stream has no qualified provider IV for this leg.')
        elif capabilities.quotes.status in {'UNSUPPORTED','UNKNOWN','DENIED','TEMPORARILY_UNAVAILABLE'}:
            return await self.snapshot(query)
        if query.feed is None and not all(record and record[0].iv_decimal is not None for record in records):
            frozen = [self.chain_observations.cached(self._chain_observation_key(guard, 'IBKR_FROZEN', binding),
                      valid=lambda _: True) for binding in bindings]
            if all(frozen):
                records, feed = frozen, 'IBKR_FROZEN'
        sampled_at = None
        if not all(records):
            # This route only prepares research models. Use the bounded display
            # read so a closed option book does not wait for a live quote before
            # returning native IV or an actual retained bid/ask.
            missing = tuple(binding for binding, record in zip(bindings, records, strict=True) if record is None)
            request = SnapshotRequest(**dataclass_to_payload(guard),bindings=missing,feed=feed,
                purpose='RESEARCH',max_age_ms=query.max_age_ms,max_leg_skew_ms=query.max_leg_skew_ms,
                prefer_closed_reference=True)
            native = await self.native_read(request,'option_snapshot')
            sampled_at = native.observed_at
            captured = {quote.canonical_id:(quote,native.snapshot_id,sampled_at) for quote in native.quotes}
            records = [record or captured.get(binding.canonical_id) for binding, record in zip(bindings,records,strict=True)]
        await self.runner.guard_option_context(guard)
        missing_ids = tuple(binding.canonical_id for binding,record in zip(bindings,records,strict=True) if record is None)
        return self._chain_snapshot_evidence(query, capabilities, feed, records, missing_ids, sampled_at)

    def _chain_snapshot_evidence(self, query, capabilities, feed, records, missing_ids, sampled_at=None):
        observed = [record for record in records if record is not None]
        quotes = tuple(record[0] for record in observed)
        clocks = [utc_datetime(quote.quote_at) for quote in quotes]
        native = OptionMarketSnapshot('chain-' + digest([[record[0].canonical_id, record[1]] for record in observed]),
            quotes, missing_ids, not missing_ids, int((max(clocks)-min(clocks)).total_seconds()*1000) if clocks else 0,
            max([record[2] for record in observed] + ([sampled_at] if sampled_at else []),key=utc_datetime))
        if query.feed == 'IBKR_FROZEN':
            return self._snapshot_evidence(query, capabilities, native, None, feed, independent_models=True)
        return self._snapshot_evidence(query, capabilities, native, None, feed)

    async def underlying_snapshot(self, query):
        from ati_shared_sdk.common.options.market_reads import market_scope
        await self.runner.guard_option_context(market_scope(query.context))
        result = await self.runner.underlying_snapshot(query)
        await self.runner.guard_option_context(market_scope(query.context))
        return result.model_dump(mode="json")

    async def paired_research_underlying(self, query):
        from ati_shared_sdk.common.options.market_reads import market_scope
        from ati_shared_sdk.common.options.underlying_market import UnderlyingScope, UnderlyingSnapshot
        from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchReference, complete_reference

        scope = market_scope(query.context)
        await self.runner.guard_option_context(scope)

        async def native():
            value = UnderlyingSnapshot.model_validate(await self.underlying_snapshot(
                UnderlyingScope(context=query.context, underlying=query.underlying)))
            require(value.context == query.context and value.underlying == query.underlying,
                'UNDERLYING_REFERENCE_SCOPE_MISMATCH', 'Native underlying quote changed scope.')
            require(complete_reference(value), 'UNDERLYING_QUOTE_MISSING', 'Native underlying quote has no paired book.')
            return value

        async def retained():
            reference = UnderlyingResearchReference.model_validate(await self.underlying_research_reference(query))
            require(reference.query == query,'UNDERLYING_REFERENCE_SCOPE_MISMATCH','Retained underlying quote changed scope.')
            return reference

        async def load():
            fallback_codes = {'UNDERLYING_QUOTE_MISSING','UNDERLYING_DATA_INVALID',
                              'UNDERLYING_REFERENCE_UNAVAILABLE','UNDERLYING_REFERENCE_BUSY','UNDERLYING_REFERENCE_STALE'}
            live = asyncio.create_task(native())
            tasks = [live]
            try:
                # A valid live book normally wins before the retained read is
                # needed. A last-only snapshot can take the full IB timeout.
                try:
                    async with asyncio.timeout(.75):
                        return await asyncio.shield(live)
                except TimeoutError:
                    pass
                except OptionDomainError as error:
                    if error.code not in fallback_codes:
                        raise
                    return await retained()
                tasks.append(asyncio.create_task(retained()))
                pending = set(tasks)
                failures = {}
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    for task in tasks:
                        if task not in done:
                            continue
                        try:
                            return task.result()
                        except OptionDomainError as error:
                            if error.code not in fallback_codes:
                                raise
                            failures[task] = error
                raise failures[tasks[-1]]
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        result = await self.read_cache.read(('paired-research-underlying',digest(query.model_dump(mode='json'))),
            load, ttl=4, valid=lambda _:True)
        await self.runner.guard_option_context(scope)
        return result

    async def underlying_research_reference(self, query):
        from ati_shared_sdk.common.options.market_reads import market_scope
        from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery
        require(type(query) is UnderlyingResearchQuery, 'UNDERLYING_REQUEST_INVALID', 'Only explicit research may read retained stock references.')
        await self.runner.guard_option_context(market_scope(query.context))
        result = await self.runner.underlying_research_reference(query)
        await self.runner.guard_option_context(market_scope(query.context))
        return result

    async def underlying_history(self, query):
        from ati_shared_sdk.common.options.market_reads import market_scope
        await self.runner.guard_option_context(market_scope(query.context))
        page = await self.runner.underlying_history(query)
        await self.runner.guard_option_context(market_scope(query.context))
        return page.model_dump(mode="json")

    async def underlying_lease(self, query, *, operation=None):
        path = "/underlying/subscriptions"
        if operation is not None:
            require(operation in {"heartbeat", "stop"}, "MARKET_REQUEST_INVALID", "Unknown lease operation.")
            path += "/" + query.subscription_id + "/" + operation
        return await self.runner._options_http(path, query.model_dump(mode="json"), expected_status=201 if operation is None else 200)

    async def native_read(self, request, method):
        require(self.runner is not None, "OPTION_MARKET_UNAVAILABLE", "Market needs an authenticated Runner transport.")
        scope = scope_of(request)
        await self.runner.guard_option_context(scope)
        if method == 'qualify_option_contracts':
            # Qualification starts before any quote/account admission proof.
            # Queue behind a slow account capture rather than making every
            # independent basket fail after the shorter execution-read wait.
            result = self.read_cache.cached((method,digest(dataclass_to_payload(request))), valid=self._qualification_current)
            if result is None:
                result = await self.qualifications.read(digest(dataclass_to_payload(scope)), request)
        else:
            result = await self._native_cached(method, request)
        await self.runner.guard_option_context(scope)
        if method == 'option_snapshot':
            self._remember_chain_observations(scope, request, result)
        return result

    async def _qualify_cohort(self, requests):
        from dataclasses import replace
        from algo_trader_broker_sdk.options import QualificationBatch
        from ati_shared_sdk.common.broker.option_catalog_lock import option_catalog_lock
        scope = scope_of(requests[0])
        require(all(scope_of(request) == scope for request in requests),
            'EXECUTION_TARGET_CHANGED', 'Qualification cohort changed scope.')
        contracts = {}
        for request in requests:
            for contract in request.contracts:
                require(contract.canonical_id not in contracts or contracts[contract.canonical_id].key == contract.key,
                    'CONTRACT_MISMATCH', 'Conflicting economics for a native qualification identity.')
                contracts[contract.canonical_id] = contract
        union = replace(requests[0], contracts=tuple(contracts[key] for key in sorted(contracts)))
        async def load():
            async with asyncio.timeout(30):
                async with option_catalog_lock(scope.execution_target, scope.profile_id, scope.expected_generation, wait_seconds=30):
                    await self.runner.guard_option_context(scope)
                    observed = await self.runner.qualify_option_contracts(union)
                    await self.runner.guard_option_context(scope)
                    return observed
        # The actual fill, not a canceled waiter, owns the lock through cleanup.
        observed = await self.read_cache.read(('qualify_option_contracts',digest(dataclass_to_payload(union))),
            load,ttl=240,valid=self._qualification_current)
        found = {item.canonical_id:item for item in observed.results}
        replies = [QualificationBatch(tuple(found[c.canonical_id] for c in request.contracts), observed.observed_at)
            for request in requests]
        for request, reply in zip(requests, replies):
            self.read_cache.remember(('qualify_option_contracts', digest(dataclass_to_payload(request))),
                reply, ttl=240, valid=self._qualification_current)
        return replies

    async def _research_cohort(self, queries):
        async def load():
            async with asyncio.timeout(30):
                return await self._collect_research_cohort(queries)
        # In-flight ownership only. Completed research quotes are never cached.
        return await self.read_cache.read(('research-cohort',digest([q.model_dump(mode='json') for q in queries])),
            load,ttl=0,valid=lambda _:False)

    async def _collect_research_cohort(self, queries):
        from dataclasses import replace
        from ati_shared_sdk.common.broker.option_catalog_lock import option_catalog_lock
        from ati_shared_sdk.common.options.market_reads import select_option_feed, market_scope
        first = queries[0]
        signature = lambda q: (q.context, q.feed, q.max_age_ms, q.max_leg_skew_ms, q.purpose)
        require(all(signature(q) == signature(first) and q.purpose == 'RESEARCH' for q in queries),
            'MARKET_REQUEST_INVALID', 'Research cohort changed its exact scope or quality bounds.')
        guard = market_scope(first.context)
        scope = dataclass_to_payload(guard)
        contracts = {leg.contract.contract_id:OptionContract(leg.contract.contract_id,
            OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})), None,None,None,'UNKNOWN')
            for query in queries for leg in query.legs}
        async with option_catalog_lock(guard.execution_target, guard.profile_id, guard.expected_generation, wait_seconds=30):
            await self.runner.guard_option_context(guard)
            qualified = await self._native_cached('qualify_option_contracts',
                QualificationRequest(**scope,contracts=tuple(contracts[key] for key in sorted(contracts))),owned=True)
            capabilities = await self._native_cached('option_capabilities',guard,owned=True)
            now = datetime.now(timezone.utc)
            require(capabilities.scope == guard,'EXECUTION_TARGET_CHANGED','Market capabilities changed scope.')
            require(utc_datetime(capabilities.observed_at) <= now < utc_datetime(capabilities.expires_at),
                'CAPABILITY_EXPIRED','Market capabilities need refresh.')
            require(capabilities.quotes.status not in {'UNSUPPORTED','UNKNOWN','DENIED','TEMPORARILY_UNAVAILABLE'},
                'OPTIONS_QUOTES_UNAVAILABLE','This connection does not currently supply option quotes.')
            feed = select_option_feed(capabilities, first.feed)
            found = {item.canonical_id:item for item in qualified.results}
            replies, selected, bindings = {}, {}, {}
            for index, query in enumerate(queries):
                try:
                    frozen = {b.contract_id:b for b in query.bindings}
                    current = []
                    for leg in query.legs:
                        row = found.get(leg.contract.contract_id)
                        require(row is not None and row.status == 'EXACT' and row.binding is not None and row.contract is not None,
                            'CONTRACT_QUALIFICATION_REQUIRED','Every frozen economic contract must resolve exactly.')
                        bound, prior = row.binding, frozen[leg.contract.contract_id]
                        require((bound.broker_contract_id,bound.local_symbol,bound.exchange) ==
                            (prior.provider_contract_id,prior.local_symbol,prior.exchange)
                            and (bound.adapter_id,bound.adapter_version) == (capabilities.adapter_id,capabilities.adapter_version),
                            'CONTRACT_BINDING_CHANGED','Current qualification differs from the confirmed binding.')
                        current.append(bound)
                    selected[index] = {binding.canonical_id for binding in current}
                    bindings.update({binding.canonical_id:binding for binding in current})
                except OptionDomainError as error:
                    replies[index] = error
        if bindings:
            recovery = await self.runner.option_recovery_context(guard)
            # Capture only the exact bindings under the qualification lock.
            # Native BBO is independent of catalog mutations and account reads.
            request = SnapshotRequest(**scope, bindings=tuple(bindings[key] for key in sorted(bindings)),
                feed=feed,purpose='RESEARCH',max_age_ms=first.max_age_ms,max_leg_skew_ms=first.max_leg_skew_ms)
            async with self.snapshot_slots:
                native = await self.runner.option_snapshot(request)
            await self.runner.guard_option_context(guard)
            self._remember_chain_observations(guard, request, native)
            for index, wanted in selected.items():
                quotes = tuple(q for q in native.quotes if q.canonical_id in wanted)
                present = {q.canonical_id for q in quotes}
                missing = tuple(sorted(wanted-present))
                clocks = [utc_datetime(q.quote_at) for q in quotes]
                part = replace(native,quotes=quotes,missing_contract_ids=missing,complete=not missing,
                    max_leg_skew_ms=int((max(clocks)-min(clocks)).total_seconds()*1000) if clocks else 0)
                try:
                    replies[index] = self._snapshot_evidence(queries[index],capabilities,part,recovery,feed)
                except OptionDomainError as error:
                    replies[index] = error
        return [replies[index] for index in range(len(queries))]

    async def bar_stream_capability(self, request):
        from algo_trader_broker_sdk.options import option_from_payload
        from algo_trader_broker_sdk.options_bars import OptionBarStreamCapability
        require(self.runner is not None, 'OPTION_MARKET_UNAVAILABLE', 'Native bars need authenticated Runner transport.')
        await self.runner.guard_option_context(request)
        raw = await self.runner._options_http('/bars/capability', dataclass_to_payload(request))
        result = option_from_payload(OptionBarStreamCapability, raw)
        await self.runner.guard_option_context(request)
        require(result.scope == request, 'EXECUTION_TARGET_CHANGED', 'Bar capability changed scope.')
        return result

    async def bar_lease(self, request, *, operation=None):
        require(self.runner is not None, 'OPTION_MARKET_UNAVAILABLE', 'Native bars need authenticated Runner transport.')
        path = '/bars/subscriptions'
        if operation is not None:
            require(operation in {'heartbeat', 'stop'}, 'MARKET_REQUEST_INVALID', 'Unknown bar lease operation.')
            path += '/' + request.subscription_id + '/' + operation
        return await self.runner._options_http(path, dataclass_to_payload(request),
            expected_status=201 if operation is None else 200)

    async def quote_lease(self, request, *, operation=None):
        require(self.runner is not None, "OPTION_MARKET_UNAVAILABLE", "Market needs an authenticated Runner transport.")
        # Runner remains the sole lease owner. Market never renews a disconnected
        # caller's lease and stopping a stale lease still permits cleanup.
        path = "/quotes/subscriptions"
        if operation is not None:
            require(operation in {"heartbeat", "stop"}, "MARKET_REQUEST_INVALID", "Unknown lease operation.")
            path += "/" + request.subscription_id + "/" + operation
        return await self.runner._options_http(path, dataclass_to_payload(request),
            expected_status=201 if operation is None else 200)

    async def calendar(self, query):
        query = OptionMarketCalendarQuery.model_validate(query.model_dump(mode="json"))
        guard, capabilities, bindings = await self._qualified(query)
        calendar = await self.runner.option_calendar(OptionCalendarQuery(**dataclass_to_payload(guard), bindings=bindings, trade_date=query.trade_date))
        await self.runner.guard_option_context(guard)
        now = datetime.now(timezone.utc)
        require(utc_datetime(calendar.observed_at) <= now < min(utc_datetime(calendar.expires_at), utc_datetime(capabilities.expires_at)),
                "CALENDAR_EXPIRED", "Calendar facts need refresh.")
        due, entry, reasons = calendar_deadlines(query, calendar, capabilities.calendar.status)
        wire = dict(query=query.model_dump(mode="json"), calendar=dataclass_to_payload(calendar), due_at=due, entry_deadline=entry,
            capability_status=capabilities.calendar.status, expires_at=utc_string(min(utc_datetime(calendar.expires_at), utc_datetime(capabilities.expires_at))), reason_codes=reasons)
        return OptionMarketCalendarEvidence(evidence_hash=digest(wire), **wire)

    async def _qualified(self, query):
        require(self.runner is not None, "OPTION_MARKET_UNAVAILABLE", "Market needs an authenticated Runner transport.")
        target = query.context
        scope = dict(protocol_version="options/1.0", execution_target=account_key(target), profile_id=target.profile_id,
            account=target.account_id, environment=target.environment.lower(), expected_generation=target.expected_generation)
        guard = OptionScope(**scope)
        await self.runner.guard_option_context(guard)
        contracts = tuple(OptionContract(canonical_id=leg.contract.contract_id,
            key=OptionContractKey(**leg.contract.model_dump(exclude={"contract_id"})), last_trade_at=None,
            exercise_cutoff_at=None, calendar_version=None, status="UNKNOWN") for leg in query.legs)
        qualified = await self.native_read(QualificationRequest(**scope, contracts=contracts), 'qualify_option_contracts')
        capabilities = await self._native_cached("option_capabilities", guard)
        now = datetime.now(timezone.utc)
        require(utc_datetime(capabilities.observed_at) <= now < utc_datetime(capabilities.expires_at),
                "CAPABILITY_EXPIRED", "Market capabilities need refresh.")
        by_id = {binding.contract_id: binding for binding in query.bindings}
        bindings = []
        for result in qualified.results:
            require(result.status == "EXACT" and result.binding is not None and result.contract is not None,
                    "CONTRACT_QUALIFICATION_REQUIRED", "Every frozen economic contract must resolve exactly.")
            frozen, binding = by_id[result.canonical_id], result.binding
            require((binding.broker_contract_id, binding.local_symbol, binding.exchange) ==
                    (frozen.provider_contract_id, frozen.local_symbol, frozen.exchange)
                    and (binding.adapter_id, binding.adapter_version) == (capabilities.adapter_id, capabilities.adapter_version),
                    "CONTRACT_BINDING_CHANGED", "Current qualification differs from the confirmed binding.")
            bindings.append(binding)
        return guard, capabilities, tuple(bindings)

    async def snapshot(self, query):
        query = OptionMarketQuery.model_validate(query.model_dump(mode="json"))
        if query.purpose == 'RESEARCH' and query.context.broker == 'IBKR':
            key = digest(dict(context=query.context.model_dump(mode='json'),feed=query.feed,
                max_age_ms=query.max_age_ms,max_leg_skew_ms=query.max_leg_skew_ms))
            return await self.research_quotes.read(key, query)
        # Qualification uses the existing shielded native cohort/catalog lock.
        # Do not retain that mutation lock across independent BBO acquisition:
        # Account must be able to capture current funds while quotes arrive.
        # Runner still checks exact current native bindings and connection on
        # both sides of its request; no source clock or age bound is changed.
        return await self._snapshot(query)

    async def _snapshot(self, query):
        guard, capabilities, bindings = await self._qualified(query)
        recovery = await self.runner.option_recovery_context(guard)
        require(recovery is None or query.purpose != 'ENTRY', 'RECOVERY_REDUCE_ONLY',
                'A recovered connection cannot supply entry evidence for an old plan.')
        scope, target = dataclass_to_payload(guard), query.context
        require(capabilities.quotes.status not in {"UNSUPPORTED", "UNKNOWN", "DENIED", "TEMPORARILY_UNAVAILABLE"},
                "OPTIONS_QUOTES_UNAVAILABLE", "This connection does not currently supply option quotes.")
        from ati_shared_sdk.common.options.market_reads import select_option_feed
        feed = select_option_feed(capabilities, query.feed)
        native = await self._native_cached("option_snapshot", SnapshotRequest(**scope, bindings=tuple(bindings), feed=feed,
            purpose=query.purpose, max_age_ms=query.max_age_ms, max_leg_skew_ms=query.max_leg_skew_ms))
        await self.runner.guard_option_context(guard)
        return self._snapshot_evidence(query, capabilities, native, recovery, feed)

    def _snapshot_evidence(self, query, capabilities, native, recovery, feed, *, independent_models=False):
        target = query.context
        now = datetime.now(timezone.utc)
        quotes = [Quote(**dict(contract_id=item.canonical_id, as_of=item.quote_at,
            **{name: getattr(item, name) for name in Quote.model_fields if name not in {"contract_id", "as_of"}})) for item in native.quotes]
        value = quote_value(query.legs, quotes, now=now, purpose="LIQUIDATION" if query.purpose == "PROTECTION" else query.purpose,
            max_age_ms=query.max_age_ms, max_leg_skew_ms=query.max_leg_skew_ms, allowed_sources=frozenset({(target.broker, feed)}), execution_target=target)
        reasons = set(value.reasons)
        if not execution_status_available(capabilities.quotes.status, target):
            reasons.add("QUOTE_NATIVE_OPERATION_UNAVAILABLE")
        if not native.complete:
            reasons.add("QUOTE_SNAPSHOT_INCOMPLETE")
        if not utc_datetime(native.observed_at) <= now < utc_datetime(capabilities.expires_at):
            reasons.add("CAPABILITY_OR_SNAPSHOT_TIME_INVALID")
        expires = min([now + timedelta(milliseconds=query.max_age_ms), utc_datetime(capabilities.expires_at)] +
            [utc_datetime(item.as_of) + timedelta(milliseconds=query.max_age_ms) for item in quotes])
        wire = dict(query=query.model_dump(mode="json"), snapshot_id=native.snapshot_id, feed=feed,
            quotes=[quote.model_dump(mode="json") for quote in quotes], missing_contract_ids=list(native.missing_contract_ids),
            observed_at=utc_string(now), expires_at=utc_string(expires), capability_revision=capabilities.revision,
            capability_status=capabilities.quotes.status, executable=not reasons and query.purpose != "RESEARCH",
            quality_reasons=sorted(reasons))
        structure = None
        if not independent_models:
            try:
                structure = execution_structure(query.legs, closing=query.purpose == "PROTECTION")
            except OptionDomainError as error:
                # A deliberately reduced position may be a nonstandard subset.
                # Its research-independent close still needs a native shape.
                if query.purpose != 'PROTECTION' or error.code != 'UNSUPPORTED_STRUCTURE':
                    raise
        shapes = [shape for shape in capabilities.shapes if shape.structure == structure and shape.route == "NATIVE"]
        if len(shapes) == 1:
            wire["execution_shape"] = dataclass_to_payload(shapes[0])
        native_greeks = [dataclass_to_payload(item.native_greeks) for item in native.quotes if item.native_greeks is not None]
        if recovery is not None:
            wire['recovery_context'] = recovery.current.model_dump(mode='json')
        if native_greeks:
            wire["native_greeks"] = native_greeks
        return OptionMarketEvidence(snapshot_hash=digest(wire), **wire)

