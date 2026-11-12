"""Optional product rights never replace native local trading permissions."""
import json
import os
from fastapi import HTTPException
from ati_shared_sdk.common.product_grants import verify_local_product, ProductGrantError
from .license import load_request_license_snapshot


async def require_product(request, product):
    try:
        keys = json.loads(os.environ.get('ATI_PRODUCT_GRANT_PUBLIC_KEYS', '{}'))
        if not isinstance(keys, dict) or not keys:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(503, detail={'code': 'PRODUCT_GRANT_TRUST_UNCONFIGURED'}) from None
    snapshot = await load_request_license_snapshot(request)
    try:
        return verify_local_product(snapshot, public_keys=keys, product=product)
    except ProductGrantError as exc:
        raise HTTPException(403, detail={'code': str(exc), 'product': product}) from None
