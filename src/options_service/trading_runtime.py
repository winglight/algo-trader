"""Local opening/control recovery from committed facts and native inputs."""
import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.plan_streams import plan_market_changes, subscription_transport_failed
from ati_shared_sdk.common.options.schedule import entry_window, ny_date

from .repository import checked
from .runtime_diagnostics import record_runtime_error

LOGGER = logging.getLogger(__name__)
NY = ZoneInfo('America/New_York')


def plan_deadlines(spec, now):
    """Actual New York date/window boundaries; native Risk calendars authorize."""
    if now >= utc_datetime(spec.exit_policy.due_at):
        return []
    schedule = spec.entry_policy.schedule
    if schedule is None:
        start, end = entry_window(spec, spec.entry_policy.trade_date)
        return [('window_start', start), ('window_end', end)]
    day = max(ny_date(now), schedule.valid_from)
    if day > schedule.valid_to:
        return []
    start, end = entry_window(spec, day)
    result = [('window_start', start), ('window_end', end)]
    # A future validity range needs its first date boundary, not daily reads
    # before it begins. Day changes preserve the exact frozen plan/hash.
    next_day = date.fromisoformat(day) if day > ny_date(now) else date.fromisoformat(day)+timedelta(days=1)
    if next_day.isoformat() <= schedule.valid_to:
        result.append(('trade_date', datetime.combine(next_day, time(), NY).astimezone(timezone.utc)))
    return result


class LocalTradingRuntime:
    def __init__(self, service, *, observed=None, clock=None):
        self.service, self.observed = service, observed
        self.signals = service.repository.events.signals
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.monitors, self.timers, self.fired = {}, {}, set()
        self.stopping = False
        from .auto_archive import ExpiredBasketArchiver
        self.archiver = ExpiredBasketArchiver(service)

    def schedule(self, kind, identity, at, scope):
        key, token = (kind, identity), (kind, identity, at)
        if at <= self.clock() or token in self.fired:
            return
        existing = self.timers.get(key)
        if existing is not None and existing[0] == at:
            return
        if existing is not None:
            existing[1].cancel()
        def expired():
            self.timers.pop(key, None)
            self.fired.add(token)
            self.signals.notify('options.trading', scope)
        timer = asyncio.get_running_loop().call_later(max(0, (at-self.clock()).total_seconds())+.001, expired)
        self.timers[key] = (at, timer)

    async def sync(self):
        repository, now = self.service.repository, self.clock()
        try:
            archive = await self.archiver.run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception('Expired basket archival awaits a later source change')
            archive = {'deadlines':[]}
        archive_deadlines = set()
        for basket, at in archive['deadlines']:
            archive_deadlines.add(('basket_expiry',basket))
            self.schedule('basket_expiry',basket,at,basket)
        async with repository.sessions() as session:
            plans = (await session.execute("""SELECT b.basket_id,p.payload,p.payload_hash FROM option_local_basket b
                JOIN option_local_plan p ON p.plan_id=b.current_plan_id WHERE b.status IN ('READY','CLOSED','RUNNING')""")).mappings().all()
            pending = (await session.execute("""SELECT 0 AS priority,r.basket_id,JSON_EXTRACT(r.payload,'$.entry_request') AS request,
                JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.grant.trade_date')) AS trade_date FROM option_local_round r
                WHERE r.state='PREPARING' AND COALESCE(JSON_TYPE(JSON_EXTRACT(r.payload,'$.cancel_requested')),'NULL')<>'OBJECT'
                UNION ALL SELECT 1 AS priority,g.basket_id,JSON_EXTRACT(g.payload,'$.evaluation_request') AS request,
                g.trade_date FROM option_local_grant g WHERE g.status='AVAILABLE' ORDER BY priority""")).mappings().all()
            imports = []
            if self.service.imports is not None:
                imports = (await session.execute("""SELECT import_id,subject,JSON_EXTRACT(payload,'$.bundle.exp') AS expires
                    FROM option_local_import WHERE status IN ('RECEIVED','REVIEW_PENDING')
                    AND JSON_TYPE(JSON_EXTRACT(payload,'$.context'))='OBJECT'""")).mappings().all()
        wanted, deadlines = {}, archive_deadlines
        for saved in plans:
            try:
                from .plan_binding import read_plan_version
                plan = read_plan_version(checked(saved['payload'], saved['payload_hash']))
                if plan.spec.entry_policy.schedule is not None:
                    for kind, at in plan_deadlines(plan.spec, now):
                        key = (kind, saved['basket_id'])
                        deadlines.add(key)
                        self.schedule(kind, saved['basket_id'], at, saved['basket_id'])
            except Exception as exc:
                await record_runtime_error(repository, exc, 'retained_plan', basket_id=saved['basket_id'])
                LOGGER.exception('Invalid retained plan awaits correction: %s', saved['basket_id'])
        for item in pending:
            try:
                request = OptionEntryRequest.model_validate(strict_json_loads(item['request']))
                if item['priority']==1:
                    # An unused daily approval watches its economic plan on
                    # the currently selected transport. An already-started
                    # round (priority 0) retains its exact financial scope.
                    from .plan_binding import bind_execution_plan
                    from ati_shared_sdk.common.options.contract import content_hash
                    execution=await bind_execution_plan(self.service,request.spec)
                    policy=request.model_policy
                    if policy is not None:
                        policy=policy.model_copy(update={'spec_hash':content_hash(
                            'OptionExecutionSpec',execution.model_dump(mode='json'))})
                    request=OptionEntryRequest.model_validate({**request.model_dump(mode='json'),
                        'context':execution.execution_target.model_dump(mode='json'),
                        'spec':execution.model_dump(mode='json'),
                        'model_policy':policy.model_dump(mode='json') if policy is not None else None})
                if request.spec.basket_id != item['basket_id']:
                    raise ValueError('Retained request differs from its basket')
                day = item['trade_date'].isoformat() if isinstance(item['trade_date'], date) else item['trade_date']
                start, end = entry_window(request.spec, day)
                for kind, at in (('entry_start', start), ('entry_end', end)):
                    key = (kind, item['basket_id'])
                    deadlines.add(key)
                    self.schedule(kind, item['basket_id'], at, item['basket_id'])
                if start <= now < end and item['basket_id'] not in wanted:
                    wanted[item['basket_id']] = request
            except Exception as exc:
                await record_runtime_error(repository, exc, 'retained_entry', basket_id=item['basket_id'])
                LOGGER.exception('Invalid retained entry awaits correction: %s', item['basket_id'])
        for item in imports:
            key = ('import_expiry', item['import_id'])
            deadlines.add(key)
            self.schedule('import_expiry', item['import_id'], datetime.fromtimestamp(int(item['expires']), timezone.utc), item['subject'])
        for key, (_, timer) in list(self.timers.items()):
            if key not in deadlines:
                timer.cancel()
                self.timers.pop(key, None)
        for basket, (signature, task) in list(self.monitors.items()):
            request = wanted.get(basket)
            desired = digest([request.spec.model_dump(mode='json'), request.model_policy is not None]) if request else None
            if desired != signature:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.monitors.pop(basket, None)
        for basket, request in wanted.items():
            current = self.monitors.get(basket)
            if current is None or current[1].done():
                signature = digest([request.spec.model_dump(mode='json'), request.model_policy is not None])
                self.monitors[basket] = (signature, asyncio.create_task(self.watch(basket, request), name='local-entry-native-inputs'))

    async def watch(self, basket, request):
        spec = request.spec
        spot_required = request.model_policy is not None or spec.entry_policy.underlying_trigger is not None or spec.entry_policy.closed_bar_trigger is not None
        failures = 0
        while not self.stopping:
            source = None
            try:
                market = self.service.proposals.market
                source = plan_market_changes(market, spec, self.service.market_pubsub,
                    owner_id='local_entry_'+uuid4().hex, purpose='ENTRY', underlying=spot_required)
                quotes, spot = {}, None
                async for kind, value in source:
                    if kind == 'OPTION':
                        moment = utc_datetime(value.quote_at)
                        if moment >= quotes.get(value.canonical_id, moment):
                            quotes[value.canonical_id] = moment
                    else:
                        moment = utc_datetime(value.as_of)
                        if spot is None or moment >= spot:
                            spot = moment
                    times = list(quotes.values())+([spot] if spot_required and spot is not None else [])
                    coherent = (set(quotes) == {leg.contract.contract_id for leg in spec.legs}
                        and (not spot_required or spot is not None)
                        and all(0 <= (self.clock()-at).total_seconds()*1000 <= spec.entry_policy.max_quote_age_ms for at in times)
                        and (max(quotes.values())-min(quotes.values())).total_seconds()*1000 <= spec.entry_policy.max_leg_skew_ms)
                    if coherent:
                        self.signals.notify('options.trading', basket)
                    failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if failures == 0:
                    await record_runtime_error(self.service.repository, exc, 'entry_subscription', basket_id=basket)
                LOGGER.warning('Local entry input subscription awaits recovery: %s', getattr(exc, 'code', type(exc).__name__))
                if not subscription_transport_failed(exc):
                    return
            finally:
                if source is not None:
                    await source.aclose()
            await asyncio.sleep(min(30, .5*2**min(failures, 6)))
            failures += 1

    async def process(self, keys):
        try:
            await self.service.run_once(include_exchange=False, keys=keys)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.observed is not None:
                self.observed('trading', 'ERROR', getattr(exc, 'code', 'LOCAL_WORKER_UNAVAILABLE'))
            raise
        finally:
            await self.sync()
        if self.observed is not None:
            self.observed('trading', 'CYCLE_COMPLETED')

    async def run(self):
        try:
            await run_change_worker(self.signals, self.process, topics={'options.trading', 'orders.options.state',
                'orders.options.facts', 'orders.options.context', 'risk.options.progress', 'risk.options.budget',
                'runner.options.context', 'runner.options.financial'},
                registry_services={'orders', 'risk', 'account', 'market-data', 'broker-runner'}, logger=LOGGER)
        finally:
            await self.close()

    async def close(self):
        self.stopping = True
        for _, timer in self.timers.values():
            timer.cancel()
        self.timers.clear()
        tasks = [task for _, task in self.monitors.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.monitors.clear()
