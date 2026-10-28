"""On-demand, instance-admin log detail projection (no runtime side effects)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import stat
from pathlib import Path

from fastapi import HTTPException, Request

from ati_shared_sdk.common.http_security import AuthenticatedUser
from ati_shared_sdk.common.log_reader import LogEntry, _SEQUENCE_OFFSET

MAX_SCAN_BYTES = 32 * 1024 * 1024
MAX_FILES = 32
MAX_RECORD_BYTES = 1024 * 1024
MAX_STACK_CHARS = 32768
MAX_TEXT_CHARS = 4096
MAX_DETAIL_CHARS = 65536
_REDACTED = "[REDACTED]"
_SECRET_KEY = re.compile(
    r"password|passwd|passphrase|secret|token|credential|authorization|cookie|"
    r"api.?key|private.?key|client.?secret|^(?:env|environ|environment|headers)$", re.I,
)
_TEXT_SECRETS = (
    re.compile(r"(?:Proxy-Authorization|Authorization|Set-Cookie|Cookie)[\"']?\s*[:=]\s*[^\r\n]+", re.I),
    re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S),
    re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9+/_=.,~%-]+", re.I),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    re.compile(r"(?<=://)[^\s/@:]+:[^\s/@]+@"),
)
_ASSIGNMENT = re.compile(
    r"(?i)(?<![\w.-])([\w.-]{0,128}(?:password|passwd|passphrase|secret|token|credential|api[_-]?key|private[_-]?key)[\w.-]{0,128}"
    r"[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)",
)


def require_log_admin(request: Request) -> AuthenticatedUser:
    # Do not use get_current_user's anonymous-mode fallback for log details.
    user = getattr(request.state, "user", None)
    if not isinstance(user, AuthenticatedUser) or user.is_expired or getattr(request.state, "auth_error", None):
        raise HTTPException(401, detail={"code": "log_details_authentication_required"})
    if "admin" not in user.roles:
        raise HTTPException(403, detail={"code": "log_details_admin_required"})
    return user


def _secret(request: Request) -> bytes:
    value = getattr(getattr(request.app.state, "settings", None), "jwt_secret", None)
    if not isinstance(value, str) or not value:
        raise HTTPException(503, detail={"code": "log_details_not_configured"})
    return value.encode("utf-8")


def _signature(body: str, username: str, secret: bytes) -> str:
    # Public domain separator; the signing key comes only from runtime settings.
    message = b"ati-log-detail-v1\0" + username.encode("utf-8") + b"\0" + body.encode("ascii")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _id_for(entry: LogEntry, module: str, username: str, secret: bytes) -> str:
    module_id = base64.urlsafe_b64encode(module.encode("utf-8")).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(entry.raw.encode("utf-8")).hexdigest()
    # Keep duplicate identical plaintext records distinct in the UI.
    sequence = entry.sequence % _SEQUENCE_OFFSET
    body = f"l1.{module_id}.{sequence}.{digest}"
    return f"{body}.{_signature(body, username, secret)}"


def decode_log_id(log_id: str, request: Request) -> tuple[str, str]:
    user = require_log_admin(request)
    try:
        if len(log_id) > 512:
            raise ValueError
        version, module_id, sequence, digest, signature = log_id.split(".")
        if version != "l1" or not re.fullmatch(r"[A-Za-z0-9_-]{1,172}", module_id):
            raise ValueError
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not re.fullmatch(r"[0-9a-f]{64}", signature):
            raise ValueError
        if not re.fullmatch(r"[0-9]{1,10}", sequence) or int(sequence) >= _SEQUENCE_OFFSET:
            raise ValueError
        body = f"{version}.{module_id}.{sequence}.{digest}"
        if not hmac.compare_digest(signature, _signature(body, user.username, _secret(request))):
            raise ValueError
        module = base64.urlsafe_b64decode(module_id + "=" * (-len(module_id) % 4)).decode("utf-8")
        if not module or len(module) > 128 or any(c in module for c in "/\\\x00"):
            raise ValueError
    except (ValueError, UnicodeError):
        raise HTTPException(404, detail={"code": "log_detail_not_found"}) from None
    return module, digest


class _Projection:
    def __init__(self) -> None:
        self.redacted = False
        self.truncated = False
        self.remaining = MAX_DETAIL_CHARS
        self.nodes = 0

    def text(self, value: str, limit: int = MAX_TEXT_CHARS) -> str:
        for pattern in _TEXT_SECRETS:
            value, count = pattern.subn(_REDACTED, value)
            self.redacted |= count > 0
        value, count = _ASSIGNMENT.subn(lambda m: m.group(1) + _REDACTED, value)
        self.redacted |= count > 0
        size = min(limit, max(self.remaining, 0))
        if len(value) > size:
            value = value[:size] + "…[truncated]"
            self.truncated = True
        self.remaining -= len(value)
        return value

    def value(self, value: object, depth: int = 0) -> object:
        self.nodes += 1
        if depth > 8 or self.nodes > 512 or self.remaining <= 0:
            self.truncated = True
            return "[truncated]"
        if isinstance(value, dict):
            result = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= 128 or self.nodes > 512 or self.remaining <= 0:
                    self.truncated = True
                    break
                key = str(key)
                if _SECRET_KEY.search(key):
                    result[self.text(key, 256)] = _REDACTED
                    self.redacted = True
                else:
                    result[self.text(key, 256)] = self.value(item, depth + 1)
            return result
        if isinstance(value, list):
            if len(value) > 128:
                self.truncated = True
            return [self.value(item, depth + 1) for item in value[:128]]
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self.text(str(value))


def summary_entries(entries, readers, request: Request) -> list[dict]:
    """Serialize already-loaded entries; never resolve/read a detail here."""
    user = require_log_admin(request)
    secret = _secret(request)
    sources = sorted(readers, key=lambda item: item[0])
    result = []
    for entry in entries:
        index = entry.sequence // _SEQUENCE_OFFSET if len(sources) > 1 else 0
        module = sources[index][0] if 0 <= index < len(sources) else None
        projection = _Projection()
        # A logger may put a traceback in message itself; summary is one line.
        message = entry.message.splitlines()[0] if entry.message else ""
        item = {
            "timestamp": entry.timestamp.isoformat() if entry.timestamp else None,
            "level": entry.level,
            "message": projection.text(message, 1000),
            "logger": projection.text(entry.logger, 256) if entry.logger else None,
            "request_id": projection.text(entry.request_id, 256) if entry.request_id else None,
            "sequence": entry.sequence,
        }
        if module is not None:
            item["module"] = module
            item["log_id"] = _id_for(entry, module, user.username, secret)
        result.append(item)
    return result


def _read_record(path: Path, digest: str, root: Path) -> str:
    """Bounded on-demand lookup, including retained rotations; no arbitrary paths."""
    root = root.resolve()
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or path.is_symlink():
            raise HTTPException(404, detail={"code": "log_detail_not_found"})
        candidates = sorted(path.parent.glob(path.name + "*"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        raise HTTPException(410, detail={"code": "log_detail_expired"}) from None
    remaining = MAX_SCAN_BYTES
    limited = len(candidates) > MAX_FILES
    for candidate in candidates[:MAX_FILES]:
        if candidate.is_symlink() or not candidate.is_file() or not candidate.resolve().is_relative_to(root):
            continue
        try:
            fd = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    continue
                size = info.st_size
                read_size = min(size, remaining)
                if read_size < size:
                    limited = True
                if not read_size:
                    continue
                handle.seek(size - read_size)
                data = handle.read(read_size)
                remaining -= len(data)
                # Drop a partial first record rather than match a fragment.
                if read_size < size:
                    data = data.partition(b"\n")[2]
                for raw in reversed(data.splitlines()):
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if hashlib.sha256(line.encode("utf-8")).hexdigest() != digest:
                        continue
                    if len(raw) > MAX_RECORD_BYTES:
                        raise HTTPException(413, detail={"code": "log_detail_too_large"})
                    return line
        except OSError:
            continue
    if limited:
        raise HTTPException(413, detail={"code": "log_detail_scan_limit"})
    raise HTTPException(410, detail={"code": "log_detail_expired"})


def read_detail(path: Path, digest: str, root: Path, log_id: str) -> dict:
    line = _read_record(path, digest, root)
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        record = None
    structured_record = isinstance(record, dict)
    if not structured_record:
        record = {"message": line}
    stacks = [record.get(key) for key in ("exc_info", "exc_text", "stack_info", "stacktrace", "stack_trace", "traceback")]
    stacks = [item for item in stacks if isinstance(item, str) and item.strip()]
    if not stacks and structured_record and isinstance(record.get("message"), str) and "Traceback (most recent call last):" in record["message"]:
        stacks = [record["message"]]
    projection = _Projection()
    stack = projection.text("\n\n".join(dict.fromkeys(stacks)), MAX_STACK_CHARS) if stacks else None
    context = {key: value for key, value in record.items() if key not in {
        "timestamp", "level", "logger", "message", "request_id", "exc_info", "exc_text", "stack_info", "stacktrace", "stack_trace", "traceback",
    }}
    context = projection.value(context)
    return {
        "log_id": log_id,
        "stacktrace": stack,
        "stacktrace_status": "available" if stack else "not_recorded",
        "context": context,
        "truncated": projection.truncated,
        "redacted": projection.redacted,
    }
