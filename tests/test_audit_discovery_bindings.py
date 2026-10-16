"""Inspect deferred binding expressions without booting trading services."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('folder', ['server', 'account', 'risk_service', 'strategy_spec_service'])
def test_existing_discovery_is_deferred_and_reused(folder):
    tree = ast.parse((ROOT / 'src' / folder / 'application.py').read_text())
    call = next(node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'build_audit_reporter_from_env')
    provider = next(item.value for item in call.keywords if item.arg == 'discovery_provider')
    app = SimpleNamespace(state=SimpleNamespace())
    resources = SimpleNamespace(service_discovery=None)
    callback = eval(compile(ast.Expression(provider), '<binding>', 'eval'), {'app': app, 'resources': resources})
    assert callback() is None
    discovery = object()
    app.state.service_discovery = resources.service_discovery = discovery
    assert callback() is discovery


@pytest.mark.parametrize('folder', ['orders', 'market_data'])
def test_redis_only_services_reuse_manager_and_registration_key(folder):
    tree = ast.parse((ROOT / 'src' / folder / 'application.py').read_text())
    call = next(node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'build_audit_reporter_from_env')
    provider = next(item.value for item in call.keywords if item.arg == 'discovery_provider')
    manager = object()
    resources = SimpleNamespace(redis_manager=None)
    settings = SimpleNamespace(service_registry_key='tenant:registry')
    callback = eval(compile(ast.Expression(provider), '<binding>', 'eval'), {'resources': resources, 'settings': settings, 'env_map': {'SERVICE_DISCOVERY_REGISTRY_KEY': 'shared:registry'}, 'RedisServiceDiscovery': lambda manager, registry_key: (manager, registry_key)})
    assert callback() is None
    resources.redis_manager = manager
    assert callback() == (manager, 'shared:registry')
