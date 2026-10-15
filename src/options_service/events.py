"""Transaction-owned event feed and receipt delivery; Redis is not authority."""

from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import require

from .repository import checked, row, wire


class LocalEvents:
    def __init__(self, repository):
        self.repository = repository
        self.signals = None

    async def append(self, session, *, subject, aggregate_type, aggregate_id, aggregate_version,
                     target, event_type, command_id, payload):
        # This lock stays held until the effect transaction commits. A feed
        # cursor cannot skip a lower sequence whose effect is still uncommitted.
        await session.execute("""INSERT INTO option_local_event_cursor (subject,sequence)
            VALUES (:subject,0) ON DUPLICATE KEY UPDATE subject=subject""", {"subject": subject})
        cursor = await row(session, "SELECT sequence FROM option_local_event_cursor WHERE subject=:subject FOR UPDATE", {"subject": subject})
        sequence = cursor["sequence"] + 1
        now = utc_string(await self.repository.now(session))
        event = dict(event_id=digest([subject, sequence]), schema_version="1.0", producer="options-service",
            aggregate_type=aggregate_type, aggregate_id=aggregate_id, aggregate_version=aggregate_version,
            execution_target=target, event_type=event_type, event_time=now, available_at=now,
            causation_command_id=command_id, payload_hash=digest(payload), payload=payload)
        await session.execute("INSERT INTO option_local_event (subject,sequence,event_id,payload,payload_hash) VALUES (:subject,:sequence,:id,:payload,:hash)",
            dict(subject=subject, sequence=sequence, id=event["event_id"], payload=wire(event), hash=digest(event)))
        await session.execute("UPDATE option_local_event_cursor SET sequence=:sequence WHERE subject=:subject",
            dict(subject=subject, sequence=sequence))
        if self.signals is not None:
            session.after_commit(lambda: self.signals.notify('options.local', subject))
        return event

    async def basket(self, session, basket_id, event_type, command_id, payload, *, aggregate_type="LocalBasket", aggregate_id=None, version=None):
        basket = await row(session, "SELECT * FROM option_local_basket WHERE basket_id=:id", {"id": basket_id})
        event = await self.append(session, subject=basket["subject"], aggregate_type=aggregate_type,
            aggregate_id=aggregate_id or basket_id, aggregate_version=version or basket["resource_version"],
            target=checked(basket["context"], basket["context_hash"]), event_type=event_type,
            command_id=command_id, payload=payload)
        if self.signals is not None:
            scope = digest([basket['subject'], basket_id])
            session.after_commit(lambda: self.signals.notify('options.workspace', scope))
            if event_type in {'round.state', 'control.state'}:
                session.after_commit(lambda: self.signals.notify('options.performance', basket_id))
        return event

    async def feed(self, subject, *, cursor=0, limit=100):
        require(type(cursor) is int and cursor >= 0 and type(limit) is int and 1 <= limit <= 200,
                "EVENT_CURSOR_INVALID", "Use a nonnegative cursor and a limit from 1 to 200.")
        async with self.repository.sessions() as session:
            head = await row(session, "SELECT sequence FROM option_local_event_cursor WHERE subject=:subject", {"subject": subject})
            sequence = head["sequence"] if head else 0
            require(cursor <= sequence, "EVENT_CURSOR_AHEAD", "Reset the projection before resuming an unknown cursor.")
            rows = (await session.execute("""SELECT * FROM option_local_event
                WHERE subject=:subject AND sequence>:cursor ORDER BY sequence LIMIT :limit""",
                dict(subject=subject, cursor=cursor, limit=limit))).mappings().all()
            items = []
            for item in rows:
                event = checked(item["payload"], item["payload_hash"])
                require(event["payload_hash"] == digest(event["payload"]), "LOCAL_EVENT_CHANGED", "Event payload changed.")
                items.append({"sequence": item["sequence"], "event": event})
            return {"items": items, "next_cursor": rows[-1]["sequence"] if rows else cursor,
                    "as_of": utc_string(await self.repository.now(session)), "projection_revision": sequence}


class LocalReceiptDelivery:
    def __init__(self, repository, transport):
        self.repository, self.transport = repository, transport

    async def run_once(self):
        async with self.repository.sessions() as session:
            rows = (await session.execute("""SELECT o.* FROM option_local_outbox o
                LEFT JOIN option_local_delivery d ON d.event_id=o.event_id
                WHERE o.kind='IMPORT_RECEIPT' AND (d.event_id IS NULL OR
                  (d.ack IS NULL AND d.next_attempt_at<=UTC_TIMESTAMP(6)))
                ORDER BY o.created_at,o.event_id LIMIT 100""")).mappings().all()
        for item in rows:
            from ati_shared_sdk.common.options.models import ImportReceipt
            receipt = ImportReceipt.model_validate(checked(item["payload"], item["payload_hash"]))
            # Network I/O is outside the transaction. Response loss replays the
            # immutable receipt; only its exact peer ACK completes delivery.
            try:
                ack = (await self.transport.deliver_receipt(receipt)).check(receipt)
            except Exception as exc:
                code = getattr(exc, "code", "EXCHANGE_DELIVERY_UNAVAILABLE")
                async with self.repository.sessions() as session:
                    await session.execute("""INSERT INTO option_local_delivery (event_id,receipt_hash,last_error,next_attempt_at)
                        VALUES (:id,:receipt,:error,DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 30 SECOND))
                        ON DUPLICATE KEY UPDATE last_error=IF(ack IS NULL,:error,last_error),
                        next_attempt_at=IF(ack IS NULL,DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 30 SECOND),next_attempt_at)""",
                        dict(id=item["event_id"], receipt=item["payload_hash"], error=code))
                continue
            async with self.repository.sessions() as session:
                await session.execute("""INSERT INTO option_local_delivery (event_id,receipt_hash,ack,ack_hash)
                    VALUES (:id,:receipt,:ack,:hash) ON DUPLICATE KEY UPDATE
                    ack=COALESCE(ack,:ack),ack_hash=COALESCE(ack_hash,:hash),last_error=NULL""",
                    dict(id=item["event_id"], receipt=item["payload_hash"], ack=wire(ack.model_dump(mode="json")),
                         hash=digest(ack.model_dump(mode="json"))))


def round_summary(payload):
    details = payload.get("protection") or {}
    protection = details.get("session", {})
    market = details.get("market_evidence") or {}
    evaluation = details.get("last_evaluation") or {}
    return {"round_id": payload["round_id"], "state": payload["state"], "reasons": payload["reasons"],
            "local_observation": payload.get("local_observation"),
            "protection": {key: protection.get(key) for key in
                ("status", "actual_legs", "effective_stop_value", "highwater_value", "active_close_group_id",
                 "lease_expires_at", "resource_version")},
            "protection_observation": dict(evaluated_at=evaluation.get("evaluated_at"),
                exit_requested=details.get("active_close_intent_id") is not None,
                close_reason=details.get("close_reason"), health_reasons=details.get("health_reasons", []),
                market_observed_at=market.get("observed_at"), market_expires_at=market.get("expires_at"),
                market_feed=market.get("feed"), capability_revision=market.get("capability_revision"))}
