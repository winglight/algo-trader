"""Durable passive Copilot jobs and push delivery, independent of trading execution."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from decimal import Decimal
from uuid import uuid4
from ati_shared_sdk.common.change_signals import RESYNC_TOPIC
from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.copilot.trade_plans import MINIMUM_RECOMMENDATION_REWARD_RISK
from src.copilot_conditional_events import TURN_CHANGED
from .conditional_advice import conditional_chart_request
from .generation import GenerationRequest, StrategyGenerator, canonical
from .repository import CopilotError, CopilotRepository


class CopilotService:
    def __init__(self, repository, ai, authority, *, concurrency=2,native=None,context=None,agent=None,assessments=None,notifications=None,signals=None):
        self.repository,self.ai,self.authority = repository,ai,authority
        self.native,self.context=native,context
        self.agent=agent
        self.assessments=assessments
        self.notifications=notifications
        self.signals = signals
        self.concurrency = max(1,min(concurrency,8))
        self.stopped = asyncio.Event()
        self.wake = asyncio.Event()
        self.tasks = []
        self.workers = [uuid4().hex for _ in range(self.concurrency)]
        self.running = {}
        self.listeners = {}
        self.healthy = True
        if signals is None and isinstance(repository, CopilotRepository):
            repository.event_listener = lambda identity: self._wake_sessions({identity})

    async def start(self):
        await self.repository.ensure_schema()
        if self.assessments:await self.assessments.repository.ensure_schema()
        self.tasks = [asyncio.create_task(self._worker(worker)) for worker in self.workers]
        self.tasks.append(asyncio.create_task(self._heartbeat()))
        if self.signals is not None:
            self.signals.notify(RESYNC_TOPIC)
            self.tasks.append(asyncio.create_task(run_change_worker(
                self.signals, self._on_changes, topics={TURN_CHANGED}, logger=logging.getLogger(__name__),
            )))

    async def close(self):
        self.stopped.set()
        self.wake.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        # Started requests are never requeued on shutdown or lease expiration.
        for turn in list(self.running.values()):
            with suppress(Exception):
                await self.repository.finish(turn['id'],turn['worker_id'],error='COPILOT_OUTCOME_UNKNOWN',expired=False)
        self.tasks.clear()

    async def _wait(self, seconds):
        try:
            await asyncio.wait_for(self.stopped.wait(),seconds)
        except asyncio.TimeoutError:
            pass

    async def _heartbeat(self):
        while not self.stopped.is_set():
            try:
                for worker in self.workers:
                    await self.repository.heartbeat(worker)
                await self.repository.expire()
            except Exception:
                self.healthy = False
            await self._wait(5)

    async def _on_changes(self, sessions):
        self._wake_sessions(sessions)

    def _wake_sessions(self, sessions):
        self.wake.set()
        for identity in self.listeners if sessions is None else sessions:
            for queue in self.listeners.get(identity, ()):
                if queue.empty():
                    queue.put_nowait(True)

    @asynccontextmanager
    async def listen(self, session):
        queue = asyncio.Queue(maxsize=1)
        listeners = self.listeners.setdefault(session,set())
        listeners.add(queue)
        try:
            yield queue
        finally:
            listeners.discard(queue)
            if not listeners:
                self.listeners.pop(session,None)

    async def _worker(self, worker):
        while not self.stopped.is_set():
            try:
                self.wake.clear()
                turn = await self.repository.claim(worker)
                if turn is None:
                    await self.wake.wait()
                    continue
                turn['worker_id'] = worker
                self.running[worker] = turn
                try:
                    await self._execute(turn,worker)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    if isinstance(error, CopilotError):
                        code = error.code
                    else:
                        code = ('COPILOT_AUTOMATION_SERVICE_ERROR' if turn.get('input', {}).get('_automation')
                                else 'COPILOT_REQUEST_FAILED')
                    logging.getLogger(__name__).warning(
                        'Copilot turn failed turn=%s request=%s code=%s exception=%s',
                        turn['id'], turn['request_id'], code, type(error).__name__)
                    meter = turn.get('automaticInference')
                    await self.repository.finish(turn['id'], worker, error=code,
                                                 **({'result': {'inference': meter}} if meter else {}))
                finally:
                    # Keep an unacknowledged in-flight claim for close() to mark
                    # unknown; DB lease recovery covers abrupt process death.
                    if not self.stopped.is_set():
                        self.running.pop(worker,None)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.healthy = False
                await self._wait(1)

    async def _execute(self, turn, worker):
        payload = turn['input']
        identity = await self.authority.authorize(payload['_principal'],write=True,products=payload.get('_products',('copilot',)))
        if identity['revision'] != payload['_authorizationRevision']:
            raise CopilotError('COPILOT_AUTHORIZATION_CHANGED',403)
        automatic = payload.get('_automation')
        receipts = []
        if automatic:
            turn['automaticInference'] = receipts

        def automation_remaining():
            remaining = automatic['deadline'] - time.time()
            if remaining <= 0:
                raise CopilotError('COPILOT_AUTOMATION_EXPIRED', 409)
            return remaining

        async def complete(**kwargs):
            current=await self.authority.authorize(payload['_principal'],write=True,products=payload.get('_products',('copilot',)))
            if current['revision']!=payload['_authorizationRevision']:
                raise CopilotError('COPILOT_AUTHORIZATION_CHANGED',403)
            kwargs['expected_binding'] = payload['_productBinding']
            if not automatic:
                return await self.ai.complete(**kwargs)
            try:
                async with asyncio.timeout(automation_remaining()):
                    if not hasattr(self.ai, 'complete_with_receipt'):
                        return await self.ai.complete(**kwargs)
                    receipt = await self.ai.complete_with_receipt(**kwargs)
            except TimeoutError:
                raise CopilotError('COPILOT_AUTOMATION_INFERENCE_TIMEOUT', 504) from None
            except CopilotError as error:
                if error.code == 'COPILOT_REQUEST_FAILED':
                    raise CopilotError('COPILOT_AUTOMATION_INFERENCE_FAILED', 502) from None
                raise
            receipts.append({key: value for key, value in receipt.items() if key != 'output'})
            return receipt['output']
        async def event(value):
            await self.repository.emit(turn['id'],worker,value['type'],value)
        if payload['feature'] == 'plan.prepare':
            # Existing archive prose is not authority to create a new plan.
            raise CopilotError('COPILOT_AUTHORED_DISPOSITION_UNAVAILABLE', 409)
        if automatic:
            automation_remaining()
        context=None
        refreshable_chart=False
        if self.context is not None and payload['feature']!='strategy.adopt':
            parent=await self.repository.session(identity['owner'],turn['session_id'])
            import json
            scope=json.loads(parent['scope_json'])
            analysis=payload.get('analysis_context')
            if payload.get('_lab_chart'):
                # Lab exports request a fresh chart capture, independent of the current tab or object.
                scope={'domain':'chart', **analysis}
            elif analysis is not None:
                if analysis['instrument'] != str(scope.get('instrument') or '').strip().upper():
                    # References tied to the previous asset cannot enter a new asset's snapshot.
                    for key in ('deploymentId','objectType','objectId','subjectId','legsJson'):
                        scope.pop(key,None)
                scope.update(instrument=analysis['instrument'],timeframe=analysis['timeframe'])
            try:
                quote_scope = {}
                if automatic and 'priceSubscriptionId' in automatic:
                    quote_scope = {'price_subscription': (automatic['priceSubscriptionId'],
                                                          automatic['contractId'], automatic['localSymbol'])}
                async with asyncio.timeout(automation_remaining() if automatic else None):
                    context=await self.context.capture(scope,username=payload['_principal'],roles=payload.get('_principalRoles',[]),
                                                       **quote_scope,
                                                       **({'question':payload['text']} if payload['feature']=='chat' else {}))
            except TimeoutError:
                if not automatic:
                    raise
                raise CopilotError('COPILOT_AUTOMATION_CONTEXT_TIMEOUT', 504) from None
            refreshable_chart = not automatic and payload['feature'] == 'chat' and conditional_chart_request(context['scope'], payload['text'])
            if not refreshable_chart:
                await self.repository.save_context(turn['id'],worker,context)
        if payload['feature']=='strategy.adopt':
            if self.native is None:
                raise CopilotError('COPILOT_NATIVE_SPEC_UNAVAILABLE',503)
            result=await self.native.adopt(payload['_adoption'],username=payload['_principal'],roles=payload['_principalRoles'],expected_binding=payload['_productBinding'])
        elif payload['feature'] == 'strategy.generate':
            result = await StrategyGenerator(complete).generate(GenerationRequest(goal=payload['text'],usage=payload.get('constraints',{}).get('strategyUsage','AUTO'),constraints=dict(userConstraints=payload.get('constraints',{}),evidenceSnapshot=context)),
                                                   request_id=turn['request_id'],on_event=event)
        elif automatic:
            if context is None:
                raise CopilotError('COPILOT_CONTEXT_UNAVAILABLE', 503)
            from .automatic_analysis import analyze
            result = await analyze(turn, payload, context, complete)
            result['inference'] = receipts
        else:
            history = await self.repository.history(identity['owner'],turn['session_id'],limit=10)
            prior=[]
            for item in history:
                if item['id']==turn['id'] or not item['result'] or item['feature']!='chat':continue
                message=dict(user=item['input']['text'],assistant=item['result'].get('answer',''))
                if len(canonical([message,*prior]).encode())>24000:break
                prior.insert(0,message)
            from .chat import answer_chat

            async def refresh_context():
                nonlocal context
                current = await self.authority.authorize(payload['_principal'], write=True,
                                                         products=payload.get('_products', ('copilot',)))
                if current['revision'] != payload['_authorizationRevision']:
                    raise CopilotError('COPILOT_AUTHORIZATION_CHANGED', 403)
                try:
                    async with asyncio.timeout(5):
                        context = await self.context.capture(context['scope'], username=payload['_principal'],
                            roles=payload.get('_principalRoles', []), question=payload['text'])
                except TimeoutError:
                    return None
                return context

            try:
                result = await answer_chat(complete, request_id=turn['request_id'], user=payload['text'],
                                           messages=prior, constraints=payload.get('constraints', {}), context=context,
                                           refresh_context=refresh_context if refreshable_chart else None,
                                           minimum_reward_risk=Decimal(payload.get('_minimumRewardRisk', MINIMUM_RECOMMENDATION_REWARD_RISK)))
            finally:
                if refreshable_chart and not self.stopped.is_set():
                    await self.repository.save_context(turn['id'], worker, context)
        if context is not None:
            import hashlib
            result.update(contextId=turn['id'],contextHash=context['contextHash'])
            if payload['feature']=='strategy.generate':
                result['constraints']=dict(userConstraints=payload.get('constraints',{}),contextReference=dict(contextId=turn['id'],contextHash=context['contextHash']))
                result['artifactHash']=hashlib.sha256(canonical({key:value for key,value in result.items() if key!='artifactHash'}).encode()).hexdigest()
        committed = await self.repository.finish(turn['id'],worker,result=result)
        if committed and self.notifications is not None and payload['feature'] != 'strategy.adopt':
            self.notifications.reply(turn['id'], payload['_principal'], payload['feature'], result)
