"""Private option evidence API. Browser bodies cannot supply financial facts."""

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field, ValidationError, field_validator

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, account_key
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.http_errors import option_error_response


async def authenticate(request: Request):
    auth = getattr(request.app.state, "options_service_auth", None)
    if auth is None:
        raise OptionDomainError("SERVICE_AUTH_UNCONFIGURED", "Options service authentication is not configured.", status=503)
    principal = auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options", "orders", "risk"}))
    request.state.audit_caller_service = principal
    return principal


router = APIRouter(prefix="/internal/options/v1/accounts/{account_id}", tags=["options-account"], dependencies=[Depends(authenticate)])


def service(request: Request):
    result = getattr(request.app.state, "option_account_service", None)
    if result is None:
        raise OptionDomainError("ACCOUNT_EVIDENCE_UNAVAILABLE", "Option account evidence storage is unavailable.", status=503)
    return result


def query_target(account_id: str, execution_target: str = Query(pattern=r"^[0-9a-f]{64}$"),
                 profile_id: str = Query(min_length=1, max_length=128), expected_generation: str = Query(pattern=r"^[1-9][0-9]*$"),
                 broker: str = Query(min_length=1,max_length=128,pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"), environment: Literal["PAPER", "LIVE"] = Query()) -> ExecutionTarget:
    try:
        target = ExecutionTarget(account_id=account_id, broker=broker, environment=environment,
            profile_id=profile_id, expected_generation=int(expected_generation))
    except (ValidationError, ValueError) as exc:
        raise OptionDomainError("ACCOUNT_CONTEXT_INVALID", "A complete execution target is required.") from exc
    require(account_key(target) == execution_target, "EXECUTION_TARGET_CHANGED", "Account URL and execution target differ.")
    return target


class SnapshotRequest(EvidenceModel):
    context: ExecutionTarget
    max_age_ms: int = Field(ge=1, le=5000)
    refresh: bool
    include_positions: Literal[True]
    include_open_orders: Literal[True]

    @field_validator("include_positions", "include_open_orders", mode="before")
    @classmethod
    def complete_snapshot_only(cls, value):
        require(value is True, "ACCOUNT_REQUEST_INVALID", "Account snapshots must include positions and open orders.")
        return value


async def parse_snapshot_request(request: Request, account_id: str) -> SnapshotRequest:
    try:
        payload = SnapshotRequest.model_validate(strict_json_loads(await request.body()))
    except ValidationError as exc:
        raise OptionDomainError("ACCOUNT_REQUEST_INVALID", "Snapshot request does not match the strict account contract.") from exc
    require(payload.context.account_id == account_id, "EXECUTION_TARGET_CHANGED", "Account URL and request context differ.")
    return payload


@router.get("/capabilities")
async def capabilities(request: Request, target: ExecutionTarget = Depends(query_target)):
    return await service(request).capabilities(target)


_snapshot_schema = SnapshotRequest.model_json_schema()
_snapshot_schema["properties"]["context"] = _snapshot_schema.pop("$defs")["ExecutionTarget"]


@router.post("/snapshots", openapi_extra={"requestBody": {"required": True, "content": {
    "application/json": {"schema": _snapshot_schema},
}}})
async def snapshots(request: Request, account_id: str):
    payload = await parse_snapshot_request(request, account_id)
    request.state.audit_snapshot_refresh = payload.refresh
    return await service(request).snapshot(payload.context, refresh=payload.refresh, max_age_ms=payload.max_age_ms)


@router.get("/positions")
async def positions(request: Request, target: ExecutionTarget = Depends(query_target),
                    contract_id: str | None = None, basket_id: str | None = None,
                    cursor: str | None = None, limit: int = Query(default=100, ge=1, le=200)):
    evidence = await service(request).snapshot(target, refresh=False)
    page_key = digest([evidence["checkpoint"], contract_id, basket_id])
    offset = 0
    if cursor:
        key, _, raw_offset = cursor.partition(":")
        require(key == page_key and raw_offset.isascii() and raw_offset.isdigit(),
                "ACCOUNT_CURSOR_STALE", "Position cursor belongs to different evidence or filters.")
        offset = int(raw_offset)
    lots = evidence["ownership"]["lots"]
    diffs = {row["contract_id"]: row for row in evidence["position_diffs"]}
    rows = []
    for position in sorted(evidence["observation"]["positions"], key=lambda row: row["contract"]["contract_id"]):
        identity = position["contract"]["contract_id"]
        owned = [lot for lot in lots if lot["contract_id"] == identity and (basket_id is None or lot["basket_id"] == basket_id)]
        if (contract_id is not None and contract_id != identity) or (basket_id is not None and not owned):
            continue
        rows.append({**position, "ownership_refs": owned, "reconciliation": diffs[identity]})
    require(offset <= len(rows), "ACCOUNT_CURSOR_STALE", "Position cursor is outside this snapshot.")
    page = rows[offset:offset + limit]
    return {"positions": page, "next_cursor": f"{page_key}:{offset + limit}" if offset + limit < len(rows) else None,
        "execution_target": target.model_dump(mode="json"), "checkpoint": evidence["checkpoint"], "complete": evidence["complete"],
        "quality_reasons": evidence["blocking_reasons"], "unresolved_positions": evidence["observation"]["unresolved_positions"]}


@router.get("/lifecycle-events")
async def lifecycle_events(request: Request, target: ExecutionTarget = Depends(query_target),
                           after_cursor: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=200)):
    return await service(request).activities(target, cursor=after_cursor, limit=limit)


@router.post("/lifecycle/flex/import")
async def import_flex_statement(request: Request, account_id: str):
    from ati_shared_sdk.common.options.flex import read_flex_upload
    request.app.state.options_service_auth.authenticate(request.headers.get("authorization"), allowed=frozenset({"options"}))
    require(not request.query_params, "FLEX_FILE_INVALID", "Statement imports have no query overrides.")
    try:
        upload = await read_flex_upload(request.stream())
    except ValidationError as exc:
        raise OptionDomainError("FLEX_FILE_INVALID", "A scoped original XML file and hash are required.") from exc
    require(upload.context.account_id == account_id, "EXECUTION_TARGET_CHANGED", "Account URL and statement target differ.")
    return await service(request).import_flex_statement(upload)


@router.get("/reconciliations/{checkpoint}")
async def reconciliation(checkpoint: str, request: Request, target: ExecutionTarget = Depends(query_target)):
    return await service(request).checkpoint(target, checkpoint)


@router.get("/fees")
async def fees(request: Request, target: ExecutionTarget = Depends(query_target),
               after_cursor: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=200)):
    return await service(request).fees(target, cursor=after_cursor, limit=limit)
