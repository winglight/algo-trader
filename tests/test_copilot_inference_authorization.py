import asyncio
import httpx
from tests.test_core_ai_provider import app

def test_copilot_service_identity_requires_a_product_grant(monkeypatch):
    import json
    monkeypatch.setenv('ATI_OPTIONS_SERVICE_TOKENS', json.dumps({'copilot': 'c' * 32}))
    monkeypatch.delenv('ATI_PRODUCT_GRANT_PUBLIC_KEYS', raising=False)
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url='http://core') as client:
            result = await client.post('/internal/ai/inference', headers={'Authorization': 'Bearer ' + 'c' * 32}, json={'module': 'copilot.test', 'variables': {}})
            assert result.status_code == 503
            assert result.json()['detail']['code'] == 'PRODUCT_GRANT_TRUST_UNCONFIGURED'
    asyncio.run(check())


def test_copilot_inference_accepts_only_the_current_signed_binding(monkeypatch):
    import json
    import time
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    from ati_shared_sdk.common.product_grants import encode, sign_grant
    key = Ed25519PrivateKey.generate()
    private = encode(key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
    public = encode(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    monkeypatch.setenv('ATI_OPTIONS_SERVICE_TOKENS', json.dumps({'copilot': 'c' * 32}))
    monkeypatch.setenv('ATI_PRODUCT_GRANT_PUBLIC_KEYS', json.dumps({'fixture': public}))
    clock = int(time.time())
    claims = dict(iss='ati-cloud-platform', aud='ati-local-products', installationId='install', environmentId='env',
                  tenantId='tenant', userId='user', leaseId='lease', bindingGeneration='gen',
                  iat=clock, nbf=clock, exp=clock+60, features={'copilot': True, 'options': False})
    state = dict(install_id='install', environment_id='env', license_state='active', runtime_lease=dict(
        tenant_id='tenant', user_id='user', cloud_lease_id='lease', binding_generation='gen', license_status='active',
        product_grant=sign_grant(claims, private_key=private, key_id='fixture')))
    async def snapshot(request):
        return state
    monkeypatch.setattr('src.server.optional_products.load_request_license_snapshot', snapshot)
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url='http://core') as client:
            request = dict(headers={'Authorization': 'Bearer ' + 'c' * 32}, json={'module': 'copilot.test', 'variables': {},'productBinding':{field:claims[field] for field in ('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')}})
            assert (await client.post('/internal/ai/inference', **request)).status_code == 200
            state['runtime_lease']['binding_generation'] = 'new-owner'
            denied = await client.post('/internal/ai/inference', **request)
            assert denied.status_code == 403
            assert denied.json()['detail']['code'] == 'PRODUCT_GRANT_BINDING_CHANGED'
    asyncio.run(check())
