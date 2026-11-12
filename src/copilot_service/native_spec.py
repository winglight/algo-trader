"""Explicit native adoption via the existing authenticated core proxy."""
import httpx
from ati_shared_sdk.common.http_security import create_access_token
from .repository import CopilotError


class NativeSpecClient:
    def __init__(self,resolve_url,jwt_secret,*,transport=None):
        self.resolve_url,self.jwt_secret,self.transport=resolve_url,jwt_secret,transport

    async def adopt(self,payload,*,username,roles,expected_binding):
        base=await self.resolve_url()
        if not base:
            raise CopilotError('COPILOT_NATIVE_SPEC_UNAVAILABLE',503)
        token=create_access_token(username,secret=self.jwt_secret,expire_minutes=1,roles=roles)
        try:
            async with httpx.AsyncClient(base_url=base,transport=self.transport,timeout=90,trust_env=False) as client:
                response=await client.post('/spec/copilot/adoptions',headers={'Authorization':'Bearer '+token},
                    json=dict(payload,productBinding=expected_binding))
        except httpx.HTTPError:
            raise CopilotError('COPILOT_ADOPTION_OUTCOME_UNKNOWN',503) from None
        try:
            value=response.json() if 'application/json' in response.headers.get('content-type','') else None
        except ValueError:
            raise CopilotError('COPILOT_ADOPTION_OUTCOME_UNKNOWN',503) from None
        if response.status_code>=500:
            raise CopilotError('COPILOT_ADOPTION_OUTCOME_UNKNOWN',503)
        if not response.is_success:
            code=(value.get('detail') or {}).get('code') if isinstance(value,dict) and isinstance(value.get('detail'),dict) else None
            raise CopilotError(code or 'COPILOT_ADOPTION_REFUSED',response.status_code)
        if not isinstance(value,dict) or type(value.get('packageId')) is not int or type(value.get('versionId')) is not int:
            raise CopilotError('COPILOT_ADOPTION_OUTCOME_UNKNOWN',503)
        return value
