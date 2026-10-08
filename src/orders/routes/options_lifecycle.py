"""Options service requests explicit attribution; Account supplies the facts."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationRequest, LifecycleAllocationQuery

router = APIRouter(prefix="/internal/options/v1/lifecycle", tags=["option-lifecycle"])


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
