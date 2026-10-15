from fastapi.testclient import TestClient

from src.server.application import create_app
from src.server.config import AppSettings
from src.server.resources import AppResources
from src.server.websocket import WebSocketHub


class _DummyRedisManager:
    async def init_pool(self):
        return object()

    async def ensure_connected(self, *args, **kwargs):
        return True

    async def get_client(self):
        return object()

    async def close(self) -> None:
        return None


class _EmptyListener:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None


class _FakePubSubChannel:
    def __init__(self, *_args, **_kwargs):
        return None

    async def listen(self, _channel):
        return _EmptyListener()


async def _fake_forward_redis_events(*_args, stop_event=None, **_kwargs):
    if stop_event is not None:
        await stop_event.wait()


class _DummyOrdersClient:
    async def list_orders(self, _params):
        raise AssertionError("list_orders should not be called during startup test")

    async def aclose(self) -> None:
        return None


class _FakeOrdersSnapshotBroadcaster:
    def __init__(self, redis_manager, hub, order_client, **kwargs):
        self.redis_manager = redis_manager
        self.hub = hub
        self.order_client = order_client
        self.kwargs = kwargs
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


def test_app_bootstrap_starts_orders_snapshot_broadcaster(monkeypatch) -> None:
    monkeypatch.setattr('src.server.application.ensure_server_env_loaded',lambda:None)
    monkeypatch.setenv('MARIADB_URL','')
    from tests.license_redis import make_license_manager
    manager = make_license_manager('orders-startup')
    monkeypatch.setattr('src.server.application.LocalLicenseManager.default',staticmethod(lambda:manager))
    monkeypatch.setattr(
        "src.server.application.OrdersSnapshotBroadcaster",
        _FakeOrdersSnapshotBroadcaster,
    )
    monkeypatch.setattr("src.server.application.forward_redis_events", _fake_forward_redis_events)
    monkeypatch.setattr('src.server.screener_notifications.PubSubChannel',_FakePubSubChannel)

    settings = AppSettings(
        allow_anonymous_access=True,
        service_discovery_enabled=False,
        orders_service_url="http://orders.local",
    )
    resources = AppResources(
        redis_manager=_DummyRedisManager(),
        websocket_hub=WebSocketHub(),
        orders_client=_DummyOrdersClient(),
    )

    app = create_app(settings=settings, resources=resources)

    with TestClient(app):
        broadcaster = app.state.orders_snapshot_broadcaster
        assert isinstance(broadcaster, _FakeOrdersSnapshotBroadcaster)
        assert broadcaster.started is True
