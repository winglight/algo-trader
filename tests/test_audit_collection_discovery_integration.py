"""One event traverses discovered reporter, collector queue and audit ingestion."""
import asyncio
import json
import httpx
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from src.audit_service.application import create_app
from tools.service_watchdog import CollectorConfig, EventCollector, _flush_collector_events


def test_discovered_pipeline_and_stats_without_destination_configuration(monkeypatch, tmp_path):
    from redis import asyncio as redis_asyncio
    class Registry:
        def __init__(self):
            self.rows = {}
        async def ping(self):
            return True
        async def hset(self, key, name, value):
            self.rows[name] = value
        async def hget(self, key, name):
            return self.rows.get(name)
        async def hdel(self, key, name):
            self.rows.pop(name, None)
        async def close(self):
            pass
    registry = Registry()
    monkeypatch.setenv('REDIS_URL', 'redis://registry:6379/2')
    monkeypatch.setattr(redis_asyncio, 'from_url', lambda *args, **kwargs: registry)
    monkeypatch.setattr('scripts.env._env_shared._is_docker_runtime', lambda: False)
    collector = EventCollector(CollectorConfig(enabled=True, host='127.0.0.1', port=0, max_buffer=100, flush_batch_size=10, forward_timeout=1, audit_service_url='', queue_path=str(tmp_path / 'queue.jsonl'), auth_token=None))
    collector.start()
    # Audit runtime gets a fake discovery object; no production Redis/database.
    monkeypatch.delenv('REDIS_URL')
    app = create_app()
    with TestClient(app) as client:
        async def run():
            monkeypatch.setenv('REDIS_URL', 'redis://registry:6379/2')
            collector.start_discovery()
            await collector._registration_task
            reporter = build_audit_reporter_from_env({}, service='risk', discovery_provider=lambda: collector._audit_discovery)
            reporter._client = httpx.AsyncClient(trust_env=False)
            try:
                event_id = reporter.emit_nowait(event_name='risk.test', stage='risk', level='warn')
                await asyncio.gather(*reporter._pending)
                assert event_id and collector.stats()['accepted'] == 1
                # Audit starts later: retain the actual queued event.
                await _flush_collector_events(collector)
                assert collector.queue_size() == 1
                registry.rows['audit'] = json.dumps({'url': 'http://audit.test:8109', 'status': 'online', 'updated_at': datetime.now(timezone.utc).isoformat(), 'metadata': {'audit_ingest': {'version': 1, 'events_path': '/audit/events/ingest'}}})
                collector._refresh_audit_endpoint = True
                from tools import service_watchdog
                original = service_watchdog.urllib_request.urlopen
                class Response:
                    status = 200
                    def __enter__(self): return self
                    def __exit__(self, *args): return False
                    def getcode(self): return 200
                    def read(self): return b'{}'
                def forward(request, **kwargs):
                    if getattr(request, 'full_url', '').startswith('http://audit.test:'):
                        result = client.post('/audit/events/ingest', json=json.loads(request.data))
                        assert result.status_code == 200
                        return Response()
                    return original(request, **kwargs)
                monkeypatch.setattr(service_watchdog.urllib_request, 'urlopen', forward)
                await _flush_collector_events(collector)
                assert collector.queue_size() == 0
                assert collector.stats()['forwarded'] == 1
                assert client.get('/audit/funnel').json()['total_events'] == 1
                app.state.audit_collector_url = None
                app.state.audit_collector_discovery = collector._audit_discovery
                stats = client.get('/audit/collector/stats').json()
                assert stats['available'] and stats['accepted'] == 1 and stats['forwarded'] == 1
            finally:
                await reporter.aclose()
                await collector.stop_discovery()
        try:
            asyncio.run(run())
        finally:
            collector.stop()
