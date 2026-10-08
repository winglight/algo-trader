"""Local runtime factory: discovery, encrypted service credentials and SQL pool."""

import os
from urllib.parse import urlparse

from algo_trader_broker_sdk.options import OptionScope
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import OptionProtectionClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.redis_client import RedisClientManager, RedisSettings
from ati_shared_sdk.shared import ServiceConfigResolver

from .application import create_app
from .repository import LocalOptionsRepository
from .service import LocalOptionsService


class RunnerGuard:
    def __init__(self, client):
        self.client = client

    async def guard(self, target):
        await self.client.guard_option_context(OptionScope(protocol_version="options/1.0",
            execution_target=account_key(target), profile_id=target.profile_id,
            account=target.account_id, environment=target.environment.lower(),
            expected_generation=target.expected_generation))


def create_runtime(env=None):
    env = dict(os.environ if env is None else env)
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
    risk = OptionEntryClient("", service_token=token, base_url_resolver=risk_resolver.endpoint.resolve)
    orders = OptionOrdersClient("", service_token=token, base_url_resolver=orders_resolver.endpoint.resolve)
    protection = OptionProtectionClient("", service_token=token, base_url_resolver=risk_resolver.endpoint.resolve)
    runner = BrokerRunnerClient(resolver("broker-runner"), redis_manager=redis, options_service_token=token)
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    service = LocalOptionsService(LocalOptionsRepository(engine.session_factory()), risk=risk, orders=orders, guard=RunnerGuard(runner), protection=protection)
    return create_app(service, jwt_secret=env["JWT_SECRET"],
        close_callbacks=(risk.aclose, orders.aclose, protection.aclose, runner.close, engine.dispose, redis.close))
