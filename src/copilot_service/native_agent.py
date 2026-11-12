"""Discover actual core-owned native session capabilities for the current user."""
import httpx
from ati_shared_sdk.common.http_security import create_access_token


class NativeAgentClient:
    def __init__(self,resolve_url,jwt_secret,*,transport=None):
        self.resolve_url,self.jwt_secret,self.transport=resolve_url,jwt_secret,transport

    async def capabilities(self,username,roles):
        base=await self.resolve_url()
        if not base:return dict(available=False,reasonCode='AGENT_CORE_UNAVAILABLE')
        token=create_access_token(username,secret=self.jwt_secret,expire_minutes=1,roles=roles)
        try:
            async with httpx.AsyncClient(base_url=base,transport=self.transport,timeout=10,trust_env=False) as client:
                reply=await client.get('/agent/capabilities',headers={'Authorization':'Bearer '+token})
            value=reply.json() if reply.status_code==200 and len(reply.content)<64000 else None
            if not isinstance(value,dict):return dict(available=False,reasonCode='AGENT_CAPABILITIES_UNAVAILABLE')
            return value
        except (ValueError,httpx.HTTPError):return dict(available=False,reasonCode='AGENT_CORE_UNAVAILABLE')
