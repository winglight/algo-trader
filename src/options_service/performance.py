"""Local actual execution projections, independent of Cloud/research consent."""
import asyncio
import base64
import csv
import io
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import Identifier, account_key
from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value as D, digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.round_cashflows import project_round_cashflows
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
from .retained_preparation import retained_reporting_preparation
from .queries import ListOptions
from .repository import checked, row, wire
from .runtime_diagnostics import record_runtime_error


class PerformanceQuery(ListOptions):
    trade_date: date | None = None
    include_position_legs: bool = False
    open_positions_only: bool = False
    executed_only: bool = False
    environment: Literal['PAPER', 'LIVE'] | None = None
    view: Literal['templates', 'rounds', 'days', 'structures', 'baskets'] = 'templates'
    strategy_template_id: Identifier | None = None
    template_id: Identifier | None = None
    template_version: int | None = Field(default=None, ge=1)
    sort: Literal['closed_rounds','winning_rounds','win_rate','net_pnl','fees_cash','average_net','profit_factor','max_round_loss','average_holding_minutes','overnight_rounds','manual_rounds'] | None = None
    direction: Literal['asc','desc'] = 'asc'



def require_projection_lease(saved, token, now):
    # DATETIME(6) is retained in UTC without tzinfo; repository.now is UTC-aware.
    until = saved['lease_until']
    if until is not None and until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    require(saved['lease_token'] == token and until is not None and until > now,
        'PERFORMANCE_LEASE_EXPIRED', 'Projection lease expired.')


class LocalPerformance:
    def __init__(self, service):
        self.service, self.repository = service, service.repository
        self.signals, self.lease_timers, self.lease_deadlines = None, {}, {}

    async def run(self, signals, *, observed=None):
        self.signals = signals
        async def project(keys):
            await self.run_once(keys=keys)
            if observed is not None:
                observed('performance', 'CYCLE_COMPLETED')
        try:
            await run_change_worker(signals, project, topics={'options.performance', 'orders.options.facts'},
                registry_services={'orders', 'options'}, logger=logging.getLogger(__name__))
        finally:
            for timer in self.lease_timers.values():
                timer.cancel()
            self.lease_timers.clear()
            self.lease_deadlines.clear()
            self.signals = None

    def lease_deadline(self, identity, basket, until):
        if self.signals is None:
            return
        if self.lease_deadlines.get(identity) == until:
            return
        self.lease_deadlines[identity] = until
        existing = self.lease_timers.pop(identity, None)
        if existing is not None:
            existing.cancel()
        def expired():
            self.lease_timers.pop(identity, None)
            self.signals.notify('options.performance', basket)
        self.lease_timers[identity] = asyncio.get_running_loop().call_later(
            max(0, (until.replace(tzinfo=timezone.utc)+timedelta(milliseconds=10)-datetime.now(timezone.utc)).total_seconds()), expired)

    async def run_once(self, *, keys=None):
        # One finite replay per actual source change, including all pages.
        # A failed old projection cannot starve later rounds. No periodic
        # report/native reads, nor backoff that hides a later financial fact.
        async with self.repository.sessions() as session:
            as_of = await self.repository.now(session)
        after = ''
        while True:
            async with self.repository.sessions() as session:
                candidates = (await session.execute("""SELECT r.round_id,r.basket_id,b.subject,
                    JSON_EXTRACT(r.payload,'$.entry_request.context') AS context
                    FROM option_local_round r JOIN option_local_basket b ON b.basket_id=r.basket_id
                    WHERE JSON_TYPE(JSON_EXTRACT(r.payload,'$.preparation'))='OBJECT'
                      AND r.round_id>:after AND r.created_at<=:as_of ORDER BY r.round_id LIMIT 100""",
                    dict(after=after, as_of=as_of.replace(tzinfo=None)))).mappings().all()
            for candidate in candidates:
                try:
                    target = ExecutionTarget.model_validate(strict_json_loads(candidate['context']))
                    if keys is None or candidate['basket_id'] in keys or account_key(target) in keys:
                        await self.project(candidate)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await record_runtime_error(self.repository, exc, 'performance_projection', round_id=candidate['round_id'])
                    logging.getLogger(__name__).exception('Performance round awaits another committed source change: %s', candidate['round_id'])
            if len(candidates) < 100:
                return
            after = candidates[-1]['round_id']

    async def project(self, candidate):
        token = str(uuid4())
        identity = candidate['round_id']
        async with self.repository.sessions() as session:
            await session.execute("""INSERT INTO option_local_performance (round_id,basket_id)
                SELECT round_id,basket_id FROM option_local_round WHERE round_id=:id
                ON DUPLICATE KEY UPDATE round_id=VALUES(round_id)""", dict(id=identity))
            claim = await session.execute("""UPDATE option_local_performance SET lease_token=:token,
                lease_until=DATE_ADD(UTC_TIMESTAMP(6),INTERVAL 60 SECOND)
                WHERE round_id=:id AND (lease_until IS NULL OR lease_until<=UTC_TIMESTAMP(6))""", dict(id=identity, token=token))
            if claim.rowcount != 1:
                retained = await row(session, 'SELECT lease_until FROM option_local_performance WHERE round_id=:id', dict(id=identity))
                if retained is not None and retained['lease_until'] is not None:
                    self.lease_deadline(identity, candidate['basket_id'], retained['lease_until'])
                return
        timer = self.lease_timers.pop(identity, None)
        if timer is not None:
            timer.cancel()
        self.lease_deadlines.pop(identity, None)
        error = None
        try:
            async with asyncio.timeout(25):
                await self.refresh(identity, candidate['subject'], token=token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = getattr(exc, 'code', 'PERFORMANCE_SOURCE_UNAVAILABLE')
            await record_runtime_error(self.repository, exc, 'performance_source', round_id=identity)
            logging.getLogger(__name__).warning(
                'Performance source read failed: code=%s type=%s', error, type(exc).__name__, exc_info=True)
        finally:
            async with self.repository.sessions() as session:
                await session.execute("""UPDATE option_local_performance SET lease_token=NULL,lease_until=NULL,
                    last_error=:error,next_attempt_at=UTC_TIMESTAMP(6)
                    WHERE round_id=:id AND lease_token=:token""", dict(id=identity, token=token, error=error))

    async def refresh(self, identity, subject, *, token=None):
        current = await self.repository.round(identity, subject)
        entry = OptionEntryRequest.model_validate(current['entry_request'])
        retained_session, reservation = retained_reporting_preparation(entry,current['preparation'])
        query = ProtectionOrdersQuery(context=entry.context,
            protection_session_id=retained_session.protection_session_id,
            basket_id=current['basket_id'], round_id=identity,
            plan_hash=content_hash('OptionExecutionSpec', entry.spec.model_dump(mode='json')))
        # Exact immutable scope also permits reading historical accounts. This
        # private authenticated read cannot trade or change the current account.
        evidence = await self.service.orders.research_snapshot(query)
        require(evidence.protection.query == query, 'PERFORMANCE_SCOPE_CHANGED', 'Orders returned another round.')
        protection = evidence.protection
        actions = {item.order_group.order_group_id: item.order_group.action for item in protection.groups}
        cash = project_round_cashflows(evidence)
        actual = [fill for fill in evidence.fills if not fill.is_bust]
        from .trade_details import trade_details
        trade_legs = trade_details(entry.spec, evidence)
        opening = [fill.effective_at for fill in actual if actions[fill.order_group_id] == 'OPEN']
        flat = cash.quantities_agree and cash.delivery_flat and not any(cash.quantities.values()) and not any(lot.signed_remaining_contracts or lot.reserved_close_contracts for lot in protection.lots)
        terminal = all(item.order_group.status in {'FILLED', 'CANCELED', 'REJECTED', 'EXPIRED'} for item in protection.groups)
        realized = current['state'] == 'CLOSED' and bool(opening) and cash.closing_ny_date is not None and flat and terminal and protection.ownership.complete
        opened = min(opening, key=utc_datetime) if opening else None
        closed = cash.closing_at if realized else None
        closed_day = cash.closing_ny_date if realized else None
        timeline_valid = closed is not None and utc_datetime(closed) >= utc_datetime(opened)
        ny = ZoneInfo('America/New_York')
        async with self.repository.sessions() as session:
            plan = await row(session, 'SELECT plan_id FROM option_local_plan WHERE basket_id=:basket AND version=:version', dict(basket=current['basket_id'], version=entry.spec.plan_version))
            controls = (await session.execute("SELECT payload,payload_hash FROM option_local_control WHERE round_id=:id", dict(id=identity))).mappings().all()
        manual = sorted({value['kind'] for item in controls if (value := checked(item['payload'], item['payload_hash']))['phase'] == 'SUCCEEDED'})
        with localcontext() as ctx:
            ctx.prec = 160
            value = dict(round_id=identity, basket_id=current['basket_id'], round_no=current['round_no'],
                execution_target=entry.context.model_dump(mode='json'), underlying=entry.spec.legs[0].contract.underlying,
                plan_id=plan['plan_id'] if plan else None, plan_version=entry.spec.plan_version, plan_hash=query.plan_hash,
                template_pins=[pin.model_dump(mode='json') for pin in entry.spec.template_pins],
                state=current['state'], round_version=current['resource_version'], trade_date=current['grant']['trade_date'],
                realized=realized, opened_at=opened, closed_at=closed,
                closed_ny_date=closed_day,
                holding_minutes=decimal_string((Decimal(str((utc_datetime(closed)-utc_datetime(opened)).total_seconds())) / 60).quantize(Decimal('0.000000000001'))) if timeline_valid else None,
                overnight=closed_day > utc_datetime(opened).astimezone(ny).date().isoformat() if closed_day and opened else None,
                entry_cashflow=decimal_string(cash.entry_cashflow), exit_cashflow=decimal_string(cash.exit_cashflow),
                option_exit_cashflow=decimal_string(cash.option_exit_cashflow), lifecycle_cashflow=decimal_string(cash.lifecycle_cashflow),
                delivery_exit_cashflow=decimal_string(cash.delivery_exit_cashflow),
                gross_pnl=decimal_string(cash.entry_cashflow+cash.exit_cashflow) if realized else None,
                fees_cash=decimal_string(cash.fees_cash) if cash.fees_cash is not None else None,
                fees_status='UNKNOWN' if cash.fees_cash is None else 'FINAL' if cash.fees_final else 'PROVISIONAL',
                net_pnl=decimal_string(cash.net_cashflow) if realized and cash.net_cashflow is not None else None,
                entry_risk_bound_cash=reservation.held_risk_cash, manual_interventions=manual,
                trade_legs=trade_legs,
                outcome='NO_TRADE' if current['state']=='CLOSED' and not actual and protection.ownership.complete else 'CLOSED' if realized else current['state'],
                fee_basis='ALPACA_PAPER_ZERO_FEES' if entry.context.broker=='ALPACA' and entry.context.environment=='PAPER' else 'BROKER_FEES',
                fill_count=cash.fill_count, total_traded_contracts=cash.total_traded_contracts,
                stock_fill_count=cash.stock_fill_count, closed_stock_shares=cash.closed_stock_shares,
                lifecycle_event_count=len(evidence.lifecycle_effects), delivery_flat=cash.delivery_flat,
                missing_fee_fill_ids=list(cash.missing_fee_fill_ids), quantities=cash.quantities,
                reconciliation_complete=protection.ownership.complete, quality_reasons=sorted(set(protection.ownership.quality_reasons
                    + (['EXECUTION_TIME_ORDER_UNKNOWN'] if closed and not timeline_valid else [])
                    + (['LIFECYCLE_DATE_ONLY'] if realized and closed is None else [])
                    + (['PERFORMANCE_QUANTITY_MISMATCH'] if not cash.quantities_agree else [])
                    + (['DELIVERY_EXIT_RECONCILIATION_REQUIRED'] if not cash.delivery_flat else []))),
                financial_sequence=protection.financial_sequence, raw_sequence=protection.raw_sequence)
        async with self.repository.sessions() as session:
            latest = await row(session, 'SELECT resource_version FROM option_local_round WHERE round_id=:id FOR UPDATE', dict(id=identity))
            require(latest['resource_version'] == current['resource_version'], 'PERFORMANCE_ROUND_CHANGED', 'Round changed during the read.')
            await session.execute("""INSERT INTO option_local_performance (round_id,basket_id)
                VALUES (:id,:basket) ON DUPLICATE KEY UPDATE round_id=round_id""", dict(id=identity, basket=current['basket_id']))
            saved = await row(session, 'SELECT * FROM option_local_performance WHERE round_id=:id FOR UPDATE', dict(id=identity))
            if token is not None:
                require_projection_lease(saved, token, await self.repository.now(session))
            if saved['payload_hash'] != digest(value):
                await session.execute("""UPDATE option_local_performance SET payload=:payload,payload_hash=:hash,
                    revision=revision+1 WHERE round_id=:id""", dict(id=identity, payload=wire(value), hash=digest(value)))
                await self.repository.events.append(session, subject=subject, aggregate_type='Performance',
                    aggregate_id=identity, aggregate_version=saved['revision']+1, target=entry.context.model_dump(mode='json'),
                    event_type='performance.updated', command_id=None,
                    payload=dict(round_id=identity, basket_id=current['basket_id'], revision=saved['revision']+1))
            await session.execute("""UPDATE option_local_performance SET observed_at=UTC_TIMESTAMP(6),source_as_of=:source,
                last_error=NULL WHERE round_id=:id""", dict(id=identity, source=utc_datetime(protection.ownership.as_of).replace(tzinfo=None)))
        return value


def metrics(items):
    closed = [item for item in items if item['realized']]
    known = [item for item in closed if item['net_pnl'] is not None and item['fees_status'] == 'FINAL']
    with localcontext() as ctx:
        ctx.prec = 160
        def total(name):
            return decimal_string(sum((D(item[name]) for item in closed), Decimal(0))) if closed and all(item[name] is not None for item in closed) else None
        gains = sum((max(Decimal(0), D(item['net_pnl'])) for item in known), Decimal(0))
        losses = sum((max(Decimal(0), -D(item['net_pnl'])) for item in known), Decimal(0))
        net = total('net_pnl')
        return dict(closed_rounds=len(closed), known_net_rounds=len(known), winning_rounds=sum(D(item['net_pnl']) > 0 for item in known) if known else None,
            win_rate=decimal_string((Decimal(sum(D(item['net_pnl']) > 0 for item in known))*100/len(known)).quantize(Decimal('0.000000000001'))) if known else None,
            net_pnl=net, gross_pnl=total('gross_pnl'), fees_cash=total('fees_cash'),
            provisional_rounds=sum(item['fees_status'] != 'FINAL' for item in closed),
            average_net=decimal_string((D(net)/len(closed)).quantize(Decimal('0.000000000001'))) if closed and net is not None else None,
            profit_factor=decimal_string((gains/losses).quantize(Decimal('0.000000000001'))) if losses else None,
            max_round_loss=decimal_string(max((max(Decimal(0), -D(item['net_pnl'])) for item in known), default=Decimal(0))) if len(known)==len(closed) and closed else None,
            average_holding_minutes=decimal_string((sum((D(item['holding_minutes']) for item in closed), Decimal(0))/len(closed)).quantize(Decimal('0.000000000001'))) if closed and all(item['holding_minutes'] is not None for item in closed) else None,
            overnight_rounds=sum(item['overnight'] is True for item in closed), manual_rounds=sum(bool(item['manual_interventions']) for item in closed),
            max_drawdown=None, drawdown_reason='EQUITY_SERIES_REQUIRED')


def ordered_performance(items, query):
    """Sort the complete retained projection before cursor slicing; unknowns last."""
    if query.sort is None:
        return items
    # Existing source order supplies a deterministic tie break. None must remain
    # last in either direction, never become a zero-value financial result.
    known = [item for item in items if item.get(query.sort) is not None]
    unknown = [item for item in items if item.get(query.sort) is None]
    return sorted(known, key=lambda item: D(item[query.sort]), reverse=query.direction == 'desc') + unknown


def covered_metrics(items, pending_closed=0):
    result = metrics(items)
    result.update(summary_complete=not pending_closed, pending_closed_rounds=pending_closed,
        coverage='PARTIAL' if pending_closed else 'COMPLETE')
    if pending_closed:
        # A known subset is not the complete filtered realized result. Retain
        # sample counts, but never publish its cash or rates as full coverage.
        result.update(**{key:None for key in ('net_pnl','gross_pnl','fees_cash','average_net',
            'winning_rounds','win_rate','profit_factor','max_round_loss')})
    return result


def performance_round_projection():
    """Decode shared round fields once before joins and filters."""
    fields = {'environment':'entry_request.context.environment', 'broker':'entry_request.context.broker',
        'account_id':'entry_request.context.account_id', 'underlying':'entry_request.spec.legs[0].contract.underlying'}
    columns = [f"{name} VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin PATH '$.{path}'"
        for name, path in fields.items()]
    columns += ["embedded_round_id JSON PATH '$.round_id'", "embedded_basket_id JSON PATH '$.basket_id'",
        "entry_request JSON PATH '$.entry_request'", "plan_version BIGINT PATH '$.entry_request.spec.plan_version'"]
    return " JOIN JSON_TABLE(r.payload,'$' COLUMNS ("+','.join(columns)+")) j "


async def performance_page(repository, subject, query, *, export=False):
    require(query.from_date is None or query.to_date is None or query.from_date <= query.to_date, 'QUERY_DATE_RANGE_INVALID', 'Invalid date range.')
    require(query.template_version is None or query.template_id is not None, 'QUERY_TEMPLATE_REQUIRED', 'Template version requires a template ID.')
    from .performance_groups import STRUCTURE_CODES
    require(query.strategy_template_id is None or query.strategy_template_id in STRUCTURE_CODES | {'UNKNOWN'},
        'QUERY_STRATEGY_TEMPLATE_INVALID', 'Unknown strategy structure filter.')
    grouped = query.view in {'structures', 'baskets'}
    identities = grouped or query.strategy_template_id is not None
    executed_only = query.executed_only or grouped
    filters = query.model_dump(mode='json', exclude={'cursor', 'limit'})
    filters['executed_only'] = executed_only
    scope = digest([subject, filters])
    conditions, params = ['b.subject=:subject'], dict(subject=subject)
    if query.environment is not None:
        conditions.append("j.environment=:environment")
        params['environment'] = query.environment
    for name in ('account_id', 'broker'):
        if getattr(query, name) is not None:
            conditions.append(f"j.{name}=:{name}")
            params[name] = getattr(query, name)
    for name, column in (('basket_id','r.basket_id'),('status','r.state'),('plan_id','l.plan_id'),('plan_version','l.version')):
        if getattr(query, name) is not None:
            conditions.append(column+'=:'+name)
            params[name] = getattr(query, name)
    if query.trade_date is not None:
        conditions.append('r.trade_date=:trade_date')
        params['trade_date'] = str(query.trade_date)
    if query.template_id:
        pin = dict(template_id=query.template_id)
        if query.template_version is not None:
            pin['version'] = query.template_version
        clause="JSON_CONTAINS(r.payload,:pin,'$.entry_request.spec.template_pins')=1"
        if query.template_id == 'CUSTOM' and query.template_version is None:
            clause="("+clause+" OR JSON_LENGTH(r.payload,'$.entry_request.spec.template_pins')=0)"
        conditions.append(clause)
        params['pin'] = wire(pin)
    if query.underlying:
        conditions.append("j.underlying=:underlying")
        params['underlying'] = query.underlying
    for name, op in (('from_date','>='),('to_date','<=')):
        if getattr(query, name):
            # Missing/stale CLOSED projections cannot establish a close date.
            # Include them as unknown coverage for the selected account/template
            # rather than silently excluding a possible in-range close.
            pending_close="(r.state='CLOSED' AND (p.payload IS NULL OR JSON_EXTRACT(p.payload,'$.round_version') IS NULL OR JSON_EXTRACT(p.payload,'$.round_version')<>r.resource_version))"
            conditions.append("(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(p.payload,'$.closed_ny_date')),r.trade_date)"+op+':'+name+' OR '+pending_close+')')
            params[name] = str(getattr(query, name))
    # Scan only retained local summaries to compute full-filter totals. Never
    # fan out into one remote request per round from a page or export request.
    async with repository.sessions() as session:
        records = (await session.execute("""SELECT r.round_id,r.basket_id,r.resource_version,r.state,r.trade_date,
            JSON_OBJECT('round_id',JSON_EXTRACT(j.embedded_round_id,'$'),'basket_id',JSON_EXTRACT(j.embedded_basket_id,'$'),'entry_request',JSON_EXTRACT(j.entry_request,'$')) AS round_payload,
            r.payload_hash=SHA2(r.payload,256) AS round_valid,r.payload_hash AS round_hash,o.payload AS origin_payload,o.payload_hash AS origin_hash,JSON_TYPE(JSON_EXTRACT(r.payload,'$.preparation'))='OBJECT' AS prepared,p.payload,p.payload_hash,p.revision,
            p.observed_at,p.source_as_of,p.last_error FROM option_local_round r"""+performance_round_projection()+"""
            JOIN option_local_basket b ON b.basket_id=r.basket_id
            LEFT JOIN option_local_origin o ON o.basket_id=r.basket_id
            LEFT JOIN option_local_plan l ON l.basket_id=r.basket_id AND l.version=j.plan_version
            LEFT JOIN option_local_performance p ON p.round_id=r.round_id WHERE """+' AND '.join(conditions)+' ORDER BY r.created_at,r.round_id', params)).mappings().all()
        now = utc_string(await repository.now(session))
        available = None
        if grouped:
            # Dropdowns cover this owner's optional historical environment, not the current
            # filter/page. This is one local read, never a remote per-round fanout.
            available = (await session.execute("""SELECT r.round_id,r.basket_id,
                JSON_OBJECT('round_id',JSON_EXTRACT(j.embedded_round_id,'$'),'basket_id',JSON_EXTRACT(j.embedded_basket_id,'$'),'entry_request',JSON_EXTRACT(j.entry_request,'$')) AS round_payload,
                r.payload_hash=SHA2(r.payload,256) AS round_valid,r.payload_hash AS round_hash,
                o.payload AS origin_payload,o.payload_hash AS origin_hash
                FROM option_local_round r"""+performance_round_projection()+""" JOIN option_local_basket b ON b.basket_id=r.basket_id
                LEFT JOIN option_local_origin o ON o.basket_id=r.basket_id
                WHERE b.subject=:subject"""
                + (" AND j.environment=:environment" if query.environment is not None else "")
                + " ORDER BY r.created_at,r.round_id",
                dict(subject=subject, **({'environment':query.environment} if query.environment is not None else {})))).mappings().all()
    # JSON validation, identity checks and aggregation are CPU work. Keep them
    # outside both the SQL transaction and the HTTP event loop; contextvars
    # retain the request-scoped evidence deduplication, never cross-read state.
    return await asyncio.to_thread(_performance_result, records, available, now,
        subject, query, filters, scope, export, grouped, identities, executed_only)


def _performance_result(records, available, now, subject, query, filters, scope,
        export, grouped, identities, executed_only):
    from .performance_groups import report_identity, report_options, report_round
    options = report_options(available, subject, query.environment) if available is not None else {}
    items, pending, pending_closed, pending_groups, matched_records = [], 0, [], [], []
    def missing_closed(record, identity):
        if record['state']!='CLOSED':
            return
        frozen=report_round(record)
        require(frozen['round_id']==record['round_id'] and
            (query.environment is None or frozen['entry_request']['context']['environment']==query.environment),
            'PERFORMANCE_SCOPE_INVALID','Pending closed projection differs from the retained round scope.')
        pending_closed.append(frozen['entry_request']['spec']['template_pins'])
        if identity is not None:
            pending_groups.append(identity)
    versions = []
    for record in records:
        versions.append([record['round_id'], record['resource_version'], record['revision'], record['last_error'],
            record.get('round_hash'),record.get('origin_hash')])
        identity = report_identity(record, subject, query.environment) if identities else None
        if query.strategy_template_id is not None and identity['strategy_template_id'] != query.strategy_template_id:
            continue
        matched_records.append(record)
        if not record['payload']:
            pending += bool(record['prepared']) or record['state']=='CLOSED'
            missing_closed(record, identity)
            continue
        value = checked(record['payload'], record['payload_hash'])
        if identity is not None:
            frozen = report_round(record)
            require(frozen['round_id'] == value['round_id']
                    and frozen['entry_request']['context'] == value['execution_target']
                    and identity['basket_id'] == value['basket_id'],
                    'PERFORMANCE_SCOPE_INVALID', 'Projection differs from the retained round scope.')
            value.update(identity)
        if query.include_position_legs:
            # Labels come from this round's immutable plan, never the basket's
            # current draft/plan, which may now describe different contracts.
            frozen = report_round(record)
            require(frozen['round_id'] == record['round_id'] == value['round_id']
                    and frozen['entry_request']['context'] == value['execution_target'],
                    'PERFORMANCE_SCOPE_INVALID', 'Projection differs from the retained round scope.')
            value['position_legs'] = [dict(leg_id=leg['leg_id'], ratio=leg['ratio'], contract=leg['contract'])
                for leg in frozen['entry_request']['spec']['legs']]
            value.update(report_identity({**record, 'basket_id':value['basket_id']},
                subject, query.environment, frozen))
        fresh = value['round_version'] == record['resource_version']
        if not fresh:
            value['trade_legs'] = []
            value['outcome'] = record['state']
            pending += 1
            missing_closed(record, identity)
        value.update(trade_date=str(record.get('trade_date') or value.get('trade_date') or ''),
            projection_current=fresh, source_error=record['last_error'],
            observed_at=utc_string(record['observed_at'].replace(tzinfo=timezone.utc)),
            source_as_of=utc_string(record['source_as_of'].replace(tzinfo=timezone.utc)))
        # A changed Local lifecycle cannot retain a realized headline while the
        # financial projection is catching up (e.g. a reopened late fill).
        if not fresh:
            value.update(realized=False, state=record['state'], **{key:None for key in (
                'net_pnl','fees_cash','gross_pnl','entry_cashflow','exit_cashflow',
                'option_exit_cashflow','lifecycle_cashflow','delivery_exit_cashflow')})
            old_day=value.get('closed_ny_date')
            if record['state']=='CLOSED' and old_day and (
                    query.from_date and old_day<str(query.from_date) or query.to_date and old_day>str(query.to_date)):
                # Retain its pending coverage without presenting an old date as
                # an actual row inside a different requested close-date range.
                continue
        # Filter only proven terminal flat positions, before pagination. A CLOSED
        # lifecycle, stale projection or absent quantities must retain its risk row.
        amounts = value.get('quantities') or {}
        proven_closed = (query.open_positions_only and fresh and not record['last_error'] and value.get('realized') is True
            and value.get('reconciliation_complete') is not False and bool(amounts)
            and all(amount is not None and D(str(amount)) == 0 for amount in amounts.values())
            and all(amounts.get(leg['leg_id'], amounts.get(leg['contract']['contract_id'])) is not None
                for leg in value.get('position_legs', [])))
        if query.open_positions_only and proven_closed:
            continue
        if not executed_only or value.get('opened_at'):
            items.append(value)
    checkpoint = digest(versions)
    offset = 0
    if query.cursor:
        try:
            cursor = strict_json_loads(base64.b64decode(query.cursor, altchars=b'-_', validate=True))
            require(isinstance(cursor,dict) and set(cursor)=={'scope','checkpoint','offset'} and cursor['scope']==scope and type(cursor['offset']) is int and cursor['offset'] > 0, 'QUERY_CURSOR_INVALID', 'Invalid performance cursor.')
            offset = cursor['offset']
        except (ValueError,TypeError,KeyError):
            require(False,'QUERY_CURSOR_INVALID','Invalid performance cursor.')
        if cursor['checkpoint'] != checkpoint:
            raise OptionDomainError('PERFORMANCE_PAGE_CHANGED', 'Projection changed; refresh the first page.', status=409)
    slices = {}
    for item in items:
        if not item['projection_current']:
            continue
        keys={(pin['template_id'],pin['version'],pin['kind'],pin['content_hash']) for pin in item['template_pins']}
        for key in keys or {('CUSTOM',0,'CUSTOM','')}:
            slices.setdefault(key,[]).append(item)
    pending_templates={}
    for pins in pending_closed:
        for key in {(pin['template_id'],pin['version'],pin['kind'],pin['content_hash']) for pin in pins} or {('CUSTOM',0,'CUSTOM','')}:
            pending_templates[key]=pending_templates.get(key,0)+1
            if not executed_only:
                slices.setdefault(key,[])
    groups = [dict(template_id=key[0],template_version=key[1] or None,kind=key[2],content_hash=key[3],
        **covered_metrics(values,pending_templates.get(key,0))) for key,values in sorted(slices.items())]
    report_groups = []
    if grouped:
        field = 'strategy_template_id' if query.view == 'structures' else 'basket_id'
        buckets, labels, missing = {}, {}, {}
        for item in items:
            key = item[field]
            labels.setdefault(key, {name:item[name] for name in (
                ('strategy_template_id','strategy_template_name') if query.view == 'structures'
                else ('basket_id','basket_name','strategy_template_id','strategy_template_name'))})
            # A stale, previously filled round may identify a row but cannot
            # contribute cash or realized counts while projection catches up.
            buckets.setdefault(key, [])
            if item['projection_current']:
                buckets[key].append(item)
        for identity in pending_groups:
            key = identity[field]
            missing[key] = missing.get(key, 0) + 1
        report_groups = [dict(**labels[key], **covered_metrics(values, missing.get(key, 0)))
            for key, values in sorted(buckets.items())]
    days = {}
    for item in items:
        if item['realized'] and item['closed_ny_date']:
            days.setdefault(item['closed_ny_date'], []).append(item)
    # An absent current close projection has no verified close date, so it may
    # affect any selected day. Do not assign its trade date as a fictitious close.
    daily = [dict(closed_ny_date=day, **covered_metrics(values,len(pending_closed))) for day, values in sorted(days.items(), reverse=True)]
    groups, daily, items, report_groups = [ordered_performance(values, query) for values in (groups, daily, items, report_groups)]
    if export:
        require(len(items)<=10000, 'EXPORT_TOO_LARGE', 'Narrow the export range to at most 10000 rounds.')
        if grouped:
            fields = (['strategy_template_id','strategy_template_name'] if query.view == 'structures'
                else ['basket_id','basket_name','strategy_template_id','strategy_template_name']) + [
                'closed_rounds','known_net_rounds','winning_rounds','win_rate','gross_pnl','fees_cash',
                'net_pnl','average_net','profit_factor','max_round_loss','average_holding_minutes',
                'overnight_rounds','manual_rounds','coverage','pending_closed_rounds']
            output = io.StringIO()
            writer = csv.DictWriter(output, fieldnames=['report_as_of','environment',
                'report_coverage','report_pending_closed_rounds'] + fields)
            writer.writeheader()
            for item in report_groups:
                cells = {name:item.get(name) for name in fields}
                for name in ('basket_id','basket_name','strategy_template_id','strategy_template_name'):
                    cell = cells.get(name)
                    if isinstance(cell,str) and cell.startswith(('=','+','-','@','\t','\r','\n')):
                        cells[name] = "'" + cell
                writer.writerow(dict(report_as_of=now, environment=query.environment,
                    report_coverage='PARTIAL' if pending_closed else 'COMPLETE',
                    report_pending_closed_rounds=len(pending_closed), **cells))
            return output.getvalue()
        if query.view == 'days':
            output = io.StringIO()
            fields = ['closed_ny_date', 'closed_rounds', 'known_net_rounds', 'winning_rounds', 'gross_pnl',
                'fees_cash', 'net_pnl', 'provisional_rounds', 'average_net', 'profit_factor', 'max_round_loss','coverage','pending_closed_rounds']
            writer = csv.DictWriter(output, fieldnames=['report_as_of', 'environment'] + fields)
            writer.writeheader()
            for item in daily:
                writer.writerow(dict(report_as_of=now, environment=query.environment, **{name:item[name] for name in fields}))
            return output.getvalue()
        output=io.StringIO()
        fields=['round_id','basket_id','plan_version','state','realized','projection_current','closed_ny_date','entry_cashflow','option_exit_cashflow','lifecycle_cashflow','delivery_exit_cashflow','exit_cashflow','gross_pnl','fees_cash','fees_status','net_pnl','observed_at','source_as_of','source_error']
        writer=csv.DictWriter(output,fieldnames=['report_as_of','environment','report_coverage','pending_closed_rounds']+fields)
        writer.writeheader()
        for item in items:
            cells={name:item.get(name) for name in fields}
            for name in ('round_id','basket_id','state','source_error'):
                cell=cells[name]
                if isinstance(cell,str) and cell.startswith(('=','+','-','@','\t','\r','\n')):
                    cells[name]="'"+cell
            writer.writerow(dict(report_as_of=now,environment=(item.get('execution_target') or {}).get('environment', query.environment),
                report_coverage='PARTIAL' if pending_closed else 'COMPLETE',pending_closed_rounds=len(pending_closed),**cells))
        return output.getvalue()
    page_items = report_groups if grouped else groups if query.view == 'templates' else daily if query.view == 'days' else items
    require(offset == 0 or offset < len(page_items), 'QUERY_CURSOR_INVALID', 'Cursor exceeds the current view.')
    next_cursor = base64.urlsafe_b64encode(canonical_bytes(dict(scope=scope,checkpoint=checkpoint,offset=offset+query.limit))).decode() if offset+query.limit<len(page_items) else None
    return dict(items=page_items[offset:offset+query.limit],next_cursor=next_cursor,as_of=now,checkpoint=checkpoint,
        summary=covered_metrics(items,len(pending_closed)), view=query.view, pending_projection_rounds=pending,
        source_error_rounds=sum(bool(record['last_error']) for record in matched_records),
        environment=query.environment,basis='LOCAL_ACTUAL_EXECUTIONS',filters=filters,**options)

