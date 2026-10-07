"""Read current close authority for the Orders service."""

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget

router = APIRouter(prefix="/internal/options/v1/close-intents", tags=["option-close-permits"])


@router.get("/{intent_id}/permit")
async def permit(intent_id: str, request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    require(auth is not None, "SERVICE_AUTH_UNCONFIGURED", "Close permits require service authentication.")
    auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"orders"}))
    fields = {"execution_target", "account_id", "profile_id", "expected_generation", "broker", "environment", "close_permit_id"}
    require(set(request.query_params) == fields and all(len(request.query_params.getlist(key)) == 1 for key in fields)
            and not await request.body(), "PROTECTION_REQUEST_INVALID", "A single complete context and permit ID are required.")
    values = dict(request.query_params)
    identity, key = values.pop("close_permit_id"), values.pop("execution_target")
    require(0 < len(intent_id) <= 128 and 0 < len(identity) <= 128 and values["expected_generation"].isascii()
            and values["expected_generation"].isdigit() and not values["expected_generation"].startswith("0")
            and len(values["expected_generation"]) <= 16, "PROTECTION_REQUEST_INVALID", "Invalid permit identity or generation.")
    try:
        values["expected_generation"] = int(values["expected_generation"])
        target = ExecutionTarget.model_validate(values)
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError("PROTECTION_REQUEST_INVALID", "A complete execution context is required.") from exc
    require(account_key(target) == key, "EXECUTION_TARGET_CHANGED", "Account and context hash differ.")
    repository = getattr(request.app.state, "option_protection_repository", None)
    require(repository is not None, "PROTECTION_STORAGE_UNAVAILABLE", "Protection storage is unavailable.")
    return await repository.close_permit(intent_id, identity, target)
