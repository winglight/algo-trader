#!/usr/bin/env python3
"""Scoped Local MCP stdio bridge. Never reads .env or signs in as administrator.

Use --authorize once in a browser, or use a Streamable HTTP MCP client directly.
Credential files contain refresh secrets: owner-only permissions are mandatory.
"""

import argparse
import asyncio
import base64
import hashlib
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser
import fcntl
import httpx

DEFAULT_SCOPES = ("local-runtime:connect", "local-runtime:read", "local-runtime:research")
OPTIONS_DEFAULT_SCOPES = ("local-options:connect", "local-options:read", "local-options:prepare")
RESOURCES = {
    "automation": ("/automation/mcp", DEFAULT_SCOPES),
    "options": ("/options-api/v1/mcp", OPTIONS_DEFAULT_SCOPES),
}


def checked_origin(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"})
    ):
        raise ValueError("Canonical HTTPS origin (or loopback HTTP) required")
    return value.rstrip("/")


def checked_credentials(value):
    issuer = checked_origin(value["issuer"])
    if value["resource"] not in {issuer + "/automation/mcp", issuer + "/options-api/v1/mcp"}:
        raise ValueError("Credential audience mismatch")
    for key in ("access_token", "refresh_token", "client_id"):
        if not isinstance(value.get(key), str) or not value[key] or len(value[key]) > 4096:
            raise ValueError("Invalid credentials")
    return value


def read_credentials(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > 32768
        ):
            raise ValueError("Credentials must be an owner-only regular file (chmod 600)")
        return checked_credentials(json.load(stream))


def write_credentials(path, value, *, exclusive=False):
    checked_credentials(value)
    fd, temp = tempfile.mkstemp(prefix=".ati-mcp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            os.link(temp, path)
        else:
            os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def refresh(path, observed):
    # Serialize rotation across all bridge processes. Reuse another process's
    # replacement rather than presenting an already consumed refresh token.
    lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = read_credentials(path)
        if value["access_token"] != observed["access_token"]:
            return value
        with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
            response = client.post(
                value["issuer"] + "/api/auth/mcp/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": value["client_id"],
                    "resource": value["resource"],
                    "refresh_token": value["refresh_token"],
                },
            )
            response.raise_for_status()
            tokens = response.json()
        if set(tokens["scope"].split()) != set(value["scope"].split()):
            raise ValueError("Refresh scope changed")
        value.update(tokens, expires_at=time.time() + tokens["expires_in"])
        write_credentials(path, value)
        return value


def authorize(path, issuer, scopes, *, resource_name="automation", manual=False):
    if path.exists():
        raise ValueError("Credential file already exists; use a new path for a new grant")
    issuer = checked_origin(issuer)
    resource_path, default_scopes = RESOURCES[resource_name]
    resource = issuer + resource_path
    connect_scope = default_scopes[0]
    scope_prefix = connect_scope.split(":")[0] + ":"
    if len(scopes) != len(set(scopes)) or connect_scope not in scopes or not all(
        scope.startswith(scope_prefix) for scope in scopes
    ):
        raise ValueError("Explicit, resource-specific connect scope required")
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    completed = None

    def exchange_code(code):
        response = client.post(
            issuer + "/api/auth/mcp/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": cid,
                "redirect_uri": redirect,
                "resource": resource,
                "code": code,
                "code_verifier": verifier,
            },
        )
        response.raise_for_status()
        tokens = response.json()
        if not set(tokens["scope"].split()) <= set(scopes):
            raise ValueError("Unexpected scope")
        write_credentials(
            path,
            {
                **tokens,
                "client_id": cid,
                "issuer": issuer,
                "resource": resource,
                "expires_at": time.time() + tokens["expires_in"],
            },
            exclusive=True,
        )

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal completed
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            valid = (
                parsed.path == "/callback"
                and query.get("state") == [state]
                and query.get("iss") == [issuer]
                and all(len(v) == 1 for v in query.values())
            )
            status, body = 400, "<p>Invalid authorization callback.</p>"
            nonce = secrets.token_urlsafe(18)
            if valid:
                completed = False
                status, body = 200, "<p>Authorization canceled.</p>"
                if query.get("code") and "error" not in query:
                    try:
                        exchange_code(query["code"][0])
                    except (ValueError, KeyError, TypeError, OSError, httpx.HTTPError):
                        status, body = 502, "<p>Authorization could not be completed.</p>"
                    else:
                        completed = True
                        body = (
                            '<p>Authorization complete.</p><a id="trading" href="'
                            + escape(issuer + "/", quote=True)
                            + f'">Return to ATI Trading System</a><script nonce="{nonce}">'
                            "history.replaceState(null, '', '/callback'); window.close();"
                            "requestAnimationFrame(() => { if (!window.closed) "
                            "location.replace(document.getElementById('trading').href); });"
                            "</script>"
                        )
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(('<!doctype html><html lang="en"><meta charset="utf-8">'
                              '<title>ATI Trading System</title>' + body + '</html>').encode("utf-8"))

    server = HTTPServer(("127.0.0.1", 0), Callback)
    server.timeout = 1
    redirect = "http://127.0.0.1:" + str(server.server_port) + "/callback"
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
        response = client.post(
            issuer + "/api/auth/mcp/oauth/register",
            json={
                "client_name": "ATI local options stdio" if resource_name == "options" else "ATI local stdio",
                "redirect_uris": [redirect],
                "scope": " ".join(scopes),
            },
        )
        response.raise_for_status()
        cid = response.json()["client_id"]
        url = (
            issuer
            + "/api/auth/mcp/oauth/authorize?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": cid,
                    "redirect_uri": redirect,
                    "scope": " ".join(scopes),
                    "resource": resource,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": state,
                }
            )
        )
        print("Open this URL to select permissions:\n" + url, file=sys.stderr)
        if not manual:
            webbrowser.open(url)
        try:
            deadline = time.monotonic() + (600 if manual else 180)
            while completed is None and time.monotonic() < deadline:
                server.handle_request()
        finally:
            server.server_close()
        if not completed:
            raise ValueError("Authorization denied or timed out")
    print(
        "Scoped credentials saved. Revoke this client from AI / MCP when no longer needed.",
        file=sys.stderr,
    )


async def serve(path):
    value = read_credentials(path)
    async with httpx.AsyncClient(timeout=125, trust_env=False, follow_redirects=False) as client:
        while True:
            line = await asyncio.to_thread(sys.stdin.buffer.readline, 1024 * 1024 + 1)
            if not line:
                return
            identity = None
            try:
                if len(line) > 1024 * 1024:
                    raise ValueError("oversize")
                payload = json.loads(line)
                identity = payload.get("id") if isinstance(payload, dict) else None
                if time.time() >= value.get("expires_at", 0):
                    value = await asyncio.to_thread(refresh, path, value)
                response = await client.post(
                    value["resource"],
                    json=payload,
                    headers={"Authorization": "Bearer " + value["access_token"]},
                )
                # Only a pre-dispatch authentication refusal permits one refresh.
                if response.status_code == 401:
                    value = await asyncio.to_thread(refresh, path, value)
                    response = await client.post(
                        value["resource"],
                        json=payload,
                        headers={"Authorization": "Bearer " + value["access_token"]},
                    )
                response.raise_for_status()
                if not response.content:
                    continue
                result = response.json()
            except Exception:
                if identity is None:
                    continue
                result = {
                    "jsonrpc": "2.0",
                    "id": identity,
                    "error": {
                        "code": -32000,
                        "message": "Local MCP unavailable. Inspect the durable command receipt and native state before retrying; no automatic business retry was made.",
                    },
                }
            print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--authorize", action="store_true")
    parser.add_argument("--resource", choices=RESOURCES, default="automation",
        help="MCP resource for a new authorization")
    parser.add_argument("--manual", action="store_true",
        help="Print the authorization URL for an existing browser tab and wait up to ten minutes")
    parser.add_argument(
        "--origin", help="Canonical configured Trading origin; required for --authorize"
    )
    parser.add_argument(
        "--scope",
        action="append",
        help="Explicit client scope ceiling; defaults to connect/read and the resource's preparation scope",
    )
    args = parser.parse_args()
    try:
        if args.authorize:
            if not args.origin:
                parser.error("--origin required")
            authorize(args.credentials, args.origin, args.scope or list(RESOURCES[args.resource][1]),
                resource_name=args.resource, manual=args.manual)
        else:
            asyncio.run(serve(args.credentials))
    except Exception:
        print(
            "Local MCP credentials unavailable. Authorize a scoped client or check owner-only credential permissions.",
            file=sys.stderr,
        )
        raise SystemExit(1)
