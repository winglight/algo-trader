"""Trading-only revocable browser sessions. No raw refresh credential is persisted.

The SQLite file belongs on the existing DATA_DIR bind mount. Transactions serialize
refresh/logout across local workers; do not put this file on a network filesystem.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException
from ati_shared_sdk.common.http_security import InvalidTokenError, TokenExpiredError, verify_token

AUDIENCE = "ati-trading-browser"
ISSUER = "ati-trading"
COOKIE_NAME = "ati_trading_refresh"
COOKIE_PATH = "/api/auth"
GRACE_SECONDS = 10
ACCESS_REUSE_MARGIN_SECONDS = 30
AUTH_CACHE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}
REFRESH_FAILURE_REASONS = frozenset({
    "refresh_invalid", "refresh_cookie_missing", "refresh_credential_invalid",
    "session_missing_or_expired", "session_revoked", "session_idle_expired",
    "session_identity_changed", "session_expired", "refresh_rotation_mismatch",
    "refresh_replay_rejected", "store_unavailable",
})


def refresh_failure_reason(value: Any) -> str:
    """Only static categories may enter logs; never exception text or credentials."""
    return value if isinstance(value, str) and value in REFRESH_FAILURE_REASONS else "refresh_invalid"


class SessionUnavailable(Exception):
    """The durable session store could not be consulted; fail closed but retryably."""

    @property
    def storage_reason(self) -> str:
        cause = self.__cause__
        code = getattr(cause, "sqlite_errorcode", None)
        if type(code) is int and (code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return "sqlite_busy"
        if isinstance(cause, sqlite3.Error):
            return "sqlite_failure"
        if isinstance(cause, OSError):
            return "storage_io_failure"
        return "store_unavailable"


class RefreshInvalid(InvalidTokenError):
    def __init__(self, message: str = "Invalid refresh", *, reason: str = "refresh_invalid"):
        super().__init__(message)
        self.reason = refresh_failure_reason(reason)


@dataclass(frozen=True)
class Session:
    sid: str
    username: str
    roles: tuple[str, ...]
    idle_expires: int
    absolute_expires: int
    access_issued: int
    access_expires: int
    refresh_token: str = field(default="", repr=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _key(settings: Any, purpose: str) -> bytes:
    return hmac.new(str(settings.jwt_secret).encode(),
                    f"ati/trading/browser/v1/{purpose}".encode(), hashlib.sha256).digest()


def credential_version(settings: Any) -> str:
    identity = json.dumps([settings.admin_username, settings.admin_password, ["admin"]],
                          separators=(",", ":"), ensure_ascii=False)
    return hmac.new(_key(settings, "credential-version"), identity.encode(), hashlib.sha256).hexdigest()


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _segment(value: dict) -> str:
    return _encode(json.dumps(value, separators=(",", ":")).encode())


def _claims(token: str) -> tuple[dict, dict]:
    try:
        if not isinstance(token, str) or len(token) > 8192:
            raise ValueError
        header, payload, _ = token.split(".")
        def decode(value):
            return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        parsed_header, parsed_payload = decode(header), decode(payload)
        if not isinstance(parsed_header, dict) or not isinstance(parsed_payload, dict):
            raise ValueError
        return parsed_header, parsed_payload
    except (ValueError, TypeError, UnicodeError) as exc:
        raise InvalidTokenError("Malformed token") from exc


def create_browser_access(settings: Any, session: Session) -> tuple[str, int]:
    now = int(time.time())
    seconds = session.access_expires - now
    if seconds <= 0:
        raise RefreshInvalid("Session expired", reason="session_expired")
    header = {"alg": "HS256", "typ": "ati-trading-browser+jwt"}
    payload = {"iss": ISSUER, "aud": AUDIENCE, "token_use": "access",
               "sub": session.username, "roles": list(session.roles), "sid": session.sid,
               "iat": session.access_issued, "exp": session.access_expires}
    signing_input = f"{_segment(header)}.{_segment(payload)}"
    signature = hmac.new(_key(settings, "access"), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_encode(signature)}", seconds


def verify_trading_access(app: Any, token: str, legacy_secret: str) -> dict:
    header, claims = _claims(token)
    is_browser = header.get("typ") == "ati-trading-browser+jwt" or any(
        key in claims for key in ("aud", "sid", "token_use", "iss"))
    if not is_browser:
        try:
            return verify_token(token, legacy_secret)
        except (ValueError, UnicodeError, OverflowError) as exc:
            raise InvalidTokenError("Malformed legacy token") from exc
    # Browser-looking tokens never fall back to the permissive legacy verifier.
    settings = app.state.settings
    if (header != {"alg": "HS256", "typ": "ati-trading-browser+jwt"}
            or claims.get("iss") != ISSUER or claims.get("aud") != AUDIENCE
            or claims.get("token_use") != "access" or not isinstance(claims.get("sid"), str)):
        raise InvalidTokenError("Invalid browser audience")
    # SDK verifier accepts a string key; verify bytes without changing SDK consumers.
    signing_input, signature = token.rsplit(".", 1)
    expected = _encode(hmac.new(_key(settings, "access"), signing_input.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature):
        raise InvalidTokenError("Invalid browser signature")
    exp = claims.get("exp")
    if type(exp) is not int or type(claims.get("iat")) is not int:
        raise InvalidTokenError("Invalid browser expiry")
    if time.time() >= exp:
        raise TokenExpiredError("Token expired")
    session = get_session_store(app).validate(claims["sid"], settings)
    if claims.get("sub") != session.username or claims.get("roles") != list(session.roles):
        raise InvalidTokenError("Invalid browser principal")
    return claims


class BrowserSessionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise SessionUnavailable() from exc
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS browser_session (
                    sid TEXT PRIMARY KEY, username TEXT NOT NULL, roles TEXT NOT NULL,
                    credential_version TEXT NOT NULL, current_hash TEXT NOT NULL UNIQUE,
                    previous_hash TEXT, grace_until INTEGER NOT NULL, generation INTEGER NOT NULL,
                    idle_expires INTEGER NOT NULL, absolute_expires INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    access_issued INTEGER NOT NULL, access_expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS browser_session_absolute_expiry ON browser_session(absolute_expires);
            """)

    @contextmanager
    def _transaction(self, *, immediate: bool = True):
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=2)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield db
            db.commit()
        except (sqlite3.Error, OSError) as exc:
            if db is not None:
                db.rollback()
            raise SessionUnavailable() from exc
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _active(row, settings: Any, now: int) -> bool:
        return bool(row is not None and not row["revoked"]
                    and now < row["idle_expires"] and now < row["absolute_expires"]
                    and hmac.compare_digest(row["credential_version"], credential_version(settings))
                    and row["username"] == settings.admin_username)

    @staticmethod
    def _session(row, token: str = "") -> Session:
        return Session(row["sid"], row["username"], tuple(json.loads(row["roles"])),
                       row["idle_expires"], row["absolute_expires"],
                       row["access_issued"], row["access_expires"], token)

    def create(self, settings: Any, *, previous_token: str | None = None) -> Session:
        now = int(time.time())
        sid = secrets.token_urlsafe(24)
        token = self._mint_refresh(settings, sid, 0, secrets.token_urlsafe(32))
        absolute = now + max(1, min(30, int(getattr(settings, "browser_refresh_absolute_days", 30)))) * 86400
        idle = min(absolute, now + max(1, min(7, int(getattr(settings, "browser_refresh_idle_days", 7)))) * 86400)
        with self._transaction() as db:
            db.execute("DELETE FROM browser_session WHERE absolute_expires <= ?", (now,))
            if previous_token:
                self._revoke_token(db, previous_token, settings)
            db.execute("INSERT INTO browser_session VALUES (?,?,?,?,?,?,0,0,?,?,0,?,?)",
                       (sid, settings.admin_username, json.dumps(["admin"]), credential_version(settings),
                        _digest(token), None, idle, absolute, now,
                        min(idle, now + max(1, min(15, int(getattr(settings, "browser_access_minutes", 15)))) * 60)))
            row = db.execute("SELECT * FROM browser_session WHERE sid=?", (sid,)).fetchone()
        return self._session(row, token)

    def validate(self, sid: str, settings: Any) -> Session:
        with self._transaction(immediate=False) as db:
            row = db.execute("SELECT * FROM browser_session WHERE sid=?", (sid,)).fetchone()
            active = self._active(row, settings, int(time.time()))
        if active:
            return self._session(row)
        if row is not None and not row["revoked"]:
            # Recheck under a write transaction. A deferred read transaction
            # cannot reliably upgrade while another worker rotates a session.
            with self._transaction() as db:
                current = db.execute("SELECT * FROM browser_session WHERE sid=?", (sid,)).fetchone()
                if self._active(current, settings, int(time.time())):
                    return self._session(current)
                db.execute("UPDATE browser_session SET revoked=1 WHERE sid=? AND revoked=0", (sid,))
        raise RefreshInvalid("Session expired or revoked")

    def _authenticate_cookie(self, db, token: str, settings: Any) -> Session:
        """Non-rotating consent authentication, with no previous-cookie grace.

        The caller may hold the grant transaction so logout/refresh and consent
        cannot race between identity verification and a credential write.
        """
        sid, generation = self._verify_refresh(settings, token)
        row = db.execute("SELECT * FROM browser_session WHERE sid=?", (sid,)).fetchone()
        if (not self._active(row, settings, int(time.time()))
                or generation != row["generation"]
                or not hmac.compare_digest(_digest(token), row["current_hash"])):
            raise RefreshInvalid("Current browser credential required")
        return self._session(row)

    def authenticate_cookie(self, token: str, settings: Any) -> Session:
        with self._transaction(immediate=False) as db:
            return self._authenticate_cookie(db, token, settings)

    def refresh(self, token: str, settings: Any) -> Session:
        sid, generation = self._verify_refresh(settings, token)
        now, token_hash = int(time.time()), _digest(token)
        invalid = False
        invalid_reason = "refresh_invalid"
        result = None
        with self._transaction() as db:
            db.execute("DELETE FROM browser_session WHERE absolute_expires <= ?", (now,))
            row = db.execute("SELECT * FROM browser_session WHERE sid=?", (sid,)).fetchone()
            if not self._active(row, settings, now):
                invalid = True
                if row is None:
                    # Cleanup already removes absolute-expired rows. Do not
                    # pretend to distinguish those from a missing store row.
                    invalid_reason = "session_missing_or_expired"
                elif row["revoked"]:
                    invalid_reason = "session_revoked"
                elif now >= row["idle_expires"]:
                    invalid_reason = "session_idle_expired"
                else:
                    invalid_reason = "session_identity_changed"
                if row is not None:
                    db.execute("UPDATE browser_session SET revoked=1 WHERE sid=?", (row["sid"],))
            elif token_hash == row["current_hash"]:
                if (now < row["grace_until"] or
                        row["generation"] > 0 and now + ACCESS_REUSE_MARGIN_SECONDS < row["access_expires"]):
                    # Tabs arriving mid-session share the still-valid access and
                    # do not needlessly consume the current refresh credential.
                    result = self._session(row, token)
                else:
                    generation = row["generation"] + 1
                    child = self._child(settings, row["sid"], generation, token)
                    idle = min(row["absolute_expires"], now + max(1, min(7, int(getattr(settings, "browser_refresh_idle_days", 7)))) * 86400)
                    db.execute("UPDATE browser_session SET previous_hash=current_hash, current_hash=?, "
                               "generation=?, grace_until=?, idle_expires=?, access_issued=?, access_expires=? WHERE sid=?",
                               (_digest(child), generation, now + GRACE_SECONDS, idle, now,
                                min(idle, now + max(1, min(15, int(getattr(settings, "browser_access_minutes", 15)))) * 60), row["sid"]))
                    result = self._session(db.execute("SELECT * FROM browser_session WHERE sid=?",
                                                      (row["sid"],)).fetchone(), child)
            elif token_hash == row["previous_hash"] and now < row["grace_until"]:
                child = self._child(settings, row["sid"], row["generation"], token)
                if hmac.compare_digest(_digest(child), row["current_hash"]):
                    result = self._session(row, child)
                else:
                    invalid = True
                    invalid_reason = "refresh_rotation_mismatch"
            else:
                # A consumed token outside the bounded retry window signals replay.
                db.execute("UPDATE browser_session SET revoked=1 WHERE sid=?", (row["sid"],))
                invalid = True
                invalid_reason = "refresh_replay_rejected"
        if invalid or result is None:
            raise RefreshInvalid("Refresh expired or revoked", reason=invalid_reason)
        return result

    @staticmethod
    def _child(settings: Any, sid: str, generation: int, parent: str) -> str:
        message = json.dumps([AUDIENCE, 1, sid, generation, parent], separators=(",", ":")).encode()
        nonce = _encode(hmac.new(_key(settings, "refresh-rotation"), message, hashlib.sha256).digest())
        return BrowserSessionStore._mint_refresh(settings, sid, generation, nonce)

    @staticmethod
    def _mint_refresh(settings: Any, sid: str, generation: int, nonce: str) -> str:
        body = f"v1.{sid}.{generation}.{nonce}"
        proof = _encode(hmac.new(_key(settings, "refresh-proof"), body.encode(), hashlib.sha256).digest())
        return f"{body}.{proof}"

    @staticmethod
    def _verify_refresh(settings: Any, token: str) -> tuple[str, int]:
        try:
            if not isinstance(token, str) or len(token) > 256:
                raise ValueError
            version, sid, generation, nonce, proof = token.split(".")
            if version != "v1" or len(sid) != 32 or len(nonce) != 43 or len(generation) > 10:
                raise ValueError
            expected = BrowserSessionStore._mint_refresh(settings, sid, int(generation), nonce)
            if not hmac.compare_digest(token, expected) or int(generation) < 0:
                raise ValueError
            return sid, int(generation)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise RefreshInvalid("Invalid refresh", reason="refresh_credential_invalid") from exc

    @staticmethod
    def _revoke_token(db, token: str, settings: Any) -> None:
        try:
            sid, _ = BrowserSessionStore._verify_refresh(settings, token)
        except RefreshInvalid:
            return
        db.execute("UPDATE browser_session SET revoked=1 WHERE sid=?", (sid,))

    def revoke(self, token: str | None, settings: Any, *, sid: str | None = None) -> None:
        with self._transaction() as db:
            if token:
                self._revoke_token(db, token, settings)
            if sid:
                db.execute("UPDATE browser_session SET revoked=1 WHERE sid=?", (sid,))


def get_session_store(app: Any) -> BrowserSessionStore:
    store = getattr(app.state, "browser_session_store", None)
    if store is None:
        configured = getattr(app.state.settings, "browser_session_db_path", "")
        path = configured or str(Path(os.environ.get("DATA_DIR", "data")) / "trading-browser-sessions.sqlite3")
        store = BrowserSessionStore(path)
        app.state.browser_session_store = store
    return store


def require_browser_origin(request: Any, *, csrf: bool = True) -> None:
    origin = request.headers.get("origin", "")
    parts = urlsplit(origin)
    settings = request.app.state.settings
    allowed = set(getattr(settings, "browser_auth_allowed_origins", ()) or ())
    origin_scheme = {"ws": "http", "wss": "https"}.get(request.url.scheme, request.url.scheme)
    allowed.add(str(request.url.replace(scheme=origin_scheme, path="", query="", fragment="")).rstrip("/"))
    if (not origin or origin == "null" or parts.scheme not in {"http", "https"}
            or not parts.netloc or parts.path or parts.query or parts.fragment
            or parts.username or parts.password or origin not in allowed
            or request.headers.get("sec-fetch-site") == "cross-site"
            or (csrf and request.headers.get("x-ati-csrf") != "1")):
        raise HTTPException(403, detail={"code": "csrf_rejected", "message": "Untrusted browser origin"}, headers=AUTH_CACHE_HEADERS)


def cookie_secure(request: Any) -> bool:
    secure = bool(getattr(request.app.state.settings, "browser_cookie_secure", True))
    origin = urlsplit(request.headers.get("origin", ""))
    loopbacks = {"localhost", "127.0.0.1", "::1"}
    if origin.scheme != "https" and origin.hostname not in loopbacks:
        raise HTTPException(403, detail={"code": "secure_transport_required"}, headers=AUTH_CACHE_HEADERS)
    if not secure:
        # An explicit development exception never permits remote plaintext cookies.
        if request.url.hostname not in loopbacks or urlsplit(request.headers.get("origin", "")).hostname not in loopbacks:
            raise HTTPException(403, detail={"code": "secure_transport_required"}, headers=AUTH_CACHE_HEADERS)
    return secure


def set_refresh_cookie(response: Any, request: Any, session: Session) -> None:
    response.set_cookie(COOKIE_NAME, session.refresh_token,
                        max_age=max(0, min(session.idle_expires, session.absolute_expires) - int(time.time())),
                        path=COOKIE_PATH, secure=cookie_secure(request), httponly=True, samesite="lax")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def browser_eula_accepted(app: Any, username: str) -> bool:
    manager = getattr(app.state, "license_manager", None)
    checker = getattr(manager, "is_eula_accepted", None)
    if not callable(checker):
        raise SessionUnavailable("License state unavailable")
    try:
        return bool(checker(username))
    except Exception as exc:
        raise SessionUnavailable("License state unavailable") from exc


async def guard_browser_websocket(websocket: Any, *, force: bool = False) -> bool:
    """Check before each inbound command/outbound event; no token is retained."""
    state = getattr(websocket, "state", None)
    sid = getattr(state, "browser_session_id", None)
    if not sid:
        return True
    try:
        if time.time() >= state.browser_access_expires:
            raise TokenExpiredError("Token expired")
        if not force and time.monotonic() < getattr(state, "browser_validation_until", 0):
            return True
        # A five-second authorization lease bounds cross-worker revocation without
        # blocking the event loop or opening a SQLite connection per market tick.
        session = await asyncio.to_thread(get_session_store(websocket.app).validate, sid, websocket.app.state.settings)
        if not await asyncio.to_thread(browser_eula_accepted, websocket.app, session.username):
            try:
                await websocket.close(code=4403, reason="eula_acceptance_required")
            except RuntimeError:
                pass
            return False
        state.browser_validation_until = time.monotonic() + 5
        return True
    except SessionUnavailable:
        code, reason = 1013, "authentication temporarily unavailable"
    except InvalidTokenError:
        code, reason = 4401, "authentication expired or revoked"
    try:
        await websocket.close(code=code, reason=reason)
    except RuntimeError:
        pass
    return False

