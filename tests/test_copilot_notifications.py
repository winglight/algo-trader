import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.copilot_notifications import ASSESSMENT, CHANNEL, INTERCEPTION, REPLY, CopilotNotifications
from src.server.application import _deliver_copilot_notification
from src.server.notification_settings import NotificationSettingsManager
from src.server.notifications import NotificationManager
from src.server.websocket import WebSocketHub


def test_old_preferences_get_independent_enabled_chrome_defaults(tmp_path):
    path = tmp_path / 'preferences.json'
    path.write_text('{"modules":{"default":{"chrome":false}}}')

    async def check():
        manager = NotificationSettingsManager(settings_path=path)
        settings = await manager.get_settings()
        assert not settings.get_preferences('default').chrome
        for event in (REPLY, INTERCEPTION, ASSESSMENT):
            assert settings.get_preferences(event).to_dict() == {
                'chrome': True, 'telegram': False, 'email': False,
            }
        settings.modules[ASSESSMENT].chrome = False
        await manager.update_settings(settings)
        reloaded = await NotificationSettingsManager(settings_path=path).get_settings()
        assert [reloaded.get_preferences(event).chrome for event in (REPLY, INTERCEPTION, ASSESSMENT)] == [True, True, False]

    asyncio.run(check())


def test_replies_are_private_and_order_notices_use_the_center_identity(monkeypatch):
    async def check():
        bus = SimpleNamespace(publish=AsyncMock())
        producer = CopilotNotifications(bus)
        producer.reply('turn', 'owner', 'chat', {
            'answer': 'Private conversation text',
            'contingencyPlans': [{'symbol': 'QQQ', 'side': 'buy', 'entryPrice': '100',
                                  'stopLossPrice': '98', 'takeProfitPrices': ['104']}],
        })
        producer.assessment('assessment', 'QQQ', 'BLOCK')
        producer.interception('QQQ', 'BUY', 'COPILOT_ASSESSMENT_BLOCK')
        await producer.close()

        hub = WebSocketHub(allowed_topics={'notifications'})
        sockets = [SimpleNamespace(send_json=AsyncMock()) for _ in range(3)]
        for index, (socket, user) in enumerate(zip(sockets, [
            {'username': 'owner', 'anonymous': False},
            {'username': 'other', 'anonymous': False},
            {'username': 'owner', 'anonymous': True},
        ], strict=True)):
            await hub.register_client(str(index), socket, user=user)
            await hub.subscribe(str(index), ['notifications'])
        monkeypatch.setattr('src.server.websocket.guard_browser_websocket', AsyncMock(return_value=True))
        manager = NotificationManager()
        app = SimpleNamespace(state=SimpleNamespace(websocket_hub=hub, notifications=manager))
        for call in bus.publish.await_args_list:
            channel, envelope = call.args
            assert channel == CHANNEL
            await _deliver_copilot_notification(app, envelope)

        owner, other, anonymous = [[call.args[0]['payload'] for call in ws.send_json.await_args_list]
                                   for ws in sockets]
        assert [item['metadata']['event'] for item in owner] == [REPLY, ASSESSMENT, INTERCEPTION]
        assert owner[0]['desktopOnly'] and 'pending plan' in owner[0]['message']
        assert 'Entry 100' in owner[0]['message'] and 'Private conversation text' not in str(owner)
        assert datetime.fromisoformat(owner[0]['created_at']).tzinfo is not None
        assert other == anonymous == owner[1:]
        history = {item.id: item for item in await manager.list()}
        assert set(history) == {item['id'] for item in other}
        assert 'Block' in other[0]['message'] and other[1]['level'] == 'warning'

    asyncio.run(check())
