"""Unified scoped tools over native business handlers; no arbitrary HTTP or code execution."""

import asyncio
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from uuid import uuid4

import httpx
import jsonschema
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import JSONResponse, Response
from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.local_mcp import TOOLS as OPTION_TOOLS
from ati_shared_sdk.common.options.oauth_scopes import TOOL_SCOPES as OPTION_TOOL_SCOPES
from . import mcp_notifications
from . import business_automation as business
from . import local_broker_tools as broker
from . import local_automation_state as receipts
from . import local_mcp_protocol as protocol
from .local_mcp_policy import AUTOMATION_PATH, ALL_SCOPES, DEFAULT_RUNTIME_SCOPES, required_scopes

router = APIRouter(tags=["local-automation"])
ACTIVE_TASKS = set()
AUTOMATION_TOOL_TIMEOUT = 30
AUTOMATION_AUDIT_TIMEOUT = 2
ID = {"type": "integer", "minimum": 1}
KEY = {"type": "string", "minLength": 8, "maxLength": 128, "pattern": "^[A-Za-z0-9_.:-]+$"}


def definition(name, description, properties=None, required=(), scope="read"):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": scope == "read",
            "destructiveHint": scope in {"execute", "admin"},
            "idempotentHint": True,
        },
    }


LOCAL_TOOLS = [
    definition("local_runtime_status", "Read native services; no Studio membership required."),
    definition("local_runtime_packages", "Read imported native strategy packages."),
    definition("local_runtime_deployments", "Read native deployment summaries."),
    definition(
        "local_runtime_provider", "Read local AI provider status; never returns credentials."
    ),
    definition(
        "local_runtime_command",
        "Read a durable command receipt; recover unknown outcomes before retrying.",
        {"id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}},
        ("id",),
    ),
    definition(
        "local_runtime_import",
        "Import an unsigned LOCAL_USER bundle through native validation. Does not create or start a deployment.",
        {"bundle": {"type": "object"}, "idempotencyKey": KEY},
        ("bundle", "idempotencyKey"),
        scope="prepare",
    ),
    definition(
        "local_runtime_start",
        "Explicitly start one existing deployment through native Risk and execution controls. Uses the system connection; no account parameter.",
        {"deploymentId": ID, "idempotencyKey": KEY},
        ("deploymentId", "idempotencyKey"),
        scope="execute",
    ),
    definition(
        "local_runtime_stop",
        "Explicitly stop one existing deployment. Does not liquidate positions.",
        {"deploymentId": ID, "idempotencyKey": KEY},
        ("deploymentId", "idempotencyKey"),
        scope="execute",
    ),
    definition(
        "local_runtime_replay",
        "Run a bounded LOCAL_USER historical backtest or simulation on server-configured Parquet. No orders, cloud receipts or Studio credits. Returns a durable command ID; poll local_runtime_command. Rule/vectorized nodes only; full ML uses the installed local research runner.",
        {
            **{name: {"type": "object"} for name in ("workflow", "execution", "instrument")},
            **{
                name: {"type": "string", "minLength": 1, "maxLength": 128}
                for name in ("symbol", "timeframe", "start", "end", "contextStart")
            },
            "mode": {"enum": ["backtest", "simulation"]},
            "idempotencyKey": KEY,
        },
        (
            "workflow",
            "execution",
            "instrument",
            "symbol",
            "timeframe",
            "start",
            "end",
            "contextStart",
            "mode",
            "idempotencyKey",
        ),
        scope="research",
    ),
]
# Explicit authority map: a new tool cannot inherit read scope from its name
# or annotations. Every addition must declare a capability here.
BROKER_TOOLS = [item for item in broker.TOOLS if item["name"] != "local_broker_dependency_health"]
TOOL_SCOPES = {
    **{
        name: ("local-runtime:read",)
        for name in (
            "local_runtime_status",
            "local_runtime_packages",
            "local_runtime_deployments",
            "local_runtime_provider",
            "local_runtime_command",
            "local_runtime_package",
            "local_runtime_version",
            "local_runtime_deployment",
            "local_runtime_reports",
            "local_broker_dependencies",
            "local_broker_profiles",
            "local_broker_stream_diagnostics",
            "local_broker_funds",
            "local_broker_switch",
            "local_broker_deployment",
        )
    },
    "local_runtime_replay": ("local-runtime:research",),
    "local_runtime_import": ("local-runtime:prepare",),
    "local_runtime_create_deployment": ("local-runtime:prepare",),
    "local_runtime_start": ("local-runtime:execute",),
    "local_runtime_stop": ("local-runtime:execute",),
    "local_broker_stop_paper_deployment": ("local-runtime:execute",),
    "local_broker_recover_paper_switch": ("local-runtime:admin",),
    "local_broker_activate_paper": ("local-runtime:admin",),
}
LOCAL_TOOLS.extend(
    [
        definition(
            "local_runtime_package",
            "Read one native package, including its retained version references.",
            {"packageId": ID},
            ("packageId",),
        ),
        definition(
            "local_runtime_version",
            "Read one native version and its original workflow/evidence.",
            {"versionId": ID},
            ("versionId",),
        ),
        definition(
            "local_runtime_deployment",
            "Read one native deployment summary; does not change its state.",
            {"deploymentId": ID},
            ("deploymentId",),
        ),
        definition(
            "local_runtime_reports",
            "Read a bounded native report catalog page. Does not invoke AI or create reports.",
            {
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        ),
        definition(
            "local_runtime_create_deployment",
            "Create a FIXED_SYMBOL deployment draft from an existing package/version using the native default runtime profile. Never starts trading or selects an execution connection.",
            {"packageId": ID, "versionId": ID, "idempotencyKey": KEY},
            ("packageId", "versionId", "idempotencyKey"),
            scope="prepare",
        ),
    ]
)
LOCAL_TOOLS.extend(business.TOOLS)
TOOL_SCOPES.update(business.SCOPES)
TOOL_MODULES=business.MODULES
BY_NAME = {item["name"]: item for item in [*LOCAL_TOOLS, *BROKER_TOOLS]}
if set(BY_NAME) != set(TOOL_SCOPES):
    raise RuntimeError("Local MCP tool catalog requires an explicit scope for every tool")


def catalog(scopes):
    granted = set(scopes)
    tools = [
        item
        for item in BY_NAME.values()
        if {"local-runtime:connect", *TOOL_SCOPES[item["name"]]} <= granted
    ]
    from .routes.options import options_enabled
    for item in OPTION_TOOLS if options_enabled() else ():
        if {"local-runtime:connect", *OPTION_TOOL_SCOPES[item.name]} <= granted:
            tools.append(
                {
                    "name": item.name,
                    "description": item.description,
                    "inputSchema": {"type": "object"},
                }
            )
    return tools


async def native_client(request):
    grant = request.state.local_mcp_oauth
    remaining = min(60, int(grant["expires"] - time.time()))
    if remaining <= 0:
        raise HTTPException(401, "Token expired")
    token = create_access_token(
        request.state.user.username,
        secret=request.app.state.settings.jwt_secret,
        expire_minutes=remaining / 60,
        roles=request.state.user.roles,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=request.app),
        base_url=str(request.base_url),
        headers={"Authorization": "Bearer " + token, "X-Request-ID": request.state.local_mcp_request_id},
        timeout=125,
        trust_env=False,
    )


async def run_replay(app, owner, identity, args):
    # No submitted paths or Python. Only the shared native kernel may run.
    process = None
    try:
        root = getattr(app.state.settings, "local_automation_data_root", "")
        if not root or not Path(root).is_dir():
            raise ValueError("local_replay_data_root_not_configured")
        from ati_shared_sdk.common.historical_runtime.local_cli import validate
        from ati_shared_sdk.common.market_data.local_files import utc, symbol_token, timeframe_token

        validate(
            args["workflow"],
            args["execution"],
            args["instrument"],
            symbol_token(args["symbol"]),
            timeframe_token(args["timeframe"]),
        )
        start, end, context = map(utc, (args["start"], args["end"], args["contextStart"]))
        if not context <= start < end or (end - context).total_seconds() > 366 * 86400:
            raise ValueError("replay_window_exceeds_366_days")
        # Source admission and hashing run inside the bounded child as well.
        import ati_shared_sdk

        sdk_path = str(Path(ati_shared_sdk.__file__).resolve().parent.parent)
        with tempfile.TemporaryDirectory(prefix="ati-local-replay-") as folder:
            folder = Path(folder)
            command = [sys.executable, "-m", "ati_shared_sdk.common.historical_runtime.bounded_cli"]
            for key in ("workflow", "execution", "instrument"):
                path = folder / (key + ".json")
                path.write_text(json.dumps(args[key]))
                command.extend(["--" + key, str(path)])
            for flag, key in [
                ("symbol", "symbol"),
                ("timeframe", "timeframe"),
                ("start", "start"),
                ("end", "end"),
                ("context-start", "contextStart"),
                ("mode", "mode"),
            ]:
                command.extend(["--" + flag, args[key]])
            output = folder / "result.json"
            command.extend(
                [
                    "--data-root",
                    root,
                    "--output",
                    str(output),
                    "--max-source-bytes",
                    str(128 * 1024 * 1024),
                ]
            )
            # Child has no Cloud, broker, DB or provider credentials.
            env = {
                "PATH": os.defpath,
                "PYTHONPATH": sdk_path,
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "PYTHONNOUSERSITE": "1",
            }
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=folder,
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(process.wait(), 120)
            if process.returncode:
                raise ValueError("native_replay_failed_check_inputs_and_coverage")
            if output.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("replay_report_exceeds_16MiB")
            result = json.loads(output.read_text())
        await asyncio.to_thread(receipts.finish, app, owner, identity, "completed", result)
    except BaseException as exc:
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        code = (
            str(exc)
            if isinstance(exc, ValueError) and re.fullmatch("[a-zA-Z0-9_]+", str(exc))
            else "native_replay_interrupted_or_unavailable"
        )
        await asyncio.to_thread(receipts.finish, app, owner, identity, "failed", {"code": code})


async def dispatch(request, name, args):
    if name not in BY_NAME:
        from .routes.options import proxy_options

        return await proxy_options("mcp", request, request.state.user)
    jsonschema.validate(args, BY_NAME[name]["inputSchema"])
    owner = request.state.user.username
    if name == "local_runtime_command":
        return await asyncio.to_thread(receipts.command, request.app, owner, args["id"])
    identity = None
    if "idempotencyKey" in args:
        # Capacity and idempotency are reserved in one SQLite transaction.
        receipt, fresh = await asyncio.to_thread(
            receipts.reserve, request.app, owner, args["idempotencyKey"], name, args
        )
        if not fresh:
            if receipt.get('status')=='rejected' and name in business.BY_NAME:
                value=receipt.get('result') or {}
                raise business.NativeRefused(value.get('nativeStatus',409),value.get('code'))
            return receipt
        identity = receipt["id"]
    if name == "local_runtime_replay":
        task = asyncio.create_task(run_replay(request.app, owner, identity, args))
        ACTIVE_TASKS.add(task)
        task.add_done_callback(ACTIVE_TASKS.discard)
        return receipt
    try:
        async with await native_client(request) as client:
            if name in business.BY_NAME:
                result=await business.call(client,name,args)
            elif name in broker.BY_NAME:
                result = await broker.call(client, name, args)
            else:
                routes = {
                    "local_runtime_status": ("GET", "/services", None),
                    "local_runtime_packages": ("GET", "/spec/packages", None),
                    "local_runtime_deployments": ("GET", "/spec/deployments", None),
                    "local_runtime_provider": ("GET", "/spec/llm/provider", None),
                }
                if name == "local_runtime_import":
                    method, path, body = (
                        "POST",
                        "/spec/packages/import",
                        {
                            "bundle": args["bundle"],
                            "source": "local_user",
                            "overwriteExisting": False,
                        },
                    )
                elif name == "local_runtime_create_deployment":
                    method, path, body = (
                        "POST",
                        "/spec/deployments",
                        {
                            "packageId": args["packageId"],
                            "versionId": args["versionId"],
                            "deploymentType": "FIXED_SYMBOL",
                        },
                    )
                elif name == "local_runtime_package":
                    method, path, body = "GET", f"/spec/packages/{args['packageId']}", None
                elif name == "local_runtime_version":
                    method, path, body = "GET", f"/spec/versions/{args['versionId']}", None
                elif name == "local_runtime_deployment":
                    method, path, body = "GET", f"/spec/deployments/{args['deploymentId']}", None
                elif name == "local_runtime_reports":
                    method, path, body = (
                        "GET",
                        f"/spec/runtime/report-catalog?limit={args.get('limit',10)}&offset={args.get('offset',0)}",
                        None,
                    )
                elif name in {"local_runtime_start", "local_runtime_stop"}:
                    method, path, body = (
                        "POST",
                        f"/spec/deployments/{args['deploymentId']}/" + name.rsplit("_", 1)[-1],
                        None,
                    )
                else:
                    method, path, body = routes[name]
                response = await client.request(method, path, json=body)
                response.raise_for_status()
                result = response.json()
        if identity:
            await asyncio.to_thread(
                receipts.finish, request.app, owner, identity, "completed", result
            )
        return {"id": identity, "status": "completed", "result": result} if identity else result
    except business.NativeRefused as error:
        if identity:await asyncio.to_thread(receipts.finish,request.app,owner,identity,'rejected',error.public())
        raise
    except BaseException:
        # Never retry a dispatch whose native outcome may already have committed.
        if identity:
            await bounded_bookkeeping(
                request, receipts.finish, request.app, owner, identity, 'outcome_unknown',
                {'code': 'read_native_state_before_new_command'},
            )
        raise


async def bounded_bookkeeping(request, operation, *args):
    try:
        async with asyncio.timeout(AUTOMATION_AUDIT_TIMEOUT):
            await asyncio.to_thread(operation, *args)
    except Exception as error:
        request.state.local_mcp_audit_status = type(error).__name__


def tool_error(message, code, request):
    return {
        'content': [{'type': 'text', 'text': message}],
        'isError': True,
        '_meta': {'ati/errorCode': code, 'ati/requestId': request.state.local_mcp_request_id},
    }


@router.get(AUTOMATION_PATH)
async def notifications(request:Request):
    if protocol.is_modern(request):
        return Response(status_code=405, headers={"Allow": "POST"})
    return await mcp_notifications.stream(request)


@router.delete(AUTOMATION_PATH)
async def close_notification_session(request:Request):
    if not getattr(request.state,'local_mcp_oauth',None):
        raise HTTPException(401,'Delegated OAuth required')
    if protocol.is_modern(request):
        return Response(status_code=405, headers={"Allow": "POST"})
    return Response(status_code=204)


@router.post(AUTOMATION_PATH)
async def mcp(request: Request):
    grant = getattr(request.state, "local_mcp_oauth", None)
    if not grant:
        raise HTTPException(401, "Delegated OAuth required")
    payload = await request.json()
    method = payload.get("method")
    identity = payload.get("id")
    params = payload.get("params", {})
    modern = getattr(request.state, "local_mcp_modern", False)
    needed = required_scopes(payload)
    if needed is None or not needed.issubset(grant["scopes"]):
        raise HTTPException(403, "Insufficient scope")
    if modern and method == "server/discover":
        return protocol.discovery(request, identity)
    if method == "notifications/initialized":
        return Response(status_code=202)
    if method == "initialize":
        version = params.get("protocolVersion", "2025-03-26")
        if version not in protocol.LEGACY_VERSIONS:
            version = "2025-03-26"
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged":version!='2024-11-05' and mcp_notifications.supported(request)}},
            "serverInfo": {"name": "ati-local-automation", "version": request.app.state.settings.version},
        }
    elif method == "tools/list":
        try:
            async with asyncio.timeout(AUTOMATION_TOOL_TIMEOUT):
                result = await list_tools(request, grant)
            if modern:
                return protocol.tool_catalog(request, identity, result)
        except Exception as error:
            timed_out = isinstance(error, (TimeoutError, httpx.TimeoutException))
            request.state.local_mcp_diagnostic_reason = 'tool_timeout' if timed_out else 'internal_error'
            request.state.local_mcp_diagnostic_exception = type(error).__name__
            return JSONResponse({'jsonrpc': '2.0', 'id': identity, 'error': {
                'code': -32000, 'message': 'Tool discovery timed out.' if timed_out else 'Tool discovery failed.',
                'data': {'requestId': request.state.local_mcp_request_id,
                         'code': 'MCP_DISCOVERY_TIMEOUT' if timed_out else 'MCP_DISCOVERY_UNAVAILABLE'},
            }}, status_code=504 if timed_out else 500, headers={'Cache-Control': 'no-store'})

    elif method == "tools/call":
        name = params["name"]
        status = "completed"
        try:
            async with asyncio.timeout(AUTOMATION_TOOL_TIMEOUT):
                result = await dispatch(request, name, params.get("arguments", {}))
            if isinstance(result, Response):
                status = "forwarded" if result.status_code < 400 else "native_refused"
                return protocol.complete_proxied_response(request, result) if modern else result
            if (isinstance(result, dict) and set(result) == {'id', 'status', 'result'}
                    and result['status'] in ('running', 'outcome_unknown', 'failed', 'rejected')):
                status = result['status']
            result = {
                'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False, allow_nan=False)}],
                'isError': name != 'local_runtime_command' and status == 'outcome_unknown',
            }
        except business.NativeRefused as error:
            status='native_refused'
            result={'content':[{'type':'text','text':json.dumps(error.public())}],'isError':True}
        except (ValueError, jsonschema.ValidationError):
            status = 'invalid_arguments'
            result = tool_error('Invalid arguments or conflicting command key. Read the durable receipt and native state.',
                                'MCP_INVALID_ARGUMENTS', request)
        except (TimeoutError, httpx.TimeoutException) as error:
            status = 'outcome_unknown'
            request.state.local_mcp_diagnostic_reason = 'tool_timeout'
            request.state.local_mcp_diagnostic_exception = type(error).__name__
            result = tool_error('Native operation timed out. Inspect the durable receipt and native state before retrying.',
                                'MCP_TOOL_TIMEOUT', request)
        except asyncio.CancelledError:
            status = 'outcome_unknown'
            raise
        except Exception as error:
            status = 'outcome_unknown'
            request.state.local_mcp_diagnostic_reason = 'tool_error'
            request.state.local_mcp_diagnostic_exception = type(error).__name__
            result = tool_error('Native operation unavailable. Inspect the durable receipt and native state before retrying.',
                                'MCP_TOOL_OUTCOME_UNKNOWN', request)
        finally:
            request.state.local_mcp_tool_status = status
            await bounded_bookkeeping(request, receipts.audit, request.app, request.state.user.username, name, status,
                                      request.state.local_mcp_request_id)
    elif method == "ping":
        result = {}
    else:
        result = (
            {"resources": []}
            if method == "resources/list"
            else {"resourceTemplates": []}
            if method == "resources/templates/list"
            else {"prompts": []}
        )
    if modern:
        result = protocol.complete(request, result)
    return JSONResponse(
        {"jsonrpc": "2.0", "id": identity, "result": result}, headers={"Cache-Control": "no-store"}
    )


async def list_tools(request, grant):
    # Option schemas come from the running owner, never a stale Gateway copy.
    from .operation_registry import operations, product_rights, permitted_operation

    rights = await product_rights(request)
    contracts = operations()
    approved = set(grant.get("consentedOperationIds", ()))
    scoped = catalog(grant["scopes"])
    permitted = {item["name"] for item in scoped if contracts[item["name"]]["id"] in approved}
    tools = [item for item in scoped if item["name"] in BY_NAME and item["name"] in permitted
             and permitted_operation(contracts[item["name"]], rights)]
    result = {"tools": tools}
    if "local-options:connect" in grant["scopes"]:
        try:
            from .routes.options import proxy_options

            response = await proxy_options("mcp", request, request.state.user)
            from .mcp_catalog import read_options_catalog

            native = await read_options_catalog(response)
            tools.extend(
                item
                for item in native
                if item.get("name") in permitted and item.get("name") not in BY_NAME
            )
        except Exception:
            result["_meta"] = {"ati/optionsCatalogUnavailable": True}
    return result


async def management_subject(request):
    from ati_shared_sdk.common.http_security import get_current_user

    user = await get_current_user(request)
    if "admin" not in user.roles:
        raise HTTPException(403, "Local admin required")
    return user


@router.get("/automation/catalog", include_in_schema=False)
@router.get("/api/automation/catalog")
async def management_catalog(request: Request):
    await management_subject(request)
    from .local_mcp_policy import mcp_enabled, available_scopes
    from .local_mcp_oauth import origin

    try:
        endpoint = origin(request) + AUTOMATION_PATH
    except HTTPException:
        endpoint = None
    from .operation_registry import operations,product_rights,permitted_operation,revision
    contracts=operations()
    rights=await product_rights(request)
    return {
        "modules":rights,"catalogPolicyRevision":revision(),
        "endpoint": endpoint,
        "configured": endpoint is not None and mcp_enabled(),
        "enabled": mcp_enabled(),
        "defaultScopes": DEFAULT_RUNTIME_SCOPES,
        "scopes": sorted(available_scopes()),
        "tools": [
            {
                **item,
                "operationId":contracts[item["name"]]["id"],
                "module":contracts[item["name"]]["module"],
                "requiredScopes": sorted(
                    required_scopes(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": item["name"]},
                        }
                    )
                ),
            }
            for item in catalog(available_scopes()) if permitted_operation(contracts[item["name"]],rights)
        ],
    }


@router.get("/automation/audit", include_in_schema=False)
@router.get("/api/automation/audit")
async def management_audit(request: Request, before: int = 0):
    if before < 0:
        raise HTTPException(422, "Invalid cursor")
    subject = await management_subject(request)
    return await asyncio.to_thread(receipts.events, request.app, subject.username, before)
