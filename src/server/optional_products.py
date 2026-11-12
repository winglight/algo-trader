"""Optional product rights never replace native local trading permissions."""
import json
import os
from fastapi import HTTPException
from ati_shared_sdk.common.product_grants import verify_local_product, ProductGrantError
from .license import load_request_license_snapshot


async def require_product(request, product, *, return_state=False):
    try:
        keys = json.loads(os.environ.get('ATI_PRODUCT_GRANT_PUBLIC_KEYS', '{}'))
        if not isinstance(keys, dict) or not keys:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(503, detail={'code': 'PRODUCT_GRANT_TRUST_UNCONFIGURED'}) from None
    snapshot = await load_request_license_snapshot(request)
    # Product admission must not reuse the manager's short display cache.
    # Keep the captured identity ceiling while observing current revocation.
    from ati_shared_sdk.common.license_state import LocalLicenseManager
    import asyncio
    manager=getattr(request.app.state,'license_manager',None)
    if isinstance(manager,LocalLicenseManager):
        await asyncio.to_thread(manager.invalidate_state_cache)
        latest=await asyncio.to_thread(manager.snapshot)
        def binding(state):
            lease=state.get('runtime_lease') or {}
            return [state.get('install_id'),state.get('environment_id'),lease.get('tenant_id'),lease.get('user_id'),lease.get('cloud_lease_id'),lease.get('binding_generation')]
        if binding(latest)!=binding(snapshot):
            raise HTTPException(403,detail={'code':'PRODUCT_GRANT_BINDING_CHANGED'})
        snapshot=latest
    try:
        claims=verify_local_product(snapshot, public_keys=keys, product=product)
        return (claims,snapshot) if return_state else claims
    except ProductGrantError as exc:
        raise HTTPException(403, detail={'code': str(exc), 'product': product}) from None
