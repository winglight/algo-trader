"""Request-scoped passive inference; delivery never owns the model task."""

import asyncio
import secrets
import time
from uuid import uuid4
from .repository import AgentError, canonical, digest


class PassiveHttpInference:
    def __init__(self, *, clock=time.time):
        self.clock = clock
        self.challenges = {}
        self.sessions = {}
        self.devices = {}
        self.jobs = {}
        self.changed = asyncio.Event()
        self.closed = False

    def close(self):
        self.closed = True
        for job in self.jobs.values():
            if not job["future"].done():
                job["future"].set_exception(AgentError("AGENT_OUTCOME_UNKNOWN", 503))
        self.changed.set()

    def challenge(self, binding):
        if self.closed:
            raise AgentError("AGENT_SESSION_UNAVAILABLE", 503)
        now = self.clock()
        self.challenges = {k: v for k, v in self.challenges.items() if v["expires"] > now}
        if len(self.challenges) >= 256:
            raise AgentError("AGENT_BACKPRESSURE", 429)
        nonce = secrets.token_urlsafe(36)
        self.challenges[nonce] = dict(binding=dict(binding), expires=now + 30)
        return dict(
            challenge=nonce, target={k: binding[k] for k in ("installationId", "environmentId")}
        )

    def open(self, nonce, envelope, binding, model, selected, verify):
        pending = self.challenges.pop(nonce, None)
        if not pending or pending["expires"] <= self.clock() or pending["binding"] != binding:
            raise AgentError("AGENT_PEER_PROOF_REQUIRED", 403)
        proof = verify(envelope, binding, nonce)
        device = proof["agentInstallationId"]
        if selected and device != selected:
            raise AgentError("AGENT_SELECTED_DEVICE_BINDING_CHANGED", 403)
        now = self.clock()
        self.sessions = {k: v for k, v in self.sessions.items() if v["expires"] > now}
        if len(self.sessions) >= 256:
            raise AgentError("AGENT_BACKPRESSURE", 429)
        token = "aip_" + secrets.token_urlsafe(32)
        session = dict(
            device=device,
            generation=proof["agentDeviceGeneration"],
            binding=dict(binding),
            model=model,
            expires=min(proof["exp"], now + 120),
        )
        for job in self.jobs.values():
            if job["device"] == device and not job["future"].done():
                if (
                    job["binding"] != binding
                    or job["packet"]["model"] != model
                    or job["generation"] not in (None, session["generation"])
                ):
                    job["future"].set_exception(AgentError("PRODUCT_GRANT_BINDING_CHANGED", 403))
                elif job["generation"] is None:
                    job["generation"] = session["generation"]
        self.sessions[digest(token)] = session
        self.devices[device] = session
        self.changed.set()
        return dict(
            token=token,
            expiresAt=session["expires"],
            scope=digest([binding, device, session["generation"], model]),
        )

    def authenticate(self, header, binding, model, selected):
        token = (header or "").removeprefix("AgentInference ")
        session = (
            self.sessions.get(digest(token))
            if (header or "").startswith("AgentInference aip_")
            else None
        )
        if not session or session["expires"] <= self.clock():
            raise AgentError("AGENT_HTTP_SESSION_EXPIRED", 401)
        if (
            session["binding"] != binding
            or session["model"] != model
            or selected
            and selected != session["device"]
        ):
            raise AgentError("AGENT_SELECTED_DEVICE_BINDING_CHANGED", 403)
        if self.devices.get(session["device"], {}).get("generation") != session["generation"]:
            raise AgentError("AGENT_SELECTED_DEVICE_BINDING_CHANGED", 403)
        return session

    def known(self, device):
        return device in self.devices

    async def request(self, binding, model, device, messages, timeout):
        if self.closed:
            raise AgentError("AGENT_SESSION_UNAVAILABLE", 503)
        if sum(not j["future"].done() for j in self.jobs.values()) >= 32:
            raise AgentError("LOCAL_AGENT_BUSY", 503)
        identity = uuid4().hex
        packet = dict(
            id=identity,
            model=model,
            messages=messages,
            timeout=timeout,
            expiresAt=self.clock() + timeout,
        )
        if len(canonical(packet).encode()) >= 256000:
            raise AgentError("LOCAL_AGENT_INPUT_TOO_LARGE", 413)
        future = asyncio.get_running_loop().create_future()
        self.jobs[identity] = dict(
            packet=packet,
            future=future,
            device=device,
            binding=dict(binding),
            generation=self.devices.get(device, {}).get("generation"),
            offered=0,
        )
        self.changed.set()
        try:
            async with asyncio.timeout(timeout):
                return await future
        except TimeoutError:
            raise AgentError("LOCAL_AGENT_TIMEOUT", 503) from None
        finally:
            self.jobs.pop(identity, None)

    async def claim(self, session, *, wait=20):
        # Worker queue long-poll. No browser or business-state polling.
        deadline = min(self.clock() + wait, session["expires"])
        while True:
            if self.closed:
                raise AgentError("AGENT_SESSION_UNAVAILABLE", 503)
            self.changed.clear()
            now = self.clock()
            if now >= session["expires"]:
                raise AgentError("AGENT_HTTP_SESSION_EXPIRED", 401)
            for job in self.jobs.values():
                if (
                    not job["future"].done()
                    and job["device"] == session["device"]
                    and job["binding"] == session["binding"]
                    and job["generation"] == session["generation"]
                    and job["packet"]["expiresAt"] > now
                    and job["offered"] <= now - 10
                ):
                    job["offered"] = now
                    return job["packet"]
            remaining = deadline - now
            if remaining <= 0:
                return None
            try:
                async with asyncio.timeout(remaining):
                    await self.changed.wait()
            except TimeoutError:
                return None

    def complete(self, session, identity, result):
        job = self.jobs.get(identity)
        if job is None:
            raise AgentError("AGENT_HTTP_REQUEST_GONE", 410)
        if (
            job["device"] != session["device"]
            or job["binding"] != session["binding"]
            or job["generation"] != session["generation"]
        ):
            raise AgentError("AGENT_SELECTED_DEVICE_BINDING_CHANGED", 403)
        if (
            not isinstance(result, dict)
            or set(result) - {"text", "error"}
            or not result
            or any(not isinstance(v, str) for v in result.values())
            or len(canonical(result).encode()) >= 480000
        ):
            raise AgentError("LOCAL_AGENT_INVALID_RESPONSE", 422)
        future = job["future"]
        if future.done():
            if not future.cancelled() and future.result() == result:
                return {"accepted": True}
            raise AgentError("AGENT_IDEMPOTENCY_CONFLICT", 409)
        future.set_result(result)
        return {"accepted": True}
