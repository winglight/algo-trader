"""Signed selection inbox and explicit draft acceptance, with read-only review."""

from datetime import datetime, timedelta, timezone
import logging

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContract, OptionContractKey, QualificationRequest, SnapshotRequest
from pydantic import Field, field_validator

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash, Identifier
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.exchange import SelectionEnvelope
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import ExecutionTarget

from .repository import checked, row, wire


def cloud_scope_verifier(scope):
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from ati_shared_sdk.common.options.exchange import ExchangeAudience, SelectionExchangeVerifier, TrustedExchangeKey
    return SelectionExchangeVerifier(ExchangeAudience(scope['tenant_id'], scope['instance_id'],
        scope['environment'], scope['audience']), {scope['kid']: TrustedExchangeKey(scope['issuer'],
            load_pem_public_key(scope['public_key_pem'].encode()))})


def check_review_reconnection(current, target):
    previous = current['context']
    if previous is None or previous == target:
        return
    require(current['status'] in {'RECEIVED','REVIEW_PENDING','REVIEWED'},
        'IMPORT_REVIEW_FINALIZED','An accepted review remains immutable; price the resulting basket through the current Runner.')


class ReceiveImport(EvidenceModel):
    context: ExecutionTarget | None = None
    envelope: SelectionEnvelope


class ReviewImport(EvidenceModel):
    context: ExecutionTarget
    expected_version: int = Field(ge=1)


class AcceptImport(ReviewImport):
    review_version: int = Field(ge=1)
    review_hash: Hash
    item_ids: list[Identifier] = Field(min_length=1, max_length=1000)

    @field_validator("item_ids")
    @classmethod
    def unique_items(cls, values):
        require(len(values) == len(set(values)), "IMPORT_ITEMS_INVALID", "Selections must be unique.")
        return values


class LocalImportService:
    def __init__(self, repository, *, verifier, market, guard, feed, cloud_trust=None):
        self.repository, self.sessions = repository, repository.sessions
        self.verifier, self.market, self.guard, self.feed = verifier, market, guard, feed
        self.cloud_trust = cloud_trust

    def verify_retained(self, current):
        # This metadata was fetched by the server through the bound HTTPS
        # session and stored inside the checksummed inbox, never from an upload.
        verifier = cloud_scope_verifier(current['cloud_trust']) if current.get('cloud_trust') else self.verifier
        require(verifier is not None, 'EXCHANGE_UNCONFIGURED', 'This import has no retained signing trust.')
        return verifier.verify(SelectionEnvelope.model_validate(current['envelope']))

    @staticmethod
    def identity(subject, command_id):
        return digest([subject, command_id])

    async def previous(self, session, subject, command_id, kind, body, *, reserve=True):
        if reserve:
            await session.execute("""INSERT INTO option_local_import_operation
                (operation_id,kind,request_hash) VALUES (:id,:kind,:request)
                ON DUPLICATE KEY UPDATE operation_id=operation_id""", dict(id=self.identity(subject, command_id), kind=kind, request=digest(body)))
        saved = await row(session, "SELECT * FROM option_local_import_operation WHERE operation_id=:id",
            {"id": self.identity(subject, command_id)})
        if saved:
            require(saved["kind"] == kind and saved["request_hash"] == digest(body), "IDEMPOTENCY_CONFLICT", "Import command already has another payload.")
            if saved["receipt"] is not None:
                return checked(saved["receipt"], saved["receipt_hash"])

    async def receipt(self, session, subject, command_id, kind, body, result, import_id):
        await session.execute("""UPDATE option_local_import_operation SET receipt=:receipt,receipt_hash=:hash,import_id=:import_id
            WHERE operation_id=:id AND kind=:kind AND request_hash=:request""",
            dict(id=self.identity(subject, command_id), kind=kind, request=digest(body), receipt=wire(result), hash=digest(result), import_id=import_id))
        await self.repository.events.append(session, subject=subject, aggregate_type="Import",
            aggregate_id=import_id, aggregate_version=result.get("resource_version", result.get("revision", 1)),
            target=body["context"], event_type="import.command." + kind.lower(), command_id=command_id, payload=result)

    async def read(self, session, identity, subject=None, lock=False):
        saved = await row(session, "SELECT * FROM option_local_import WHERE import_id=:id" + (" FOR UPDATE" if lock else ""), {"id": identity})
        if saved is None or (subject is not None and saved["subject"] != subject):
            raise OptionDomainError("IMPORT_NOT_FOUND", "Import was not found.", status=404)
        return checked(saved["payload"], saved["payload_hash"])

    async def get(self, identity, subject):
        async with self.sessions() as session:
            return await self.read(session, identity, subject)

    async def list(self, subject, *, cursor=None, limit=50, query=None):
        from .inbox_queries import inbox_page
        from .queries import ListOptions
        return await inbox_page(self.repository, subject, query or ListOptions(cursor=cursor, limit=limit))

    async def stage_receipt(self, session, payload, status):
        from ati_shared_sdk.common.options.contract import content_hash
        from ati_shared_sdk.common.options.models import ImportReceipt
        revision = payload["receipt_revision"] + 1
        review = payload.get("review")
        reviewed = {item["selection_id"]: item for item in review["items"]} if review else {}
        results = []
        for selection in payload["bundle"]["selections"]:
            item = reviewed.get(selection["selection_id"], {})
            results.append(dict(selection_id=selection["selection_id"], selection_hash=selection["content_hash"],
                status=item.get("status", status) if status == "REVIEWED" else status, basket_id=None,
                reason_codes=item.get("reason_codes", payload["reasons"]), review_hash=review["review_hash"] if review else None))
        receipt = dict(schema="option.import-receipt/v1", receipt_id="receipt_" + digest([payload["import_id"], revision]),
            bundle_id=payload["bundle"]["bundle_id"], instance_id=payload["bundle"]["instance_id"],
            environment=payload["bundle"]["environment"], revision=revision, content_hash="0" * 64,
            created_at=utc_string(await self.repository.now(session)), results=results)
        receipt["content_hash"] = content_hash("ImportReceipt", receipt)
        receipt = ImportReceipt.model_validate(receipt).model_dump(mode="json", by_alias=True)
        payload.update(last_receipt=receipt, receipt_revision=revision)
        await session.execute("INSERT INTO option_local_outbox (event_id,kind,payload,payload_hash) VALUES (:id,'IMPORT_RECEIPT',:payload,:hash)",
            dict(id=receipt["receipt_id"], payload=wire(receipt), hash=digest(receipt)))

    async def save(self, session, payload):
        payload = {**payload, "resource_version": payload["resource_version"] + 1}
        await session.execute("""UPDATE option_local_import SET status=:status,resource_version=:version,
            payload=:payload,payload_hash=:hash WHERE import_id=:id""", dict(id=payload["import_id"],
            status=payload["status"], version=payload["resource_version"], payload=wire(payload), hash=digest(payload)))
        saved = await row(session, "SELECT subject FROM option_local_import WHERE import_id=:id", {"id": payload["import_id"]})
        await self.repository.events.append(session, subject=saved["subject"], aggregate_type="Import",
            aggregate_id=payload["import_id"], aggregate_version=payload["resource_version"], target=payload["context"],
            event_type="import.state", command_id=None, payload={"import_id": payload["import_id"],
                "status": payload["status"], "resource_version": payload["resource_version"], "reasons": payload.get("reasons", [])})
        return payload

    async def receive(self, request, subject, command_id):
        require(self.verifier is not None, 'EXCHANGE_UNCONFIGURED',
            'Signed file reception requires trusted exchange configuration; import saved research through the bound Cloud account.')
        body = request.model_dump(mode="json")
        async with self.sessions() as session:
            prior = await self.previous(session, subject, command_id, "RECEIVE", body, reserve=False)
        if prior is not None:
            return prior
        bundle = self.verifier.verify(request.envelope)
        if request.context is not None:
            require(bundle.environment == request.context.environment, "EXCHANGE_AUDIENCE_MISMATCH", "Bundle and execution environment differ.")
            await self.guard.guard(request.context)
        identity = digest([bundle.iss, bundle.tenant_id, bundle.instance_id, bundle.environment, bundle.bundle_id])
        replay = digest([bundle.iss, bundle.tenant_id, bundle.instance_id, bundle.environment, bundle.jti])
        async with self.sessions() as session:
            prior = await self.previous(session, subject, command_id, "RECEIVE", body)
            if prior is not None:
                return prior
            claims=[]
            claim_imports=[]
            retained=set()
            for selection in sorted(bundle.selections,key=lambda item:item.selection_id):
                claim_id=digest(['selection-import',bundle.iss,bundle.tenant_id,bundle.instance_id,bundle.environment,selection.selection_id])
                await session.execute("""INSERT INTO option_local_import_operation(operation_id,kind,request_hash)
                    VALUES (:id,'SELECTION_RECEIVE',:hash) ON DUPLICATE KEY UPDATE operation_id=operation_id""",
                    dict(id=claim_id,hash=selection.content_hash))
                claim=await row(session,'SELECT * FROM option_local_import_operation WHERE operation_id=:id FOR UPDATE',dict(id=claim_id))
                require(claim['kind']=='SELECTION_RECEIVE' and claim['request_hash']==selection.content_hash,
                    'SELECTION_IMPORT_CONFLICT','This selection identity has different immutable content.')
                claims.append(claim_id)
                claimed_import=claim['import_id']
                if not claimed_import:
                    legacy=await row(session,"""SELECT i.import_id,s.content_hash FROM option_local_import i
                        JOIN JSON_TABLE(i.payload,'$.bundle.selections[*]' COLUMNS(selection_id VARCHAR(128) PATH '$.selection_id',
                            content_hash VARCHAR(64) PATH '$.content_hash')) s
                        WHERE JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.iss'))=:issuer
                            AND JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.tenant_id'))=:tenant
                            AND JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.instance_id'))=:instance
                            AND JSON_UNQUOTE(JSON_EXTRACT(i.payload,'$.bundle.environment'))=:environment
                            AND s.selection_id=:selection ORDER BY i.created_at DESC LIMIT 1""",
                        dict(issuer=bundle.iss,tenant=bundle.tenant_id,instance=bundle.instance_id,
                            environment=bundle.environment,selection=selection.selection_id))
                    if legacy:
                        require(legacy['content_hash']==selection.content_hash,'SELECTION_IMPORT_CONFLICT','Retained selection content differs.')
                        claimed_import=legacy['import_id']
                        await session.execute('UPDATE option_local_import_operation SET import_id=:import_id WHERE operation_id=:id',
                            dict(import_id=claimed_import,id=claim_id))
                claim_imports.append(claimed_import)
                if claimed_import and claimed_import!=identity: retained.add(claimed_import)
            if retained:
                if not (len(retained)==1 and all(import_id in retained for import_id in claim_imports)):
                    raise OptionDomainError('SELECTION_ALREADY_IMPORTED','The bundle contains an already imported combination.',status=409)
                existing=await self.read(session,next(iter(retained)),subject,lock=True)
                result=dict(import_id=existing['import_id'],status='DUPLICATE',resource_version=existing['resource_version'],
                    status_url='/options-api/v1/imports/'+existing['import_id'])
                await self.receipt(session,subject,command_id,'RECEIVE',body,result,existing['import_id'])
                return result
            # The inbox row serializes both the bundle and its permanent jti.
            await session.execute("""INSERT INTO option_local_import
                (import_id,replay_key,subject,bundle_hash,payload,payload_hash)
                VALUES (:id,:replay,:subject,:bundle,'{}',:empty)
                ON DUPLICATE KEY UPDATE import_id=import_id""", dict(id=identity, replay=replay, subject=subject,
                bundle=bundle.payload_hash, empty=digest({})))
            saved = await row(session, "SELECT * FROM option_local_import WHERE import_id=:id OR replay_key=:replay FOR UPDATE", dict(id=identity, replay=replay))
            require(saved["subject"] == subject, "IMPORT_SCOPE_CONFLICT", "Bundle is already bound to another local user.")
            payload = checked(saved["payload"], saved["payload_hash"])
            if saved["bundle_hash"] != bundle.payload_hash or saved["import_id"] != identity:
                conflict_id = digest([identity, replay, bundle.payload_hash, subject])
                result = dict(conflict_id=conflict_id, status="QUARANTINED", reasons=["EXCHANGE_REPLAY_CONFLICT"],
                    status_url="/options-api/v1/import-conflicts/" + conflict_id)
                evidence = {**result, "request": body, "retained_import_id": saved["import_id"]}
                await session.execute("""INSERT INTO option_local_import_quarantine
                    (conflict_id,subject,payload,payload_hash) VALUES (:id,:subject,:payload,:hash)
                    ON DUPLICATE KEY UPDATE conflict_id=conflict_id""", dict(id=conflict_id, subject=subject, payload=wire(evidence), hash=digest(evidence)))
                await self.receipt(session, subject, command_id, "RECEIVE", body, result, saved["import_id"])
                return result
            if not payload:
                payload = dict(import_id=identity, subject=subject, context=body["context"], envelope=body["envelope"],
                    bundle=bundle.model_dump(mode="json", by_alias=True), resource_version=0, status="RECEIVED",
                    review=None, last_receipt=None, receipt_revision=0, reasons=[])
                if self.cloud_trust is not None:
                    payload['cloud_trust'] = self.cloud_trust
                await self.stage_receipt(session, payload, "RECEIVED")
                payload = await self.save(session, payload)
            result = dict(import_id=identity, status=payload["status"], resource_version=payload["resource_version"],
                status_url="/options-api/v1/imports/" + identity)
            for claim_id in claims:
                await session.execute('UPDATE option_local_import_operation SET import_id=:import_id WHERE operation_id=:id',
                    dict(import_id=identity,id=claim_id))
            await self.receipt(session, subject, command_id, "RECEIVE", body, result, identity)
            return result

    async def conflict(self, identity, subject):
        async with self.sessions() as session:
            saved = await row(session, "SELECT * FROM option_local_import_quarantine WHERE conflict_id=:id AND subject=:subject",
                dict(id=identity, subject=subject))
            if saved is None:
                raise OptionDomainError("IMPORT_NOT_FOUND", "Conflict was not found.", status=404)
            return checked(saved["payload"], saved["payload_hash"])

    async def request_review(self, identity, request, subject, command_id):
        body = {"import_id": identity, **request.model_dump(mode="json")}
        await self.guard.guard(request.context)
        async with self.sessions() as session:
            prior = await self.previous(session, subject, command_id, "REVIEW", body)
            if prior is not None:
                return prior
            current = await self.read(session, identity, subject, lock=True)
            self.repository.version(current, request.expected_version)
            require(current["bundle"]["environment"] == request.context.environment, "EXCHANGE_AUDIENCE_MISMATCH", "Bundle and review environment differ.")
            check_review_reconnection(current, body['context'])
            current.update(status="REVIEW_PENDING", context=body["context"], review=None, reasons=[])
            result = await self.save(session, current)
            await self.receipt(session, subject, command_id, "REVIEW", body, result, identity)
            return result

    async def qualify(self, selection, target):
        contracts = tuple(OptionContract(canonical_id=leg.contract.contract_id,
            key=OptionContractKey(**leg.contract.model_dump(exclude={"contract_id"})), last_trade_at=None,
            exercise_cutoff_at=None, calendar_version=None, status="UNKNOWN") for leg in selection.legs)
        return await self.market.resolve(target, QualificationRequest(**dataclass_to_payload(market_scope(target)), contracts=contracts))

    async def review(self, identity):
        async with self.sessions() as session:
            current = await self.read(session, identity)
        if current["status"] not in {"RECEIVED", "REVIEW_PENDING"}:
            return
        if current["context"] is None:
            return
        bundle = self.verify_retained(current)
        target = ExecutionTarget.model_validate(current["context"])
        await self.guard.guard(target)
        from ati_shared_sdk.common.options.market_reads import select_option_feed
        feed = select_option_feed(await self.market.capabilities(target), self.feed)
        items = []
        for selection in bundle.selections:
            qualified = await self.qualify(selection, target)
            exact = all(item.status == "EXACT" for item in qualified.results)
            bindings = [dataclass_to_payload(item.binding) for item in qualified.results if item.binding]
            reasons = sorted({reason for item in qualified.results for reason in item.reason_codes})
            snapshot = None
            if exact:
                try:
                    snapshot = await self.market.raw_snapshot(target, SnapshotRequest(**dataclass_to_payload(market_scope(target)),
                        bindings=tuple(item.binding for item in qualified.results), feed=feed, purpose="RESEARCH", max_age_ms=3000, max_leg_skew_ms=1000))
                    if not snapshot.complete:
                        reasons.append("REVIEW_QUOTES_INCOMPLETE")
                except OptionDomainError as exc:
                    reasons.append(exc.code)
            else:
                reasons.append("CONTRACT_QUALIFICATION_REQUIRED")
            items.append(dict(selection_id=selection.selection_id, selection_hash=selection.content_hash,
                status="REVIEWED" if exact else "BLOCKED", bindings=bindings, qualifications=dataclass_to_payload(qualified),
                quotes=dataclass_to_payload(snapshot) if snapshot else None, reason_codes=sorted(set(reasons))))
        await self.guard.guard(target)
        async with self.sessions() as session:
            latest = await self.read(session, identity, lock=True)
            if latest["resource_version"] != current["resource_version"] or latest["status"] != current["status"]:
                return
            now = await self.repository.now(session)
            expires = min(now + timedelta(minutes=5), datetime.fromtimestamp(bundle.exp, timezone.utc))
            review = dict(review_version=current["resource_version"] + 1, context=current["context"],
                reviewed_at=utc_string(now), expires_at=utc_string(expires), items=items)
            review["review_hash"] = digest(review)
            await session.execute("""INSERT INTO option_local_import_review (import_id,review_version,payload,payload_hash)
                VALUES (:id,:version,:payload,:hash)""", dict(id=identity, version=review["review_version"], payload=wire(review), hash=digest(review)))
            current.update(status="REVIEWED", review=review, reasons=[])
            await self.stage_receipt(session, current, "REVIEWED")
            await self.save(session, current)

    async def accept(self, identity, request, subject, command_id):
        from .import_acceptance import accept_import
        return await accept_import(self, identity, request, subject, command_id)

    async def run_once(self, *, keys=None):
        from .pending import pending_ids
        identities = await pending_ids(self.sessions, """SELECT import_id AS identity,NULL AS basket_id,subject,
            JSON_EXTRACT(payload,'$.context') AS context FROM option_local_import
            WHERE status IN ('RECEIVED','REVIEW_PENDING') AND JSON_TYPE(JSON_EXTRACT(payload,'$.context'))='OBJECT'
            AND import_id>:after AND created_at<=:as_of ORDER BY import_id LIMIT 100""", keys=keys)
        for identity in identities:
            try:
                await self.review(identity)
            except Exception as exc:
                logging.getLogger(__name__).warning("Import %s review remains pending: %s", identity,
                    getattr(exc, "code", "IMPORT_REVIEW_UNAVAILABLE"), exc_info=not isinstance(exc, OptionDomainError))
                async with self.sessions() as session:
                    current = await self.read(session, identity, lock=True)
                    if current["status"] in {"RECEIVED", "REVIEW_PENDING"}:
                        code = getattr(exc, "code", "IMPORT_REVIEW_UNAVAILABLE")
                        if current.get("reasons") == [code] and code not in {
                                "BUNDLE_EXPIRED", "EXCHANGE_KEY_UNTRUSTED", "EXCHANGE_AUDIENCE_MISMATCH"}:
                            # Retrying an unchanged read failure is not a new
                            # state. Re-emitting it continuously aborts the
                            # selected import's in-flight detail/accept UI.
                            continue
                        current["reasons"] = [code]
                        if code in {"BUNDLE_EXPIRED", "EXCHANGE_KEY_UNTRUSTED", "EXCHANGE_AUDIENCE_MISMATCH"}:
                            current["status"] = "BLOCKED"
                            await self.stage_receipt(session, current, "BLOCKED")
                        await self.save(session, current)
