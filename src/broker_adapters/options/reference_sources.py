"""Native reference-data adapter selection, independent of basket ownership."""
from ati_shared_sdk.broker_adapters.alpaca.reference_collection import ResearchReferenceCollector
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import require


def source_factory(env):
    key,secret=env.get('BROKER_RUNNER_ALPACA_API_KEY_ID'),env.get('BROKER_RUNNER_ALPACA_SECRET_KEY')
    environment=str(env.get('BROKER_RUNNER_ALPACA_ENVIRONMENT','paper')).lower()
    auxiliary=None
    if key and secret:
        require(environment in {'paper','live'},'REFERENCE_SOURCE_INVALID','Invalid configured native reference environment.')
        base=env.get('BROKER_RUNNER_ALPACA_ENDPOINT') or ('https://paper-api.alpaca.markets' if environment=='paper' else 'https://api.alpaca.markets')
        auxiliary=(key,secret,base)

    def create(adapter,cache):
        selected=auxiliary
        binding='LOCAL_AUXILIARY_PROFILE'
        if adapter.manifest().provider_id=='ALPACA':
            settings=adapter._settings
            selected=(settings.api_key_id,settings.secret_key,settings.trading_base_url)
            binding='ACTIVE_PROFILE'
        require(selected is not None,'REFERENCE_SOURCE_UNCONFIGURED','A local native reference-data adapter must be configured.')
        api_key,secret_key,trading_base=selected
        headers={'APCA-API-KEY-ID':api_key,'APCA-API-SECRET-KEY':secret_key}
        collector=ResearchReferenceCollector(cache,namespace='local:options:reference-source',headers=headers,
            trading_base=trading_base,connection_revision=digest([headers,trading_base]))
        collector.source_adapter_id='alpaca-data-references'
        collector.binding_kind=binding
        return collector
    return create
