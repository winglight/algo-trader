"""Orders host publishing must remain loopback-only in both deployment templates."""
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.ghcr.yml"])
def test_orders_host_port_is_loopback_only(filename: str) -> None:
    compose = yaml.safe_load((ROOT / "docker" / filename).read_text(encoding="utf-8"))
    orders = compose["services"]["orders-service"]
    assert orders["ports"] == ["127.0.0.1:8101:8101"]
    # Keep the normal bridge network and container endpoint for internal callers.
    assert orders.get("network_mode") is None
    assert compose["networks"]["default"]["name"] == "stack"
