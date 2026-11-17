import asyncio
import json
import time
import httpx
import pytest
from fastapi import FastAPI
from src.agent_sessions.channel import AgentHub
from src.agent_sessions.passive_http import PassiveHttpInference
from src.agent_sessions.repository import AgentError


def test_websocket_disconnect_cannot_fail_a_pending_http_inference():
    from src.agent_sessions.channel import AgentConnection

    async def check():
        hub = AgentHub(object())
        binding = {"installationId": "target", "environmentId": "env"}

        def verify(*args):
            return dict(
                agentInstallationId="device", agentDeviceGeneration="gen", exp=time.time() + 120
            )

        nonce = hub.passive_http.challenge(binding)["challenge"]
        receipt = hub.passive_http.open(nonce, {}, binding, "codex", "device", verify)
        session = hub.passive_http.authenticate(
            "AgentInference " + receipt["token"], binding, "codex", "device"
        )
        task = asyncio.create_task(
            hub.passive_http.request(
                binding, "codex", "device", [{"role": "user", "content": "fixture"}], 60
            )
        )
        await asyncio.sleep(0)
        packet = await hub.passive_http.claim(session, wait=0)
        incoming = asyncio.Queue()

        async def send(packet):
            pass

        async def close():
            pass

        peer = AgentConnection(
            object(),
            incoming.get,
            send,
            close,
            {
                "agentInstallationId": "device",
                "agentDeviceGeneration": "gen",
                "targetInstallationId": "target",
            },
            {"provider": "codex", "passiveInference": True},
        )
        peer.reader = asyncio.create_task(peer._read())
        await peer.close()
        assert not task.done(), "A WebSocket cannot own the HTTP request future"
        hub.passive_http.complete(session, packet["id"], {"text": "result after disconnect"})
        assert await task == {"text": "result after disconnect"}

    asyncio.run(check())


def test_peer_refresh_preserves_a_request_and_fences_changed_bindings():
    async def check():
        now = [time.time()]
        hub = PassiveHttpInference(clock=lambda: now[0])
        binding = {"installationId": "target", "environmentId": "env"}

        def verify(*args):
            return dict(agentInstallationId="device", agentDeviceGeneration="gen", exp=now[0] + 120)

        def session():
            nonce = hub.challenge(binding)["challenge"]
            result = hub.open(nonce, {}, binding, "codex", "device", verify)
            return hub.authenticate("AgentInference " + result["token"], binding, "codex", "device")

        peer = session()
        task = asyncio.create_task(
            hub.request(binding, "codex", "device", [{"role": "user", "content": "fixture"}], 60)
        )
        await asyncio.sleep(0)
        first = await hub.claim(peer, wait=0)
        assert first
        now[0] += 11
        second_peer = session()
        second = await hub.claim(second_peer, wait=0)
        assert second == first and not task.done()
        with pytest.raises(AgentError):
            hub.complete(
                dict(second_peer, binding={"installationId": "other"}),
                first["id"],
                {"text": "wrong owner"},
            )
        assert hub.complete(second_peer, first["id"], {"text": "fixture"}) == {"accepted": True}
        assert hub.complete(second_peer, first["id"], {"text": "fixture"}) == {"accepted": True}
        assert await task == {"text": "fixture"}
        with pytest.raises(AgentError, match="AGENT_HTTP_REQUEST_GONE"):
            hub.complete(second_peer, first["id"], {"text": "fixture"})
        with pytest.raises(AgentError, match="AGENT_HTTP_SESSION_EXPIRED"):
            hub.authenticate("Bearer local-jwt", binding, "codex", "device")

    asyncio.run(check())


def test_http_worker_requires_nonce_bound_proof_and_selected_device(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    from ati_shared_sdk.common.product_grants import encode
    from ati_shared_sdk.common.agent_session_grants import sign_peer
    from src.server.routes import agent

    key = Ed25519PrivateKey.generate()
    private = encode(
        key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
    )
    public = encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    monkeypatch.setenv("ATI_AGENT_REVERSE_ENABLED", "true")
    monkeypatch.setenv("ATI_PRODUCT_GRANT_PUBLIC_KEYS", json.dumps({"fixture": public}))
    binding = dict(
        installationId="target",
        environmentId="env",
        bindingGeneration="generation",
        tenantId="tenant",
        userId="owner",
        leaseId="lease",
    )

    async def credentials(request):
        return binding, {}, "codex", "device"

    monkeypatch.setattr(agent, "credentials", credentials)
    app = FastAPI()
    app.state.agent_session_hub = AgentHub(object())
    app.include_router(agent.router)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://backend"
        ) as client:
            nonce = (await client.get("/agent/inference/challenge")).json()["challenge"]
            now = int(time.time())
            proof = sign_peer(
                dict(
                    iss="ati-cloud-platform",
                    aud="ati-agent-session-peer",
                    purpose="agent-session-v2",
                    iat=now,
                    nbf=now,
                    exp=now + 120,
                    targetInstallationId="target",
                    targetEnvironmentId="env",
                    targetBindingGeneration="generation",
                    tenantId="tenant",
                    userId="owner",
                    agentInstallationId="device",
                    agentEnvironmentId="device-env",
                    agentDeviceGeneration="gen",
                    challenge=nonce,
                ),
                private_key=private,
                key_id="fixture",
            )
            response = await client.post(
                "/agent/inference/session", json={"challenge": nonce, "certificate": proof}
            )
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert response.json()["token"].startswith("aip_")
            assert (
                await client.post(
                    "/agent/inference/session", json={"challenge": nonce, "certificate": proof}
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/agent/inference/claim", headers={"Authorization": "Bearer local-jwt"}
                )
            ).status_code == 401

    asyncio.run(check())
