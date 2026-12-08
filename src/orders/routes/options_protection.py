"""Risk-only protection snapshot from the existing Orders financial authority."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery, ProtectionTerminalRequest, ProtectionReplacementRequest

router = APIRouter(prefix="/internal/options/v1/order-groups", tags=["option-protection-evidence"])


@router.post('/retire-expired-unsent')
async def retire_expired_unsent(request: Request):
    from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
    from ..options_expired_unsent import retire
    auth=getattr(request.app.state,'options_service_auth',None)
    require(auth is not None,'SERVICE_AUTH_UNCONFIGURED','Recovery requires explicit service authentication.')
    auth.authenticate(request.headers.get('authorization'),allowed=frozenset({'risk'}))
    require(not request.query_params,'DISPATCH_REQUEST_INVALID','No query overrides are accepted.')
    command=OptionOrderGroupCommand.model_validate(strict_json_loads(await request.body()))
    service=getattr(request.app.state,'option_group_service',None)
    require(service is not None,'OPTION_DISPATCH_UNAVAILABLE','Orders dispatch service is required.')
    return await retire(service,command)

@router.post('/identity')
async def order_identity(request: Request):
    from ati_shared_sdk.common.options.order_identity import OrderIdentityQuery
    auth=getattr(request.app.state,'options_service_auth',None)
    require(auth is not None,'SERVICE_AUTH_UNCONFIGURED','Order identity requires service authentication.')
    auth.authenticate(request.headers.get('authorization'),allowed=frozenset({'options'}))
    require(not request.query_params,'ORDER_IDENTITY_REQUEST_INVALID','Order identity accepts no query overrides.')
    try:
        query=OrderIdentityQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('ORDER_IDENTITY_REQUEST_INVALID','A complete original group scope is required.') from exc
    service=getattr(request.app.state,'option_ownership_service',None)
    require(service is not None,'OWNERSHIP_STORAGE_UNAVAILABLE','Orders ownership service is unavailable.')
    return await service.order_identity(query)


@router.post("/research-snapshot")
async def research_snapshot(request: Request):
    from ati_shared_sdk.common.options.research_evidence import RESEARCH_GROUP_HISTORY_MEDIA_TYPE

    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Research evidence requires service authentication.")
    include_history = request.headers.get('accept') == RESEARCH_GROUP_HISTORY_MEDIA_TYPE
    roles = frozenset({"options"} if include_history else {"options", "risk"})
    auth.authenticate(request.headers.get("authorization"), allowed=roles)
    require(not request.query_params, "RESEARCH_REQUEST_INVALID", "Research snapshot accepts no query overrides.")
    try:
        query = ProtectionOrdersQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("RESEARCH_REQUEST_INVALID", "A complete research scope is required.") from exc
    service = getattr(request.app.state, "option_ownership_service", None)
    require(service is not None, "OWNERSHIP_STORAGE_UNAVAILABLE", "Orders ownership service is unavailable.")
    if include_history:
        return await service.research_snapshot(query, include_group_history=True)
    return await service.research_snapshot(query)


@router.post("/protection-snapshot")
async def snapshot(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Protection evidence requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Protection snapshot does not accept query overrides.")
    try:
        query = ProtectionOrdersQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete protection scope is required.") from exc
    service = getattr(request.app.state, "option_ownership_service", None)
    require(service is not None, "OWNERSHIP_STORAGE_UNAVAILABLE", "Orders ownership service is unavailable.")
    return await service.protection_snapshot(query)


@router.post("/terminal-reconciliation")
async def reconcile(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Terminal reconciliation requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Reconciliation accepts no query overrides.")
    try:
        command = ProtectionTerminalRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete protection scope and writer are required.") from exc
    service = getattr(request.app.state, "option_terminal_service", None)
    require(service is not None, "TERMINAL_RECONCILIATION_UNAVAILABLE", "Orders terminal reconciliation is unavailable.")
    return await service.reconcile(command)


@router.post("/replacement-reconciliation")
async def replacement(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Replacement reconciliation requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Replacement accepts no query overrides.")
    try:
        command = ProtectionReplacementRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "An exact prior group and Guardian scope are required.") from exc
    service = getattr(request.app.state, "option_terminal_service", None)
    require(service is not None, "TERMINAL_RECONCILIATION_UNAVAILABLE", "Orders reconciliation is unavailable.")
    return await service.replacement(command)


async def recovery_request(request, model):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Recovery requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"risk"}))
    require(not request.query_params, "PROTECTION_REQUEST_INVALID", "Recovery accepts no query overrides.")
    try:
        command = model.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete recovery scope is required.") from exc
    service = getattr(request.app.state, "option_terminal_service", None)
    require(service is not None, "RECOVERY_UNAVAILABLE", "Orders recovery storage is unavailable.")
    return service, command


@router.post("/protection-recoveries/query")
async def recoveries(request: Request):
    from ati_shared_sdk.common.options.recovery import OptionRecoveryQuery
    from ..options_recovery import pending
    service, command = await recovery_request(request, OptionRecoveryQuery)
    return await pending(service, command.context)


@router.post("/protection-recoveries/activate")
async def activate_recovery(request: Request):
    from ati_shared_sdk.common.options.recovery import OptionRecoveryActivate
    from ..options_recovery import activate, pending
    service, command = await recovery_request(request, OptionRecoveryActivate)
    notices = await pending(service, command.context)
    notice = next((item for item in notices.items if item.recovery_id == command.recovery_id), None)
    require(notice is not None, "RECOVERY_NOT_FOUND", "No active recovery exists for this account.")
    groups = getattr(request.app.state, "option_group_service", None)
    require(groups is not None and groups.risk is not None, "PROTECTION_UNAVAILABLE", "Orders must independently read Risk recovery state.")
    details = await groups.risk.get(notice.protection_session_id, command.context)
    return await activate(service, command, details)


@router.post("/allocation-reconciliation")
async def reconcile_allocations(request: Request):
    service, command = await recovery_request(request, ProtectionTerminalRequest)
    return await service.reconcile_allocations(command)
