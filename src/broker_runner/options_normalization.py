"""Durable native interpretation using independently retained qualifications."""

from hashlib import sha256

from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import OptionScope, QualificationBatch, QualificationRequest, QualificationResult, option_from_payload
from algo_trader_broker_sdk.options_events import OptionNativeInterpretation, OptionRawEvent
from ati_shared_sdk.common.broker.options_events import native_event_facts
from ati_shared_sdk.common.broker.options_validation import validate_read_response
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import ExecutionTarget
from pydantic import ValidationError

from .options_journal import _payload, _row


def ib_pending_identity(raw, observed):
    """Retain an API identity without claiming IB acceptance or a fill."""
    from ati_shared_sdk.common.options.order_events import BrokerFactBatch
    if raw["source"] not in {"IB_OPTION_CALLBACK", "IB_OPTION_SUBMISSION"}:
        return None
    value = _payload(raw["raw_payload"])
    if raw["source"] == "IB_OPTION_CALLBACK":
        if (value.get("kind") != "orderStatus" or value.get("state", {}).get("status") != "ApiPending"
                or value.get("order", {}).get("permId") != 0):
            return None
        native = value["order"]
    else:
        if value.get("observations") != []:
            return None
        preparation = _payload(value["preparation"])
        native = preparation["order"]
        value = preparation
    client, order, reference = native.get("clientId"), native.get("orderId"), native.get("orderRef")
    from algo_trader_broker_adapter_ibkr_paper.settings import account_matches_environment
    require(native.get("account") == value.get("native_account_ref")
            and account_matches_environment(native.get("account"), observed.environment.lower()),
            "NATIVE_EVENT_INVALID", "Pending IB identity differs from its actual account or environment.")
    require(type(client) is int and client >= 0 and type(order) is int and order > 0
            and isinstance(reference, str) and reference.startswith("atiopt_"),
            "NATIVE_EVENT_INVALID", "Pending IB identity needs its retained API client and order reference.")
    return BrokerFactBatch(kind="BATCH", facts=[dict(kind="LINK", leg_id=None, correlation=dict(
        client_order_ref=reference, broker_order_id=f"api:{client}:{order}",
        broker_order_session_key=f"IBKR_API_GENERATION_{observed.expected_generation}"))])


def scope_of(target):
    return OptionScope("options/1.0", account_key(target), target.profile_id, target.expected_generation,
                       target.account_id, target.environment.lower())


class RunnerOptionNormalizer:
    def __init__(self, journal):
        self.journal, self.sessions = journal, journal.sessions

    async def save_qualifications(self, target, request, result, adapter_id):
        require(scope_of(target) == OptionScope(**{name: getattr(request, name) for name in OptionScope.__dataclass_fields__}),
                "EXECUTION_TARGET_CHANGED", "Qualification request changed its verified target.")
        validate_read_response(request, result, adapter_id=adapter_id)
        async with self.sessions() as session:
            await self.journal._lock(session, target)
            for item in result.results:
                if item.status != "EXACT": continue
                binding = item.binding
                require(all(0 < len(value) <= 128 for value in (binding.broker_contract_id, binding.local_symbol)) and len(adapter_id) <= 64,
                        "QUALIFICATION_INVALID", "Native qualification references exceed storage bounds.")
                wire = dataclass_to_payload(item)
                content = digest(wire)
                identity = digest([account_key(target), adapter_id, content])
                previous = await _row(session, "SELECT payload,payload_hash FROM broker_option_qualification WHERE evidence_id=:id", {"id": identity})
                if previous:
                    require(previous["payload_hash"] == content == digest(_payload(previous["payload"])),
                            "QUALIFICATION_CONFLICT", "Retained qualification bytes changed.")
                    continue
                await session.execute("""INSERT INTO broker_option_qualification
                    (evidence_id,account_key,adapter_id,native_contract_id,local_symbol,canonical_id,payload,payload_hash,observed_target)
                    VALUES (:id,:key,:adapter,:native,:symbol,:canonical,:payload,:hash,:target)""",
                    {"id": identity, "key": account_key(target), "adapter": adapter_id, "native": binding.broker_contract_id,
                     "symbol": binding.local_symbol, "canonical": item.canonical_id, "payload": canonical_bytes(wire).decode(),
                     "hash": content, "target": canonical_bytes(target.model_dump(mode="json")).decode()})

    async def _resolve(self, target, adapter_id, native_id, symbol):
        require(type(native_id) is str and type(symbol) is str and len(native_id) <= 128 and len(symbol) <= 128,
                "QUALIFICATION_PENDING", "Native qualification reference is invalid.")
        async with self.sessions() as session:
            params = {"key": account_key(target), "adapter": adapter_id, "native": native_id, "symbol": symbol}
            identities = (await session.execute("""SELECT DISTINCT canonical_id FROM broker_option_qualification
                WHERE account_key=:key AND adapter_id=:adapter AND native_contract_id=:native AND local_symbol=:symbol LIMIT 2""", params)).mappings().all()
            records = (await session.execute("""SELECT canonical_id,payload,payload_hash FROM broker_option_qualification
                WHERE account_key=:key AND adapter_id=:adapter AND native_contract_id=:native AND local_symbol=:symbol
                ORDER BY created_at DESC,evidence_id LIMIT 1""", params)).mappings().all()
        require(bool(records), "QUALIFICATION_PENDING", "Execution contract needs retained qualification.")
        require(len(identities) == 1, "QUALIFICATION_AMBIGUOUS", "Native identity maps to different economic contracts.")
        values = []
        for record in records:
            wire = _payload(record["payload"])
            require(digest(wire) == record["payload_hash"], "QUALIFICATION_CONFLICT", "Qualification integrity differs.")
            value = option_from_payload(QualificationResult, wire)
            require(value.status == "EXACT" and value.binding is not None and value.contract is not None,
                    "QUALIFICATION_CONFLICT", "Stored binding is not exact.")
            request = QualificationRequest(**dataclass_to_payload(scope_of(target)), contracts=(value.contract,))
            validate_read_response(request, QualificationBatch((value,), value.binding.qualified_at), adapter_id=adapter_id)
            require((value.binding.broker_contract_id, value.binding.local_symbol) == (native_id, symbol),
                    "QUALIFICATION_CONFLICT", "Qualification lookup identity differs.")
            require(value.canonical_id == record["canonical_id"] == identities[0]["canonical_id"],
                    "QUALIFICATION_CONFLICT", "Qualification economic lookup identity differs.")
            values.append(value)
        require(len({value.canonical_id for value in values}) == 1, "QUALIFICATION_AMBIGUOUS", "Native identity maps to different economic contracts.")
        return values[0]

    async def process(self, adapter, target, receipt_id):
        async with self.sessions() as session:
            raw = await _row(session, "SELECT * FROM broker_option_raw_event WHERE account_key=:key AND receipt_id=:id",
                {"key": account_key(target), "id": receipt_id})
        require(raw is not None, "RAW_RECEIPT_NOT_FOUND", "Normalization requires retained raw evidence.")
        if raw["normalized_hash"] is not None: return True
        try:
            require(sha256(raw["raw_payload"]).hexdigest() == raw["raw_hash"], "RAW_AUTHORITY_CONFLICT", "Native bytes changed.")
            from .options_flex_trades import SOURCE, FlexTradeCancellations, check_native_cancellation
            if raw["source"] == SOURCE:
                return await FlexTradeCancellations(self.sessions).process(target, receipt_id)
            from .options_flex_fees import SOURCE as FEE_SOURCE, FlexTradeFees
            if raw["source"] == FEE_SOURCE:
                return await FlexTradeFees(self.sessions).process(target, receipt_id)
            observed = ExecutionTarget.model_validate(_payload(raw["observed_target"]))
            require(account_key(observed) == account_key(target), "EXECUTION_TARGET_CHANGED", "Raw evidence changed stable account.")
            pending_identity = ib_pending_identity(raw, observed)
            if pending_identity is not None:
                await self.journal.normalize(observed, receipt_id, pending_identity)
                return True
            event = OptionRawEvent(scope_of(observed), raw["source"], raw["raw_payload"], raw["native_event_id"])
            resolutions = {}
            async def resolve(native, symbol):
                value = await self._resolve(observed, adapter.adapter_id, native, symbol)
                resolutions[(native, symbol)] = value
                return value
            interpretation = await adapter.decode_option_event(event, resolve)
            require(type(interpretation) is OptionNativeInterpretation, "BROKER_OPTIONS_RESPONSE_INVALID", "Decoder returned an invalid interpretation.")
            require(interpretation.scope == event.scope, "BROKER_EVIDENCE_SCOPE_MISMATCH", "Decoder changed historical scope.")
            facts = native_event_facts(interpretation)
            async with self.sessions() as session:
                account = await self.journal._lock(session, observed)
                await self.recheck_qualifications(session, observed, adapter.adapter_id, resolutions)
                await check_native_cancellation(session, observed, facts)
                from .options_fee_revisions import callback_fees
                facts = await callback_fees(session, observed, facts)
                await self.journal.normalize_in_transaction(session, observed, account, receipt_id, facts)
            return True
        except (BrokerContractError, OptionDomainError, ValidationError) as exc:
            reason = getattr(exc, "code", "NATIVE_EVENT_INVALID")
        async with self.sessions() as session:
            await self.journal._lock(session, target)
            await session.execute("""UPDATE broker_option_normalization_attempt a JOIN broker_option_raw_event r ON r.receipt_id=a.receipt_id
                SET a.reason=:reason,a.observed_at=UTC_TIMESTAMP(6) WHERE a.receipt_id=:id AND r.normalized_hash IS NULL""",
                {"id": receipt_id, "reason": reason})
        return False

    async def recheck_qualifications(self, session, target, adapter_id, resolutions):
        for (native, symbol), value in resolutions.items():
            identities = (await session.execute("""SELECT DISTINCT canonical_id FROM broker_option_qualification
                WHERE account_key=:key AND adapter_id=:adapter AND native_contract_id=:native AND local_symbol=:symbol LIMIT 2""",
                {"key": account_key(target), "adapter": adapter_id, "native": native, "symbol": symbol})).mappings().all()
            require(len(identities) == 1 and identities[0]["canonical_id"] == value.canonical_id,
                    "QUALIFICATION_AMBIGUOUS", "Qualification changed while decoding the native frame.")
            content = digest(dataclass_to_payload(value))
            proof = await _row(session, "SELECT payload,payload_hash FROM broker_option_qualification WHERE evidence_id=:id",
                {"id": digest([account_key(target), adapter_id, content])})
            require(proof is not None and proof["payload_hash"] == content == digest(_payload(proof["payload"])),
                    "QUALIFICATION_CONFLICT", "Used qualification changed before normalization commit.")

    async def replay(self, adapter, target, *, limit=100):
        require(type(limit) is int and 1 <= limit <= 100, "PAGE_INVALID", "Normalization replay must be bounded.")
        async with self.sessions() as session:
            await self.journal._lock(session, target)
            key = account_key(target)
            await session.execute("INSERT IGNORE INTO broker_option_normalization_cursor (account_key) VALUES (:key)", {"key": key})
            cursor = await _row(session, "SELECT after_sequence FROM broker_option_normalization_cursor WHERE account_key=:key", {"key": key})
            records = (await session.execute("""SELECT a.receipt_id,a.source_sequence FROM broker_option_normalization_attempt a
                JOIN broker_option_raw_event r ON r.receipt_id=a.receipt_id
                WHERE a.account_key=:key AND r.normalized_hash IS NULL AND a.source_sequence>:after
                ORDER BY a.source_sequence LIMIT :limit""", {"key": key, "after": cursor["after_sequence"], "limit": limit})).mappings().all()
            if not records:
                await session.execute("UPDATE broker_option_normalization_cursor SET after_sequence=0 WHERE account_key=:key", {"key": key})
        for record in records:
            await self.process(adapter, target, record["receipt_id"])
            async with self.sessions() as session:
                await self.journal._lock(session, target)
                await session.execute("UPDATE broker_option_normalization_cursor SET after_sequence=:after WHERE account_key=:key",
                    {"key": key, "after": record["source_sequence"]})
        return len(records)
