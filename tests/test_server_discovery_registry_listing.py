import json

import pytest

from src.server.discovery import RedisServiceDiscovery


@pytest.mark.asyncio
async def test_list_services_reads_all_registry_entries() -> None:
    class _Client:
        async def hgetall(self, key: str):
            assert key == "services:registry"
            return {
                b"orders": json.dumps(
                    {"url": "http://orders-service:8101", "status": "online"}
                ).encode(),
                "risk": "http://risk-service:8103",
            }

    class _Manager:
        async def get_client(self):
            return _Client()

    discovery = RedisServiceDiscovery(_Manager())  # type: ignore[arg-type]

    services = await discovery.list_services()

    assert set(services) == {"orders", "risk"}
    assert services["orders"].url == "http://orders-service:8101"
    assert services["orders"].status == "online"
    assert services["risk"].url == "http://risk-service:8103"
