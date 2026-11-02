"""No Docker, Redis, broker, or production service is contacted by these tests."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from tools import service_watchdog as watchdog


BEFORE = {'exists': True, 'running': True, 'started_at': '2026-10-21T10:00:00+00:00'}
AFTER = {**BEFORE, 'started_at': '2026-10-21T11:00:00+00:00'}


class Controller:
    def __init__(self, before=BEFORE, after=AFTER, status=204):
        self.observations = iter([before, after])
        self.calls = []
        self.status = status
    async def fetch_container_status(self, container):
        self.calls.append(('inspect', container))
        item = next(self.observations)
        if isinstance(item, Exception):
            raise item
        return item
    async def container_action(self, container, action):
        self.calls.append((action, container))
        if isinstance(self.status, Exception):
            raise self.status
        return {'container': container, 'action': action, 'status_code': self.status, 'succeeded': self.status in (200,204,304)}


def run(controller):
    return asyncio.run(watchdog._restart_ib_gateway_container(SimpleNamespace(container='ib-gateway'), controller))


def test_verifies_exact_container_restart_after_success():
    controller = Controller()
    result = run(controller)
    assert result['succeeded'] is True and result['restart_attempts'] == 1
    assert result['verification'] == {'kind': 'container_restart', 'verified': True,
        'beforeStartedAt': BEFORE['started_at'], 'afterStartedAt': AFTER['started_at']}
    assert controller.calls == [('inspect','ib-gateway'), ('restart','ib-gateway'), ('inspect','ib-gateway')]
    assert 'not yet confirmed' in result['detail']


@pytest.mark.parametrize('after', [BEFORE, {**AFTER,'running':False}, {**AFTER,'exists':False},
                                     {**AFTER,'started_at':None}, {**AFTER,'started_at':'invalid'}])
def test_docker_success_without_new_running_lifecycle_is_not_success(after):
    controller = Controller(after=after)
    assert run(controller)['succeeded'] is False
    assert controller.calls.count(('restart','ib-gateway')) == 1


@pytest.mark.parametrize('before', [{'exists':False}, {**BEFORE,'started_at':None}, RuntimeError('inspect failed')])
def test_no_mutation_when_preflight_cannot_establish_start_time(before):
    controller = Controller(before=before)
    result = run(controller)
    assert result['succeeded'] is False and result['restart_attempts'] == 0
    assert controller.calls == [('inspect','ib-gateway')]


@pytest.mark.parametrize('status', [304, 404, 500, httpx.ReadTimeout('lost Docker response')])
def test_rejection_or_uncertain_action_is_never_retried(status):
    controller = Controller(status=status)
    result = run(controller)
    assert result['succeeded'] is False and result['restart_attempts'] == 1
    assert controller.calls == [('inspect','ib-gateway'), ('restart','ib-gateway')]


def test_lost_post_restart_observation_is_unknown_not_success():
    controller = Controller(after=RuntimeError('could contain credentials'))
    result = run(controller)
    assert result['succeeded'] is False and 'unknown' in result['detail']
    assert 'credentials' not in result['detail']
    assert controller.calls.count(('restart','ib-gateway')) == 1


def test_manual_container_completion_does_not_import_runner_or_wait_for_login(monkeypatch):
    controller = Controller()
    notifications = []
    monkeypatch.setattr(watchdog, 'DockerRuntimeController', lambda **_: controller)
    async def forbidden(*_):
        raise AssertionError('Container completion must not wait for broker login or import the Runtime server')
    async def notify(**event):
        notifications.append(event)
    monkeypatch.setattr(watchdog, '_wait_for_ib_gateway_ready', forbidden)
    monkeypatch.setattr(watchdog, '_publish_watchdog_notification_async', notify)
    config = watchdog.IBGatewayWatchdogConfig(enabled=True,container='ib-gateway',docker_host='unused',
        restart_timeout=5,max_uptime_seconds=0,restart_cooldown_seconds=0,post_restart_grace_seconds=0)
    result = asyncio.run(watchdog._restart_ib_gateway(config, reason='admin_console_restart:ib-gateway',
        source='cloud_admin_console', completion='container'))
    assert result['succeeded'] is True and result['completion'] == 'container'
    assert notifications[0]['metadata']['source'] == 'cloud_admin_console'


def test_disabled_gateway_still_blocks_manual_container_completion(monkeypatch):
    async def notify(**_): pass
    monkeypatch.setattr(watchdog, '_publish_watchdog_notification_async', notify)
    monkeypatch.setattr(watchdog, 'DockerRuntimeController', lambda **_: pytest.fail('must not access Docker'))
    config = watchdog.IBGatewayWatchdogConfig(enabled=False,container='ib-gateway',docker_host='unused',
        restart_timeout=5,max_uptime_seconds=0,restart_cooldown_seconds=0,post_restart_grace_seconds=0)
    result = asyncio.run(watchdog._restart_ib_gateway(config, reason='manual', completion='container'))
    assert result['succeeded'] is False and result['blocked'] is True


@pytest.mark.parametrize(('override', 'base'), [
    (None, 'http://broker-runner-service:8115'),
    ('  ', 'http://broker-runner-service:8115'),
    (' http://custom-runner:9115/ ', 'http://custom-runner:9115'),
])
@pytest.mark.parametrize('connected', [True, False])
def test_gateway_readiness_probes_runner_service_and_requires_connection(monkeypatch, override, base, connected):
    monkeypatch.delenv('REDIS_URL', raising=False)
    if override is None:
        monkeypatch.delenv('BROKER_RUNNER_URL', raising=False)
    else:
        monkeypatch.setenv('BROKER_RUNNER_URL', override)
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(200 if connected else 503, json={
            'status': 'ready' if connected else 'not_ready',
            'connection': {'connected': connected},
        })

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client_class(
        **kwargs, transport=httpx.MockTransport(respond)))
    config = SimpleNamespace(readiness_probe_timeout_seconds=1, readiness_timeout_seconds=1)
    result = asyncio.run(watchdog._wait_for_ib_gateway_ready(config, None))
    assert result['ready'] is connected
    assert result['attempts'] == 1
    assert requests == [base + '/readyz']


def test_real_watchdog_http_route_forwards_completion_and_rejects_invalid_modes(tmp_path, monkeypatch):
    controller = Controller()
    async def notify(**_): pass
    monkeypatch.setattr(watchdog, '_publish_watchdog_notification_async', notify)
    monkeypatch.setattr(watchdog, 'DockerRuntimeController', lambda **_: controller)
    config = watchdog.IBGatewayWatchdogConfig(enabled=True,container='ib-gateway',docker_host='unused',
        restart_timeout=5,max_uptime_seconds=0,restart_cooldown_seconds=0,post_restart_grace_seconds=0)
    collector = watchdog.EventCollector(watchdog.CollectorConfig(enabled=True,host='127.0.0.1',port=0,
        max_buffer=10,flush_batch_size=1,forward_timeout=1,audit_service_url='',queue_path=str(tmp_path/'events.jsonl')),
        ib_gateway_watchdog=config)
    collector.start()
    try:
        url = f'http://127.0.0.1:{collector._server.server_port}/watchdog/actions/ib-gateway/restart'
        with httpx.Client(trust_env=False) as client:
            for mode in ['other', [], None]:
                response = client.post(url, json={'completion':mode})
                assert response.status_code == 400
            assert controller.calls == []
            response = client.post(url, json={'completion':'container','source':'cloud_admin_console','reason':'manual'})
        assert response.status_code == 200
        assert response.json()['verification']['verified'] is True
        assert controller.calls.count(('restart','ib-gateway')) == 1
    finally:
        collector.stop()
