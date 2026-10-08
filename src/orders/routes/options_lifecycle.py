"""Options service requests explicit attribution; Account supplies the facts."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationRequest, LifecycleAllocationQuery

router = APIRouter(prefix="/internal/options/v1/lifecycle", tags=["option-lifecycle"])


async def delivery_body(request, model):
    try:
        return model.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('DELIVERY_CLOSE_INVALID', 'A frozen delivery command or proof query is required.') from exc


@router.post('/delivery-close')
async def delivery_close(request: Request):
    from ati_shared_sdk.common.options.delivery_close import DeliveryCloseRequest
    from ..delivery_close import submit_delivery_close
    auth = getattr(request.app.state, 'options_service_auth', None)
    require(auth is not None, 'SERVICE_AUTH_UNCONFIGURED', 'Delivery exits require service authentication.')
    auth.authenticate(request.headers.get('authorization'), allowed=frozenset({'options'}))
    require(not request.query_params, 'DELIVERY_CLOSE_INVALID', 'Delivery exits accept no query overrides.')
    command = await delivery_body(request, DeliveryCloseRequest)
    lifecycle = getattr(request.app.state, 'option_lifecycle_service', None)
    orders = getattr(request.app.state, 'order_service', None)
    require(lifecycle is not None and orders is not None, 'DELIVERY_CLOSE_UNAVAILABLE', 'Delivery exit authorities are unavailable.')
    return await submit_delivery_close(lifecycle, orders, command)


@router.post('/delivery-close-result')
async def delivery_close_result(request: Request):
    from ati_shared_sdk.common.options.delivery_close import DeliveryCloseRequest
    from ..delivery_close import DeliveryCloseRepository
    auth = getattr(request.app.state, 'options_service_auth', None)
    require(auth is not None, 'SERVICE_AUTH_UNCONFIGURED', 'Delivery results require service authentication.')
    auth.authenticate(request.headers.get('authorization'), allowed=frozenset({'options'}))
    require(not request.query_params, 'DELIVERY_CLOSE_INVALID', 'Delivery results accept no query overrides.')
    command = await delivery_body(request, DeliveryCloseRequest)
    lifecycle = getattr(request.app.state, 'option_lifecycle_service', None)
    dispatch = getattr(request.app.state, 'exposure_dispatch_repository', None)
    require(lifecycle is not None and dispatch is not None, 'DELIVERY_CLOSE_UNAVAILABLE', 'Delivery exit authorities are unavailable.')
    await lifecycle.ownership.guard.guard(command.context)
    return await DeliveryCloseRepository(dispatch).receipt(command)


@router.post('/delivery-reduction')
async def delivery_reduction(request: Request):
    from ati_shared_sdk.common.options.cash_reduction import CashReductionQuery
    from ..delivery_close import DeliveryCloseRepository
    auth = getattr(request.app.state, 'options_service_auth', None)
    require(auth is not None, 'SERVICE_AUTH_UNCONFIGURED', 'Delivery proof requires service authentication.')
    auth.authenticate(request.headers.get('authorization'), allowed=frozenset({'risk'}))
    require(not request.query_params, 'DELIVERY_CLOSE_INVALID', 'Delivery proof accepts no query overrides.')
    query = await delivery_body(request, CashReductionQuery)
    lifecycle = getattr(request.app.state, 'option_lifecycle_service', None)
    dispatch = getattr(request.app.state, 'exposure_dispatch_repository', None)
    require(lifecycle is not None and dispatch is not None, 'DELIVERY_CLOSE_UNAVAILABLE', 'Delivery exit authorities are unavailable.')
    await lifecycle.ownership.guard.guard(query.context)
    return await DeliveryCloseRepository(dispatch).proof(query)


@router.post('/delivery-lots')
async def delivery_lots(request: Request):
    from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery
    auth=getattr(request.app.state,'options_service_auth',None)
    require(auth is not None,'SERVICE_AUTH_UNCONFIGURED','Delivery queries require service authentication.')
    auth.authenticate(request.headers.get('authorization'),allowed=frozenset({'options','risk','account'}))
    require(not request.query_params,'LIFECYCLE_REQUEST_INVALID','Delivery queries accept no overrides.')
    try:
        query=DeliveryLotQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError('LIFECYCLE_REQUEST_INVALID','A frozen round delivery query is required.') from exc
    service=getattr(request.app.state,'option_lifecycle_service',None)
    require(service is not None,'LIFECYCLE_ALLOCATION_UNAVAILABLE','Delivery ownership is unavailable.')
    return await service.delivery_lots(query)


@router.post("/query")
async def query(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Lifecycle queries require service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options", "account", "risk"}))
    require(not request.query_params, "LIFECYCLE_REQUEST_INVALID", "Lifecycle queries accept no overrides.")
    try:
        body = LifecycleAllocationQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("LIFECYCLE_REQUEST_INVALID", "A scoped lifecycle page query is required.") from exc
    service = getattr(request.app.state, "option_lifecycle_service", None)
    require(service is not None, "LIFECYCLE_ALLOCATION_UNAVAILABLE", "Lifecycle attribution is unavailable.")
    return await service.query(body)


@router.post("/allocate")
async def allocate(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Lifecycle attribution requires service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))
    require(not request.query_params, "LIFECYCLE_REQUEST_INVALID", "Attribution accepts no query overrides.")
    try:
        body = LifecycleAllocationRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("LIFECYCLE_REQUEST_INVALID", "An explicit event revision and lot allocation are required.") from exc
    service = getattr(request.app.state, "option_lifecycle_service", None)
    require(service is not None, "LIFECYCLE_ALLOCATION_UNAVAILABLE", "Lifecycle attribution is unavailable.")
    return await service.allocate(body)


@router.post("/review")
async def review(request: Request):
    from ati_shared_sdk.common.options.lifecycle_review import LifecycleReviewQuery
    auth=getattr(request.app.state,"options_service_auth",None)
    require(auth is not None,"SERVICE_AUTH_UNCONFIGURED","Lifecycle review requires service authentication.")
    auth.authenticate(request.headers.get("authorization"),allowed=frozenset({"options"}))
    require(not request.query_params,"LIFECYCLE_REQUEST_INVALID","Review accepts no query overrides.")
    try:
        query=LifecycleReviewQuery.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("LIFECYCLE_REQUEST_INVALID","An exact event and account are required.") from exc
    service=getattr(request.app.state,"option_lifecycle_service",None)
    require(service is not None,"LIFECYCLE_ALLOCATION_UNAVAILABLE","Lifecycle review is unavailable.")
    return await service.review(query)
