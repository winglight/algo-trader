"""Authenticated Local options API, assembled with private typed service ports."""

import asyncio
import logging
from uuid import uuid4

from ati_shared_sdk.app_logging import bind_request_id
from time import perf_counter
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import StreamingResponse, Response
from pydantic import Field, model_validator

from ati_shared_sdk.common.http_security import AuthenticatedUser, InvalidTokenError, get_current_user, parse_authorization_header, verify_token
from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash, Identifier
from ati_shared_sdk.common.options.canonical import canonical_bytes, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import Consent, CreateProposal, ExecutionTarget, OptionExecutionSpec, OptionPlanSpec, StartBasket

from .controls import CarryRound, CloseRound, EmergencyRound, RepriceRound, TightenRound
from .grants import StopEntries
from .imports import AcceptImport, ReceiveImport, ReviewImport, LocalImportService
from .proposals import AdoptProposal, SaveDraft, T01, T01_PIN
from .research_proposals import CreateResearchProposal
from .queries import InboxOptions, ListOptions, LocalQueries
from .account_views import account_capabilities
from .unsent_retirement import RetireUnsent
from .connection_recovery import RecoverRoundConnection, recover_connection
from .installed_templates import TemplateQuery, installed_templates, template_detail, template_export
from .model_plan import ModelPlanInput
from .template_installation import InstallTemplate, ApplyInstalledTemplate, install_template, apply_template
from .list_exports import export_list
from .preferences import PlanPreferences, save_preferences
from .round_views import read_round, round_detail
from .execution_views import ExecutionQuery, execution_page, execution_export, execution_identity
from .calendar_views import CalendarQuery, calendar_page, calendar_details
from .operations_views import AuditQuery, audit_page, audit_detail, health_view
from .diagnostics import diagnostic_report
from .performance import PerformanceQuery, performance_page
from .research_views import ResearchBatchQuery, batch_page, batch_detail, batch_export
from .reconciliation_views import reconciliation_page, lifecycle_page
from .delivery_views import delivery_page
from .round_queries import RoundEvidenceQuery
from .round_exports import round_export
from .lifecycle_review import ReviewLifecycle, review_lifecycle, allocate_lifecycle
from .import_chart_views import ImportChartQuery, import_history_page
from .market_views import ChartHistoryQuery, frozen_market, history_page, quote_events
from .workspace_views import workspace_page
from .notifications import NotificationQuery, ReadAllNotifications, notifications_page, mark_read


class CreateBasket(EvidenceModel):
    basket_id: Identifier

    @model_validator(mode='before')
    @classmethod
    def ignore_legacy_connection_metadata(cls, value):
        if isinstance(value,dict):
            value=dict(value)
            value.pop('execution_target',None)
        return value


class ArchiveBasket(EvidenceModel):
    expected_version: int = Field(ge=1)
    restore: bool = False


class ReviewPlan(ModelPlanInput):
    expected_version: int = Field(ge=1)
    spec: OptionExecutionSpec | OptionPlanSpec


class PreparePlan(ReviewPlan):
    reference_snapshot_hash: Hash
    reference_quote_as_of: str


class ConfirmPlan(EvidenceModel):
    expected_version: int = Field(ge=1)
    review_id: Hash
    review_hash: Hash


class CancelRound(EvidenceModel):
    context: ExecutionTarget
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1000)


class ReviewFee(EvidenceModel):
    fee_key: Hash
    fee_hash: Hash
    fill_id: Identifier
    expected_fee_revision: int = Field(ge=0, le=2**53 - 2)
    reason: str = Field(min_length=1, max_length=1000)


def create_app(service, *, jwt_secret: str, worker_enabled=True, start_callbacks=(), close_callbacks=()):
    require(bool(jwt_secret), "AUTH_UNCONFIGURED", "Local user JWT signing configuration is required.")

    workers = {name: dict(enabled=worker_enabled, state="NOT_STARTED" if worker_enabled else "DISABLED", started_at=None,
        last_cycle_at=None, last_error=None) for name in ("trading", "exchange", "performance")}

    def observed(name, state, error=None):
        value = workers[name]
        value.update(state=state, last_error=error)
        value["last_cycle_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    async def worker():
        from .trading_runtime import LocalTradingRuntime
        await LocalTradingRuntime(service, observed=observed).run()

    async def exchange_worker():
        from .exchange_runtime import LocalExchangeRuntime
        await LocalExchangeRuntime(service, observed=observed).run()

    async def performance_worker():
        await service.performance.run(service.repository.events.signals, observed=observed)

    @asynccontextmanager
    async def lifespan(app):
        tasks = []
        try:
            for start in start_callbacks:
                await start()
            tasks = [asyncio.create_task(worker()), asyncio.create_task(exchange_worker()), asyncio.create_task(performance_worker())] if worker_enabled else []
            if worker_enabled and service.inbox_pull is not None:
                tasks.append(asyncio.create_task(service.inbox_pull.run(observed=observed)))
            if worker_enabled:
                for value in workers.values():
                    value.update(state="STARTED", started_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            if worker_enabled:
                for value in workers.values():
                    value["state"] = "STOPPED"
            for close in close_callbacks:
                await close()

    app = FastAPI(title="Local Options", lifespan=lifespan)
    app.state.auth_optional = False
    app.add_exception_handler(OptionDomainError, option_error_response)

    @app.middleware("http")
    async def log_mcp_transport(request, call_next):
        # Fixed route only: never serialize query strings, request bodies,
        # credentials, client request IDs or arbitrary exception messages.
        if request.url.path != "/options-api/v1/mcp":
            return await call_next(request)
        request_id = uuid4().hex
        method = request.method if request.method in {"POST", "GET", "DELETE", "HEAD", "OPTIONS"} else "OTHER"
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            with bind_request_id(request_id):
                logging.getLogger(__name__).info(
                    "options.mcp.request path=/options-api/v1/mcp http_method=%s http_status=%s request_id=%s",
                    method, status, request_id,
                    extra={"event": "options.mcp.request", "path": "/options-api/v1/mcp",
                           "http_status": status, "request_id": request_id},
                )

    @app.middleware("http")
    async def authenticate(request, call_next):
        started = perf_counter()
        token = parse_authorization_header(request.headers.get("authorization"))
        if token:
            try:
                claims = verify_token(token, jwt_secret)
                request.state.user = AuthenticatedUser(username=str(claims["sub"]), roles=tuple(claims.get("roles", [])),
                    issued_at=datetime.fromtimestamp(claims["iat"], timezone.utc),
                    expires_at=datetime.fromtimestamp(claims["exp"], timezone.utc))
            except (InvalidTokenError, KeyError, TypeError, ValueError):
                request.state.auth_error = "Invalid Local user credential"
        from .repository import verified_read_scope
        if request.method == 'GET':
            with verified_read_scope():
                response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers['Server-Timing'] = f'options_app;dur={(perf_counter()-started)*1000:.1f}'
        return response

    async def command_id(idempotency_key: str = Header(alias="Idempotency-Key")):
        require(bool(idempotency_key.strip()) and len(idempotency_key) <= 128,
                "COMMAND_ID_INVALID", "A bounded Idempotency-Key is required.")
        return idempotency_key

    async def body(request, model):
        from pydantic import ValidationError
        raw = await request.body()
        require(len(raw) <= 1024 * 1024, "REQUEST_TOO_LARGE", "Local option commands are bounded to 1 MiB.")
        try:
            return model.model_validate(strict_json_loads(raw))
        except ValidationError as exc:
            raise OptionDomainError("OPTIONS_REQUEST_INVALID", "Request does not match the Local options contract.") from exc

    @app.get("/health")
    async def health():
        return {"service": "options", "status": "ok", "new_entry_enabled": service.new_entry_enabled}

    @app.get("/options-api/v1/events")
    async def events(cursor: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=200),
        accept: str = Header(default=""), last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        follow: bool = True, user=Depends(get_current_user)):
        if last_event_id is not None:
            require(last_event_id.isascii() and last_event_id.isdecimal() and len(last_event_id) <= 16,
                    "EVENT_CURSOR_INVALID", "Last-Event-ID must be a nonnegative event sequence.")
            resumed = int(last_event_id)
            require(cursor in {0, resumed}, "EVENT_CURSOR_INVALID", "Query cursor and Last-Event-ID differ.")
            cursor = resumed
        streaming = "text/event-stream" in accept.lower()
        changes = None
        if streaming and follow:
            signals = service.repository.events.signals
            require(signals is not None, 'EVENT_TRANSPORT_UNAVAILABLE', 'Durable change notification transport is required.')
            # Capture the transport cursor before the SQL read. A commit
            # during or after that read remains visible to the blocking wait.
            changes = await signals.open()
        initial = await service.repository.events.feed(user.username, cursor=cursor, limit=limit)
        if not streaming:
            return initial
        async def stream():
            page, position = initial, cursor
            while datetime.now(timezone.utc) < user.expires_at:
                for item in page["items"]:
                    yield "id: " + str(item["sequence"]) + "\nevent: option_event\ndata: " + canonical_bytes(item["event"]).decode() + "\n\n"
                position = page["next_cursor"]
                if not follow:
                    if len(page["items"]) < limit:
                        return
                elif len(page["items"]) < limit:
                    while True:
                        remaining = (user.expires_at - datetime.now(timezone.utc)).total_seconds()
                        if remaining <= 0:
                            yield 'event: authorization_expired\ndata: {}\n\n'
                            return
                        try:
                            async with asyncio.timeout(remaining):
                                hints = await changes.wait()
                        except asyncio.TimeoutError:
                            yield 'event: authorization_expired\ndata: {}\n\n'
                            return
                        if any(topic == 'runtime.resync' or topic == 'options.local' and subject in {'*', user.username}
                               for topic, subject in hints):
                            break
                page = await service.repository.events.feed(user.username, cursor=position, limit=limit)
            yield 'event: authorization_expired\ndata: {}\n\n'
        return StreamingResponse(stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def research():
        require(service.research is not None, "EXCHANGE_UNCONFIGURED", "Paired research configuration is required.")
        return service.research

    @app.get("/options-api/v1/consent")
    async def get_consent(user=Depends(get_current_user)):
        if service.research is None:
            # Pairing is optional for Local. Report its readiness without
            # inventing consent, an audience, or a research delivery scope.
            return {"available": False, "pairing": {"connection_status": "UNCONFIGURED"}}
        return await research().get(user.username)

    @app.post("/options-api/v1/consent", status_code=202)
    async def update_consent(request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await research().update(await body(request, Consent), user.username, key)

    @app.get("/options-api/v1/research/batches")
    async def research_batches(query: ResearchBatchQuery = Depends(), user=Depends(get_current_user)):
        return await batch_page(research(), user.username, query)

    @app.get("/options-api/v1/research/batches/export")
    async def export_research_batches(query: ResearchBatchQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await batch_export(research(), user.username, query)
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get("/options-api/v1/research/batches/{batch_id}")
    async def research_batch(batch_id: Identifier, user=Depends(get_current_user)):
        return await batch_detail(research(), user.username, batch_id)

    def importer():
        require(service.imports is not None, "LOCAL_IMPORTS_UNAVAILABLE", "Local definition import service is unavailable.")
        return service.imports

    def import_reader():
        # Retained inbox data belongs to this Local user. Reading it does not
        # fetch a new definition or depend on a current Cloud connection.
        return service.imports or LocalImportService(service.repository, reader=None,
            market=None, guard=None, feed=None)

    @app.get('/options-api/v1/cloud-selections')
    async def cloud_selections(request:Request,limit:int=Query(20,ge=1,le=50),cursor:str|None=None,include_imported:bool=False,user=Depends(get_current_user)):
        from .cloud_catalog import OptionsCloudCatalog
        return await OptionsCloudCatalog(service.repository,service.imports,request.headers).listing(user.username,limit=limit,cursor=cursor,include_imported=include_imported)

    @app.post('/options-api/v1/cloud-selections/{selection_id}/import')
    async def cloud_selection_import(selection_id:Identifier,request:Request,user=Depends(get_current_user)):
        from .cloud_catalog import OptionsCloudCatalog
        return await OptionsCloudCatalog(service.repository,importer(),request.headers).import_selection(selection_id,user.username)

    @app.get("/options-api/v1/execution-context")
    async def execution_context(user=Depends(get_current_user)):
        require(callable(getattr(service.guard, "current", None)), "EXECUTION_CONTEXT_UNAVAILABLE",
                "Current established broker context is unavailable.")
        context = await service.guard.current()
        await service.guard.guard(context)
        return {"execution_target": context.model_dump(mode="json")}

    @app.get('/options-api/v1/accounts/current')
    async def current_account_capabilities(include_permissions: bool = True, user=Depends(get_current_user)):
        return await account_capabilities(service, include_permissions=include_permissions)

    @app.get('/options-api/v1/accounts/current/snapshot')
    async def current_account_snapshot(refresh:bool=False,user=Depends(get_current_user)):
        from .account_views import account_snapshot
        return await account_snapshot(service,refresh=refresh)

    @app.get('/options-api/v1/accounts/current/limits')
    async def current_account_limits(user=Depends(get_current_user)):
        target = await service.guard.current()
        await service.guard.guard(target)
        result = await service.risk.account_limits(target)
        await service.guard.guard(target)
        require(await service.guard.current() == target, 'EXECUTION_TARGET_CHANGED', 'Current account changed during the read.')
        return {**result.model_dump(mode='json'), 'can_edit': bool(set(user.roles) & {'admin','super_admin'})}

    @app.post('/options-api/v1/accounts/current/limits')
    async def save_account_limits(request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        from .account_views import SaveAccountLimits
        from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
        from ati_shared_sdk.common.options.canonical import digest
        if not set(user.roles) & {'admin','super_admin'}:
            raise OptionDomainError('ACCOUNT_LIMIT_EDIT_FORBIDDEN', 'Account-wide limit changes require a Local administrator.', status=403)
        command = await body(request, SaveAccountLimits)
        target = await service.guard.current()
        await service.guard.guard(target)
        # Settings belong to the stable account, not an admission generation.
        # Never let an old dialog write to a newly selected account.
        require((command.context.broker, command.context.environment, command.context.account_id) ==
                (target.broker, target.environment, target.account_id),
                'EXECUTION_TARGET_CHANGED', 'Current account differs from the account being edited.')
        require(await service.guard.current() == target, 'EXECUTION_TARGET_CHANGED', 'Current account changed before saving its limits.')
        result = await service.risk.update_account_limits(AccountLimitsUpdate(**command.model_dump(mode='json'),
            command_id=digest([user.username, key]), actor=user.username))
        # Keep the original request identity for permanent retry receipts, but
        # do not expose its old connection as a current budget observation.
        response = result.model_dump(mode='json')
        response['context'] = target.model_dump(mode='json')
        if result.context != target:
            response.update(budget_available=False, open_risk_cash=None,
                claimed_risk_cash=None, claimed_bp_cash=None)
        return response

    @app.get('/options-api/v1/accounts/current/readiness')
    async def current_account_readiness(user=Depends(get_current_user)):
        target = await service.guard.current()
        await service.guard.guard(target)
        result = await service.risk.account_readiness(target)
        await service.guard.guard(target)
        require(await service.guard.current() == target,'EXECUTION_TARGET_CHANGED','Current account changed during the read.')
        return result.model_dump(mode='json')

    @app.post('/options-api/v1/accounts/current/activate')
    async def activate_current_account(request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        from .account_views import ActivateAccount
        from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
        from ati_shared_sdk.common.options.canonical import digest
        if not set(user.roles)&{'admin','super_admin'}:
            raise OptionDomainError('ACCOUNT_ACTIVATION_FORBIDDEN','Account activation requires a Local administrator.',status=403)
        command=await body(request,ActivateAccount)
        await service.guard.guard(command.context)
        require(await service.guard.current()==command.context,'EXECUTION_TARGET_CHANGED','Refresh current account before activation.')
        result=await service.risk.activate_account(AccountAdmissionActivate(context=command.context,
            command_id=digest(['LOCAL_ACCOUNT_ACTIVATE',user.username,key]),paper_phase=command.paper_phase))
        return result.model_dump(mode='json')

    @app.post('/options-api/v1/accounts/current/journal/sync')
    async def sync_current_account_journal(request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        from .account_views import AccountContextCommand
        if not set(user.roles)&{'admin','super_admin'}:
            raise OptionDomainError('ACCOUNT_JOURNAL_SYNC_FORBIDDEN','Journal collection requires a Local administrator.',status=403)
        command=await body(request,AccountContextCommand)
        await service.guard.guard(command.context)
        require(await service.guard.current()==command.context,'EXECUTION_TARGET_CHANGED','Refresh the current account before collecting events.')
        result=await service.orders.sync_events(command.context)
        await service.guard.guard(command.context)
        require(await service.guard.current()==command.context,'EXECUTION_TARGET_CHANGED','Current account changed during event collection.')
        return dict(progress=result.model_dump(mode='json'),execution_authority=False)

    @app.get('/options-api/v1/templates/installed')
    async def list_installed_templates(query:TemplateQuery=Depends(),user=Depends(get_current_user)):
        return await installed_templates(service.repository,user.username,query)

    @app.get('/options-api/v1/templates/installed/export')
    async def export_installed_templates(query:TemplateQuery=Depends(),user=Depends(get_current_user)):
        content,headers=await template_export(service.repository,user.username,query)
        return Response(content='\ufeff'+content,media_type='text/csv; charset=utf-8',headers=headers)

    @app.get('/options-api/v1/templates/installed/{template_id}/{version}')
    async def installed_template_detail(template_id: Identifier,version: int,user=Depends(get_current_user)):
        return await template_detail(service.repository,user.username,template_id,version)

    @app.post('/options-api/v1/templates/install',status_code=202)
    async def install_local_template(request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        if not set(user.roles)&{'admin','super_admin'}:
            raise OptionDomainError('LOCAL_ADMIN_REQUIRED','Template installation requires Local administrator authority.',status=403)
        return await install_template(service,await body(request,InstallTemplate),user.username,key)

    @app.post('/options-api/v1/baskets/{basket_id}/templates/apply',status_code=202)
    async def apply_local_template(basket_id:Identifier,request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        return await apply_template(service,basket_id,await body(request,ApplyInstalledTemplate),user.username,key)

    @app.post("/options-api/v1/imports", status_code=202)
    async def receive_import(request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await importer().receive(await body(request, ReceiveImport), user.username, key)

    @app.get("/options-api/v1/imports")
    async def list_imports(query: InboxOptions = Depends(), user=Depends(get_current_user)):
        return await import_reader().list(user.username, query=query)

    @app.get('/options-api/v1/imports/export')
    async def export_imports(query: InboxOptions = Depends(), user=Depends(get_current_user)):
        content, headers = await export_list(service.repository, user.username, query, 'imports')
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get("/options-api/v1/imports/{import_id}")
    async def get_import(import_id: str, user=Depends(get_current_user)):
        return await import_reader().get(import_id, user.username)

    @app.get('/options-api/v1/imports/{import_id}/market/history')
    async def import_history(import_id: Identifier, query: ImportChartQuery = Depends(), user=Depends(get_current_user)):
        return await import_history_page(service, import_reader(), import_id, user.username, query)

    @app.get('/options-api/v1/imports/{import_id}/cloud-reference')
    async def import_cloud_reference(import_id: str, request: Request, user=Depends(get_current_user)):
        from .cloud_catalog import OptionsCloudCatalog
        return await OptionsCloudCatalog(service.repository, import_reader(), request.headers).reference(import_id, user.username)

    @app.get("/options-api/v1/import-conflicts/{conflict_id}")
    async def get_import_conflict(conflict_id: str, user=Depends(get_current_user)):
        return await import_reader().conflict(conflict_id, user.username)

    @app.post("/options-api/v1/imports/{import_id}/review", status_code=202)
    async def review_import(import_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await importer().request_review(import_id, await body(request, ReviewImport), user.username, key)

    @app.post("/options-api/v1/imports/{import_id}/accept")
    async def accept_import(import_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await importer().accept(import_id, await body(request, AcceptImport), user.username, key)

    @app.post("/options-api/v1/baskets", status_code=201)
    async def create(request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.create(await body(request, CreateBasket), user.username, key)

    @app.get("/options-api/v1/baskets")
    async def list_baskets(query: ListOptions = Depends(), user=Depends(get_current_user)):
        result = await LocalQueries(service.repository).list(user.username, query)
        return {**result, 'studio_url': getattr(service, 'public_studio_url', None)}

    @app.post('/options-api/v1/baskets/{basket_id}/archive')
    async def archive_basket(basket_id: Identifier, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.repository.archive(basket_id, await body(request, ArchiveBasket), user.username, key)

    @app.get("/options-api/v1/rounds")
    async def list_rounds(query: ListOptions = Depends(), user=Depends(get_current_user)):
        return await LocalQueries(service.repository).list(user.username, query, rounds=True)

    @app.get('/options-api/v1/baskets/export')
    async def export_baskets(query: ListOptions = Depends(), user=Depends(get_current_user)):
        content, headers = await export_list(service.repository, user.username, query, 'baskets')
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get('/options-api/v1/rounds/export')
    async def export_rounds(query: ListOptions = Depends(), user=Depends(get_current_user)):
        content, headers = await export_list(service.repository, user.username, query, 'rounds')
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get("/options-api/v1/baskets/{basket_id}")
    async def read(basket_id: str, observe_binding: bool = False, user=Depends(get_current_user)):
        if observe_binding:
            return await service.read(basket_id, user.username)
        # Display owned durable facts without waiting on Runner/discovery.
        # Commands still resolve and guard their actual execution identity.
        current = await service.repository.read(basket_id, user.username)
        return {**current, 'binding_observation': 'NOT_REQUESTED',
            'current_binding_observed': False, 'analysis_execution_target': None,
            'execution_context_changed': None, 'execution_connection_changed': None}

    @app.get("/options-api/v1/performance")
    async def performance(query: PerformanceQuery = Depends(), user=Depends(get_current_user)):
        return await performance_page(service.repository, user.username, query)

    from .funnel import FunnelQuery, SaveFunnelScope, SubmitFunnelAnalysis, funnel_page, save_scope, submit_analysis

    @app.get('/options-api/v1/performance/funnel')
    async def execution_funnel(trade_date: date, period: Literal['DAY','WEEK','MONTH','YEAR']='DAY',
            environment: Literal['PAPER','LIVE'] | None=None, scope_id: str='daily', user=Depends(get_current_user)):
        from .funnel_review import FunnelPeriodQuery,funnel_period_page
        if environment is None:environment=(await service.guard.current()).environment
        return await funnel_period_page(service.repository,user.username,FunnelPeriodQuery(trade_date=trade_date,period=period,environment=environment,scope_id=scope_id))

    @app.get('/options-api/v1/performance/execution-issues')
    async def execution_issues(trade_date: date, environment: Literal['PAPER','LIVE'] | None=None,
            scope_id: str='daily',user=Depends(get_current_user)):
        from .funnel_review import FunnelPeriodQuery,funnel_period_page
        if environment is None:environment=(await service.guard.current()).environment
        page=await funnel_period_page(service.repository,user.username,FunnelPeriodQuery(trade_date=trade_date,environment=environment,scope_id=scope_id))
        return page['execution_review']

    @app.post('/options-api/v1/performance/execution-issues/retests')
    async def record_execution_issue_retest(request: Request,user=Depends(get_current_user),key=Depends(command_id)):
        from .execution_issues import RecordIssueRetest,record_retest
        return await record_retest(service,user.username,await body(request,RecordIssueRetest),key)

    @app.post('/options-api/v1/performance/funnel/scopes')
    async def record_funnel_scope(request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await save_scope(service.repository,user.username,await body(request,SaveFunnelScope),key)

    @app.post('/options-api/v1/performance/funnel/analysis')
    async def record_funnel_analysis(request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await submit_analysis(service.repository,user.username,await body(request,SubmitFunnelAnalysis),key)

    @app.post('/options-api/v1/performance/funnel/summarize')
    async def summarize_funnel(request: Request,user=Depends(get_current_user),key=Depends(command_id)):
        from .funnel_review import SummarizeFunnel,summarize_review
        return await summarize_review(service,user.username,await body(request,SummarizeFunnel),key)

    @app.post('/options-api/v1/baskets/archive-expired')
    async def archive_expired(user=Depends(get_current_user), key=Depends(command_id)):
        # Only this owner's candidates may be changed by an interactive command.
        from .auto_archive import ExpiredBasketArchiver
        result = await ExpiredBasketArchiver(service).run_once(subject=user.username)
        return {**result,'deadlines':[(bid,at.isoformat()) for bid,at in result['deadlines']]}

    @app.get("/options-api/v1/performance/export")
    async def export_performance(query: PerformanceQuery = Depends(), user=Depends(get_current_user)):
        require(query.cursor is None, "EXPORT_CURSOR_UNSUPPORTED", "Export uses the complete filter, without a page cursor.")
        result = await performance_page(service.repository, user.username, query, export=True)
        return Response(content="\ufeff" + result, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="options-performance.csv"'})

    @app.get("/options-api/v1/operations/health")
    async def operations_health(query: ListOptions = Depends(), include_rounds: bool = True, user=Depends(get_current_user)):
        return await health_view(service, user.username, query, workers, include_rounds=include_rounds)

    @app.get('/options-api/v1/notifications')
    async def list_notifications(query: NotificationQuery = Depends(), user=Depends(get_current_user)):
        return await notifications_page(service.repository,user.username,query)

    @app.post('/options-api/v1/notifications/read-all')
    async def read_all_notifications(request: Request, user=Depends(get_current_user)):
        value=await body(request,ReadAllNotifications)
        return await mark_read(service.repository,user.username,through=value.through_sequence)

    @app.post('/options-api/v1/notifications/{sequence}/read')
    async def read_notification(sequence: int, user=Depends(get_current_user)):
        if not 0<sequence<=2**53-1:
            raise OptionDomainError('NOTIFICATION_NOT_FOUND','Notification was not found.',status=404)
        return await mark_read(service.repository,user.username,sequence)

    @app.get("/options-api/v1/audit")
    async def list_audit(query: AuditQuery = Depends(), user=Depends(get_current_user)):
        return await audit_page(service.repository, user.username, query)

    @app.get('/options-api/v1/audit/export')
    async def export_audit(query: AuditQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await export_list(service.repository, user.username, query, 'audit')
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get("/options-api/v1/operations/diagnostics")
    async def export_diagnostics(round_id: Identifier | None = None, user=Depends(get_current_user)):
        report = await diagnostic_report(service, user.username, workers, round_id)
        return Response(canonical_bytes(report), media_type='application/json', headers={
            'Content-Disposition':'attachment; filename="options-diagnostics.json"', 'Cache-Control':'no-store'})

    @app.get("/options-api/v1/audit/{sequence}")
    async def read_audit(sequence: int, user=Depends(get_current_user)):
        require(0 < sequence <= 2**53 - 1, "QUERY_CURSOR_INVALID", "Audit sequence must be a positive safe integer.")
        return await audit_detail(service.repository, user.username, sequence)

    @app.get("/options-api/v1/calendar")
    async def list_calendar(query: CalendarQuery = Depends(), user=Depends(get_current_user)):
        return await calendar_page(service.repository, user.username, query)

    @app.get('/options-api/v1/calendar/export')
    async def export_calendar(query: CalendarQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await export_list(service.repository, user.username, query, 'calendar')
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get("/options-api/v1/baskets/{basket_id}/calendar")
    async def get_calendar(basket_id: str, trade_date: date | None = None, user=Depends(get_current_user)):
        return await calendar_details(service, basket_id, user.username, trade_date)

    @app.get("/options-api/v1/baskets/{basket_id}/preflight")
    async def preflight(basket_id: Identifier, feed: Literal['OPRA', 'INDICATIVE'] | None = None, user=Depends(get_current_user)):
        from .preflight import basket_preflight
        return await basket_preflight(service, basket_id, user.username, feed=feed)

    @app.post('/options-api/v1/baskets/{basket_id}/plans/broker-preview')
    async def broker_preview(basket_id:Identifier,request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
        from ati_shared_sdk.common.options.canonical import digest
        command=await body(request,ReviewPlan)
        require(command.spec.basket_id==basket_id,'PLAN_SOURCE_CHANGED','Preview belongs to another basket.')
        current=await service.check_plan_source(command.spec,user.username,model_policy=command.model_policy)
        require(current['resource_version']==command.expected_version and current.get('draft') is not None
            and current['draft']['spec']==command.spec.model_dump(mode='json'),'PLAN_DRAFT_CHANGED','Save the exact draft before native preview.')
        from .plan_binding import bind_execution_plan
        runtime_spec = await bind_execution_plan(service, command.spec)
        runtime_policy = command.model_policy
        if runtime_policy is not None:
            from ati_shared_sdk.common.options.contract import content_hash
            runtime_policy = runtime_policy.model_copy(update={'spec_hash':content_hash('OptionExecutionSpec',runtime_spec.model_dump(mode='json'))})
        identity=digest([user.username,basket_id,key])
        result=await service.risk.broker_preview(OptionEntryRequest(context=runtime_spec.execution_target,spec=runtime_spec,
            command_id='preview_'+identity,round_id='preview_round_'+identity,order_group_id='preview_group_'+identity,
            intent_id='preview_intent_'+identity,assessment_phase='PLAN_REVIEW',model_policy=runtime_policy))
        await service.guard.guard(runtime_spec.execution_target)
        return result

    @app.get("/options-api/v1/baskets/{basket_id}/workspace")
    async def workspace(basket_id: str, plan_id: str, user=Depends(get_current_user)):
        return await workspace_page(service, basket_id, user.username, plan_id)

    @app.get("/options-api/v1/baskets/{basket_id}/market/history")
    async def market_history(basket_id: str, query: ChartHistoryQuery = Depends(), user=Depends(get_current_user)):
        return await history_page(service, basket_id, user.username, query)

    @app.get("/options-api/v1/baskets/{basket_id}/market/events")
    async def market_events(basket_id: str, plan_id: Identifier | None = None, draft_version: int | None = Query(default=None, ge=1), follow: bool = True, user=Depends(get_current_user)):
        spec, market = await frozen_market(service, basket_id, user.username, plan_id, draft_version)
        return StreamingResponse(quote_events(service, basket_id, user.username, plan_id, spec, market, user.expires_at, follow=follow, draft_version=draft_version),
            media_type="text/event-stream", headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})

    @app.get("/options-api/v1/baskets/{basket_id}/fees/pending")
    async def pending_fees(basket_id: str, cursor: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=100), fill_id: Identifier | None = None, user=Depends(get_current_user)):
        return await service.pending_fees(basket_id, user.username, cursor, limit, fill_id)

    @app.post("/options-api/v1/baskets/{basket_id}/fees/allocate")
    async def allocate_fee(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.allocate_fee(basket_id, await body(request, ReviewFee), user.username, key)

    @app.post("/options-api/v1/baskets/{basket_id}/plans/preview")
    async def review(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        payload = await body(request, ReviewPlan)
        require(payload.spec.basket_id == basket_id, "BASKET_CHANGED", "URL and plan basket differ.")
        return await service.review(payload, user.username, key)

    @app.post('/options-api/v1/baskets/{basket_id}/plans/preparation')
    async def prepare_plan(basket_id: Identifier, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .plan_preparation import review_preparation
        payload=await body(request,PreparePlan)
        require(payload.spec.basket_id==basket_id,'BASKET_CHANGED','URL and prepared plan differ.')
        return await review_preparation(service,payload,user.username,key)

    def proposer():
        require(service.proposals is not None, "PROPOSALS_UNCONFIGURED", "Local Market proposal configuration is required.")
        return service.proposals

    @app.get("/options-api/v1/proposal-templates")
    async def proposal_templates(user=Depends(get_current_user)):
        from ati_shared_sdk.common.options.plan_profiles import PLAN_PROFILES, profile_pin
        return {"items": [{"pin": T01_PIN, "content": T01}]+[dict(pin=profile_pin(key),content=value) for key,value in PLAN_PROFILES.items()],
                "model_reason_codes": ["MODEL_INPUT_MISSING"]}

    @app.post("/options-api/v1/baskets/{basket_id}/draft")
    async def save_draft(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        payload = await body(request, SaveDraft)
        require(payload.spec.basket_id == basket_id, "BASKET_CHANGED", "URL and draft basket differ.")
        return await proposer().save_draft(payload, user.username, key)

    @app.get('/options-api/v1/baskets/{basket_id}/algorithm-options')
    async def algorithm_choices(basket_id: str, proposal_id: str | None = None, user=Depends(get_current_user)):
        from .algorithm_selection import algorithm_options
        return await algorithm_options(service,basket_id,user.username,proposal_id)

    @app.get('/options-api/v1/algorithm-providers')
    async def price_algorithm_providers(user=Depends(get_current_user)):
        from ati_shared_sdk.common.options.algorithm_providers import providers
        return providers('OPTIONS_TRADING')

    @app.post('/options-api/v1/baskets/{basket_id}/algorithm-price-advice')
    async def algorithm_price_advice(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .algorithm_pricing import GexPriceAdvice, create
        return await create(service,basket_id,await body(request,GexPriceAdvice),user.username,key)

    @app.get('/options-api/v1/baskets/{basket_id}/algorithm-price-advice/{result_id}')
    async def read_algorithm_price_advice(basket_id: str, result_id: str, user=Depends(get_current_user)):
        from .algorithm_pricing import read
        return await read(service.repository,basket_id,user.username,result_id)

    @app.get('/options-api/v1/baskets/{basket_id}/control-commands/{original_command_id}')
    async def control_command_receipt(basket_id: str, original_command_id: str, user=Depends(get_current_user)):
        from .repository import row,checked
        async with service.repository.sessions() as session:
            await service.repository.basket(session,basket_id,user.username)
            identity=service.repository.operation_id(basket_id,user.username,original_command_id)
            retained=await row(session,"SELECT kind,receipt,receipt_hash FROM option_local_operation WHERE operation_id=:id AND basket_id=:basket",dict(id=identity,basket=basket_id))
            if retained is None:return dict(state='UNKNOWN',receipt=None)
            require(retained['kind'] in {'REPRICE','REVISE_PRICES'},'CONTROL_COMMAND_INVALID','This command is not a price control.')
            return dict(state='ACCEPTED',receipt=checked(retained['receipt'],retained['receipt_hash']))

    @app.post('/options-api/v1/baskets/{basket_id}/algorithm-recommendation')
    async def algorithm_advice(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .algorithm_selection import RecommendAlgorithm,recommend_algorithm
        return await recommend_algorithm(service,basket_id,await body(request,RecommendAlgorithm),user.username,key)

    @app.post("/options-api/v1/baskets/{basket_id}/workspace/estimate")
    async def workspace_estimate(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .workspace_estimates import WorkspaceEstimate, estimate_workspace
        return await estimate_workspace(service,basket_id,await body(request,WorkspaceEstimate),user.username,key)

    @app.get("/options-api/v1/baskets/{basket_id}/plans/defaults")
    async def recommended_plan_defaults(basket_id: str, user=Depends(get_current_user)):
        from .plan_defaults import plan_defaults
        return await plan_defaults(service,basket_id,user.username)

    @app.post("/options-api/v1/baskets/{basket_id}/plans/save")
    async def save_plan(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await save_preferences(service,basket_id,await body(request,PlanPreferences),user.username,key,publish=True)

    @app.post("/options-api/v1/baskets/{basket_id}/preferences")
    async def preferences(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await save_preferences(service, basket_id, await body(request, PlanPreferences), user.username, key)

    @app.post("/options-api/v1/baskets/{basket_id}/proposals", status_code=202)
    async def proposals(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        result = await proposer().generate(basket_id, await body(request, CreateProposal), user.username, key)
        return result["job"]

    @app.post("/options-api/v1/baskets/{basket_id}/research-proposals", status_code=202)
    async def research_proposals(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        payload = await body(request, CreateResearchProposal)
        result = await proposer().generate(basket_id, payload.proposal, user.username, key, research_inputs=payload.model_inputs)
        return result["job"]

    @app.post("/options-api/v1/baskets/{basket_id}/server-research-proposals", status_code=202)
    async def server_research_proposals(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .model_inputs import CreateServerResearchProposal
        payload = await body(request, CreateServerResearchProposal)
        result = await proposer().generate(basket_id,payload.proposal,user.username,key,server_request=payload)
        return result["job"]

    @app.get("/options-api/v1/proposal-jobs/{proposal_id}")
    async def proposal_job(proposal_id: str, user=Depends(get_current_user)):
        result = await proposer().get(proposal_id, user.username)
        return {"job": result["job"], "result": result}

    @app.get("/options-api/v1/proposals/{proposal_id}")
    async def get_proposal(proposal_id: str, user=Depends(get_current_user)):
        return await proposer().get(proposal_id, user.username)

    @app.post("/options-api/v1/baskets/{basket_id}/proposals/{proposal_id}/adopt")
    async def adopt_proposal(basket_id: str, proposal_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await proposer().adopt(basket_id, proposal_id, await body(request, AdoptProposal), user.username, key)

    @app.post("/options-api/v1/baskets/{basket_id}/plans/confirm")
    async def confirm(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.confirm(basket_id, await body(request, ConfirmPlan), user.username, key)

    @app.post("/options-api/v1/baskets/{basket_id}/start", status_code=202)
    async def start(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.start(basket_id, await body(request, StartBasket), user.username, key)

    @app.post("/options-api/v1/baskets/{basket_id}/grants/daily-first", status_code=201)
    async def approve_daily(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.approve_daily(basket_id, await body(request, StartBasket), user.username, key)

    @app.get("/options-api/v1/grants/{grant_id}")
    async def grant_details(grant_id: str, user=Depends(get_current_user)):
        return await service.grants.get(grant_id, user.username)

    @app.post("/options-api/v1/baskets/{basket_id}/stop")
    async def stop_entries(basket_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.stop_entries(basket_id, await body(request, StopEntries), user.username, key)

    @app.get("/options-api/v1/rounds/{round_id}")
    async def round_details(round_id: str, user=Depends(get_current_user)):
        return await round_detail(service, round_id, user.username)

    @app.get("/options-api/v1/rounds/{round_id}/control-context")
    async def round_control_context(round_id: str, user=Depends(get_current_user)):
        return await read_round(service, round_id, user.username, fresh=True)

    @app.post('/options-api/v1/rounds/{round_id}/retire-unsent')
    async def retire_unsent(round_id:Identifier,request:Request,user=Depends(get_current_user),key=Depends(command_id)):
        from .unsent_retirement import retire
        require(bool(set(user.roles)&{'admin','super_admin'}),'SERVICE_SCOPE_DENIED','Only an administrator may retire an expired unsent entry.')
        return await retire(service,round_id,await body(request,RetireUnsent),user.username,key)

    @app.get("/options-api/v1/rounds/{round_id}/execution")
    async def round_execution(round_id: Identifier, query: ExecutionQuery = Depends(), user=Depends(get_current_user)):
        return await execution_page(service, round_id, user.username, query)

    @app.get('/options-api/v1/rounds/{round_id}/execution/export')
    async def export_round_execution(round_id: Identifier, query: ExecutionQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await execution_export(service, round_id, user.username, query)
        return Response('\ufeff'+content, media_type='text/csv', headers=headers)

    @app.get('/options-api/v1/rounds/{round_id}/execution/groups/{group_id}/identity')
    async def round_order_identity(round_id: Identifier, group_id: Identifier, user=Depends(get_current_user)):
        return await execution_identity(service,round_id,user.username,group_id)

    @app.get("/options-api/v1/rounds/{round_id}/reconciliation")
    async def round_reconciliation(round_id: Identifier, query: RoundEvidenceQuery = Depends(), user=Depends(get_current_user)):
        return await reconciliation_page(service,round_id,user.username,query=query)

    @app.get('/options-api/v1/rounds/{round_id}/reconciliation/export')
    async def export_reconciliation(round_id: Identifier, query: RoundEvidenceQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await round_export(service,round_id,user.username,query,'reconciliation')
        return Response('\ufeff'+content,media_type='text/csv',headers=headers)

    @app.get("/options-api/v1/rounds/{round_id}/lifecycle-review")
    async def lifecycle_review(round_id: str, event_ref: str = Query(pattern="^[0-9a-f]{64}$"),user=Depends(get_current_user)):
        return await review_lifecycle(service,round_id,user.username,event_ref)

    @app.post("/options-api/v1/rounds/{round_id}/lifecycle-review/allocate",status_code=202)
    async def lifecycle_allocate(round_id: str,request: Request,user=Depends(get_current_user),key=Depends(command_id)):
        return await allocate_lifecycle(service,round_id,await body(request,ReviewLifecycle),user.username,key)

    @app.get("/options-api/v1/rounds/{round_id}/lifecycle")
    async def round_lifecycle(round_id: Identifier, query: RoundEvidenceQuery = Depends(), user=Depends(get_current_user)):
        return await lifecycle_page(service,round_id,user.username,query=query)

    @app.get('/options-api/v1/rounds/{round_id}/lifecycle/export')
    async def export_lifecycle(round_id: Identifier, query: RoundEvidenceQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await round_export(service,round_id,user.username,query,'lifecycle')
        return Response('\ufeff'+content,media_type='text/csv',headers=headers)

    @app.get('/options-api/v1/rounds/{round_id}/delivery-lots')
    async def round_delivery_lots(round_id: Identifier, query: RoundEvidenceQuery = Depends(), user=Depends(get_current_user)):
        return await delivery_page(service,round_id,user.username,query=query)

    @app.get('/options-api/v1/rounds/{round_id}/delivery-lots/export')
    async def export_delivery_lots(round_id: Identifier, query: RoundEvidenceQuery = Depends(), user=Depends(get_current_user)):
        content, headers = await round_export(service,round_id,user.username,query,'deliveries')
        return Response('\ufeff'+content,media_type='text/csv',headers=headers)

    @app.post('/options-api/v1/rounds/{round_id}/delivery-close', status_code=202)
    async def round_delivery_close(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .delivery_views import CloseDelivery, close_delivery
        return await close_delivery(service, round_id, await body(request, CloseDelivery), user.username, key)

    @app.get("/options-api/v1/rounds/{round_id}/lifecycle/{sequence}")
    async def round_lifecycle_receipt(round_id: str, sequence: int, user=Depends(get_current_user)):
        require(0<sequence<=2**53-1,"QUERY_CURSOR_INVALID","A positive safe lifecycle sequence is required.")
        return await lifecycle_page(service,round_id,user.username,sequence=sequence)

    @app.post("/options-api/v1/rounds/{round_id}/cancel", status_code=202)
    async def cancel_round(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.cancel(round_id, await body(request, CancelRound), user.username, key)

    @app.post('/options-api/v1/rounds/{round_id}/recover-connection')
    async def recover_round_connection(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await recover_connection(service, round_id, await body(request, RecoverRoundConnection), user.username, key)

    @app.post("/options-api/v1/rounds/{round_id}/close", status_code=202)
    async def close_round(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.control(round_id, await body(request, CloseRound), user.username, key, "CLOSE")

    @app.post('/options-api/v1/rounds/{round_id}/overnight-review')
    async def carry_review(round_id: str, user=Depends(get_current_user)):
        from .round_views import review_carry
        return await review_carry(service, round_id, user.username)

    @app.post('/options-api/v1/rounds/{round_id}/carry', status_code=202)
    async def carry_approve(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.control(round_id, await body(request, CarryRound), user.username, key, 'CARRY')

    @app.post("/options-api/v1/rounds/{round_id}/tighten", status_code=202)
    async def tighten_round(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.control(round_id, await body(request, TightenRound), user.username, key, "TIGHTEN")

    @app.post("/options-api/v1/rounds/{round_id}/revise-prices", status_code=202)
    async def revise_round_prices(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        from .controls import RevisePricesRound
        return await service.control(round_id, await body(request, RevisePricesRound), user.username, key, "REVISE_PRICES")

    @app.post("/options-api/v1/rounds/{round_id}/reprice", status_code=202)
    async def reprice_round(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.control(round_id, await body(request, RepriceRound), user.username, key, "REPRICE")

    @app.post("/options-api/v1/rounds/{round_id}/emergency-close", status_code=202)
    async def emergency_round(round_id: str, request: Request, user=Depends(get_current_user), key=Depends(command_id)):
        return await service.control(round_id, await body(request, EmergencyRound), user.username, key, "EMERGENCY")

    @app.get("/options-api/v1/rounds/{round_id}/writer")
    async def round_writer(round_id: str, user=Depends(get_current_user)):
        return await service.writer(round_id, user.username)

    @app.get("/options-api/v1/controls/{control_id}")
    async def control_details(control_id: str, user=Depends(get_current_user)):
        return await service.controls.get(control_id, user.username)

    from .mcp_api import install_mcp
    install_mcp(app)
    return app



