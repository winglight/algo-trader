from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from src.server.routes.cloud_gateway import (
    cloud_gateway_url_from_request,
    cloud_session_headers_from_request,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/cloud/issues", tags=["cloud-issues"])
compat_router = APIRouter(prefix="/api/cloud/issues", tags=["cloud-issues"], include_in_schema=False)


class IssueReportRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    source: str = "local-main"
    ticketType: str | None = "issue"
    feedbackTopic: str | None = None
    origin: str | None = "user_submitted"
    categorySystem: str | None = "local-main"
    categoryModule: str | None = None
    categoryPage: str | None = None
    priority: str | None = "runtime"
    page: str
    action: str
    message: str
    frontendError: str | None = None
    backendError: str | None = None
    consoleTrace: str | None = None
    backendTrace: str | None = None
    request: dict[str, Any] = Field(default_factory=dict)
    response: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)


async def submit_cloud_issue(
    payload: IssueReportRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    gateway_url = cloud_gateway_url_from_request(request)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **cloud_session_headers_from_request(request),
    }
    if "cookie" not in headers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cloud session is not configured; sync cloud authorization before submitting issues",
        )
    body = payload.model_dump(by_alias=True)
    body["source"] = body.get("source") or "local-main"
    context = body.setdefault("context", {})
    context.setdefault("localUser", getattr(user, "username", None))
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(f"{gateway_url}/cloud/issues", json=body, headers=headers)
    except httpx.RequestError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=response.text)
    data = response.json()
    return data if isinstance(data, dict) else {"issue": data}


router.post("", summary="Submit a local frontend issue to cloud platform")(submit_cloud_issue)
compat_router.post("", summary="Submit a local frontend issue to cloud platform")(submit_cloud_issue)
