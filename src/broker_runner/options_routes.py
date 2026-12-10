"""Strict, scoped read transport for the optional broker options extension."""

from fastapi import APIRouter, Request
import logging
from time import perf_counter

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerConnectionError, BrokerContractError
from algo_trader_broker_sdk.options import (
    ActivityQuery, BrokerOptionBinding, ContractPage, OptionActivityPage, OptionContextRequest,
    OptionContractQuery, OptionHistoryPage, OptionHistoryRequest, OptionMarketSnapshot,
    OptionReconciliation, OptionScope, QualificationBatch, QualificationRequest,
    ReconcileOptionsRequest, SnapshotRequest, OptionExecutionRequest, OrderPreview, option_from_payload,
)
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
from algo_trader_broker_sdk.options_account import OptionAccountPermissions, OptionAccountState
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarQuery
from ati_shared_sdk.common.broker.options_validation import nested, scope_of, validate_read_response
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.broker_journal import JournalQuery
from ati_shared_sdk.common.options.activity_backfill import ActivityBackfillRequest, ActivityInterpretRequest
from ati_shared_sdk.common.options.models import ExecutionTarget
from pydantic import ValidationError
from .options_context import RunnerOptionContext

router = APIRouter(prefix="/broker/options/v1", tags=["broker-options"])
READERS = frozenset({"account", "orders", "market"})
CONTEXT_READERS = READERS | frozenset({"options"})
LOGGER = logging.getLogger(__name__)
NATIVE_READ_RESOURCE_KINDS = frozenset({"ACCOUNT", "ACCOUNT_ACTIVITIES", "POSITIONS", "ORDERS",
    "OPTION_CONTRACTS", "ORDER_DETAIL", "OPTION_CONTRACT_DETAIL", "OPTION_HISTORY", "OTHER"})
WHAT_IF_CHECKS = (
    'IB preview requires current exact contract bindings',
    'IB preview connection or request expired',
    'IB preview did not return one unambiguous what-if response',
    'IB what-if response rejected the exact order',
    'IB what-if response changed its account or order',
    'IB preview changed the qualified option',
    'IB preview changed the exact combo vector',
)


def _log_native_read_failure(method, exc):
    kind = exc.details.get('resource_kind')
    if not isinstance(kind, str) or kind not in NATIVE_READ_RESOURCE_KINDS:
        kind = 'OPTION_HISTORY' if method == 'option_history' else 'UNKNOWN'
    error_type = exc.details.get('error_type', type(exc).__name__)
    if method == 'option_history' and isinstance(exc.__cause__, TimeoutError):
        error_type = 'TimeoutError'
    LOGGER.warning('Native option operation unavailable: method=%s resource_kind=%s error_type=%s status_code=%s',
        method, kind, error_type, exc.details.get('status_code'))
    return kind


def _native_contract_failure(parsed, method, exc):
    if method == 'option_calendar':
        reason = exc.details.get('calendar_reason')
        if reason == 'OPTION_CALENDAR_DATE_UNAVAILABLE':
            return OptionDomainError(reason, 'The broker supplied no option calendar coverage for the requested date.', status=422)
        if reason == 'OPTION_CALENDAR_DATE_AMBIGUOUS':
            return OptionDomainError(reason, 'The broker supplied multiple option calendar entries for the requested date.', status=422)
        if reason == 'OPTION_CALENDAR_TIMEZONE_UNAVAILABLE':
            return OptionDomainError(reason, 'The broker supplied no supported explicit timezone for this option calendar.', status=422)
    codes = exc.details.get('broker_error_codes')
    if method == 'preview_option_order':
        check = next((name for name in WHAT_IF_CHECKS if str(exc).startswith(name)), 'OTHER')
        broker_codes = [code for code in codes if type(code) is int] if isinstance(codes, list) else []
        LOGGER.warning('Native option what-if failed check=%s broker_codes=%s', check, broker_codes)
    if (method == 'preview_option_order' and type(parsed) is OptionExecutionRequest
            and exc.details.get('provider_id') == 'IBKR'
            and exc.details.get('operation') == 'OPTION_WHAT_IF'
            and type(codes) is list and codes and all(type(code) is int and code == 201 for code in codes)):
        phase = exc.details.get('position_effect')
        if phase in ('OPEN', 'CLOSE') and parsed.legs and all(leg.position_effect == phase for leg in parsed.legs):
            return OptionDomainError(f'BROKER_{phase}_WHAT_IF_REJECTED_201',
                f'IB rejected the hypothetical {phase} what-if (phase={phase}_WHAT_IF, broker_code=201). '
                'This is a preview rejection, not an actual OPEN or CLOSE order rejection.', status=502)
    if method == 'preview_option_order':
        return OptionDomainError('BROKER_OPTIONS_CONTRACT_INVALID',
            'Native option what-if preview failed. Inspect the retained original broker evidence; '
            'the failure has not been classified as a CLOSE fee rejection.', status=502)
    return OptionDomainError('BROKER_OPTIONS_CONTRACT_INVALID', str(exc), status=502)


@router.post('/reference-inputs/read')
async def reference_inputs(request: Request):
    from ati_shared_sdk.common.options.reference_collection import LocalReferenceQuery
    from .options_references import read_references
    runtime = _authorize(request, frozenset({'market'}))
    require(not request.query_params, 'OPTIONS_CONTRACT_INVALID', 'Reference reads do not accept query overrides.')
    try:
        query = LocalReferenceQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('OPTIONS_CONTRACT_INVALID', 'Reference request requires the local account, symbol and expiry.') from exc
    return await read_references(getattr(request.app.state, 'option_reference_collector', None), runtime, query)


def _authorize(request, allowed):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Options service authentication is unavailable.", status=503)
    auth.authenticate(request.headers.get("authorization"), allowed=allowed)
    runtime = getattr(request.app.state, "option_context", None)
    if runtime is None:
        raise OptionDomainError("OPTION_CONTEXT_UNAVAILABLE", "Verified option connection registry is unavailable.", status=503)
    return runtime


async def _parse(request, cls):
    try:
        return option_from_payload(cls, strict_json_loads(await request.body()))
    except BrokerContractError as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", str(exc)) from exc


async def _invoke(request, request_type, response_type, method, *, allowed=READERS):
    runtime = _authorize(request, allowed)
    parsed = await _parse(request, request_type)
    return await read_native(request.app, runtime, parsed, response_type, method)


async def read_native(app, runtime, parsed, response_type, method):
    scope = scope_of(parsed)
    try:
        active, verified = await runtime.current_account(scope)
        if isinstance(parsed, SnapshotRequest) and parsed.purpose == 'ENTRY':
            require(await runtime.recovery_context(scope) is None, 'RECOVERY_REDUCE_ONLY',
                    'Recovered option scopes cannot supply entry quotes.')
        for binding in nested(parsed, BrokerOptionBinding):
            require(binding.account_scope == scope.account and binding.environment == scope.environment and binding.adapter_id == active.adapter_id,
                    "EXECUTION_TARGET_CHANGED", "Request binding belongs to another execution target.")
        # This is an internal call with a registry-verified native reference;
        # caller JSON is never permitted to supply this binding object.
        active.bind_option_account(verified)
        dispatch = getattr(app.state, "option_dispatch_service", None)
        lifecycle = getattr(app.state, "option_lifecycle_archive", None)
        normalizer = getattr(runtime, "normalizer", None)
        from src.broker_adapters.options import state_extension
        extension = state_extension(active)
        native_options = {}
        if lifecycle is not None:
            target = ExecutionTarget(broker=verified.broker, environment=scope.environment.upper(), account_id=scope.account,
                profile_id=scope.profile_id, expected_generation=scope.expected_generation)
            async def resolve_contract(native, symbol):
                try:
                    return await normalizer._resolve(target, active.adapter_id, native, symbol)
                except OptionDomainError:
                    raise BrokerContractError('Native lifecycle needs retained exact qualification') from None
            native_options = extension.read_kwargs(lifecycle,scope,method,resolve_contract if normalizer is not None else None)
        async def retain_lifecycle(raw):
            return await lifecycle.retain(scope, raw)
        if method in {"option_capabilities", "option_account_permissions"} and isinstance(runtime, RunnerOptionContext):
            result = await runtime.capability_read(scope, permissions=method == "option_account_permissions")
        elif method == "option_calendar" and getattr(runtime, "calendar_rules", None) is not None and runtime.calendar_rules.has_scope(verified.broker, scope.account, scope.environment.upper()):
            result = await runtime.calendar_with_rules(parsed)
        elif method == "reconcile_options" and dispatch is not None:
            async def resolve_order(client_order_id):
                return await dispatch.repository.native_request(scope, client_order_id)
            result = await active.reconcile_options(parsed, resolve_order=resolve_order)
        elif method == "option_lifecycle_events" and lifecycle is not None:
            result = await active.option_lifecycle_events(parsed, retain_evidence=retain_lifecycle, **native_options)
        elif method == "option_account_state" and lifecycle is not None:
            result = await active.option_account_state(parsed, retain_lifecycle=retain_lifecycle, **native_options)
        else:
            result = await getattr(active, method)(parsed)
        checked, _ = await runtime.guard(scope)
        require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed while reading option evidence.")
        try:
            result = option_from_payload(response_type, dataclass_to_payload(result))
        except BrokerContractError as exc:
            raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Broker returned an invalid options response.", status=502) from exc
        validate_read_response(parsed, result, adapter_id=active.adapter_id)
        if isinstance(result, OptionAccountState):
            if not (all(item.provider_id == verified.broker for item in result.cash_executions or ()) and
                    (result.stock_inventory is None or result.stock_inventory.provider_id == verified.broker)):
                raise OptionDomainError("BROKER_ACCOUNT_PROVENANCE_MISMATCH",
                    "Native account facts differ from the registry-verified provider.", status=502)
        normalizer = getattr(runtime, "normalizer", None)
        if isinstance(result, QualificationBatch) and normalizer is not None:
            target = ExecutionTarget(broker=verified.broker, environment=scope.environment.upper(), account_id=scope.account,
                profile_id=scope.profile_id, expected_generation=scope.expected_generation)
            changed = await normalizer.save_qualifications(target, parsed, result, active.adapter_id)
            # A refreshed qualification clock cannot resolve a different raw
            # execution. Only a worker that has drained this verified account
            # and adapter can take responsibility for its native events.
            worker = getattr(app.state, "option_activity_worker", None)
            if changed or worker is None or worker.replay_scope != (
                    scope.execution_target, target.profile_id, active.adapter_id):
                await normalizer.replay(active, target)
            await runtime.guard(scope)
        return dataclass_to_payload(result)
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc
    except BrokerConnectionError as exc:
        # Keep provider status/type visible to diagnose a failed read. Never
        # log request payloads, credentials, URLs or native response bodies.
        kind = _log_native_read_failure(method, exc)
        if method == 'option_history' and exc.details.get('operation') == 'OPTION_SESSION_VOLUME':
            raise OptionDomainError('OPTION_SESSION_VOLUME_TIMEOUT', str(exc), status=504) from exc
        message = f"Broker native read is unavailable (resource_kind={kind})."
        if method == 'option_history' and isinstance(exc.__cause__, TimeoutError):
            message = 'Broker native option history timed out before the read completed (resource_kind=OPTION_HISTORY).'
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", message, status=503) from exc
    except BrokerContractError as exc:
        raise _native_contract_failure(parsed, method, exc) from exc


@router.post("/context")
async def context(request: Request):
    runtime = _authorize(request, READERS)
    parsed = await _parse(request, OptionContextRequest)
    try:
        return dataclass_to_payload(await runtime.establish(parsed))
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Broker connection is unavailable.", status=503) from exc
    except BrokerContractError as exc:
        raise OptionDomainError("BROKER_OPTIONS_CONTRACT_INVALID", str(exc), status=502) from exc


@router.post("/guard")
async def guard(request: Request):
    runtime = _authorize(request, CONTEXT_READERS)
    scope = await _parse(request, OptionScope)
    try:
        await runtime.guard(scope)
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Broker connection is unavailable.", status=503) from exc
    except BrokerContractError as exc:
        raise OptionDomainError("BROKER_OPTIONS_CONTRACT_INVALID", str(exc), status=502) from exc
    return {"scope": dataclass_to_payload(scope), "verified": True}


@router.post("/context/current")
async def current_context(request: Request):
    runtime = _authorize(request, CONTEXT_READERS)
    require(not request.query_params and strict_json_loads(await request.body()) == {},
            "OPTIONS_CONTRACT_INVALID", "Current context does not accept selection overrides.")
    target = await runtime.current_target()
    require(target is not None, "OPTION_CONTEXT_REQUIRED", "Select and connect an option broker account in the main account page.")
    return target.model_dump(mode="json")


@router.post('/context/recovery')
async def recover_context(request: Request):
    from ati_shared_sdk.common.options.connection_recovery import OptionConnectionRecovery
    runtime = _authorize(request, frozenset({'options'}))
    require(not request.query_params, 'OPTIONS_CONTRACT_INVALID', 'Recovery accepts only its exact context body.')
    try:
        parsed = OptionConnectionRecovery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('OPTIONS_CONTRACT_INVALID', 'Complete original and current contexts are required.') from exc
    return (await runtime.recover(parsed)).model_dump(mode='json')


@router.post('/context/recovery/read')
async def read_recovery_context(request: Request):
    runtime = _authorize(request, CONTEXT_READERS)
    scope = await _parse(request, OptionScope)
    receipt = await runtime.recovery_context(scope)
    return {'recovery': receipt.model_dump(mode='json') if receipt is not None else None}


async def _admission_fence(request, *, enforce):
    _authorize(request, frozenset({"risk"}) if enforce else frozenset({"risk", "orders"}))
    require(not request.query_params, "OPTIONS_CONTRACT_INVALID", "Admission enforcement does not accept query overrides.")
    try:
        target = ExecutionTarget.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "A complete execution context is required.") from exc
    control = getattr(request.app.state, "admission_control", None)
    require(control is not None, "ADMISSION_WRITERS_INCOMPLETE", "Runner write enforcement is not installed.")
    return (await control.fence(target, enforce=enforce)).model_dump(mode="json")


@router.post("/admission/enforce")
async def enforce_admission(request: Request):
    return await _admission_fence(request, enforce=True)


@router.post("/admission/status")
async def admission_status(request: Request):
    return await _admission_fence(request, enforce=False)


@router.post("/cash/qualify")
async def cash_qualification(request: Request):
    from ati_shared_sdk.common.options.cash_exposure import CashQualificationRequest
    from .cash_qualification import qualify_cash_stock
    runtime = _authorize(request, frozenset({"orders"}))
    require(not request.query_params, "OPTIONS_CONTRACT_INVALID", "Qualification does not accept query overrides.")
    try:
        parsed = CashQualificationRequest.model_validate(strict_json_loads(await request.body()))
        return (await qualify_cash_stock(runtime, parsed)).model_dump(mode="json")
    except ValidationError as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "A scoped stock qualification is required.") from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Broker connection is unavailable.", status=503) from exc
    except (BrokerContractError, KeyError, TypeError, ValueError) as exc:
        raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", "Native stock qualification is invalid.", status=502) from exc


@router.post("/capabilities")
async def capabilities(request: Request):
    return await _invoke(request, OptionScope, OptionCapabilities, "option_capabilities")


@router.post("/contracts/query")
async def contracts(request: Request):
    return await _invoke(request, OptionContractQuery, ContractPage, "list_option_contracts", allowed=frozenset({"market"}))


@router.post("/account/permissions")
async def account_permissions(request: Request):
    return await _invoke(request, OptionScope, OptionAccountPermissions, "option_account_permissions", allowed=frozenset({"account"}))


@router.post("/account/state")
async def account_state(request: Request):
    return await _invoke(request, OptionScope, OptionAccountState, "option_account_state", allowed=frozenset({"account"}))


@router.post('/account/display')
async def account_display(request: Request):
    runtime = _authorize(request, frozenset({'options'}))
    scope = await _parse(request, OptionScope)
    started = perf_counter()
    try:
        active, binding = await runtime.current_account(scope)
        read = getattr(active, 'option_account_display', None)
        if not callable(read):
            raise OptionDomainError('ACCOUNT_DISPLAY_UNAVAILABLE', 'Current option account display is unavailable.', status=503)
        active.bind_option_account(binding)
        broker_started = perf_counter()
        observation = await read(scope)
        broker_ms = (perf_counter() - broker_started) * 1000
        checked, _ = await runtime.guard(scope)
        require(checked is active, 'EXECUTION_TARGET_CHANGED', 'Account changed during the read.')
    except BrokerConnectionError as exc:
        raise OptionDomainError('BROKER_CONNECTION_UNAVAILABLE', 'Current broker account data is unavailable.', status=503) from exc
    except BrokerContractError as exc:
        raise _native_contract_failure(scope, 'option_account_display', exc) from exc
    runner_ms = (perf_counter() - started) * 1000
    LOGGER.info('Option account display runner_ms=%.1f broker_ms=%.1f', runner_ms, broker_ms)
    return dict(observation=observation, timing_ms=dict(runner=round(runner_ms), broker=round(broker_ms)))


@router.post("/contracts/qualify")
async def qualify(request: Request):
    return await _invoke(request, QualificationRequest, QualificationBatch, "qualify_option_contracts", allowed=frozenset({"market"}))


@router.post("/snapshots")
async def snapshots(request: Request):
    return await _invoke(request, SnapshotRequest, OptionMarketSnapshot, "option_snapshot", allowed=frozenset({"market"}))


@router.post("/history")
async def history(request: Request):
    return await _invoke(request, OptionHistoryRequest, OptionHistoryPage, "option_history", allowed=frozenset({"market"}))


@router.post("/calendar")
async def calendar(request: Request):
    return await _invoke(request, OptionCalendarQuery, OptionCalendar, "option_calendar", allowed=frozenset({"market"}))


@router.post("/reconciliation")
async def reconciliation(request: Request):
    return await _invoke(request, ReconcileOptionsRequest, OptionReconciliation, "reconcile_options", allowed=frozenset({"account", "orders"}))


@router.post("/orders/preview")
async def preview_order(request: Request):
    return await _invoke(request, OptionExecutionRequest, OrderPreview, "preview_option_order", allowed=frozenset({"risk", "orders"}))


@router.post("/lifecycle/query")
async def lifecycle(request: Request):
    return await _invoke(request, ActivityQuery, OptionActivityPage, "option_lifecycle_events", allowed=frozenset({"account"}))


@router.post("/lifecycle/flex/import")
async def import_flex_statement(request: Request):
    from ati_shared_sdk.common.options.flex import read_flex_upload
    runtime = _authorize(request, frozenset({"account"}))
    require(not request.query_params, "FLEX_FILE_INVALID", "Flex import has no query overrides.")
    try:
        upload = await read_flex_upload(request.stream())
    except ValidationError as exc:
        raise OptionDomainError("FLEX_FILE_INVALID", "A scoped original XML file and hash are required.") from exc
    scope = RunnerOptionContext.scope(upload.context)
    try:
        active, verified = await runtime.current_account(scope)
        from src.broker_adapters.options import state_extension
        extension = state_extension(active)
        archive = getattr(request.app.state, "option_lifecycle_archive", None)
        normalizer = getattr(runtime, "normalizer", None)
        require(archive is not None and normalizer is not None, "FLEX_STORAGE_UNAVAILABLE", "Flex imports require durable source and qualification storage.")
        active.bind_option_account(verified)
        async def retain(raw):
            return await archive.retain(scope, raw)
        async def resolve(native, symbol):
            try:
                return await normalizer._resolve(upload.context, active.adapter_id, native, symbol)
            except OptionDomainError:
                raise BrokerContractError("Flex lifecycle needs retained exact qualification") from None
        store = extension.statement_store(archive,scope)
        await active.import_option_flex_statement(scope, upload.raw_bytes(), retain_evidence=retain,
            resolve_contract=resolve, flex_state=store)
        checked, _ = await runtime.guard(scope)
        require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed while importing the statement.")
        return (await store.receipt(upload.file_hash)).model_dump(mode="json")
    except BrokerContractError as exc:
        raise OptionDomainError("FLEX_FILE_INVALID", str(exc)) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Verified native connection is unavailable.", status=503) from exc


@router.post("/lifecycle/flex/coverage")
async def flex_coverage(request: Request):
    from ati_shared_sdk.common.options.flex import FlexCoverageQuery
    runtime = _authorize(request, frozenset({"account"}))
    require(not request.query_params, "FLEX_COVERAGE_INVALID", "Coverage has no query overrides.")
    try:
        query = FlexCoverageQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("FLEX_COVERAGE_INVALID", "Use a scoped native account and bounded report dates.") from exc
    scope = RunnerOptionContext.scope(query.context)
    try:
        active, verified = await runtime.current_account(scope)
        from src.broker_adapters.options import state_extension
        extension = state_extension(active)
        archive = getattr(request.app.state, "option_lifecycle_archive", None)
        require(archive is not None, "FLEX_STORAGE_UNAVAILABLE", "Durable statement storage is unavailable.")
        active.bind_option_account(verified)
        result = await extension.statement_store(archive,scope).coverage(query)
        checked, _ = await runtime.guard(scope)
        require(checked is active, "EXECUTION_TARGET_CHANGED", "Adapter changed while reading coverage.")
        return result.model_dump(mode="json")
    except BrokerContractError as exc:
        raise OptionDomainError("FLEX_COVERAGE_INVALID", str(exc)) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Verified native connection is unavailable.", status=503) from exc


@router.post("/events/query")
async def journal_events(request: Request):
    runtime = _authorize(request, frozenset({"orders", "account"}))
    try:
        query = JournalQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "A complete scoped journal query is required.") from exc
    journal = getattr(request.app.state, "option_journal", None)
    if journal is None:
        raise OptionDomainError("OPTION_JOURNAL_UNAVAILABLE", "Durable broker evidence storage is unavailable.", status=503)
    try:
        # Native callbacks and the recovery worker normalize retained frames.
        # A page reader must not replay an entire pending batch before it can
        # observe already committed events. The journal validates the exact
        # independently observed scope; reconnecting cannot revoke a read of
        # those immutable facts. Executing operations retain runtime guards.
        result = await journal.page(query)
        from .options_identity import identity_page
        result = await identity_page(journal, runtime.active_adapter(), result)
        return result.model_dump(mode="json")
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Broker connection is unavailable.", status=503) from exc
    except BrokerContractError as exc:
        raise OptionDomainError("BROKER_OPTIONS_CONTRACT_INVALID", str(exc), status=502) from exc


@router.post("/activities/backfill")
async def activity_backfill(request: Request):
    runtime = _authorize(request, frozenset({"orders", "account"}))
    try:
        parsed = ActivityBackfillRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "A complete bounded activity scan is required.") from exc
    collector = getattr(request.app.state, "option_activity_backfill", None)
    if collector is None:
        raise OptionDomainError("OPTION_JOURNAL_UNAVAILABLE", "Durable activity acquisition is unavailable.", status=503)
    try:
        return (await collector.collect(parsed, runtime)).model_dump(mode="json")
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Broker activity source is unavailable.", status=503) from exc
    except BrokerContractError as exc:
        raise OptionDomainError("BROKER_OPTIONS_CONTRACT_INVALID", str(exc), status=502) from exc


@router.post("/activities/interpret")
async def activity_interpret(request: Request):
    runtime = _authorize(request, frozenset({"orders", "account"}))
    try:
        parsed = ActivityInterpretRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("OPTIONS_CONTRACT_INVALID", "A complete bounded activity replay is required.") from exc
    interpreter = getattr(request.app.state, "option_activity_interpreter", None)
    if interpreter is None:
        raise OptionDomainError("OPTION_JOURNAL_UNAVAILABLE", "Durable activity interpretation is unavailable.", status=503)
    try:
        return (await interpreter.replay(parsed, runtime)).model_dump(mode="json")
    except BrokerCapabilityError as exc:
        raise OptionDomainError(exc.code, str(exc), status=409) from exc
    except BrokerConnectionError as exc:
        raise OptionDomainError("BROKER_CONNECTION_UNAVAILABLE", "Broker activity source is unavailable.", status=503) from exc
    except BrokerContractError as exc:
        raise OptionDomainError("BROKER_OPTIONS_CONTRACT_INVALID", str(exc), status=502) from exc


@router.post('/plans/bind')
async def bind_economic_plan(request: Request):
    from .option_plan_binding import bind_plan
    runtime = _authorize(request, frozenset({'options'}))
    try:
        from ati_shared_sdk.common.options.models import OptionPlanSpec
        plan = OptionPlanSpec.model_validate(strict_json_loads(await request.body()))
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError('OPTIONS_CONTRACT_INVALID', 'An economic option plan without execution selectors is required.') from exc
    return (await bind_plan(request.app, runtime, plan)).model_dump(mode='json')


@router.post('/contracts/bind-economic')
async def bind_economic_contracts(request: Request):
    from .option_plan_binding import resolve_bindings
    from ati_shared_sdk.common.options.models import EconomicLeg
    from ati_shared_sdk.common.options.account_evidence import EvidenceModel
    from pydantic import Field

    class Query(EvidenceModel):
        legs: list[EconomicLeg] = Field(min_length=1, max_length=8)

    runtime = _authorize(request, frozenset({'options'}))
    try:
        query = Query.model_validate(strict_json_loads(await request.body()))
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError('OPTIONS_CONTRACT_INVALID', 'Economic option legs without execution selectors are required.') from exc
    _, bindings, caps = await resolve_bindings(request.app, runtime, query.legs)
    return {'bindings': [binding.model_dump(mode='json') for binding in bindings],
            'capabilities': dataclass_to_payload(caps)}
