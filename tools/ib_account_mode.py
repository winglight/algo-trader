"""Allowlisted Gateway environment changes for the account-mode coordinator.

Only the configured IB container and its mode and login references are writable.
Credential values come from the installed middleware environment and never enter receipts.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from urllib.parse import quote

import httpx
from dotenv import dotenv_values
from ati_shared_sdk.common.runtime_control import DockerRuntimeController


_LOGIN_REFERENCES = {
    "paper": {"TWS_USERID": "TWS_USERID", "TWS_PASSWORD": "TWS_PASSWORD"},
    "live": {"TWS_USERID": "TWS_LIVE_USERID", "TWS_PASSWORD": "TWS_LIVE_PASSWORD"},
}


def read_gateway_login(compose: Path, mode: str) -> dict[str, str]:
    """Resolve the optional dedicated LIVE pair without changing the Paper login."""
    if mode not in _LOGIN_REFERENCES:
        raise ValueError("Unsupported IB account mode")
    values = dotenv_values(compose.with_name(".env"), interpolate=False)
    live_keys = _LOGIN_REFERENCES["live"].values()
    if not any(values.get(key) for key in live_keys):
        # Legacy installations retain the credentials already on the container.
        # If Compose already uses the LIVE pair, missing values must fail closed.
        text = compose.read_text()
        if not any("${" + key + "}" in text for key in live_keys):
            return {}
    login = {name: values.get(key) or "" for name, key in _LOGIN_REFERENCES[mode].items()}
    if not all(login.values()):
        raise ValueError(f"Gateway {mode.upper()} login requires both configured credentials")
    if mode == "live" and not all(values.get(key) for key in _LOGIN_REFERENCES["paper"].values()):
        raise ValueError("Gateway LIVE switch requires the PAPER credentials for rollback")
    return login


def gateway_mode(payload):
    rows = payload.get("Config", {}).get("Env", [])
    return next((x.split("=", 1)[1] for x in rows if x.startswith("TRADING_MODE=")), None)


def persist_gateway_mode(path: Path, mode: str, *, mode_specific_login=False):
    """Persist the mode and the selected credential references in the same update."""
    if mode not in {"paper", "live"}:
        raise ValueError("Unsupported IB account mode")
    text = path.read_text()
    pattern = r'(?m)^(\s*-?\s*TRADING_MODE\s*[=:]\s*[\"\']?)(paper|live)([\"\']?\s*(?:#.*)?)$'
    updated, count = re.subn(pattern, lambda m: m[1] + mode + m[3], text)
    if count != 1:
        raise ValueError("Configured Gateway Compose must declare one literal TRADING_MODE")
    if mode_specific_login:
        for name, target in _LOGIN_REFERENCES[mode].items():
            live = _LOGIN_REFERENCES["live"][name]
            pattern = (rf'''(?m)^([ \t]*(?:-[ \t]*)?{name}[ \t]*[:=][ \t]*["']?)'''
                       rf'''\$\{{(?:{name}|{live})\}}(["']?[ \t]*(?:#.*)?)$''')
            updated, count = re.subn(pattern, lambda m: m[1] + "${" + target + "}" + m[2], updated)
            if count != 1:
                raise ValueError(f"Gateway Compose must declare exactly one {name} variable reference")
    if updated == text:
        return
    temp = path.with_name(path.name + ".account-mode-tmp")
    temp.write_text(updated)
    temp.chmod(path.stat().st_mode & 0o777)
    temp.replace(path)


async def _docker_json(controller, method, path, body=None):
    host = controller.host
    transport = None
    if host.startswith("unix://"):
        transport = httpx.AsyncHTTPTransport(uds=host[7:]); host = "http://docker"
    elif host.startswith("tcp://"):
        host = "http://" + host[6:]
    async with httpx.AsyncClient(base_url=host, transport=transport, timeout=90) as client:
        result = await client.request(method, path, json=body)
    result.raise_for_status()
    return result.json() if result.content else {}


def replacement_config(before, mode, login=None):
    # Docker inspect includes computed fields that are not CreateContainer input.
    allowed = {"Hostname", "Domainname", "User", "AttachStdin", "AttachStdout", "AttachStderr",
               "ExposedPorts", "Tty", "OpenStdin", "StdinOnce", "Env", "Cmd", "Healthcheck",
               "ArgsEscaped", "Image", "Volumes", "WorkingDir", "Entrypoint", "NetworkDisabled",
               "MacAddress", "OnBuild", "Labels", "StopSignal", "StopTimeout", "Shell"}
    body = {k: v for k, v in before["Config"].items() if k in allowed}
    body["Image"] = before["Image"]  # Retain the exact running image, never pull a tag.
    environment = {"TRADING_MODE": mode, **(login or {})}
    body["Env"] = [item for item in body.get("Env", []) if item.partition("=")[0] not in environment]
    body["Env"].extend(f"{key}={value}" for key, value in environment.items())
    body["HostConfig"] = before["HostConfig"]
    networks = before.get("NetworkSettings", {}).get("Networks", {})
    body["NetworkingConfig"] = {"EndpointsConfig": {name: {"Aliases": data.get("Aliases") or []}
                                                     for name, data in networks.items()}}
    return body


async def apply_gateway_mode(config, mode, operation_id):
    if mode not in {"paper", "live"} or not re.fullmatch(r"ibmode_[0-9a-f]{32}", operation_id):
        raise ValueError("Invalid IB account mode operation")
    compose = Path(os.environ["SERVICE_WATCHDOG_IB_MODE_COMPOSE_PATH"])
    # Gate is shared with native order admission and other broker switches.
    from redis import asyncio as redis_asyncio
    client = redis_asyncio.from_url(os.environ["REDIS_URL"], decode_responses=True)
    try:
        gate = json.loads(await client.get("broker_adapter_switch:gate") or "null")
    finally:
        await client.aclose()
    if not isinstance(gate, dict) or gate.get("operation_id") != operation_id or gate.get("operation_type") != "ib_account_mode":
        raise ValueError("Matching IB account mode gate is required")
    if mode not in {gate.get("target_mode"), gate.get("previous_mode")}:
        raise ValueError("Gateway mode is outside the gated operation")
    controller = DockerRuntimeController(host=config.docker_host, timeout=30)
    name = config.container
    backup = name + "-" + operation_id
    before = await controller.inspect_container(name)
    retained = await controller.inspect_container(backup)
    if retained.get("exists") and (not before.get("exists") or gateway_mode(retained) == mode):
        # Recover an interrupted rename/create without requiring a host script.
        if before.get("exists"):
            await controller.request("DELETE", path=f"/containers/{quote(name, safe='')}?force=true")
        await _docker_json(controller, "POST", f"/containers/{quote(backup, safe='')}/rename?name={quote(name, safe='')}")
        await controller.container_action(name, "start")
        before = await controller.inspect_container(name)
    if not before.get("exists"):
        raise ValueError("Configured Gateway is unavailable")
    previous = gateway_mode(before)
    if previous not in {"paper", "live"}:
        raise ValueError("Configured Gateway does not declare a single trading mode")
    login = read_gateway_login(compose, mode)
    if previous == mode:
        persist_gateway_mode(compose, mode, mode_specific_login=bool(login))
        return {"succeeded": True, "mode": mode, "changed": False}
    encoded = quote(name, safe="")
    renamed = False
    try:
        # Prove persistence is writable before interrupting the Gateway.
        persist_gateway_mode(compose, mode, mode_specific_login=bool(login))
        stopped = await controller.container_action(name, "stop")
        if not stopped.get("succeeded"):
            raise RuntimeError("Gateway stop was not acknowledged")
        await _docker_json(controller, "POST", f"/containers/{encoded}/rename?name={quote(backup, safe='')}")
        renamed = True
        await _docker_json(controller, "POST", f"/containers/create?name={encoded}", replacement_config(before, mode, login))
        started = await controller.container_action(name, "start")
        if not started.get("succeeded"):
            raise RuntimeError("Gateway start was not acknowledged")
        after = await controller.inspect_container(name)
        if gateway_mode(after) != mode or not after.get("State", {}).get("Running"):
            raise RuntimeError("Gateway container mode was not verified")
        await controller.request("DELETE", path=f"/containers/{quote(backup, safe='')}")
        return {"succeeded": True, "mode": mode, "previous_mode": previous, "changed": True}
    except BaseException:
        # Retain the original container until its replacement is independently read.
        if renamed:
            current = await controller.inspect_container(name)
            if current.get("exists"):
                await controller.request("DELETE", path=f"/containers/{encoded}?force=true")
            await _docker_json(controller, "POST", f"/containers/{quote(backup, safe='')}/rename?name={encoded}")
            await controller.container_action(name, "start")
        persist_gateway_mode(compose, previous, mode_specific_login=bool(login))
        raise
