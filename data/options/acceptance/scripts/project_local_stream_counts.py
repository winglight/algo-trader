"""Run inside Options container: counts only; never creates or stops streams."""
import asyncio
from datetime import datetime, timezone
import json
import socket

from src.options_service import bootstrap


async def main():
    bootstrap.create_app = lambda service, **settings: (service, settings)
    service, settings = bootstrap.create_runtime()
    result = {'as_of': datetime.now(timezone.utc).isoformat()}
    try:
        runner = service.guard.client
        status = await runner._get('/broker/streams/status')
        result['local_consumers'] = status['active_stream_count']
        result['consumer_types'] = status['stream_counts']
        redis = await runner._redis_manager.get_client()
        channels = await redis.pubsub_channels('broker_runner.stream.*')
        result['stream_channel_count'] = len(channels)
        result['stream_channel_subscriber_count'] = sum(int(count) for _, count in
            (await redis.pubsub_numsub(*channels) if channels else []))
        own_ip = socket.gethostbyname(socket.gethostname())
        clients = await redis.client_list()
        result['options_single_channel_listener_count'] = sum(
            str(client.get('addr', '')).rsplit(':', 1)[0] == own_ip
            and client.get('cmd') == 'subscribe' and int(client.get('sub', 0)) == 1
            for client in clients)
    except Exception as exc:
        result['error_code'] = getattr(exc, 'code', type(exc).__name__)
    finally:
        for close in settings['close_callbacks']:
            try:
                await close()
            except Exception:
                result['cleanup_error'] = True
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    asyncio.run(main())
