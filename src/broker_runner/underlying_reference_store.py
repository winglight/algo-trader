"""Append-only stock observations, separate from all financial ledgers."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
from time import monotonic

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot
from ati_shared_sdk.common.options.underlying_reference import UnderlyingResearchQuery, UnderlyingResearchReference, complete_reference


SCHEMA = """CREATE TABLE IF NOT EXISTS broker_underlying_reference (
    scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    underlying VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_at DATETIME(6) NOT NULL,
    observed_at DATETIME(6) NOT NULL,
    raw_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    raw_payload MEDIUMBLOB NOT NULL,
    received_at DATETIME(6) NOT NULL DEFAULT UTC_TIMESTAMP(6),
    PRIMARY KEY (scope_key, underlying, raw_hash),
    KEY latest_source (scope_key, underlying, source_at, observed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"""


def scope_key(target):
    return digest([account_key(target), target.profile_id])


class UnderlyingReferenceStore:
    def __init__(self, sessions):
        self.sessions, self.pending, self.unavailable = sessions, {}, {}
        self.slots, self.closed = asyncio.Semaphore(1), False

    async def initialize(self):
        async with self.sessions() as session:
            await session.execute(SCHEMA)

    async def retain(self, quote, source_kind='NATIVE_SNAPSHOT'):
        quote = UnderlyingSnapshot.model_validate(quote.model_dump(mode='json'))
        if not complete_reference(quote):
            return False
        UnderlyingResearchReference.from_observation(
            UnderlyingResearchQuery(context=quote.context, underlying=quote.underlying), quote, source_kind, quote.observed_at)
        raw = canonical_bytes(dict(observation=quote.model_dump(mode='json'), source_kind=source_kind))
        key, reference = scope_key(quote.context), sha256(raw).hexdigest()
        params = dict(key=key, symbol=quote.underlying, source=utc_datetime(quote.as_of).replace(tzinfo=None),
            observed=utc_datetime(quote.observed_at).replace(tzinfo=None), hash=reference, raw=raw)
        async with self.sessions() as session:
            await session.execute("""INSERT IGNORE INTO broker_underlying_reference
                (scope_key,underlying,source_at,observed_at,raw_hash,raw_payload)
                VALUES (:key,:symbol,:source,:observed,:hash,:raw)""", params)
            row = (await session.execute("""SELECT raw_payload FROM broker_underlying_reference
                WHERE scope_key=:key AND underlying=:symbol AND raw_hash=:hash""", params)).mappings().first()
            require(row is not None and bytes(row['raw_payload']) == raw,
                'CONTENT_HASH_CONFLICT', 'Retained stock source bytes changed.')
        return True

    async def latest(self, query):
        async with self.sessions() as session:
            row = (await session.execute("""SELECT raw_hash,raw_payload FROM broker_underlying_reference
                WHERE scope_key=:key AND underlying=:symbol
                ORDER BY source_at DESC,observed_at DESC,raw_hash DESC LIMIT 1""",
                dict(key=scope_key(query.context),symbol=query.underlying))).mappings().first()
        if row is None:
            return None
        raw = bytes(row['raw_payload'])
        require(sha256(raw).hexdigest() == row['raw_hash'], 'CONTENT_HASH_CONFLICT', 'Retained stock source bytes changed.')
        value = strict_json_loads(raw)
        quote = UnderlyingSnapshot.model_validate(value['observation'])
        return UnderlyingResearchReference.from_observation(query, quote, value['source_kind'],
            utc_string(datetime.now(timezone.utc)))

    async def read(self, query, load, *, minimum_source_at=None):
        """Reuse a recent observation or share one bounded native history refresh."""
        require(not self.closed, 'UNDERLYING_REFERENCE_UNAVAILABLE', 'Research source is shutting down.')

        def recent(value):
            return value is not None and (minimum_source_at is None or
                utc_datetime(value.observation.as_of) >= minimum_source_at)

        previous = await self.latest(query)
        if recent(previous):
            return previous
        key = digest(query.model_dump(mode='json'))
        require(monotonic() >= self.unavailable.get(key, 0), 'UNDERLYING_QUOTE_MISSING',
            'No retained native underlying BBO; the last bounded historical read was unavailable.')
        task = self.pending.get(key)
        if task is None:
            require(len(self.pending) < 32, 'UNDERLYING_REFERENCE_BUSY', 'Research reference queue is at capacity.')
            async def fill():
                try:
                    async with asyncio.timeout(12):
                        async with self.slots:
                            # A prior queued read may already have retained it.
                            saved = await self.latest(query)
                            if recent(saved):
                                return saved
                            quote = await load()
                            require(quote is not None,
                                'UNDERLYING_QUOTE_MISSING', 'No genuine native historical BID_ASK observation is available.')
                            if minimum_source_at is not None:
                                require(utc_datetime(quote.as_of) >= minimum_source_at,
                                    'UNDERLYING_REFERENCE_STALE','Native historical BID_ASK did not cover the latest stock session.')
                            require(await self.retain(quote, 'HISTORICAL_BID_ASK'),
                                'UNDERLYING_QUOTE_MISSING','The native historical stock BBO is incomplete.')
                            return await self.latest(query)
                except (TimeoutError, OptionDomainError):
                    self.unavailable[key] = monotonic() + 60
                    # This is a read throttle, not evidence or a new source time.
                    if len(self.unavailable) > 256:
                        self.unavailable = {k:v for k,v in self.unavailable.items() if v > monotonic()}
                        while len(self.unavailable) > 256:
                            self.unavailable.pop(next(iter(self.unavailable)))
                    raise
            task = self.pending[key] = asyncio.create_task(fill())
            def done(result):
                self.pending.pop(key, None)
                if not result.cancelled():result.exception()
            task.add_done_callback(done)
        try:
            value = await asyncio.shield(task)
            require(recent(value),'UNDERLYING_REFERENCE_STALE','Native historical BID_ASK did not cover the latest stock session.')
            return value
        except TimeoutError as exc:
            raise OptionDomainError('UNDERLYING_QUOTE_MISSING', 'Native historical stock BID_ASK exceeded its bounded read budget.', status=502) from exc

    async def aclose(self):
        self.closed = True
        tasks = list(self.pending.values())
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
