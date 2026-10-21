"""Local runtime factory: discovery, encrypted service credentials and SQL pool."""

import os
from urllib.parse import urlparse

from algo_trader_broker_sdk.options import OptionScope
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.market import OptionMarketClient
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import OptionProtectionClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.redis_client import RedisClientManager, RedisSettings, PubSubChannel
from ati_shared_sdk.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig
from ati_shared_sdk.shared import ServiceConfigResolver

from .application import create_app
from .repository import LocalOptionsRepository
from .service import LocalOptionsService
from .imports import LocalImportService


def exchange_verifier(env):
    if not env.get("ATI_OPTIONS_EXCHANGE_TRUST"):
        return None
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Identifier
    from ati_shared_sdk.common.options.exchange import ExchangeAudience, SelectionExchangeVerifier, TrustedExchangeKey
    class KeyConfig(EvidenceModel):
        issuer: Identifier
        public_key_pem: str
        revoked: bool = False
    raw = strict_json_loads(env["ATI_OPTIONS_EXCHANGE_TRUST"])
    require(isinstance(raw, dict), "EXCHANGE_TRUST_UNCONFIGURED", "Exchange trust must map kid to an issuer/public key.")
    keys = {}
    for kid, value in raw.items():
        config = KeyConfig.model_validate(value)
        keys[kid] = TrustedExchangeKey(config.issuer, load_pem_public_key(config.public_key_pem.encode()), config.revoked)
    audience = ExchangeAudience(env.get("ATI_OPTIONS_TENANT_ID"), env.get("ATI_OPTIONS_INSTANCE_ID"),
        env.get("ATI_OPTIONS_ENVIRONMENT"), env.get("ATI_OPTIONS_EXCHANGE_AUDIENCE"))
    return SelectionExchangeVerifier(audience, keys)


class RunnerGuard:
    def __init__(self, client):
        self.client = client

    async def guard(self, target):
        await self.client.guard_option_context(OptionScope(protocol_version="options/1.0",
            execution_target=account_key(target), profile_id=target.profile_id,
            account=target.account_id, environment=target.environment.lower(),
            expected_generation=target.expected_generation))

    async def current(self):
        return await self.client.current_option_context()


def create_runtime(env=None):
    env = dict(os.environ if env is None else env)
    entry_flag = env.get("ATI_OPTIONS_NEW_ENTRY_ENABLED", "true").strip().lower()
    require(entry_flag in {"true", "false"}, "OPTIONS_ENTRY_CONFIG_INVALID", "ATI_OPTIONS_NEW_ENTRY_ENABLED must be true or false.")
    token = OptionServiceAuth.from_json(env.get("ATI_OPTIONS_SERVICE_TOKENS")).outbound_token("options")
    require(token is not None and bool(env.get("JWT_SECRET")), "AUTH_UNCONFIGURED", "Options service and Local user credentials are required.")
    require(bool(env.get("MARIADB_URL")) and bool(env.get("REDIS_URL")), "LOCAL_STORAGE_UNCONFIGURED", "Local database and discovery Redis are required.")
    url = urlparse(env["REDIS_URL"])
    require(url.scheme in {"redis", "rediss"} and bool(url.hostname), "LOCAL_DISCOVERY_INVALID", "Redis discovery URL is invalid.")
    redis = RedisClientManager(RedisSettings(host=url.hostname, port=url.port or 6379,
        db=int(url.path.lstrip("/") or 0), password=url.password, use_ssl=url.scheme == "rediss"))
    discovery = RedisServiceDiscovery(redis)
    def resolver(name):
        return ServiceConfigResolver(name, discovery=discovery,
            metadata_keys=(name.replace("-", "_") + "_base_url", "rest_base_url", "api_url", "url"))
    risk_resolver, orders_resolver = resolver("risk"), resolver("orders")
    # Admission and entry review collect independent Account/Orders/Market
    # observations. Their bounded native reads can exceed the client's 10s
    # default; keep the caller alive for the complete command response.
    risk = OptionEntryClient("", service_token=token, timeout=90, base_url_resolver=risk_resolver.endpoint.resolve)
    orders = OptionOrdersClient("", service_token=token, base_url_resolver=orders_resolver.endpoint.resolve)
    protection = OptionProtectionClient("", service_token=token, timeout=90, base_url_resolver=risk_resolver.endpoint.resolve)
    market = OptionMarketClient("", service_token=token, timeout=30, base_url_resolver=resolver("market-data").endpoint.resolve)
    account = OptionAccountClient("", service_token=token, timeout=30, base_url_resolver=resolver("account").endpoint.resolve)
    runner = BrokerRunnerClient(resolver("broker-runner"), redis_manager=redis, options_service_token=token)
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    repository, guard = LocalOptionsRepository(engine.session_factory()), RunnerGuard(runner)
    from ati_shared_sdk.common.change_signals import ChangeSignals
    signals = repository.events.signals = ChangeSignals(redis)
    verifier = exchange_verifier(env)
    # Bound-account research imports obtain their verifier from the authenticated
    # Gateway per request. Retained review workers do not require static pairing.
    imports = LocalImportService(repository, verifier=verifier, market=market, guard=guard,
        feed=None)
    from ati_shared_sdk.common.options.exchange_client import OptionExchangeClient
    exchange = None
    if env.get("ATI_OPTIONS_EXCHANGE_URL") or env.get("ATI_OPTIONS_PAIRING_TOKEN"):
        exchange = OptionExchangeClient(env.get("ATI_OPTIONS_EXCHANGE_URL"), pairing_token=env.get("ATI_OPTIONS_PAIRING_TOKEN"))
    require(not env.get("ATI_OPTIONS_EXCHANGE_SUBJECT") or (exchange is not None and verifier is not None),
        "EXCHANGE_PULL_UNCONFIGURED", "Automatic reception requires paired transport and trusted exchange configuration.")
    from .model_inputs import LocalModelSource
    model_path, model_sha = env.get("ATI_OPTIONS_MODEL_REFERENCE_FILE"), env.get("ATI_OPTIONS_MODEL_REFERENCE_SHA256")
    model_source = LocalModelSource(model_path or None,model_sha or None)
    service = LocalOptionsService(repository, risk=risk, orders=orders, guard=guard, protection=protection, imports=imports,
        market=market, feed=None, exchange=exchange,
        exchange_subject=env.get("ATI_OPTIONS_EXCHANGE_SUBJECT"), market_pubsub=PubSubChannel(redis), account=account,
        new_entry_enabled=entry_flag == "true",model_source=model_source)
    from .public_studio import public_studio_origin
    service.public_studio_url = public_studio_origin(env.get('ATI_OPTIONS_STUDIO_PUBLIC_ORIGIN'))
    registrar = ServiceRegistrar(redis, ServiceRegistrationConfig(name="options",
        registry_key=env.get("SERVICE_REGISTRY_KEY", "services:registry"),
        url=env.get("OPTIONS_SERVICE_ADVERTISE_URL", "http://127.0.0.1:8118"),
        metadata={"health_path": "/health", "protocol": "option-execution/1.0"}), retry_attempts=1)
    async def announce_recovery():
        # Replay is from durable SQL cursors. This repairs a producer crash
        # between its commit and publication without a background DB scan.
        signals.notify('options.local')
    return create_app(service, jwt_secret=env["JWT_SECRET"], start_callbacks=(registrar.start, announce_recovery),
        close_callbacks=(signals.close, registrar.stop, risk.aclose, orders.aclose, protection.aclose, market.aclose, account.aclose, runner.close, engine.dispose, redis.close)
            + ((exchange.aclose,) if exchange is not None else ()))
