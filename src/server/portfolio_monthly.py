"""Monthly accounting over the retained ordinary and option execution records."""

import asyncio
import hashlib
import json
import logging
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from ati_shared_sdk.common.accounting.execution_sessions import ClosingPrice, ExecutionSession, ledger_session_series
from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from ati_shared_sdk.common.accounting.session_pnl import SessionPnl, SessionSeries, daily_portfolio_pnl
from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.market_data.equity_calendar import NEW_YORK, cash_sessions
from ati_shared_sdk.database import BaseRepository
from ati_shared_sdk.shared.service_config import ServiceConfigResolver


LOGGER = logging.getLogger(__name__)
PREFIX = 'portfolio.monthly.v1.'
SOURCE_TOPICS = {'orders.portfolio.month', 'options.portfolio.month'}
SOURCE_TIMEOUT_SECONDS = 25
Fingerprint = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=191)]
Cash = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=36, decimal_places=12)]


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class SessionWindow(Record):
    day: date
    opens_at: AwareDatetime
    closes_at: AwareDatetime


class OrdinaryScope(Record):
    account: Fingerprint
    adapter: Reference
    deployment_id: Annotated[int, Field(strict=True, gt=0)]
    version_id: Annotated[int, Field(strict=True, gt=0)]
    starts: date
    ends: date
    calendar: Literal['XNYS', 'RETAINED_VENUE_SESSIONS'] = 'XNYS'
    calendar_reference: Reference | None = None
    venue_sessions: tuple[SessionWindow, ...] = Field(default=(), max_length=31)

    @property
    def owner(self):
        return f'spec-deployment:{self.deployment_id}'

    def sessions(self):
        if self.calendar == 'XNYS':
            return [ExecutionSession(day, *bounds) for day, bounds in cash_sessions(self.starts.year).items()
                    if self.starts <= day <= self.ends]
        return [ExecutionSession(item.day, item.opens_at, item.closes_at) for item in self.venue_sessions]


class OptionScope(Record):
    account: Fingerprint
    strategy_version: Reference
    starts: date
    ends: date


class PortfolioScope(Record):
    environment: Literal['PAPER', 'LIVE']
    ordinary: tuple[OrdinaryScope, ...] = Field(min_length=1, max_length=32)
    options: tuple[OptionScope, ...] = Field(min_length=1, max_length=32)

    def verify_month(self, month):
        for scope in (*self.ordinary, *self.options):
            if scope.starts.replace(day=1) != month or scope.ends.replace(day=1) != month or scope.starts > scope.ends:
                raise ValueError('Strategy active dates must be inside the report month')
        ordinary_keys = {(item.account, item.owner, item.version_id) for item in self.ordinary}
        if len(ordinary_keys) != len(self.ordinary):
            raise ValueError('Ordinary strategy account and version must be unique')
        if len({(item.account, item.strategy_version) for item in self.options}) != len(self.options):
            raise ValueError('Option strategy account and version must be unique')
        for item in self.ordinary:
            retained = item.calendar == 'RETAINED_VENUE_SESSIONS'
            if retained != bool(item.calendar_reference) or not retained and item.venue_sessions:
                raise ValueError('Retained venue sessions require a calendar reference')
            sessions = item.sessions()
            if any(not item.starts <= row.day <= item.ends
                   or row.closes_at.astimezone(NEW_YORK).date() != row.day
                   or row.opens_at < row.closes_at - timedelta(days=1) for row in sessions) or (
                any(a.day >= b.day or a.closes_at >= b.opens_at for a, b in zip(sessions, sessions[1:]))
            ):
                raise ValueError('Sessions must be unique, ordered and inside the active dates')
        if not any(row.sessions() for row in self.ordinary) and not any(option_dates(row) for row in self.options):
            raise ValueError('The portfolio must have at least one planned session')


class ClosingMark(Record):
    price: Annotated[Cash, Field(gt=0)]
    as_of: AwareDatetime
    reference: Reference


class OrdinarySessionEvidence(Record):
    account: Fingerprint
    deployment_id: Annotated[int, Field(strict=True, gt=0)]
    version_id: Annotated[int, Field(strict=True, gt=0)]
    day: date
    callback_coverage_reference: Reference | None = None
    closing_prices: dict[Reference, ClosingMark] = Field(default_factory=dict, max_length=64)


class Expense(Record):
    amount: Annotated[Cash, Field(ge=0)]
    reference: Reference


class MonthlyEvidence(Record):
    ordinary: tuple[OrdinarySessionEvidence, ...] = Field(default=(), max_length=992)
    operating_costs: dict[date, Expense] = Field(default_factory=dict, max_length=31)

    def verify_scope(self, scope):
        sessions = {(item.account, item.deployment_id, item.version_id, window.day): window
                    for item in scope.ordinary for window in item.sessions()}
        used = set()
        for item in self.ordinary:
            key = (item.account, item.deployment_id, item.version_id, item.day)
            if key in used or key not in sessions:
                raise ValueError('Ordinary evidence must refer to one frozen strategy session')
            used.add(key)
            if any(mark.as_of != sessions[key].closes_at for mark in item.closing_prices.values()):
                raise ValueError('Closing marks must use the exact instrument and frozen session close time')
        if self.operating_costs.keys() - ({key[-1] for key in sessions} |
                                          {day for item in scope.options for day in option_dates(item)}):
            raise ValueError('Operating expenses must be allocated to planned days')


def option_dates(scope):
    return tuple(day for day in cash_sessions(scope.starts.year) if scope.starts <= day <= scope.ends)


def month_due(month):
    following = (month + timedelta(days=32)).replace(day=1)
    session = next(day for day in cash_sessions(following.year) if day >= following)
    return datetime.combine(session, time(8), NEW_YORK)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str, allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def native_ledger(payload, scope, environment):
    if not isinstance(payload, dict) or payload.get('accountScope') != {
        'fingerprint': scope.account, 'adapterId': scope.adapter, 'environment': environment,
    }:
        return None
    ledger = PerformanceLedger.from_read_model(payload)
    for event in ledger.events:
        if (event['adapter'] != scope.adapter or hashlib.sha256(event['account'].encode()).hexdigest() != scope.account
                or (event['owner'], event['versionId']) == (scope.owner, scope.version_id)
                and event['secType'] in {'OPT', 'FOP', 'BAG', 'OPTION'}):
            return None
    return ledger


def option_observations(reports, scope, environment, days):
    dates = set(days)
    for report in reports:
        pnl = report.get('session_pnl', {})
        if (report.get('environment') != environment or pnl.get('environment') != environment
                or pnl.get('schema') != 'ati.options-session-pnl/v1'):
            continue
        for source in pnl['sources']:
            if (source['environment'], source['account_fingerprint'], source['strategy_version']) != (
                environment, scope.account, scope.strategy_version,
            ):
                continue
            results = {}
            planned = set(map(date.fromisoformat, source['planned_days']))
            for row in source['observations']:
                day = date.fromisoformat(row['day'])
                if day not in dates or day not in planned:
                    continue
                if day in results:
                    raise ValueError('Duplicate option session observation')
                results[day] = SessionPnl(Decimal(row['known_net_cash']),
                                          None if row['net_cash'] is None else Decimal(row['net_cash']))
            return results
    return {}


def monthly_report(month, scope, evidence, orders, options, previous=None):
    sources, unavailable = [], []
    for item in scope.ordinary:
        identity = 'ordinary:' + fingerprint([item.account, item.adapter, item.owner, item.version_id])
        sessions = item.sessions()
        ledger = native_ledger(orders, item, scope.environment)
        if ledger is None:
            sources.append(SessionSeries(identity, [session.day for session in sessions], {}))
            if sessions:
                unavailable.append(identity)
            continue
        observed = [row for row in evidence.ordinary if (row.account, row.deployment_id, row.version_id)
                    == (item.account, item.deployment_id, item.version_id)]
        # Replaying the prior close establishes the opening mark for this month.
        # The earlier session is trimmed from the statement after attribution.
        if previous and sessions:
            prior_scope, prior_evidence = previous
            for old in prior_scope.ordinary:
                if (old.account, old.adapter, old.owner, old.version_id) != (
                    item.account, item.adapter, item.owner, item.version_id,
                ) or not (prior_sessions := old.sessions()) or prior_sessions[-1].closes_at >= sessions[0].opens_at:
                    continue
                prior_close = prior_sessions[-1]
                sessions = [prior_close, *sessions]
                observed.extend(row for row in prior_evidence.ordinary if (
                    row.account, row.deployment_id, row.version_id, row.day,
                ) == (old.account, old.deployment_id, old.version_id, prior_close.day))
        series = ledger_session_series(
            ledger, source_id=identity, owner=item.owner, version_id=item.version_id, sessions=sessions,
            complete_days={row.day for row in observed if row.callback_coverage_reference},
            closing_prices={row.day: {key: ClosingPrice(mark.price, mark.as_of)
                                     for key, mark in row.closing_prices.items()} for row in observed},
        )
        sources.append(SessionSeries(identity, tuple(day for day in series.planned_days if day >= month),
                                     {day: result for day, result in series.results.items() if day >= month}))
    for item in scope.options:
        identity = 'options:' + fingerprint([item.account, item.strategy_version])
        dates = option_dates(item)
        results = option_observations(options or [], item, scope.environment, dates)
        if options is None and dates:
            unavailable.append(identity)
        sources.append(SessionSeries(identity, dates, results))

    result = daily_portfolio_pnl(sources, {day: item.amount for day, item in evidence.operating_costs.items()})
    prior_evidence = fingerprint(previous[1].model_dump(mode='json')) if previous else None
    return {'schema': 'ati.portfolio-monthly-pnl/v1', 'month': month.isoformat(), 'environment': scope.environment,
            'currency': 'USD', 'planned_days': len(result.days), 'scope_fingerprint': fingerprint(scope.model_dump(mode='json')),
            'evidence_fingerprint': fingerprint(evidence.model_dump(mode='json')), 'prior_evidence_fingerprint': prior_evidence,
            'unavailable_sources': unavailable,
            'target_average_trading_net': '200',
            'meets_target': None if result.average_net is None else result.average_net >= Decimal(200),
            **asdict(result)}


class MonthlyPortfolio(BaseRepository):
    def __init__(self, session_factory, app, *, signals=None):
        super().__init__(session_factory)
        self.app = app
        self.changed = asyncio.Event()
        self.signals = signals
        self.pending_months = set()
        self.rescan_all = True
        self.options_resolver = None

    def prefix(self):
        owner = self.app.state.settings.admin_username
        return f'{PREFIX}{fingerprint(owner)}.'

    def key(self, month, environment, field):
        return f'{self.prefix()}{environment}.{month.isoformat()}.{field}'

    async def read(self, key):
        row = await self.fetch_one('SELECT config_value FROM config WHERE config_key=?', (key,))
        return json.loads(row['config_value']) if row else None

    async def seal(self, month, scope):
        key = self.key(month, scope.environment, 'scope')
        value = scope.model_dump(mode='json')
        result = await self.execute('INSERT IGNORE INTO config (config_key,config_value) VALUES (?,?)',
                                    (key, canonical(value)))
        matches = await self.read(key) == value
        if result.rowcount:
            self.request_scan(month)
            await self.notify_month(month)
        return matches

    async def save_evidence(self, month, environment, evidence):
        value = evidence.model_dump(mode='json')
        payload = canonical(value)
        async with self.session_factory() as session:
            await session.execute('INSERT IGNORE INTO config (config_key,config_value) VALUES (?,?)',
                                  (self.key(month, environment, f'evidence.{fingerprint(value)}'), payload))
            await session.execute('''INSERT INTO config (config_key,config_value) VALUES (?,?)
                ON DUPLICATE KEY UPDATE config_value=VALUES(config_value)''',
                (self.key(month, environment, 'evidence'), payload))
            await session.commit()
        self.request_scan(month)

    async def previous(self, month, environment):
        prior = (month - timedelta(days=1)).replace(day=1)
        scope = await self.read(self.key(prior, environment, 'scope'))
        if scope is None:
            return None
        evidence = await self.read(self.key(prior, environment, 'evidence')) or {}
        return PortfolioScope.model_validate(scope), MonthlyEvidence.model_validate(evidence)

    async def publish(self, month, environment, value, as_of):
        key = self.key(month, environment, 'report')
        async with self.session_factory() as session:
            await session.execute('''INSERT INTO config (config_key,config_value) VALUES (?,?)
                ON DUPLICATE KEY UPDATE config_key=VALUES(config_key)''', (key, '{}'))
            result = await session.execute('SELECT config_value FROM config WHERE config_key=? FOR UPDATE', (key,))
            current = json.loads(result.mappings().first()['config_value'])
            identity = fingerprint(value)
            if current and (current['as_of'] >= as_of or current['fingerprint'] == identity
                            or set(value['unavailable_sources']) - set(current['unavailable_sources'])):
                return
            revision = current.get('revision', 0) + 1
            report = canonical({**value, 'as_of': as_of, 'fingerprint': identity, 'revision': revision})
            await session.execute('INSERT INTO config (config_key,config_value) VALUES (?,?)',
                                  (self.key(month, environment, f'revision.{revision}'), report))
            await session.execute('UPDATE config SET config_value=? WHERE config_key=?', (report, key))
            await session.commit()
        await self.notify_month(month)

    async def notify_month(self, month):
        hub = getattr(self.app.state, 'websocket_hub', None)
        if hub is None:
            return
        try:
            await hub.broadcast_to_user('strategy_spec.reports',
                {'reportType': 'portfolio-monthly', 'month': month.isoformat()},
                username=self.app.state.settings.admin_username, require_authenticated=True)
        except Exception as error:
            LOGGER.warning('Portfolio month %s notification unavailable (%s)', month, type(error).__name__)

    async def read_options(self, month, owner):
        if self.options_resolver is None:
            self.options_resolver = ServiceConfigResolver('options', discovery=self.app.state.service_discovery)
        base = (await self.options_resolver.resolve()).base_url
        if not base:
            return None
        token = create_access_token(owner, secret=self.app.state.settings.jwt_secret, expire_minutes=1, roles=('admin',))
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.get(f'{base.rstrip("/")}/options-api/v1/workbench/review/monthly',
                                        params={'month': month.isoformat()}, headers={'Authorization': f'Bearer {token}'})
            response.raise_for_status()
            return response.json()['items']

    async def process(self, *, from_month=None):
        as_of = datetime.now(UTC)
        owner = self.app.state.settings.admin_username
        rows = await self.fetch_all('SELECT config_key,config_value FROM config WHERE config_key LIKE ?',
                                    (f'{self.prefix()}%.scope',))
        for row in rows:
            month = date.fromisoformat(row['config_key'].split('.')[-2])
            if (from_month is not None and month < from_month
                    or month >= as_of.astimezone(NEW_YORK).date().replace(day=1) or as_of < month_due(month)):
                continue
            try:
                scope = PortfolioScope.model_validate_json(row['config_value'])
                evidence = MonthlyEvidence.model_validate(await self.read(self.key(month, scope.environment, 'evidence')) or {})
                previous = await self.previous(month, scope.environment)
                cutoff = max((session.closes_at for item in scope.ordinary for session in item.sessions()),
                             default=month_due(month))
                orders_client = getattr(self.app.state, 'orders_client', None)
                orders_read = orders_client.get_scoped_performance_ledger(as_of=cutoff.isoformat()) if orders_client else no_data()
                orders, options = await asyncio.gather(
                    asyncio.wait_for(orders_read, timeout=SOURCE_TIMEOUT_SECONDS),
                    asyncio.wait_for(self.read_options(month, owner), timeout=SOURCE_TIMEOUT_SECONDS),
                    return_exceptions=True,
                )
                value = await asyncio.to_thread(monthly_report, month, scope, evidence,
                    None if isinstance(orders, Exception) else orders, None if isinstance(options, Exception) else options,
                    previous)
                await self.publish(month, scope.environment, value, as_of.isoformat())
            except Exception as error:
                LOGGER.warning('Portfolio month %s awaits evidence (%s)', month, type(error).__name__)

    def request_scan(self, month=None):
        if month is None:
            self.rescan_all = True
        else:
            self.pending_months.add(month)
        self.changed.set()

    async def source_changed(self, subjects):
        if subjects is None:
            self.request_scan()
            return
        current = datetime.now(NEW_YORK).date().replace(day=1)
        for subject in subjects:
            try:
                month = date.fromisoformat(subject)
            except ValueError:
                continue
            if month.day == 1 and month < current:
                self.request_scan(month)

    async def run(self):
        if self.signals is None:
            await self.run_calendar()
            return
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run_change_worker(self.signals, self.source_changed, topics=SOURCE_TOPICS, logger=LOGGER))
            await self.run_calendar()

    async def run_calendar(self):
        while True:
            self.changed.clear()
            from_month = None if self.rescan_all else min(self.pending_months, default=None)
            self.pending_months.clear()
            self.rescan_all = False
            started = datetime.now(NEW_YORK)
            deadline = datetime.combine(started.date(), time(8), NEW_YORK)
            if started >= deadline:
                deadline += timedelta(days=1)
            try:
                # Later months may need the revised opening valuation.
                await self.process(from_month=from_month)
            except Exception as error:
                LOGGER.warning('Portfolio review pass failed (%s)', type(error).__name__)
            try:
                # If this pass crossed the cutoff, immediately pick up the newly due month.
                remaining = (deadline.astimezone(UTC) - datetime.now(UTC)).total_seconds()
                await asyncio.wait_for(self.changed.wait(), timeout=max(0, remaining))
            except TimeoutError:
                self.rescan_all = True


async def no_data():
    return None
