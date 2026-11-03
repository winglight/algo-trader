"""MCP account selection using the original authenticated Gateway controls."""

import re
import httpx


IDENTITY = dict(type="string", minLength=1, maxLength=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
NUMERIC_ID = dict(type="string", minLength=1, maxLength=16, pattern=r"^[1-9][0-9]*$")


def schema(properties, required=()):
    return dict(
        type="object", properties=properties, required=list(required), additionalProperties=False
    )


def entry(name, description, properties, required=(), *, read=True):
    return dict(
        name="local_broker_" + name,
        description=description,
        inputSchema=schema(properties, required),
        annotations=dict(
            readOnlyHint=read, destructiveHint=not read, idempotentHint=True, openWorldHint=True
        ),
    )


TOOLS = [
    entry("dependencies", "Read the original Gateway managed-service health observations.", {}),
    entry(
        "dependency_health",
        "Read current native health responses of the five fixed local broker-switch dependent services; never restarts services.",
        {},
    ),
    entry(
        "profiles",
        "Read configured broker summaries and the current switch operation; no secrets, connection or account changes.",
        {},
    ),
    entry(
        "stream_diagnostics",
        "Read opaque current-adapter option key/feed stream identities and the existing context through native diagnostics. No credentials accepted or returned, no provider connection/subscription/reconnect, no trading prerequisite or entry authority. Compare only the same provider endpoint and lowercase feed; identity equality does not establish entitlement.",
        {},
    ),
    entry(
        "funds",
        "Read the retained native funding state for one configured profile; preserve source clocks.",
        dict(profile_id=IDENTITY),
        ["profile_id"],
    ),
    entry(
        "switch",
        "Read the original guarded account-switch operation by its durable ID.",
        dict(operation_id=IDENTITY),
        ["operation_id"],
    ),
    entry(
        "deployment",
        "Read one native deployment summary, including status and package/version identity.",
        dict(deployment_id=NUMERIC_ID),
        ["deployment_id"],
    ),
    entry(
        "stop_paper_deployment",
        "Stop one explicitly authorized deployment through the original Gateway control before a PAPER adapter switch. Requires the observed current PAPER profile and deployment package/version identity. Does not liquidate positions or grant order authority. Read back after unknown outcomes.",
        dict(
            deployment_id=NUMERIC_ID,
            expected_package_id=NUMERIC_ID,
            expected_version_id=NUMERIC_ID,
            expected_current_profile_id=IDENTITY,
        ),
        [
            "deployment_id",
            "expected_package_id",
            "expected_version_id",
            "expected_current_profile_id",
        ],
        read=False,
    ),
    entry(
        "recover_paper_switch",
        "Repair an explicitly authorized failed PAPER switch through the original rollback_previous control. Retains gate, ownership checks and durable operation identity; never grants order authority.",
        dict(operation_id=IDENTITY),
        ["operation_id"],
        read=False,
    ),
    entry(
        "activate_paper",
        "Explicitly authorized PAPER account switch through the original Gateway orchestrator. Preserves active-order/position/recovery gates. Never selects LIVE, submits orders or grants entry. Read profiles and recover the same operation/key on unknown outcomes.",
        dict(
            profile_id=IDENTITY,
            expected_current_profile_id=IDENTITY,
            idempotency_key=dict(
                type="string", minLength=8, maxLength=128, pattern=r"^[A-Za-z0-9_.:-]+$"
            ),
        ),
        ["profile_id", "expected_current_profile_id", "idempotency_key"],
        read=False,
    ),
]
BY_NAME = {item["name"]: item for item in TOOLS}


def checked_arguments(name, arguments):
    definition = BY_NAME[name]["inputSchema"]
    if (
        not isinstance(arguments, dict)
        or set(arguments) - set(definition["properties"])
        or not set(definition["required"]) <= set(arguments)
    ):
        raise ValueError("Invalid broker MCP arguments")
    for key, value in arguments.items():
        spec = definition["properties"][key]
        if (
            not isinstance(value, str)
            or not spec["minLength"] <= len(value) <= spec["maxLength"]
            or not re.fullmatch(spec["pattern"], value)
        ):
            raise ValueError("Invalid broker MCP identity")
    return arguments


async def call(client, name, arguments):
    args = checked_arguments(name, arguments)

    async def request(method, path, **kwargs):
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    if name == "local_broker_dependencies":
        data = await request("GET", "/services")
    elif name == "local_broker_stream_diagnostics":
        data = await request("GET", "/runtime/broker-stream-diagnostics")
    elif name == "local_broker_dependency_health":
        data = {}
        for service, port in [
            ("account", 8100),
            ("orders", 8101),
            ("market-data", 8102),
            ("risk", 8103),
            ("strategy-spec", 8114),
        ]:
            try:
                response = await client.request("GET", f"http://{service}-service:{port}/healthz")
                data[service] = dict(http_status=response.status_code, health=response.json())
            except httpx.HTTPError:
                data[service] = dict(unavailable=True)
    elif name == "local_broker_deployment":
        data = await request("GET", "/spec/deployments/" + args["deployment_id"])
    elif name == "local_broker_stop_paper_deployment":
        state = await request("GET", "/runtime/broker-adapters")
        profile = next(
            (
                p
                for p in state.get("profiles", [])
                if p.get("profile_id") == args["expected_current_profile_id"]
            ),
            None,
        )
        if (
            state.get("active_profile_id") != args["expected_current_profile_id"]
            or profile is None
            or str(profile.get("environment", "")).upper() != "PAPER"
        ):
            raise ValueError("Stopping deployments requires the observed current PAPER profile")
        path = "/spec/deployments/" + args["deployment_id"]
        data = await request("GET", path)
        for field, expected in [
            ("deploymentId", "deployment_id"),
            ("packageId", "expected_package_id"),
            ("versionId", "expected_version_id"),
        ]:
            if str(data.get(field)) != args[expected]:
                raise ValueError("Deployment identity changed; review before stopping")
        runtime_status = (data.get("runtimeState") or {}).get("status")
        if str(data.get("status", "")).lower() != "stopped" or runtime_status not in (
            None,
            "stopped",
        ):
            await request("POST", path + "/stop")
            data = await request("GET", path)
    elif name in {"local_broker_switch", "local_broker_recover_paper_switch"}:
        data = await request("GET", "/runtime/broker-adapter-switches/" + args["operation_id"])
        if name == "local_broker_switch" and any(
            item.get("code") == "broker_switch_deployment_running"
            for item in data.get("blockers", [])
        ):
            try:
                page = await request("GET", "/spec/deployments")
            except httpx.HTTPError:
                data = {**data, "running_deployments_available": False}
            else:
                running = [
                    item
                    for item in page.get("items", [])
                    if str(item.get("status", "")).lower() in {"starting", "running", "stopping"}
                ]
                keys = {
                    "id",
                    "deployment_id",
                    "name",
                    "status",
                    "strategy_id",
                    "version_id",
                    "symbol",
                    "symbols",
                    "timeframe",
                    "mode",
                    "execution_mode",
                    "account_id",
                    "broker_profile_id",
                    "deploymentId",
                    "packageId",
                    "packageKey",
                    "packageName",
                    "versionId",
                    "runtimeProfileKey",
                }
                data = {
                    **data,
                    "running_deployments": [
                        {key: value for key, value in item.items() if key in keys}
                        for item in running[:20]
                    ],
                    "running_deployments_total": len(running),
                    "running_deployments_truncated": len(running) > 20,
                }
        if name == "local_broker_recover_paper_switch":
            state = await request("GET", "/runtime/broker-adapters")
            previous = next(
                (
                    p
                    for p in state.get("profiles", [])
                    if p.get("profile_id") == data.get("previous_adapter_id")
                ),
                None,
            )
            if previous is None or str(previous.get("environment", "")).upper() != "PAPER":
                raise ValueError("Recovery target must be an existing PAPER profile")
            data = await request(
                "POST",
                "/runtime/broker-adapter-switches/" + args["operation_id"] + "/recover",
                json=dict(action="rollback_previous"),
            )
    elif name == "local_broker_funds":
        data = await request(
            "GET", "/runtime/broker-accounts/" + args["profile_id"] + "/fund-state"
        )
    else:
        state = await request("GET", "/runtime/broker-adapters")
        if name == "local_broker_profiles":
            # Runtime profiles may include configuration. Return visible summaries only.
            keys = {
                "profile_id",
                "adapter_id",
                "adapter_type",
                "display_name",
                "environment",
                "enabled",
                "installed",
                "configured",
                "configuration_status",
                "active",
                "adapter_version",
                "execution_mode",
                "dry_run",
                "diagnostic_codes",
            }
            data = {
                key: state.get(key)
                for key in (
                    "active_profile_id",
                    "active_adapter_id",
                    "switch",
                    "gate_active",
                    "control_plane_available",
                    "error",
                )
            }
            data["profiles"] = [
                {key: value for key, value in item.items() if key in keys}
                for item in state.get("profiles", [])
            ]
        else:
            if state.get("active_profile_id") != args["expected_current_profile_id"]:
                raise ValueError("Current profile changed; read profiles before another switch")
            profile = next(
                (p for p in state.get("profiles", []) if p.get("profile_id") == args["profile_id"]),
                None,
            )
            if profile is None or str(profile.get("environment", "")).upper() != "PAPER":
                raise ValueError("The selected target is not a verified PAPER profile")
            if not all(profile.get(key) is True for key in ("enabled", "installed", "configured")):
                raise ValueError("The selected PAPER profile is unavailable")
            data = await request(
                "POST",
                "/runtime/broker-accounts/" + args["profile_id"] + "/activate",
                headers={"Idempotency-Key": args["idempotency_key"]},
            )
    result = dict(ok=True, data=data)
    import json

    return dict(
        structuredContent=result,
        content=[dict(type="text", text=json.dumps(result))],
        isError=False,
    )
