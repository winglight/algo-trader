"""Local provider acquisition; never calls Cloud or reads its credentials/cache."""
from datetime import datetime, timezone

import redis
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.reference_collection import ResearchReferenceCollector, LocalReferenceEvidence


def configured_collector(env):
    key, secret = env.get('BROKER_RUNNER_ALPACA_API_KEY_ID'), env.get('BROKER_RUNNER_ALPACA_SECRET_KEY')
    if not key or not secret or not env.get('REDIS_URL'): return None
    headers = {'APCA-API-KEY-ID':key, 'APCA-API-SECRET-KEY':secret}
    return ResearchReferenceCollector(redis.Redis.from_url(env['REDIS_URL']), namespace='local:options:reference-source',
        headers=headers, trading_base=env.get('BROKER_RUNNER_ALPACA_ENDPOINT') or 'https://paper-api.alpaca.markets',
        connection_revision=digest(headers))


async def read_references(collector, runtime, query):
    from ati_shared_sdk.common.options.market_reads import market_scope
    require(collector is not None, 'REFERENCE_SOURCE_UNCONFIGURED', 'Local provider credentials and cache must be configured in Broker Runner.')
    scope = market_scope(query.context)
    await runtime.guard(scope)
    result = await collector.collect(query.context.profile_id, account_key(query.context), query.underlying, query.through)
    await runtime.guard(scope)
    wire = dict(query=query.model_dump(mode='json'), **result, observed_at=utc_string(datetime.now(timezone.utc)), execution_authority=False)
    return LocalReferenceEvidence(content_hash=digest(wire), **wire)
