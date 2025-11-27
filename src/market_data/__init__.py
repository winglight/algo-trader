"""Market Data service package exposing subscription utilities."""

_LAZY_EXPORTS = {
    "create_app": (".application", "create_app"),
    "MarketDataApiSettings": (".config", "MarketDataApiSettings"),
    "MarketDataPersistenceSettings": (".config", "MarketDataPersistenceSettings"),
    "MarketDataServiceSettings": (".config", "MarketDataServiceSettings"),
    "MarketDataSubscription": (".config", "MarketDataSubscription"),
    "load_market_data_api_settings": (".config", "load_market_data_api_settings"),
    "load_market_data_settings": (".config", "load_market_data_settings"),
    "ensure_market_data_env_loaded": (".environment", "ensure_market_data_env_loaded"),
    "load_market_data_environment": (".environment", "load_market_data_environment"),
    "MarketDataQueryService": (".query", "MarketDataQueryService"),
    "MarketDataApiResources": (".resources", "MarketDataApiResources"),
    "ContractQualificationError": (".service", "ContractQualificationError"),
    "MarketDataService": (".service", "MarketDataService"),
    "MarketDataServiceError": (".service", "MarketDataServiceError"),
    "RealTimeDataUnavailableError": (".service", "RealTimeDataUnavailableError"),
    "SubscriptionNotFoundError": (".service", "SubscriptionNotFoundError"),
    "ParquetPersistenceWorker": (".persistence", "ParquetPersistenceWorker"),
    "BackfillRequest": (".storage", "BackfillRequest"),
    "BackfillScheduler": (".storage", "BackfillScheduler"),
    "HistoricalBar": (".storage", "HistoricalBar"),
    "HistoricalDataProvider": (".storage", "HistoricalDataProvider"),
    "IndexedFile": (".storage", "IndexedFile"),
    "LocalDataIndexer": (".storage", "LocalDataIndexer"),
}

__all__ = list(_LAZY_EXPORTS.keys())

def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    module_name, attr = target
    from importlib import import_module
    mod = import_module(module_name, package=__name__)
    value = getattr(mod, attr)
    globals()[name] = value
    return value
