"""Short notifications from committed Copilot results and native refusals."""

import asyncio
from datetime import datetime, timezone
import logging
from uuid import uuid4


CHANNEL = 'notifications.copilot'
REPLY = 'copilot_reply'
INTERCEPTION = 'copilot_order_intercepted'
ASSESSMENT = 'copilot_order_assessed'
ORDER_EVENTS = frozenset({INTERCEPTION, ASSESSMENT})
LOGGER = logging.getLogger(__name__)

_TITLES = {
    REPLY: ('Copilot replied', 'Copilot 新回复'),
    INTERCEPTION: ('Order blocked by Copilot assessment', 'Copilot 评估拦截订单'),
    ASSESSMENT: ('Copilot order assessment', 'Copilot 订单评估'),
}
_RESULTS = {
    'PASS': ('Pass', '通过'),
    'REVIEW': ('Review', '需复核'),
    'BLOCK': ('Block', '建议拦截'),
    'UNKNOWN': ('Unknown', '未知'),
}


class CopilotNotifications:
    def __init__(self, publisher):
        self._publisher = publisher
        self._pending = set()

    async def automation_run(self, turn_id, username):
        from src.copilot_conditional_events import STATUS_TOPIC
        await self._publish({'username': username, 'automation': True, 'runId': turn_id}, topic=STATUS_TOPIC)

    def reply(self, turn_id, username, feature, result):
        plans = result.get('tradePlans') or result.get('contingencyPlans') or []
        if plans:
            plan = plans[0]
            symbol = plan['symbol']
            side_en, side_zh = ('Buy', '买入') if plan['side'] == 'buy' else ('Sell', '卖出')
            entry, stop, target = plan['entryPrice'], plan['stopLossPrice'], plan['takeProfitPrices'][0]
            plan_en, plan_zh = ('plan', '计划') if result.get('tradePlans') else ('pending plan', '待触发计划')
            en = f'{symbol} {side_en} {plan_en} · Entry {entry} · Stop {stop} · Target {target}'
            zh = f'{symbol} {side_zh}{plan_zh} · 入场 {entry} · 止损 {stop} · 止盈 {target}'
            if len(plans) > 1:
                en += f' · {len(plans)} plans'
                zh += f' · 共 {len(plans)} 个计划'
        elif feature == 'strategy.generate':
            en, zh = 'Strategy generation finished.', '策略生成已完成。'
        elif feature == 'plan.prepare':
            en, zh = 'Trade plan review finished.', '交易计划已审阅。'
        elif result.get('recommendation') == 'HOLD':
            en, zh = 'Recommendation · Wait', '建议 · 观望'
        else:
            en, zh = 'Your reply is ready.', '你的回复已就绪。'
        self._send(REPLY, turn_id, en, zh, username=username)

    def assessment(self, assessment_id, instrument, result):
        en, zh = _RESULTS[result]
        subject = str(instrument or '')[:64]
        self._send(ASSESSMENT, assessment_id, f'{subject} · {en}' if subject else en,
                   f'{subject} · {zh}' if subject else zh)

    def interception(self, instrument, side, code):
        subject = f'{str(instrument or "")[:64]} {str(side or "")[:16]}'.strip()
        reason = _RESULTS.get(code.removeprefix('COPILOT_ASSESSMENT_'), (code, code))
        self._send(INTERCEPTION, uuid4().hex, f'{subject} · {reason[0]}' if subject else reason[0],
                   f'{subject} · {reason[1]}' if subject else reason[1])

    def _send(self, event, identity, en, zh, *, username=None):
        if self._publisher is None or len(self._pending) >= 32:
            return
        en_title, zh_title = _TITLES[event]
        payload = {
            'id': f'{event}:{identity}', 'title': en_title, 'message': en,
            'category': 'copilot', 'level': 'warning' if event == INTERCEPTION else 'info',
            'created_at': datetime.now(timezone.utc).isoformat(),
            'metadata': {
                'event': event,
                'localized_content': {'en': {'title': en_title, 'message': en},
                                      'zh': {'title': zh_title, 'message': zh}},
            },
        }
        task = asyncio.create_task(self._publish({'username': username, 'notification': payload}))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _publish(self, envelope, *, topic=CHANNEL):
        try:
            async with asyncio.timeout(2):
                await self._publisher.publish(topic, envelope)
        except Exception:
            LOGGER.warning('Copilot notification delivery failed', exc_info=True)

    async def close(self):
        await asyncio.gather(*self._pending, return_exceptions=True)
