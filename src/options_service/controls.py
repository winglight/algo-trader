"""User-owned, durable controls; service authorities retain all trading writes."""

from pydantic import Field, field_validator, model_serializer

from ati_shared_sdk.common.options.account_evidence import EvidenceModel, Hash, Identifier
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import CommandAccepted, ExecutionTarget, OptionExitPolicy

from .repository import checked, row, wire
from .algorithm_pricing import PriceAlgorithmAdoption


class RoundControl(EvidenceModel):
    context: ExecutionTarget
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1000)


class CloseRound(RoundControl):
    expected_protection_version: int = Field(ge=1)
    requested_groups: int | None = Field(default=None, ge=1)


class TightenRound(RoundControl):
    exit_policy: OptionExitPolicy | None = None
    expected_protection_version: int = Field(ge=1)
    new_stop_value: str

    @model_serializer(mode='wrap')
    def preserve_wire(self, handler):
        wire = handler(self)
        if self.exit_policy is None: wire.pop('exit_policy', None)
        return wire

    @field_validator("new_stop_value")
    @classmethod
    def exact_stop(cls, value):
        return decimal_string(decimal_value(value))


class RevisePricesRound(TightenRound):
    price_algorithm_adoption: PriceAlgorithmAdoption | None = None
    exit_policy: OptionExitPolicy
    price_revision: bool = True

    @model_serializer(mode='wrap')
    def optional_algorithm_source(self,handler):
        wire=handler(self)
        if self.price_algorithm_adoption is None:wire.pop('price_algorithm_adoption',None)
        return wire

    @field_validator("price_revision")
    @classmethod
    def explicit_price_revision(cls, value):
        require(value is True, "PRICE_REVISION_CONFIRMATION_REQUIRED", "Explicit price revision confirmation is required.")
        return value


class CarryRound(RoundControl):
    expected_protection_version: int = Field(ge=1)
    review_hash: Hash


class RepriceLeg(EvidenceModel):
    leg_id: Identifier
    price: str

    @field_validator("price")
    @classmethod
    def positive_price(cls, value):
        amount = decimal_value(value)
        require(amount > 0, "LEG_PRICE_INVALID", "Each option leg price must be positive.")
        return decimal_string(amount)


class RepriceRound(RoundControl):
    leg_prices: list[RepriceLeg] | None = None

    @model_serializer(mode="wrap")
    def preserve_wire(self, handler):
        result = handler(self)
        if self.leg_prices is None: result.pop("leg_prices", None)
        return result

    group_id: Identifier
    expected_group_version: int = Field(ge=1)
    new_signed_limit: str
    quote_snapshot_hash: Hash

    @field_validator("new_signed_limit")
    @classmethod
    def exact_price(cls, value):
        return decimal_string(decimal_value(value))


def validate_reprice_legs(spec, request):
    """Optional UI detail is audited and must exactly produce the order limit."""
    if request.leg_prices is None:
        return
    from decimal import localcontext
    values = {leg.leg_id: decimal_value(leg.price) for leg in request.leg_prices}
    require(len(values) == len(request.leg_prices) and set(values) == {leg.leg_id for leg in spec.legs},
            "REPRICE_LEGS_CHANGED", "Every fixed leg must appear exactly once in the price review.")
    with localcontext() as precision:
        precision.prec = 160
        net = sum((values[leg.leg_id] * leg.ratio for leg in spec.legs), decimal_value("0"))
    require(net == decimal_value(request.new_signed_limit), "REPRICE_NET_MISMATCH",
            "The signed limit must equal the exact fixed-ratio leg sum.")


class EmergencyRound(RoundControl):
    expected_writer_version: int = Field(ge=1)
    confirmed: bool

    @field_validator("confirmed")
    @classmethod
    def explicit_confirmation(cls, value):
        require(value is True, "EMERGENCY_CONFIRMATION_REQUIRED", "Explicit emergency takeover confirmation is required.")
        return value


class LocalControlRepository:
    def __init__(self, rounds):
        self.rounds, self.sessions = rounds, rounds.sessions

    async def enqueue(self, round_id, request, subject, command_id, kind, backend):
        from ati_shared_sdk.common.options.canonical import digest
        body = {"round_id": round_id, **request.model_dump(mode="json")}
        async with self.sessions() as session:
            item = await row(session, "SELECT basket_id FROM option_local_round WHERE round_id=:id", {"id": round_id})
            require(item is not None, "ROUND_NOT_FOUND", "Round was not found.")
            await self.rounds.basket(session, item["basket_id"], subject, lock=True)
            prior = await self.rounds.previous(session, item["basket_id"], subject, command_id, kind, body)
            if prior is not None:
                return prior
            saved = await row(session, "SELECT * FROM option_local_round WHERE round_id=:id FOR UPDATE", {"id": round_id})
            current = checked(saved["payload"], saved["payload_hash"])
            if kind == 'CLOSE':
                require(request.expected_version <= saved['resource_version'], 'VERSION_CONFLICT',
                        'The close intent cannot reference a future round version.')
            else:
                self.rounds.version(saved, request.expected_version)
            require(current["entry_request"]["context"] == body["context"], "EXECUTION_TARGET_CHANGED", "Control context differs from the frozen round.")
            require(kind in {"LIFECYCLE", "DELIVERY"} or current["state"] not in {"PREPARING", "OPEN_REQUESTED", "CLOSED", "CANCELED", "BLOCKED"},
                    "ROUND_CONTROL_UNAVAILABLE", "The prepared active round is required.")
            identity = self.rounds.operation_id(item["basket_id"], subject, command_id)
            if kind == "EMERGENCY":
                from ati_shared_sdk.common.options.canonical import utc_string
                from ati_shared_sdk.common.options.emergency import OptionEmergencyRequest
                command = {**backend["request"], "user_authorization": dict(subject_id=subject,
                    confirmation_id="confirm_" + identity, confirmed_at=utc_string(await self.rounds.now(session)))}
                backend = {**backend, "request": OptionEmergencyRequest.model_validate(command).model_dump(mode="json")}
            payload = dict(control_id=identity, round_id=round_id, basket_id=item["basket_id"], kind=kind,
                approved_by=subject, request=body, backend=backend, phase="PENDING", resource_version=1,
                result=None, preparation=None, reasons=[])
            await session.execute("""INSERT INTO option_local_control
                (control_id,round_id,basket_id,payload,payload_hash)
                VALUES (:id,:round,:basket,:payload,:hash)""", dict(id=identity, round=round_id,
                basket=item["basket_id"], payload=wire(payload), hash=digest(payload)))
            current["resource_version"] = saved["resource_version"] + 1
            await session.execute("""UPDATE option_local_round SET resource_version=resource_version+1,
                payload=:payload,payload_hash=:hash WHERE round_id=:id""",
                dict(id=round_id, payload=wire(current), hash=digest(current)))
            receipt = CommandAccepted(command_id=command_id, status="ACCEPTED", resource_id=identity,
                resource_version=1, status_url="/options-api/v1/controls/" + identity, correlation_id=identity).model_dump(mode="json")
            await self.rounds.receipt(session, item["basket_id"], subject, command_id, kind, body, receipt)
            return receipt

    async def get(self, identity, subject=None):
        async with self.sessions() as session:
            item = await row(session, "SELECT * FROM option_local_control WHERE control_id=:id", {"id": identity})
            if item is None:
                raise OptionDomainError("CONTROL_NOT_FOUND", "Control was not found.", status=404)
            if subject is not None:
                await self.rounds.basket(session, item["basket_id"], subject)
            return checked(item["payload"], item["payload_hash"])

    async def save(self, payload):
        from ati_shared_sdk.common.options.canonical import digest
        version = payload["resource_version"]
        updated = {**payload, "resource_version": version + 1}
        async with self.sessions() as session:
            result = await session.execute("""UPDATE option_local_control SET phase=:phase,
                resource_version=resource_version+1,payload=:payload,payload_hash=:hash
                WHERE control_id=:id AND resource_version=:version""", dict(id=payload["control_id"],
                phase=payload["phase"], version=version, payload=wire(updated), hash=digest(updated)))
            if result.rowcount == 1:
                exception = {"exception": payload["exception"]} if payload.get("exception") and payload["reasons"] else {}
                await self.rounds.events.basket(session, payload["basket_id"], "control.state", payload["backend"]["request"]["command_id"],
                    {"control_id": payload["control_id"], "phase": payload["phase"], "reasons": payload["reasons"],
                     "resource_version": updated["resource_version"], **exception}, aggregate_type="LocalControl",
                    aggregate_id=payload["control_id"], version=updated["resource_version"])
            return result.rowcount == 1

    async def pending(self, *, keys=None):
        from .pending import pending_ids
        return await pending_ids(self.sessions, """SELECT c.control_id AS identity,c.basket_id,b.subject,
            JSON_EXTRACT(c.payload,'$.request.context') AS context FROM option_local_control c
            JOIN option_local_basket b ON b.basket_id=c.basket_id WHERE c.phase NOT IN ('SUCCEEDED','FAILED')
            AND c.control_id>:after AND c.created_at<=:as_of ORDER BY c.control_id LIMIT 100""", keys=keys)
