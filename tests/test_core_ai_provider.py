"""Core settings work without the optional SPEC service and reject privilege bypass."""
import asyncio
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from ati_shared_sdk.common.http_security import get_current_user
from src.server.routes import ai, strategy_spec


class Provider:
    async def provider(self):
        return {"providerType": "openai", "model": "test-model", "configured": True}

    async def save_provider(self, value):
        return {"model": value.model, "configured": True}

    async def run(self, **kwargs):
        return SimpleNamespace(ok=True, text='{}', json_payload={}, error=None, duration_ms=1, model="test")


def app(roles=("admin",)):
    instance = FastAPI()
    instance.state.ai_provider_service = Provider()
    instance.dependency_overrides[get_current_user] = lambda: SimpleNamespace(roles=roles)
    instance.include_router(ai.router)
    instance.include_router(strategy_spec.router)
    instance.include_router(strategy_spec.compat_router)
    return instance


def test_new_and_legacy_settings_do_not_require_spec_discovery():
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
            for path in ("/ai/provider", "/api/ai/provider", "/api/spec/llm/provider"):
                result = await client.get(path)
                assert result.status_code == 200, result.text
                assert result.json()["configured"]
                assert result.headers["cache-control"] == "no-store"
            assert (await client.post("/api/spec/llm/provider/run", json={})).status_code == 404
            assert (await client.delete("/ai/provider")).status_code == 409
            result = await client.put("/ai/provider", json={"enabled": False})
            assert result.status_code == 422
    asyncio.run(check())


def test_settings_require_admin_and_validation_does_not_echo_credentials():
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(())), base_url="http://test") as client:
            assert (await client.get("/ai/provider")).status_code == 403
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
            result = await client.put("/ai/provider", json={"apiKey": "secret-marker", "unexpected": "secret-marker"})
            assert result.status_code == 422
            assert "secret-marker" not in result.text
    asyncio.run(check())


def test_internal_inference_rejects_browser_and_wrong_service_credentials(monkeypatch):
    import json
    monkeypatch.delenv("ATI_PRODUCT_GRANT_PUBLIC_KEYS",raising=False)
    monkeypatch.setenv("ATI_OPTIONS_SERVICE_TOKENS", json.dumps({"options": "o" * 32, "orders": "r" * 32}))
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
            for token, expected in (("browser-jwt", 401), ("r" * 32, 403), ("o" * 32, 503)):
                result = await client.post("/internal/ai/inference", headers={"authorization": "Bearer " + token}, json={"module": "options.test", "variables": {}})
                assert result.status_code == expected, result.text
    asyncio.run(check())


def test_optional_spec_service_cannot_be_a_second_configuration_writer():
    from src.strategy_spec_service.local_llm_api import router
    isolated = FastAPI()
    isolated.include_router(router)
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=isolated), base_url='http://spec') as client:
            for method, path, code in [('GET', '/spec/llm/provider', 410), ('PUT', '/spec/llm/provider', 410),
                                       ('DELETE', '/spec/llm/provider', 409), ('POST', '/spec/llm/provider/test', 410)]:
                result = await client.request(method, path, json={})
                assert result.status_code == code
                assert result.json()['detail']['settingsPath'] == '/api/ai/provider'
    asyncio.run(check())


def test_internal_inference_receipt_uses_the_exact_configuration_snapshot(monkeypatch):
    import json
    from src.ai_provider.provider import LocalLlmProviderConfig,LocalLlmService
    fields=('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')
    binding={field:'synthetic-'+field for field in fields}
    async def granted(*args,**kwargs):return binding
    monkeypatch.setattr('src.server.optional_products.require_product',granted)
    monkeypatch.setenv('ATI_OPTIONS_SERVICE_TOKENS',json.dumps({'copilot':'c'*32}))
    async def check():
        reads=[];used=[]
        async def config():
            reads.append(True)
            return LocalLlmProviderConfig('openai','fixture','https://synthetic.invalid','configured-fixture-model','synthetic-secret',True,30,revision=7,config_digest='a'*64)
        service=LocalLlmService(SimpleNamespace(get=config))
        async def chat(snapshot,**kwargs):used.append(snapshot);return '{}','native-response-model'
        service._chat=chat
        instance=app();instance.state.ai_provider_service=service
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=instance),base_url='http://core') as client:
            result=await client.post('/internal/ai/inference',headers={'Authorization':'Bearer '+'c'*32},json=dict(productBinding=binding,module='copilot.assessment',variables={}))
            assert result.status_code==200,result.text
            receipt=result.json()
            assert receipt['providerVersion']=='a'*64 and receipt['providerRevision']==7 and receipt['model']=='native-response-model'
            assert len(reads)==len(used)==1
            assert 'synthetic-secret' not in result.text
    asyncio.run(check())
