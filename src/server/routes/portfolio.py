"""Authenticated, read-only trading results and sealed accounting inputs."""

import asyncio
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request

from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.market_data.equity_calendar import NEW_YORK
from src.server.license import require_runtime_entitlement
from src.server.portfolio_monthly import Fingerprint, MonthlyEvidence, PortfolioScope
from src.server.routes.broker_accounts import _proxy as broker_runner_request


router = APIRouter(prefix='/portfolio/monthly', tags=['portfolio monthly'])
Environment = Literal['PAPER', 'LIVE']


def portfolio(request, user, month):
    if user.username != request.app.state.settings.admin_username or 'admin' not in user.roles:
        raise HTTPException(403, 'Portfolio reports require the local administrator')
    require_runtime_entitlement(request, 'local_trading.pnl_calendar.enabled', label='pnl_calendar')
    service = getattr(request.app.state, 'monthly_portfolio', None)
    if service is None:
        raise HTTPException(503, 'Monthly portfolio service is unavailable')
    now = datetime.now(NEW_YORK).date()
    if month.day != 1 or not date(2000, 1, 1) <= month <= (now + timedelta(days=365)):
        raise HTTPException(422, 'Use the first day of a supported report month')
    return service


@router.put('/{month}/scope')
async def seal_scope(month: date, payload: PortfolioScope, request: Request, user=Depends(get_current_user)):
    service = portfolio(request, user, month)
    try:
        await asyncio.to_thread(payload.verify_month, month)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if not await service.seal(month, payload):
        raise HTTPException(409, 'This month and environment already have a sealed scope')
    return {'status': 'SEALED', 'month': month, 'environment': payload.environment}


@router.put('/{month}/{environment}/evidence')
async def save_evidence(month: date, environment: Environment, payload: MonthlyEvidence, request: Request,
                        user=Depends(get_current_user)):
    service = portfolio(request, user, month)
    scope = await service.read(service.key(month, environment, 'scope'))
    if scope is None:
        raise HTTPException(409, 'Seal the monthly portfolio scope first')
    try:
        await asyncio.to_thread(payload.verify_scope, PortfolioScope.model_validate(scope))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    await service.save_evidence(month, environment, payload)
    return {'status': 'SAVED', 'month': month, 'environment': environment}


@router.get('/{month}/{environment}/scope')
async def read_scope(month: date, environment: Environment, request: Request, user=Depends(get_current_user)):
    service = portfolio(request, user, month)
    return {'scope': await service.read(service.key(month, environment, 'scope'))}


@router.get('/{month}/{environment}/evidence')
async def read_evidence(month: date, environment: Environment, request: Request,
                        evidence_fingerprint: Fingerprint | None = None, user=Depends(get_current_user)):
    service = portfolio(request, user, month)
    field = f'evidence.{evidence_fingerprint}' if evidence_fingerprint else 'evidence'
    return {'evidence': await service.read(service.key(month, environment, field))}


@router.get('/{month}/{environment}')
async def read_report(month: date, environment: Environment, request: Request, revision: int | None = None,
                      user=Depends(get_current_user)):
    service = portfolio(request, user, month)
    if revision is not None and revision < 1:
        raise HTTPException(422, 'Report revisions start at 1')
    report = await service.read(service.key(month, environment, 'report' if revision is None else f'revision.{revision}'))
    if report:
        return {'status': 'READY', 'report': report}
    scope = await service.read(service.key(month, environment, 'scope'))
    return {'status': 'PENDING' if scope else 'SCOPE_REQUIRED', 'report': None}


@router.get('/{month}')
async def read_current_broker_report(month: date, request: Request, user=Depends(get_current_user)):
    service = portfolio(request, user, month)
    try:
        async with asyncio.timeout(5):
            _, binding, _ = await broker_runner_request(request, 'GET', '/broker/account/performance-scope')
    except TimeoutError:
        raise HTTPException(503, 'The current broker account is unavailable') from None
    if not isinstance(binding, dict) or binding.get('schemaVersion') != 'performance-account-scope.v1':
        raise HTTPException(503, 'The current broker account is unavailable')
    account = binding.get('account')
    adapter = binding.get('adapterId')
    if not isinstance(account, str) or not account or not isinstance(adapter, str) or not adapter:
        raise HTTPException(503, 'The current broker account is unavailable')
    account_hash = sha256(account.encode()).hexdigest()
    confirmed_environment = binding.get('brokerEnvironment')
    environments = (confirmed_environment,) if confirmed_environment in ('PAPER', 'LIVE') else ('PAPER', 'LIVE')
    matching = []
    for environment in environments:
        stored = await service.read(service.key(month, environment, 'scope'))
        if stored is None:
            continue
        scope = PortfolioScope.model_validate(stored)
        if all((item.account, item.adapter) == (account_hash, adapter) for item in scope.ordinary):
            matching.append(environment)
    if len(matching) > 1:
        raise HTTPException(409, 'The current broker account has more than one matching report scope')
    if not matching:
        return {'status': 'SCOPE_REQUIRED', 'report': None}
    report = await service.read(service.key(month, matching[0], 'report'))
    return {'status': 'READY' if report else 'PENDING', 'report': report}
