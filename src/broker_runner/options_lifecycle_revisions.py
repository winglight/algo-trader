"""Account-scoped Alpaca NTA revisions from retained, explicit native states."""

from dataclasses import replace
from hashlib import sha256

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionLifecycleEvent, check, option_from_payload
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads
from ati_shared_sdk.common.options.errors import require


def economics(event):
    return {key: value for key, value in dataclass_to_payload(event).items()
        if key not in {"revision", "correction_of_revision", "observed_at", "raw_ref"}}


class LifecycleRevisions:
    def __init__(self, sessions, scope):
        self.sessions, self.scope = sessions, scope

    async def record(self, event, native_status):
        check(type(event) is OptionLifecycleEvent and event.source == "ALPACA_OPTION_NTA"
              and native_status in {"executed", "correct", "canceled"}, "Unsupported native lifecycle revision")
        params = {"key": self.scope.execution_target, "event": digest([event.source, event.event_id])}
        async with self.sessions() as session:
            await session.execute("INSERT IGNORE INTO broker_option_lifecycle_account (account_key) VALUES (:key)", params)
            await session.execute("SELECT account_key FROM broker_option_lifecycle_account WHERE account_key=:key FOR UPDATE", params)
            raw = (await session.execute("""SELECT raw_payload FROM broker_option_lifecycle_evidence
                WHERE account_key=:key AND raw_hash=:raw""", {**params, "raw": event.raw_ref})).mappings().first()
            require(raw is not None, "LIFECYCLE_SOURCE_MISSING", "Retain the original native proof before recording a revision.")
            require(sha256(bytes(raw["raw_payload"])).hexdigest() == event.raw_ref,
                    "LIFECYCLE_SOURCE_CONFLICT", "Retained native lifecycle proof changed.")
            rows = (await session.execute("""SELECT payload,payload_hash,raw_hash,native_status FROM broker_option_lifecycle_revision
                WHERE account_key=:key AND activity_key=:event ORDER BY revision DESC""", params)).mappings().all()
            old = None
            if rows:
                wire = strict_json_loads(rows[0]["payload"])
                require(digest(wire) == rows[0]["payload_hash"], "LIFECYCLE_REVISION_CONFLICT", "Stored lifecycle revision changed.")
                old = option_from_payload(OptionLifecycleEvent, wire)
                # Replayed original bytes cannot undo a later correction/cancel.
                if any(row["raw_hash"] == event.raw_ref for row in rows):
                    return old
                before, after = economics(old), economics(event)
                financial = {"signed_option_contracts_delta", "delivered_shares", "cash_delta"}
                check({k: v for k, v in before.items() if k not in financial} ==
                      {k: v for k, v in after.items() if k not in financial}, "Lifecycle correction changed its identity")
                if native_status == "canceled":
                    if rows[0]["native_status"] == "canceled":
                        previous = strict_json_loads(rows[1]["payload"])
                        require(digest(previous) == rows[1]["payload_hash"], "LIFECYCLE_REVISION_CONFLICT", "Stored lifecycle revision changed.")
                        check(economics(option_from_payload(OptionLifecycleEvent, previous)) == after,
                              "Cancellation differs from the canceled lifecycle economics")
                        return old
                    check(before == after, "Cancellation must identify the latest reported lifecycle economics")
                elif before == after:
                    return old
                else:
                    check(native_status == "correct" and old.signed_option_contracts_delta != 0,
                          "Changed lifecycle economics require an explicit native correction")
            else:
                check(native_status == "executed", "Lifecycle correction needs its retained original activity")
            if native_status == "canceled":
                event = replace(event, signed_option_contracts_delta=0, delivered_shares=0, cash_delta="0")
            event = replace(event, revision=1 if old is None else old.revision + 1,
                            correction_of_revision=None if old is None else old.revision)
            payload = dataclass_to_payload(event)
            await session.execute("""INSERT INTO broker_option_lifecycle_revision
                (account_key,activity_key,revision,native_status,raw_hash,payload_hash,payload)
                VALUES (:key,:event,:revision,:status,:raw,:hash,:payload)""",
                {**params, "revision": event.revision, "status": native_status, "raw": event.raw_ref,
                 "hash": digest(payload), "payload": canonical_bytes(payload).decode()})
            return event
