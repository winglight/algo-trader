"""Scoped native adapter references; no provider API or credential interpretation."""
from datetime import datetime,timezone

import redis
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest,utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.reference_collection import LocalReferenceEvidence


class AdapterReferenceCollectors:
    def __init__(self,cache,create_source):
        self.redis,self.create_source=cache,create_source
        self._adapter,self._collector=None,None

    def for_adapter(self,adapter):
        candidate=self.create_source(adapter,self.redis)
        require(candidate.redis is self.redis and candidate.namespace=='local:options:reference-source',
                'REFERENCE_CACHE_SCOPE_INVALID','Reference adapter must use the Local Runner cache.')
        if self._adapter is not adapter or self._collector is None or self._collector.revision!=candidate.revision:
            self._adapter,self._collector=adapter,candidate
        return self._collector


def configured_collector(env):
    if not env.get('REDIS_URL'):
        return None
    from src.broker_adapters.options.reference_sources import source_factory
    return AdapterReferenceCollectors(redis.Redis.from_url(env['REDIS_URL']),source_factory(env))


async def read_references(collector,runtime,query):
    from ati_shared_sdk.common.options.market_reads import market_scope
    require(collector is not None,'REFERENCE_SOURCE_UNCONFIGURED','Local provider credentials and cache must be configured in Broker Runner.')
    scope=market_scope(query.context)
    active,_=await runtime.guard(scope)
    source=collector.for_adapter(active)
    result=await source.collect(query.context.profile_id,account_key(query.context),query.underlying,query.through)
    checked,_=await runtime.guard(scope)
    require(checked is active,'EXECUTION_TARGET_CHANGED','Native reference adapter changed during acquisition.')
    provenance={**result['provenance']}
    if getattr(source,'source_adapter_id',None):
        provenance.update(reference_adapter_id=source.source_adapter_id,reference_binding=source.binding_kind)
    wire=dict(query=query.model_dump(mode='json'),**{**result,'provenance':provenance},
        observed_at=utc_string(datetime.now(timezone.utc)),execution_authority=False)
    return LocalReferenceEvidence(content_hash=digest(wire),**wire)
