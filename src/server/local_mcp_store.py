"""Durable Local OAuth credentials; no raw codes/tokens or copied user database.

All consume/rotate/revoke transitions run under the existing SQLite transaction
primitive. There is no positive authorization cache and no network I/O here.
"""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
import hmac
import json
import secrets
from threading import Lock
import time
from uuid import uuid4

from ati_shared_sdk.common.oauth_security import consume_code, family_active, refresh_transition
from ati_shared_sdk.common.options.oauth_scopes import SCOPES
from .local_mcp_policy import resource_policy
from . import operation_registry as operations
from .browser_sessions import credential_version, RefreshInvalid, SessionUnavailable

GRANT_DURATIONS = {
    "3600": "1 hour",
    "86400": "1 day",
    "604800": "7 days",
    "2592000": "30 days",
    "7776000": "90 days",
}
DEFAULT_GRANT_DURATION = "7776000"


class RefreshScopeInvalid(ValueError):
    """Requested refresh scope is not the unchanged consented scope set."""


def hashed(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class LocalMCPStore:
    def __init__(self, sessions):
        self.sessions = sessions
        self._verification_inputs = OrderedDict()
        self._verification_lock = Lock()
        with sessions._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS local_mcp_oauth (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO local_mcp_oauth VALUES (1,?)",
                (json.dumps(dict(clients=[], consents=[], codes=[], tokens=[], rate=[])),),
            )

            # Older workers may still write the document. Let SQLite change the
            # revision atomically with every replacement, including theirs.
            db.execute("CREATE TABLE IF NOT EXISTS local_mcp_revision (id INTEGER PRIMARY KEY, value BLOB NOT NULL)")
            db.execute("INSERT OR IGNORE INTO local_mcp_revision VALUES (1, randomblob(16))")
            for event in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS local_mcp_revision_{event}
                            AFTER {event} ON local_mcp_oauth BEGIN
                            UPDATE local_mcp_revision SET value=randomblob(16) WHERE id=1; END""")

    @staticmethod
    def _decode_state(row):
        try:
            state = json.loads(row["payload"])
            if (not isinstance(state, dict)
                    or set(state) != {"clients", "consents", "codes", "tokens", "rate"}
                    or any(not isinstance(v, list) or any(not isinstance(x, dict) for x in v)
                           for v in state.values())):
                raise ValueError()
        except (TypeError, ValueError, KeyError):
            raise SessionUnavailable() from None
        return state

    def transaction(self, operation, *, write=True):
        with self.sessions._transaction(immediate=write) as db:
            state = self._decode_state(db.execute("SELECT payload FROM local_mcp_oauth WHERE id=1").fetchone())
            try:
                result = operation(state, db)
            except (KeyError, TypeError, AttributeError):
                raise SessionUnavailable() from None
            if write:
                db.execute(
                    "UPDATE local_mcp_oauth SET payload=? WHERE id=1",
                    (json.dumps(state, separators=(",", ":")),),
                )
            return deepcopy(result)

    def register(self, metadata, *, peer):
        def op(state, db):
            now = time.time()
            state["rate"] = [x for x in state["rate"] if x["at"] > now - 60]
            # Reclaim abandoned registrations, never an in-progress or live grant.
            protected = {
                x["clientId"]
                for x in state["tokens"]
                if x["refreshExpires"] > now and family_active(state["tokens"], x["familyId"])
            }
            protected.update(
                x["clientId"]
                for x in state["codes"]
                if x["expires"] > now and x["status"] == "active"
            )
            protected.update(
                x["values"]["client_id"] for x in state["consents"] if x["expires"] > now
            )
            reclaim = sorted(
                (
                    x
                    for x in state["clients"]
                    if x["client_id"] not in protected and x["client_id_issued_at"] < now - 1800
                ),
                key=lambda x: x["client_id_issued_at"],
            )
            for item in reclaim:
                if len(state["clients"]) < 1000 and item["client_id_issued_at"] >= now - 30 * 86400:
                    break
                state["clients"].remove(item)
            if len(state["clients"]) >= 1000 or sum(x["peer"] == peer for x in state["rate"]) >= 10:
                raise ValueError("registration_rate_limited")
            state["rate"].append(dict(peer=peer, at=now))
            item = dict(
                metadata,
                client_id="local_mcp_client_" + uuid4().hex,
                client_id_issued_at=int(now),
                status="active",
            )
            state["clients"].append(item)
            return item

        return self.transaction(op)

    def client(self, client_id):
        return self.transaction(
            lambda state, db: next(
                (
                    x
                    for x in state["clients"]
                    if x["client_id"] == client_id and x["status"] == "active"
                ),
                None,
            ),
            write=False,
        )

    def consent(self, session, values, binding, settings, cookie):
        nonce = secrets.token_urlsafe(32)
        values=deepcopy(values)
        values.setdefault('offeredOperationIds',sorted(operations.ceiling(values.get('offeredScopes',values['scopes']),values['resource']).values()))
        values['catalogPolicyRevision']=operations.revision()

        def op(state, db):
            current = self.sessions._authenticate_cookie(db, cookie, settings)
            if current.sid != session.sid:
                raise RefreshInvalid("Browser session changed")
            now = time.time()
            state["consents"] = [x for x in state["consents"] if x["expires"] > now]
            if len(state["consents"]) >= 200:
                raise ValueError("too_many_pending_consents")
            state["consents"].append(
                dict(
                    nonce=hashed(nonce),
                    sid=session.sid,
                    username=session.username,
                    roles=list(session.roles),
                    binding=binding,
                    credentialVersion=credential_version(settings),
                    values=values,
                    expires=now + 300,
                )
            )

        self.transaction(op)
        return nonce

    def decide(self, nonce, session, binding, settings, approve, cookie, allowed, selected,
               duration=DEFAULT_GRANT_DURATION):
        if duration not in GRANT_DURATIONS:
            raise ValueError("Invalid authorization duration")

        def op(state, db):
            item = next(
                (x for x in state["consents"] if hmac.compare_digest(x["nonce"], hashed(nonce))),
                None,
            )
            if item is None or item["sid"] != session.sid:
                return None
            state["consents"].remove(item)
            current = self.sessions._authenticate_cookie(db, cookie, settings)
            if (
                item["expires"] <= time.time()
                or item["binding"] != binding
                or item["credentialVersion"] != credential_version(settings)
                or current.sid != session.sid
            ):
                return None
            values = item["values"]
            if not approve:
                return values, None
            offered = values.get("offeredScopes", values["scopes"])
            if (
                resource_policy(values["resource"], values["issuer"])[1] not in selected
                or len(selected) != len(set(selected))
                or not set(selected).issubset(offered)
                or not set(selected).issubset(allowed)
                or not any(
                    c["client_id"] == values["client_id"]
                    and c["status"] == "active"
                    and values["redirect_uri"] in c["redirect_uris"]
                    and set(selected).issubset(c.get("scope", " ".join(SCOPES)).split())
                    for c in state["clients"]
                )
            ):
                return None
            code = "lmcp_code_" + secrets.token_urlsafe(32)
            now = time.time()
            state["codes"] = [x for x in state["codes"] if x["expires"] > now]
            state["codes"].append(
                dict(
                    consentedOperationIds=sorted(set(values['offeredOperationIds']) & set(operations.ceiling(selected,values['resource']).values())),
                    catalogPolicyRevision=values['catalogPolicyRevision'],
                    codeHash=hashed(code),
                    status="active",
                    expires=now + 120,
                    familyExpires=now + int(duration),
                    clientId=values["client_id"],
                    redirectUri=values["redirect_uri"],
                    resource=values["resource"],
                    issuer=values["issuer"],
                    scopes=[scope for scope in offered if scope in selected],
                    codeChallenge=values["code_challenge"],
                    codeChallengeMethod="S256",
                    username=item["username"],
                    roles=item["roles"],
                    credentialVersion=item["credentialVersion"],
                    binding=binding,
                )
            )
            return values, code

        return self.transaction(op)

    @staticmethod
    def _subject(record, binding, settings, issuer):
        return (
            record.get("username") == settings.admin_username
            and record.get("roles") == ["admin"]
            and isinstance(record.get("scopes"), list)
            and resource_policy(record.get("resource"), issuer)[1] in record["scopes"]
            and set(record["scopes"]).issubset(resource_policy(record.get("resource"), issuer)[0])
            and record.get("credentialVersion") == credential_version(settings)
            and record.get("binding") == binding
            and record.get("issuer") == issuer
        )

    @staticmethod
    def _disable(state, family):
        for item in state["tokens"]:
            if item["familyId"] == family:
                item["status"] = item["refreshStatus"] = "revoked"

    @staticmethod
    def _issue(state, source, family=None):
        access, refresh = (
            "lmcp_" + secrets.token_urlsafe(32),
            "lmcp_refresh_" + secrets.token_urlsafe(32),
        )
        now = time.time()
        absolute = source.get("familyExpires", now + int(DEFAULT_GRANT_DURATION))
        record = {
            key: deepcopy(source[key])
            for key in (
                "clientId",
                "resource",
                "issuer",
                "scopes",
                "username",
                "roles",
                "credentialVersion",
                "binding",
            )
        }
        record.update(consentedOperationIds=deepcopy(source.get('consentedOperationIds',operations.legacy_ceiling(source['scopes'],source['resource']))),
                      catalogPolicyRevision=source.get('catalogPolicyRevision','legacy-baseline-v1'))
        record.update(
            familyId=family or uuid4().hex,
            accessHash=hashed(access),
            refreshHash=hashed(refresh),
            status="active",
            refreshStatus="active",
            issued=now,
            expires=min(now + 900, absolute),
            refreshExpires=min(now + 30 * 86400, absolute),
            familyExpires=absolute,
        )
        state["tokens"].append(record)
        return dict(
            access_token=access,
            refresh_token=refresh,
            token_type="Bearer",
            expires_in=int(record["expires"] - now),
            scope=" ".join(record["scopes"]),
        )

    def exchange(self, values, binding, settings, issuer, allowed):
        def op(state, db):
            if not any(
                x["client_id"] == values["client_id"] and x["status"] == "active"
                for x in state["clients"]
            ):
                return None
            if values["grant_type"] == "authorization_code":
                record = next(
                    (
                        x
                        for x in state["codes"]
                        if hmac.compare_digest(x["codeHash"], hashed(values.get("code", "")))
                    ),
                    None,
                )
                if record is None:
                    return None
                valid = consume_code(
                    record,
                    now=time.time(),
                    expires=record["expires"],
                    client_id=values["client_id"],
                    resource=values["resource"],
                    redirect_uri=values.get("redirect_uri", ""),
                    verifier=values.get("code_verifier", ""),
                )
                if (
                    not valid
                    or not self._subject(record, binding, settings, issuer)
                    or not set(record["scopes"]).issubset(allowed)
                ):
                    return None
                record["status"] = "used"
                return self._issue(state, record)
            record = next(
                (
                    x
                    for x in state["tokens"]
                    if hmac.compare_digest(
                        x["refreshHash"], hashed(values.get("refresh_token", ""))
                    )
                ),
                None,
            )
            if record is None:
                return None
            transition = refresh_transition(
                record,
                tokens=state["tokens"],
                now=time.time(),
                expires=record["refreshExpires"],
                client_id=values["client_id"],
                resource=values["resource"],
            )
            if transition in {"replay", "expired"}:
                self._disable(state, record["familyId"])
            if transition != "rotate":
                return None
            if not self._subject(record, binding, settings, issuer) or not set(
                record["scopes"]
            ).issubset(allowed):
                self._disable(state, record["familyId"])
                return None
            # The current record shares access and refresh grant scopes. Accept
            # explicit same-scope refreshes; do not silently ignore a downscope
            # request and issue a wider access token. Compare inside this same
            # transaction, after client/replay/native checks and before consume.
            requested_scope = values.get("scope")
            if requested_scope is not None and set(requested_scope.split()) != set(
                record["scopes"]
            ):
                raise RefreshScopeInvalid()
            record["refreshStatus"] = "used"
            return self._issue(state, record, record["familyId"])

        return self.transaction(op)

    @staticmethod
    def _verification_input(state, access_hash):
        record = next((x for x in state["tokens"] if hmac.compare_digest(x["accessHash"], access_hash)), None)
        if record is None:
            return None, False, False
        family_ok = family_active(state["tokens"], record["familyId"])
        client_ok = any(c["client_id"] == record["clientId"] and c["status"] == "active" for c in state["clients"])
        return record, family_ok, client_ok

    def _read_verification_input(self, access_hash):
        # Store only parsed inputs to the verifier. Every request reads the
        # durable revision, then checks current time, credentials and binding.
        with self.sessions._transaction(immediate=False) as db:
            row = db.execute("SELECT value FROM local_mcp_revision WHERE id=1").fetchone()
            if row is None:
                raise SessionUnavailable()
            key = (row["value"], access_hash)
            with self._verification_lock:
                if key in self._verification_inputs:
                    self._verification_inputs.move_to_end(key)
                    return self._verification_inputs[key]
            payload = db.execute("SELECT payload FROM local_mcp_oauth WHERE id=1").fetchone()
        # Parsing large grants needn't hold a shared SQLite lock. Both the bytes
        # and revision above came from one committed snapshot.
        try:
            inputs = self._verification_input(self._decode_state(payload), access_hash)
        except (KeyError, TypeError, AttributeError):
            raise SessionUnavailable() from None
        if inputs[0] is not None:
            with self._verification_lock:
                self._verification_inputs[key] = inputs
                if len(self._verification_inputs) > 32:
                    self._verification_inputs.popitem(last=False)
        return inputs

    def verify(self, token, binding, settings, issuer, resource):
        access_hash = hashed(token)

        def check(inputs, state=None):
            record, family_ok, client_ok = inputs
            if record is None:
                return False, None
            if not self._subject(record, binding, settings, issuer) or record["resource"] != resource:
                if state is None:
                    return True, None
                self._disable(state, record["familyId"])
                return False, None
            if record["status"] != "active" or record["expires"] <= time.time() or not family_ok or not client_ok:
                return False, None
            if "consentedOperationIds" not in record:
                if state is None:
                    return True, None
                record["consentedOperationIds"] = operations.legacy_ceiling(record["scopes"], record["resource"])
                record["catalogPolicyRevision"] = "legacy-baseline-v1"
            keys = ("username", "roles", "scopes", "issued", "expires", "familyId",
                    "consentedOperationIds", "catalogPolicyRevision")
            return False, {k: deepcopy(record[k]) for k in keys}

        try:
            needs_write, result = check(self._read_verification_input(access_hash))
        except (KeyError, TypeError, AttributeError):
            raise SessionUnavailable() from None
        if needs_write:
            # Re-read after acquiring the writer lock; a rotation or revocation
            # may have committed since the read-only observation.
            _, result = self.transaction(lambda state, db: check(self._verification_input(state, access_hash), state))
        return result

    def revoke(self, token, client_id):
        def op(state, db):
            record = next(
                (
                    x
                    for x in state["tokens"]
                    if x["clientId"] == client_id
                    and (
                        hmac.compare_digest(x["accessHash"], hashed(token))
                        or hmac.compare_digest(x["refreshHash"], hashed(token))
                    )
                ),
                None,
            )
            if record:
                self._disable(state, record["familyId"])

        self.transaction(op)

    def grants(self, username, offset=0, limit=100):
        def op(state, db):
            rows = {}
            for item in state["tokens"]:
                if item["username"] == username:
                    family = item["familyId"]
                    previous = rows.get(family)
                    rows[family] = dict(
                        id=family,
                        client_id=item["clientId"],
                        scopes=item["scopes"],
                        resource=item["resource"],
                        authorized_at=previous["authorized_at"] if previous else item["issued"],
                        active=family_active(state["tokens"], family)
                        and item["refreshExpires"] > time.time(),
                    )
            return list(reversed(list(rows.values())))[offset:offset+limit]

        return self.transaction(op, write=False)

    def revoke_grant(self, family, username):
        def op(state, db):
            if any(x["familyId"] == family and x["username"] == username for x in state["tokens"]):
                self._disable(state, family)

        self.transaction(op)
