"""Consume operator-reviewed account certificates; never issue certification.

The empty default preserves native IMPLEMENTED/UNKNOWN reports. Engineering
evidence stays FIXTURE_VERIFIED and cannot satisfy a trading capability gate.
"""
from dataclasses import replace
from datetime import datetime, timezone
from typing import Literal

from pydantic import Field, field_validator, model_validator

from algo_trader_broker_sdk.options_capabilities import OptionCapability, OptionShapeCapability
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.semantics import SUPPORTED_STRUCTURES, execution_structure_limits

Feature = Literal["discovery", "quotes", "greeks", "history_bars", "history_quotes", "history_trades",
                  "lifecycle_activities", "account_permissions", "calendar"]
Reference = str


class CertifiedShape(EvidenceModel):
    structure: str
    net_tick: str
    zero_net_price: bool
    evidence_refs: list[Reference] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def supported(self):
        require(self.structure in SUPPORTED_STRUCTURES, "CERTIFICATE_INVALID", "Unknown execution structure.")
        self.dto("FIXTURE_VERIFIED")
        return self

    def dto(self, status):
        max_legs, max_ratio = execution_structure_limits(self.structure)
        return OptionShapeCapability(self.structure, "NATIVE", OptionCapability(status, (), tuple(self.evidence_refs)),
            max_legs, max_ratio, self.net_tick, self.zero_net_price, max_legs > 1, False, False)


class AccountCertificate(EvidenceModel):
    schema_version: Literal["option-account-certificate/1"]
    broker: Literal["ALPACA", "IBKR"]
    environment: Literal["PAPER", "LIVE"]
    account_id: str = Field(min_length=1, max_length=128)
    adapter_id: Literal["alpaca_paper", "ibkr_paper"]
    adapter_version: str = Field(min_length=1, max_length=128)
    native_revision: str = Field(min_length=1, max_length=128)
    ib_server_version: int | None = Field(default=None, ge=1)
    evidence_kind: Literal["ENGINEERING_FIXTURE", "BROKER_PAPER", "BROKER_LIVE"]
    reviewed_by: str = Field(min_length=1, max_length=128)
    reviewed_at: str
    expires_at: str
    features: dict[Feature, list[Reference]]
    feeds: list[str] = Field(min_length=1, max_length=16)
    shapes: list[CertifiedShape] = Field(max_length=len(SUPPORTED_STRUCTURES))
    approval_level: str | None = Field(default=None, min_length=1, max_length=128)
    permitted_structures: list[str] = Field(default_factory=list, max_length=len(SUPPORTED_STRUCTURES))
    trading_entitlement: Literal["ALLOWED", "DENIED", "UNKNOWN"] = "UNKNOWN"
    certificate_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("reviewed_at", "expires_at")
    @classmethod
    def time(cls, value):
        utc_datetime(value)
        return value

    @model_validator(mode="after")
    def coherent(self):
        require((self.broker, self.adapter_id) in {("ALPACA", "alpaca_paper"), ("IBKR", "ibkr_paper")}
            and (self.broker != "IBKR" or self.ib_server_version is not None),
            "CERTIFICATE_INVALID", "Certificate must bind the actual adapter and IB server version.")
        require(self.evidence_kind == "ENGINEERING_FIXTURE" or self.evidence_kind == "BROKER_" + self.environment,
            "CERTIFICATE_INVALID", "Paper evidence cannot certify a live account.")
        require(utc_datetime(self.reviewed_at) < utc_datetime(self.expires_at), "CERTIFICATE_INVALID", "Certificate validity is empty.")
        require(len(set(self.feeds)) == len(self.feeds) and all(self.feeds)
            and len({shape.structure for shape in self.shapes}) == len(self.shapes)
            and len(set(self.permitted_structures)) == len(self.permitted_structures)
            and set(self.permitted_structures) <= SUPPORTED_STRUCTURES,
            "CERTIFICATE_INVALID", "Certificate has invalid feeds or structures.")
        references = [ref for values in self.features.values() for ref in values]
        references += [ref for shape in self.shapes for ref in shape.evidence_refs]
        require(all(values for values in self.features.values()) and bool(references)
            and all(len(ref) == 64 and all(c in "0123456789abcdef" for c in ref) for ref in references),
            "CERTIFICATE_INVALID", "Certified features need immutable SHA256 evidence references.")
        require(not self.permitted_structures or self.approval_level is not None and "account_permissions" in self.features,
            "CERTIFICATE_INVALID", "Account approval requires reviewed permission evidence.")
        require(digest(self.model_dump(mode="json", exclude={"certificate_hash"})) == self.certificate_hash,
            "CERTIFICATE_INVALID", "Certificate contents differ from their pinned hash.")
        return self

    @property
    def status(self):
        return "FIXTURE_VERIFIED" if self.evidence_kind == "ENGINEERING_FIXTURE" else self.environment + "_CERTIFIED"


class OptionCertificates:
    def __init__(self, records=()):
        self.records = tuple(AccountCertificate.model_validate(record) for record in records)
        identities = [(r.broker, r.environment, r.account_id, r.adapter_id) for r in self.records]
        require(len(set(identities)) == len(identities), "CERTIFICATE_INVALID", "Duplicate account certificates are ambiguous.")

    @classmethod
    def from_json(cls, value):
        require(type(value) is str and len(value.encode()) <= 8 * 1024 * 1024,
            "CERTIFICATE_INVALID", "Certificate configuration exceeds its bound.")
        wire = strict_json_loads(value)
        require(type(wire) is list and len(wire) <= 100, "CERTIFICATE_INVALID", "Certificates must be a bounded list.")
        return cls(wire)

    def select(self, scope, broker, native, *, ib_server_version=None):
        matches = [r for r in self.records if (r.broker, r.environment, r.account_id, r.adapter_id,
            r.adapter_version, r.native_revision) == (broker, scope.environment.upper(), scope.account,
            native.adapter_id, native.adapter_version, native.revision)]
        if not matches:
            return None
        record = matches[0]
        now = datetime.now(timezone.utc)
        if not utc_datetime(record.reviewed_at) <= now < utc_datetime(record.expires_at):
            return None
        if broker == "IBKR" and record.ib_server_version != ib_server_version:
            return None
        return record

    @staticmethod
    def capabilities(native, record):
        if record is None:
            return native
        updates = {}
        for feature, refs in record.features.items():
            value = getattr(native, feature)
            # Missing runtime facts are not fixed by an operator attestation.
            # In particular, native Greeks with unknown time/units/model stay blocked.
            if value.status in {"IMPLEMENTED", "FIXTURE_VERIFIED"} and set(value.reason_codes) <= {
                    "ACCOUNT_CERTIFICATION_REQUIRED", "LIFECYCLE_SOURCE_UNVERIFIED"}:
                updates[feature] = OptionCapability(record.status, (), tuple(refs) + (record.certificate_hash,))
        shapes = { (s.structure, s.route): s for s in native.shapes }
        for shape in record.shapes:
            existing = shapes.get((shape.structure, "NATIVE"))
            if existing is None and native.adapter_id != "ibkr_paper":
                continue
            if existing is not None and existing.capability.status not in {"IMPLEMENTED", "FIXTURE_VERIFIED"}:
                continue
            shapes[shape.structure, "NATIVE"] = shape.dto(record.status)
        return replace(native, **updates, shapes=tuple(shapes.values()),
            feeds=tuple(feed for feed in native.feeds if feed in record.feeds),
            revision=digest([native.revision, record.certificate_hash]),
            expires_at=utc_string(min(utc_datetime(native.expires_at), utc_datetime(record.expires_at))))

    @staticmethod
    def permissions(native, record):
        if record is None or record.status == "FIXTURE_VERIFIED" or "account_permissions" not in record.features:
            return native
        structures = native.permitted_structures
        approval, level, trading = native.approval_status, native.approval_level, native.trading_entitlement
        if approval == "ALLOWED":
            structures = tuple(s for s in structures if s in record.permitted_structures)
        elif approval == "UNKNOWN" and record.approval_level is not None:
            approval, level, structures = "ALLOWED", record.approval_level, tuple(record.permitted_structures)
        if trading == "UNKNOWN":
            trading = record.trading_entitlement
        if record.trading_entitlement == "DENIED":
            trading = "DENIED"
        reasons = tuple(r for r in native.reason_codes if r != "IB_OPTION_APPROVAL_UNOBSERVED" or approval == "UNKNOWN")
        return replace(native, approval_status=approval, approval_level=level, permitted_structures=structures,
            trading_entitlement=trading, reason_codes=reasons,
            source_ref=digest([native.source_ref, record.certificate_hash]),
            expires_at=utc_string(min(utc_datetime(native.expires_at), utc_datetime(record.expires_at))))
