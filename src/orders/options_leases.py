"""Durable Orders-owned Guardian fences, using only the database clock.

No lease grants permission to submit an order. Group admission/dispatch also
needs Risk authorization, exact owned quantities and fresh runtime gates.
An expired lease is reacquired with a new epoch, even by the same instance.
"""

from datetime import timedelta, timezone
from typing import Callable
from uuid import uuid4

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_control import WriterLease, WriterLeaseClaim, WriterLeaseRenew

from .options_store import lock_account, row

LEASE_TTL_SECONDS = 15
HEARTBEAT_SECONDS = 5
MAX_VERSION = 2**53 - 1


def _conflict(condition, code, message):
    if not condition:
        raise OptionDomainError(code, message, status=409)


def _identifier(value):
    require(type(value) is str and 0 < len(value) <= 128 and value == value.strip(),
            "WRITER_REQUEST_INVALID", "A bounded protection session ID is required.")


class OptionWriterLeaseRepository:
    def __init__(self, session_factory: Callable):
        self.sessions = session_factory
        self.signals = None

    @staticmethod
    async def _now(session):
        # Query after acquiring locks. Statement time from a blocked SELECT
        # would allow a waiter to validate against a pre-lock timestamp.
        return (await row(session, "SELECT UTC_TIMESTAMP(6) AS now", {}))["now"]

    @staticmethod
    def _view(state, target):
        return WriterLease(execution_target=ExecutionTarget(account_id=target.account_id, broker=target.broker,
            environment=target.environment, profile_id=state["profile_id"], expected_generation=state["context_generation"]),
            protection_session_id=state["session_id"], guardian_instance_id=state["owner"], guardian_epoch=state["epoch"],
            expires_at=state["expires_at"].replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
            resource_version=state["row_version"])

    @staticmethod
    def _scope(state, target):
        _conflict(state["account_key"] == account_key(target), "EXECUTION_TARGET_CHANGED", "Session belongs to another account.")

    @staticmethod
    def _context(state, target):
        _conflict((state["profile_id"], state["context_generation"]) == (target.profile_id, target.expected_generation),
                  "WRITER_CONTEXT_FENCED", "Writer lease belongs to another profile or connection generation.")

    async def _state(self, session, session_id):
        return await row(session, "SELECT * FROM option_writer_lease WHERE session_id=:id FOR UPDATE", {"id": session_id})

    async def _event(self, session, state, target, kind):
        payload = self._view(state, target).model_dump(mode="json")
        await session.execute("""INSERT INTO option_writer_outbox
            (event_id,account_key,session_id,resource_version,event_kind,payload,created_at)
            VALUES (:id,:key,:session,:version,:kind,:payload,UTC_TIMESTAMP(6))""",
            {"id": digest([state["session_id"], state["row_version"]]), "key": state["account_key"],
             "session": state["session_id"], "version": state["row_version"], "kind": kind,
             "payload": canonical_bytes(payload).decode()})
        if self.signals is not None and kind == 'CLAIMED':
            session.after_commit(lambda: self.signals.notify('orders.options.context', state['account_key']))

    async def _change(self, session_id, request, kind):
        _identifier(session_id)
        model = WriterLeaseClaim if kind == "CLAIM" else WriterLeaseRenew
        # Revalidate nested models, including instances altered via model_copy.
        require(type(request) is model, "WRITER_REQUEST_INVALID", "Expected a typed writer operation.")
        request = model.model_validate(request.model_dump(mode="json"))
        target = request.context
        key = account_key(target)
        payload_hash = digest([session_id, kind, request.model_dump(mode="json")])
        async with self.sessions() as session:
            await lock_account(session, target)
            previous = await row(session, """SELECT payload_hash,response FROM option_writer_command
                WHERE account_key=:key AND command_id=:command""", {"key": key, "command": request.command_id})
            if previous:
                _conflict(previous["payload_hash"] == payload_hash, "IDEMPOTENCY_CONFLICT", "Writer command ID has different contents.")
                return WriterLease.model_validate(strict_json_loads(previous["response"]))
            emergency = await row(session, "SELECT command_id FROM option_emergency_exit WHERE active_session_id=:id", {"id": session_id})
            _conflict(emergency is None, "EMERGENCY_WRITER_ACTIVE", "Orders emergency exit retains the writer until terminal reconciliation.")
            # Use a unique-key write before a locking read of a potentially
            # absent lease. Two different accounts claiming the same session
            # must serialize here, without competing missing-row gap locks.
            creation = uuid4().hex
            if kind == "CLAIM":
                await session.execute("""INSERT INTO option_writer_lease
                    (session_id,account_key,owner,epoch,profile_id,context_generation,expires_at,row_version,created_at,updated_at,creation_token)
                    VALUES (:id,:key,:owner,1,:profile,:generation,UTC_TIMESTAMP(6),1,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),:creation)
                    ON DUPLICATE KEY UPDATE session_id=session_id""",
                    {"id": session_id, "key": key, "owner": request.guardian_instance_id, "profile": target.profile_id,
                     "generation": target.expected_generation, "creation": creation})
            state = await self._state(session, session_id)
            created = state is not None and state["creation_token"] == creation
            now = await self._now(session)
            if state:
                self._scope(state, target)
            if kind == "RENEW":
                _conflict(state is not None, "WRITER_LEASE_MISSING", "No writer lease exists for this session.")
                self._context(state, target)
                _conflict(state["owner"] == request.guardian_instance_id and state["epoch"] == request.guardian_epoch,
                          "WRITER_FENCED", "Only the current owner and epoch can renew.")
                _conflict(now < state["expires_at"], "WRITER_LEASE_EXPIRED", "An expired lease must be claimed with a new epoch.")
                epoch, version, changed = state["epoch"], state["row_version"] + 1, True
            else:
                if created:
                    _conflict(request.expected_epoch in (None, 0), "WRITER_EPOCH_CONFLICT", "Initial claim must expect no previous epoch.")
                    epoch, version, changed = 1, 1, True
                else:
                    _conflict(request.expected_epoch in (None, state["epoch"]), "WRITER_EPOCH_CONFLICT", "Writer epoch changed.")
                    _conflict(target.expected_generation >= state["context_generation"], "WRITER_CONTEXT_FENCED", "Connection generation cannot move backwards.")
                    if target.expected_generation == state["context_generation"]:
                        self._context(state, target)
                    if now < state["expires_at"]:
                        self._context(state, target)
                        _conflict(state["owner"] == request.guardian_instance_id, "WRITER_LEASE_BUSY", "An unexpired lease has another owner.")
                        # Claim is not heartbeat. A fresh command from the same
                        # live owner also does not extend the deadline.
                        epoch, version, changed = state["epoch"], state["row_version"], False
                    else:
                        epoch, version, changed = state["epoch"] + 1, state["row_version"] + 1, True
            _conflict(epoch <= MAX_VERSION and version <= MAX_VERSION, "WRITER_VERSION_EXHAUSTED", "Writer fence version exhausted.")
            if changed:
                params = {"id": session_id, "key": key, "owner": request.guardian_instance_id,
                    "epoch": epoch, "profile": target.profile_id, "generation": target.expected_generation,
                    "expires": now + timedelta(seconds=LEASE_TTL_SECONDS), "now": now, "version": version}
                await session.execute("""UPDATE option_writer_lease SET owner=:owner,epoch=:epoch,profile_id=:profile,
                    context_generation=:generation,expires_at=:expires,row_version=:version,updated_at=:now
                    WHERE session_id=:id AND account_key=:key""", params)
                state = await self._state(session, session_id)
                await self._event(session, state, target, "CLAIMED" if kind == "CLAIM" else "RENEWED")
            result = self._view(state, target)
            await session.execute("""INSERT INTO option_writer_command
                (account_key,command_id,session_id,operation,payload_hash,response,created_at)
                VALUES (:key,:command,:session,:kind,:hash,:response,UTC_TIMESTAMP(6))""",
                {"key": key, "command": request.command_id, "session": session_id, "kind": kind, "hash": payload_hash,
                 "response": canonical_bytes(result.model_dump(mode="json")).decode()})
            return result

    async def claim(self, session_id: str, request: WriterLeaseClaim) -> WriterLease:
        return await self._change(session_id, request, "CLAIM")

    async def renew(self, session_id: str, request: WriterLeaseRenew) -> WriterLease:
        return await self._change(session_id, request, "RENEW")

    async def assert_writer(self, session, target: ExecutionTarget, session_id: str, epoch: int, *, owner: str | None = None) -> WriterLease:
        """Call after the account lock, inside group admission/dispatch's transaction.

        Keeps the writer locked through the group mutation. A receipt or an
        earlier HTTP read is never a substitute for this check.
        """
        _identifier(session_id)
        require(type(epoch) is int and 1 <= epoch <= MAX_VERSION, "WRITER_REQUEST_INVALID", "An exact positive writer epoch is required.")
        state = await self._state(session, session_id)
        _conflict(state is not None, "WRITER_LEASE_MISSING", "No writer lease exists for this session.")
        self._scope(state, target)
        self._context(state, target)
        _conflict(state["epoch"] == epoch and (owner is None or state["owner"] == owner), "WRITER_FENCED", "Writer epoch or owner changed.")
        _conflict(await self._now(session) < state["expires_at"], "WRITER_LEASE_EXPIRED", "Writer lease has expired.")
        return self._view(state, target)

    async def get(self, target: ExecutionTarget, session_id: str) -> WriterLease:
        _identifier(session_id)
        async with self.sessions() as session:
            # Reads do not create an empty financial account.
            account = await row(session, "SELECT account_key FROM option_order_account WHERE account_key=:key FOR UPDATE", {"key": account_key(target)})
            state = await self._state(session, session_id) if account else None
            if state is None or state["account_key"] != account_key(target):
                raise OptionDomainError("WRITER_LEASE_NOT_FOUND", "Writer lease was not found for this account.", status=404)
            self._context(state, target)
            return self._view(state, target)

    async def emergency_status(self, target, session_id):
        from .options_emergency import retained
        async with self.sessions() as session:
            stored = await row(session, """SELECT * FROM option_emergency_exit WHERE account_key=:key AND session_id=:id
                ORDER BY created_at DESC,command_id DESC LIMIT 1""", {"key": account_key(target), "id": session_id})
            result = retained(stored) if stored else None
            require(result is None or result.request.context == target, "EXECUTION_TARGET_CHANGED", "Emergency belongs to another context.")
            return result
