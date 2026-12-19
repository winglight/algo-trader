"""Authenticated native Studio MCP client. No alternate research execution path."""

from __future__ import annotations
import json
from uuid import uuid4
import httpx


class StudioMCPError(ValueError):
    pass


class ReportStudioClient:
    def __init__(self, spec_service, request_headers, *, transport=None):
        self.service = spec_service
        self.headers = self.service._cloud_authorization_headers_for_request(request_headers)
        # A host can delegate the current user's resource-bound Studio OAuth
        # credential. Keep it request-only; never put credentials in task JSON.
        delegated = (request_headers or {}).get("x-ati-studio-authorization")
        self.delegated = bool(delegated)
        if delegated:
            if not delegated.startswith("Bearer mcp_") or delegated.startswith(
                "Bearer mcp_refresh_"
            ):
                raise StudioMCPError("STUDIO_RESOURCE_TOKEN_REQUIRED")
            self.headers = {"authorization": delegated}
        self.url = self.service._require_cloud_base_url().rstrip("/") + "/strategy-studio/mcp"
        self.transport = transport

    async def rpc(self, method, params=None):
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=55,
                headers={
                    **self.headers,
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-06-18",
                },
            ) as client:
                response = await client.post(
                    self.url,
                    json={
                        "jsonrpc": "2.0",
                        "id": uuid4().hex,
                        "method": method,
                        "params": params or {},
                    },
                )
        except httpx.HTTPError as exc:
            raise StudioMCPError("STUDIO_UNAVAILABLE") from exc
        if response.status_code in {401, 403}:
            raise StudioMCPError("STUDIO_USER_AUTHORIZATION_REQUIRED")
        if response.status_code != 200:
            raise StudioMCPError("STUDIO_MCP_UNAVAILABLE")
        try:
            body = response.json()
            if "error" in body:
                raise StudioMCPError("STUDIO_MCP_REQUEST_REJECTED")
            result = body["result"]
            if not isinstance(result, dict):
                raise StudioMCPError("STUDIO_MCP_PAYLOAD_INVALID")
            return result
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise StudioMCPError("STUDIO_MCP_PAYLOAD_INVALID") from exc

    async def call(self, name, arguments):
        if not self.delegated and name in {"research_study_get", "research_study_export_candidate", "research_campaign_list", "research_campaign_items", "research_item_get"}:
            # These owned reads share the exact current workspace controller
            # with MCP. Use the user's existing Gateway login for handoff,
            # rather than requiring a second resource OAuth credential.
            path=name.removeprefix("research_").replace("_","/")
            try:
                async with httpx.AsyncClient(transport=self.transport,timeout=55,headers=self.headers) as client:
                    response=await client.get(self.service._require_cloud_base_url().rstrip("/")+
                        "/strategy-studio/research/workspace/"+path,params=arguments)
            except httpx.HTTPError as exc:
                raise StudioMCPError("STUDIO_UNAVAILABLE") from exc
            if response.status_code in {401,403}:
                raise StudioMCPError("STUDIO_USER_AUTHORIZATION_REQUIRED")
            if response.status_code!=200:
                raise StudioMCPError("STUDIO_OWNED_READ_REJECTED")
            try:
                payload=response.json()
            except ValueError as exc:
                raise StudioMCPError("STUDIO_MCP_PAYLOAD_INVALID") from exc
            if not isinstance(payload,dict): raise StudioMCPError("STUDIO_MCP_PAYLOAD_INVALID")
            return payload
        result = await self.rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            # Preserve server-owned failure evidence, without assigning success.
            return {"ok": False, "mcpResult": result}
        structured = result.get("structuredContent")
        if structured is None:
            try:
                structured = json.loads(
                    next(block["text"] for block in result["content"] if block["type"] == "text")
                )
            except (KeyError, StopIteration, ValueError) as exc:
                raise StudioMCPError("STUDIO_MCP_PAYLOAD_INVALID") from exc
        return structured

    async def catalog(self):
        return await self.rpc("tools/list")

    async def audit(self, path, body=None, *, method=None):
        """Use the bound user's Gateway session and native original Audit endpoints."""
        if self.delegated:
            raise StudioMCPError("STUDIO_USER_AUTHORIZATION_REQUIRED")
        url = self.service._require_cloud_base_url().rstrip("/") + "/strategy-studio/research/" + path
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=80, headers=self.headers) as client:
                response = await client.request(method or ("POST" if body else "GET"), url, json=body)
            if response.status_code in {401,403}:
                raise StudioMCPError("STUDIO_USER_AUTHORIZATION_REQUIRED")
            if response.is_error:
                import re
                reason = response.json().get("detail")
                if isinstance(reason, dict):
                    reason = reason.get("code")
                if not isinstance(reason, str) or not re.fullmatch(r'[a-zA-Z_0-9]{2,90}', reason):
                    reason = str(response.status_code)
                raise StudioMCPError("AUDIT_" + reason.upper())
            return response.json()
        except httpx.HTTPError as exc:
            raise StudioMCPError("STUDIO_UNAVAILABLE") from exc
