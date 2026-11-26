"""At-least-once Runner delivery into the Orders raw and financial authority."""

import asyncio
import logging
from base64 import b64decode

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.broker_journal import JournalPage, JournalQuery
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.execution_identity_evidence import NativeIdentityEvidence

from .options_inbox import OptionEventInbox
from .options_ownership import payload, rows
from .options_store import lock_account, row


LOGGER = logging.getLogger(__name__)


def _report_fee_collection_error(error, *, trigger):
    code = error.code if isinstance(error, OptionDomainError) else None
    if code in {'OPTION_CONTEXT_REQUIRED', 'EXECUTION_TARGET_CHANGED'}:
        LOGGER.info('Option account fees await a verified connection: %s', code)
        return
    if ((code == 'BROKER_CONNECTION_UNAVAILABLE' and error.status in (422, 503))
            or (code == 'BROKER_OPTIONS_TRANSPORT_UNAVAILABLE' and error.status == 503)):
        LOGGER.warning('Option account fees await Runner recovery: %s', code)
        return
    cause = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    LOGGER.error('Option account fee collection failed', extra={
        'event': 'order.option_account_fee.collection_failed',
        'trigger': trigger,
        'exception_type': type(error).__name__,
        'cause_type': type(cause).__name__ if cause is not None else None,
        'error_code': code,
    })


class OptionJournalCollector:
    def __init__(self, session_factory, client, guard, *, signals=None):
        self.sessions, self.client, self.guard = session_factory, client, guard
        self.inbox = OptionEventInbox(session_factory)
        self._after_account = ""
        self._reported_pending = {}
        self.account_fees = None
        self.account = None
        self.signals = signals
        self.copilot = None

    async def _cursor(self, session, target):
        await session.execute("""INSERT INTO option_broker_feed_cursor (account_key) VALUES (:key)
            ON DUPLICATE KEY UPDATE account_key=account_key""", {"key": account_key(target)})
        return await row(session, "SELECT * FROM option_broker_feed_cursor WHERE account_key=:key", {"key": account_key(target)})

    async def ingest(self, page: JournalPage):
        """Raw copy, normalization, source receipt and delivery cursor commit together."""
        page = JournalPage.model_validate(page.model_dump(mode="json"))
        target, key = page.context, account_key(page.context)
        async with self.sessions() as session:
            account = await lock_account(session, target)
            cursor = await self._cursor(session, target)
            require(page.after_sequence <= cursor["consumed_sequence"], "JOURNAL_GAP", "Runner page skipped unconsumed events.")
            for event in page.events:
                wire = event.model_dump(mode="json")
                if event.kind == "NORMALIZED":
                    await self._retain_identity(session, page, event)
                previous = await row(session, "SELECT * FROM option_broker_feed_event WHERE account_key=:key AND source_sequence=:sequence",
                    {"key": key, "sequence": event.sequence})
                if previous:
                    require(previous["event_id"] == event.event_id and digest(payload(previous["payload"])) == digest(wire),
                            "JOURNAL_INTEGRITY_CONFLICT", "Previously consumed broker evidence changed.")
                    continue
                require(event.sequence == cursor["consumed_sequence"] + 1, "JOURNAL_GAP", "Broker event delivery is not contiguous.")
                local_id, runner_id = None, None
                if event.kind == "RAW":
                    duplicate = await row(session, """SELECT event_id FROM option_broker_feed_event
                        WHERE account_key=:key AND event_kind='RAW' AND runner_receipt_id=:raw LIMIT 1""",
                        {"key": key, "raw": event.raw.receipt_id})
                    require(duplicate is None, "RAW_IDENTITY_CONFLICT", "A Runner receipt cannot acquire a second raw identity.")
                    result = await self.inbox.receive_in_transaction(session, event.raw.observed_target, account,
                        source=event.raw.source, raw_payload=b64decode(event.raw.raw_payload_base64, validate=True), native_event_id=event.raw.native_event_id)
                    local_id, runner_id = result["receipt_id"], event.raw.receipt_id
                elif event.kind == "NORMALIZED":
                    original = await row(session, """SELECT f.local_receipt_id,r.raw_hash FROM option_broker_feed_event f
                        JOIN option_order_raw_inbox r ON r.receipt_id=f.local_receipt_id WHERE f.account_key=:key
                        AND f.event_kind='RAW' AND f.runner_receipt_id=:raw""", {"key": key, "raw": event.receipt_id})
                    require(original is not None and original["raw_hash"] == event.raw_hash,
                            "RAW_IDENTITY_CONFLICT", "Normalization requires the same previously received raw bytes.")
                    local_id, runner_id = original["local_receipt_id"], event.receipt_id
                    await self.inbox.stage_in_transaction(session, target, local_id, event.fact)
                await session.execute("""INSERT INTO option_broker_feed_event
                    (account_key,source_sequence,event_id,event_kind,runner_receipt_id,local_receipt_id,payload)
                    VALUES (:key,:sequence,:event,:kind,:runner,:local,:payload)""",
                    {"key": key, "sequence": event.sequence, "event": event.event_id, "kind": event.kind,
                     "runner": runner_id, "local": local_id, "payload": canonical_bytes(wire).decode()})
                cursor["consumed_sequence"] = event.sequence
            await session.execute("UPDATE option_broker_feed_cursor SET consumed_sequence=:sequence WHERE account_key=:key",
                {"key": key, "sequence": cursor["consumed_sequence"]})
            return cursor["consumed_sequence"]

    async def _retain_identity(self, session, page, event):
        proofs = [proof for proof in page.identity_evidence or [] if proof.runner_receipt_id == event.receipt_id]
        if not proofs:
            return
        original = await row(session, """SELECT r.* FROM option_broker_feed_event f
            JOIN option_order_raw_inbox r ON r.receipt_id=f.local_receipt_id
            WHERE f.account_key=:key AND f.event_kind='RAW' AND f.runner_receipt_id=:raw""",
            {"key": account_key(page.context), "raw": event.receipt_id})
        require(original is not None and original["raw_hash"] == event.raw_hash,
                "RAW_IDENTITY_CONFLICT", "Native identity proof requires its previously received raw evidence.")
        retained = payload(original["native_identity_evidence"]) if original["native_identity_evidence"] is not None else []
        require((not retained and original["native_identity_evidence_hash"] is None) or
                digest(retained) == original["native_identity_evidence_hash"],
                "EXECUTION_ALIAS_CONFLICT", "Retained native identity proofs changed.")
        by_fact = {}
        for wire in retained:
            proof = NativeIdentityEvidence.model_validate(wire)
            require(proof.account_key == account_key(page.context) and proof.raw_hash == event.raw_hash and
                    proof.runner_receipt_id == event.receipt_id,
                    "EXECUTION_ALIAS_CONFLICT", "Retained native identity belongs to another receipt.")
            by_fact[proof.fact_hash] = wire
        for proof in proofs:
            wire = proof.model_dump(mode="json")
            require(proof.fact_hash not in by_fact or by_fact[proof.fact_hash] == wire,
                    "EXECUTION_ALIAS_CONFLICT", "A retained native identity cannot be reinterpreted.")
            by_fact[proof.fact_hash] = wire
        retained = [by_fact[key] for key in sorted(by_fact)]
        await session.execute("""UPDATE option_order_raw_inbox SET native_identity_evidence=:proof,
            native_identity_evidence_hash=:hash WHERE receipt_id=:id AND account_key=:key""",
            {"proof": canonical_bytes(retained).decode(), "hash": digest(retained),
             "id": original["receipt_id"], "key": account_key(page.context)})

    async def _identity_pending(self, target, receipt_id):
        async with self.sessions() as session:
            await lock_account(session, target)
            await session.execute("""UPDATE option_order_raw_inbox SET reason='NATIVE_IDENTITY_EVIDENCE_PENDING'
                WHERE account_key=:key AND receipt_id=:id AND processing_state='PENDING'""",
                {"key": account_key(target), "id": receipt_id})

    async def _refresh_identity(self, target, receipt_id, *, allow_source=True):
        async with self.sessions() as session:
            original = await row(session, """SELECT r.normalized,r.normalized_hash,r.native_identity_evidence,
                r.native_identity_evidence_hash,
                f.source_sequence FROM option_order_raw_inbox r JOIN option_broker_feed_event f
                ON f.local_receipt_id=r.receipt_id AND f.event_kind='NORMALIZED'
                WHERE r.account_key=:key AND r.receipt_id=:id""",
                {"key": account_key(target), "id": receipt_id})
        if original is None or original["normalized"] is None:
            return True
        try:
            wire = payload(original["normalized"])
            proofs = payload(original["native_identity_evidence"]) or []
            # Local integrity conflicts belong to the inbox's existing
            # transactional rejection/quarantine path, never a source wait.
            if original["normalized_hash"] != digest(wire) or (
                    (proofs or original["native_identity_evidence_hash"] is not None)
                    and original["native_identity_evidence_hash"] != digest(proofs)):
                return True
            facts = wire["facts"] if wire["kind"] == "BATCH" else [wire]
            retained = {proof["fact_hash"] for proof in proofs}
        except (ValueError, KeyError, TypeError):
            return True
        missing = any(f["kind"] == "EXECUTION" and f.get("native_evidence") and
                      not all(f["native_evidence"].get(name) for name in ("provider_id", "order_namespace", "match_candidate")) and
                      digest(f) not in retained for f in facts)
        if missing:
            if not allow_source or self.client is None:
                await self._identity_pending(target, receipt_id)
                return False
            query = JournalQuery(context=target, after_sequence=original["source_sequence"] - 1, limit=1)
            try:
                page = await self.client.option_journal_events(query)
            except Exception:
                LOGGER.warning('Retained receipt %s awaits native identity source', receipt_id, exc_info=True)
                await self._identity_pending(target, receipt_id)
                return False
            require(page.context == target and page.after_sequence == query.after_sequence and len(page.events) == 1,
                    "BROKER_OPTIONS_RESPONSE_INVALID", "Identity refresh changed its retained journal scope.")
            await self.ingest(page)
            # A valid page can still lack the required identity attestation.
            # Never let that absence quarantine an otherwise pending receipt.
            return await self._refresh_identity(target, receipt_id, allow_source=False)
        return True

    async def _replay_receipt(self, target, receipt_id, *, refresh_identity=True):
        if await self._refresh_identity(target, receipt_id, allow_source=refresh_identity):
            return await self.inbox.apply(target, receipt_id)
        return await self.inbox.get(target, receipt_id)

    async def replay(self, target, *, limit=100, refresh_identity=True):
        require(type(limit) is int and 1 <= limit <= 100, "PAGE_INVALID", "Replay must use a bounded batch.")
        key = account_key(target)
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, target)
            async def batch(after):
                return await rows(session, """SELECT receipt_id,receive_sequence FROM option_order_raw_inbox
                    WHERE account_key=:key AND processing_state='PENDING' AND receive_sequence>:after
                    ORDER BY receive_sequence LIMIT :limit""", {"key": key, "after": after, "limit": limit})
            candidates = await batch(cursor["replay_sequence"])
            if not candidates:
                candidates = await batch(0)
        results = []
        for item in candidates:
            try:
                results.append(await self._replay_receipt(target, item["receipt_id"], refresh_identity=refresh_identity))
            except OptionDomainError as exc:
                LOGGER.warning('Retained receipt %s rejected independent evidence: %s', item['receipt_id'], exc.code)
        async with self.sessions() as session:
            await lock_account(session, target)
            # This is fairness progress, not proof that earlier events applied.
            await session.execute("UPDATE option_broker_feed_cursor SET replay_sequence=:sequence WHERE account_key=:key",
                {"key": key, "sequence": candidates[-1]["receive_sequence"] if candidates else 0})
        return results

    async def collect(self, target, *, limit=100, project=True, collect_account_fees=True):
        # Runner availability governs new source acquisition, not processing
        # the exact financial facts already committed in Orders.
        applied = await self.replay(target, limit=limit, refresh_identity=False) if project else []
        if self.client is None:
            raise OptionDomainError("BROKER_JOURNAL_UNAVAILABLE", "Scoped Runner transport is required.", status=503)
        async with self.sessions() as session:
            await lock_account(session, target)
            cursor = await self._cursor(session, target)
        query = JournalQuery(context=target, after_sequence=cursor["consumed_sequence"], limit=limit)
        page = await self.client.option_journal_events(query)
        require(page.context == target and page.after_sequence == query.after_sequence and len(page.events) <= limit,
                "BROKER_OPTIONS_RESPONSE_INVALID", "Runner changed the requested feed scope or cursor.")
        consumed = await self.ingest(page)
        if project:
            applied.extend(await self.replay(target, limit=limit))
        if project and collect_account_fees and self.account_fees is not None:
            try:
                await self.account_fees.collect(target, limit=limit)
            except Exception as exc:
                _report_fee_collection_error(exc, trigger='journal_collection')
        async with self.sessions() as session:
            await lock_account(session, target)
            if project:
                # Group progress is derived from retained native statuses and
                # exact current leg fills. Reproject it even when this bounded
                # page has no new facts, so a corrected projection can recover
                # an already-applied cancel/fill race without altering receipts.
                from .options_progress import project_progress
                await project_progress(session, target)
            cursor = await self._cursor(session, target)
            pending = await row(session, """SELECT COUNT(*) AS n FROM option_order_raw_inbox
                WHERE account_key=:key AND processing_state<>'APPLIED'""", {"key": account_key(target)})
        unresolved = await self.inbox.pending(target, limit=min(limit, 20)) if pending["n"] else []
        for item in unresolved:
            marker = (item['processing_state'], item.get('reason'))
            if self._reported_pending.get(item['receipt_id']) == marker:
                continue
            metadata = {}
            if item['processing_state'] == 'RECEIVED':
                retained = await self.inbox.get(target, item['receipt_id'], include_raw=True)
                if item.get('source') == 'IB_OPTION_CALLBACK':
                    raw = payload(retained['raw_payload'])
                    # Fixed native frame labels only; no account, payload or fee values.
                    for key, value in dict(kind=raw.get('kind'),
                            security_type=(raw.get('contract') or {}).get('secType'),
                            native_status=(raw.get('state') or {}).get('status')).items():
                        if isinstance(value, str) and value.isalnum() and len(value) <= 32:
                            metadata[key] = value
                elif item.get('source') == 'IB_OPTION_SUBMISSION':
                    raw = payload(retained['raw_payload'])
                    observations = raw.get('observations', [])
                    metadata['native_statuses'] = sorted({status for observation in observations
                        if isinstance(observation, dict)
                        and isinstance(status := (observation.get('state') or {}).get('status'), str)
                        and status.isalnum() and len(status) <= 32})
                    metadata['broker_codes'] = sorted({observation['code'] for observation in observations
                        if isinstance(observation, dict) and type(observation.get('code')) is int})
            LOGGER.warning('Native option receipt unresolved receipt=%s state=%s reason=%s source=%s frame=%s',
                item['receipt_id'], item['processing_state'], item.get('reason'), item.get('source'), metadata)
            if len(self._reported_pending) >= 256:
                self._reported_pending.pop(next(iter(self._reported_pending)))
            self._reported_pending[item['receipt_id']] = marker
        if applied and self.copilot is not None:
            for receipt in applied:
                result=receipt.get('result_ref') or {}
                for fact in result.get('components',[result]):
                    if fact.get('fill_id') and fact.get('order_group_id'):
                        try:await self.copilot.fill(target,fact['order_group_id'],fact['fill_id'])
                        except Exception:LOGGER.exception('copilot.options.fill_assessment.unavailable')
        return {"context": target.model_dump(mode="json"), "consumed_sequence": max(consumed, cursor["consumed_sequence"]),
            "observed_runner_head": page.head_sequence, "has_more": cursor["consumed_sequence"] < page.head_sequence,
            "replayed_receipts": len(applied), "unresolved_receipts": pending["n"], "replay_sequence": cursor["replay_sequence"]}


    async def run_once(self, *, account_keys=None, drain=False):
        """One bounded pass over persisted account scopes, including late facts.

        Lease expiry ends write authority, not financial evidence consumption.
        The journal verifies the independently retained scope and immutable
        source bytes. Financial callbacks must still be consumed when that
        connection retires; collection cannot acquire execution authority.
        """
        params = {'after': self._after_account}
        predicate = ''
        if account_keys is not None:
            if not account_keys:
                return []
            params.update({f'key_{i}': key for i, key in enumerate(sorted(account_keys))})
            predicate = ' AND a.account_key IN (' + ','.join(':'+key for key in params if key != 'after') + ')'
        async with self.sessions() as session:
            accounts = await rows(session, """SELECT a.account_key,a.broker,a.environment,a.account_id,
                l.profile_id,l.context_generation FROM option_order_account a
                JOIN option_writer_lease l ON l.session_id=(
                    SELECT candidate.session_id FROM option_writer_lease candidate
                    WHERE candidate.account_key=a.account_key
                    ORDER BY candidate.context_generation DESC,candidate.updated_at DESC,candidate.session_id LIMIT 1)
                WHERE a.account_key>:after""" + predicate + ' ORDER BY a.account_key LIMIT 100', params)
        results = []
        for account in accounts:
            target = ExecutionTarget(broker=account["broker"], environment=account["environment"],
                account_id=account["account_id"], profile_id=account["profile_id"],
                expected_generation=account["context_generation"])
            try:
                results.append(await self.catch_up(target) if drain else await self.collect(target, limit=100))
            except OptionDomainError as exc:
                # Unknown source scopes never fall back to another profile.
                LOGGER.debug("Option journal account %s awaits context/source: %s", account["account_key"], exc.code)
            except Exception:
                LOGGER.exception("Option journal account %s collection failed", account["account_key"])
        self._after_account = accounts[-1]["account_key"] if len(accounts) == 100 else ""
        return results

    async def run(self):
        require(self.signals is not None, 'EVENT_TRANSPORT_UNAVAILABLE', 'Orders journal collection requires committed change notifications.')
        delay = 1
        while True:
            try:
                changes = await self.signals.open()
                await self._notified()
                delay = 1
                while True:
                    hints = await changes.wait()
                    keys = {subject for topic, subject in hints if topic in {
                        'runner.options.journal', 'options.account', 'orders.options.context'}}
                    if any(topic == 'runtime.resync' or topic == 'service.registry' and subject in {'broker-runner', 'account'}
                           for topic, subject in hints):
                        keys.add('*')
                    if keys:
                        await self._notified(None if '*' in keys else keys)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception('Orders journal subscription unavailable; restoring its source notifications')
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    async def _notified(self, keys=None):
        self._after_account = ''
        try:
            while True:
                await self.run_once(account_keys=keys, drain=True)
                if not self._after_account:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception('Orders journal projection awaits another committed source notification')

    async def catch_up(self, target):
        """Drain a captured journal head, then attempt each pending raw row once.

        Failed correlations stay durable until new evidence arrives. Replaying
        them repeatedly until they succeed would be polling in another form.
        """
        try:
            result = await self.collect(target, project=False)
            through = result['observed_runner_head']
            while result['consumed_sequence'] < through:
                previous = result['consumed_sequence']
                result = await self.collect(target, project=False)
                require(result['consumed_sequence'] > previous, 'JOURNAL_NO_PROGRESS', 'Runner journal did not advance its durable cursor.')
        except Exception:
            # Even a failed source read leaves previously committed financial
            # receipts available. Unknown Runner coverage is still an error;
            # local replay never advances the consumed source cursor.
            await self._replay_retained(target, refresh_identity=False)
            raise
        await self._replay_retained(target, refresh_identity=True)
        from .options_external_close import apply_pending_external_closes
        await apply_pending_external_closes(self.sessions, self.account, target, result['observed_runner_head'])
        if self.account_fees is not None:
            try:
                await self.account_fees.collect(target, limit=100)
            except Exception as exc:
                _report_fee_collection_error(exc, trigger='journal_catch_up')
        return result

    async def _replay_retained(self, target, *, refresh_identity):
        async with self.sessions() as session:
            end = await row(session, 'SELECT MAX(receive_sequence) AS last_sequence FROM option_order_raw_inbox WHERE account_key=:key',
                            {'key': account_key(target)})
        after, end = 0, (end or {}).get('last_sequence') or 0
        while after < end:
            async with self.sessions() as session:
                candidates = await rows(session, """SELECT receipt_id,receive_sequence FROM option_order_raw_inbox
                    WHERE account_key=:key AND processing_state='PENDING' AND receive_sequence>:after
                    AND receive_sequence<=:through ORDER BY receive_sequence LIMIT 100""",
                    {'key': account_key(target), 'after': after, 'through': end})
            if not candidates:
                break
            for item in candidates:
                try:
                    await self._replay_receipt(target, item['receipt_id'], refresh_identity=refresh_identity)
                except OptionDomainError as exc:
                    LOGGER.warning('Retained receipt %s awaits independent evidence: %s', item['receipt_id'], exc.code)
            after = candidates[-1]['receive_sequence']
