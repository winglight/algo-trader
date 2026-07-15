"""Small assertions reusable by independently released adapters."""

from __future__ import annotations

from .capabilities import BrokerAdapterManifest
from .errors import BrokerContractError
from .metadata import validate_adapter_metadata


def assert_manifest_compatible(manifest: BrokerAdapterManifest, *, protocol_major: int = 1) -> None:
    try:
        major = int(manifest.protocol_version.split(".", 1)[0])
    except (AttributeError, TypeError, ValueError) as exc:
        raise BrokerContractError("manifest protocol_version is invalid") from exc
    if major != protocol_major:
        raise BrokerContractError(
            "adapter protocol major is incompatible",
            details={"expected": protocol_major, "actual": major},
        )
    if not manifest.adapter_id.strip():
        raise BrokerContractError("manifest adapter_id is required")
    if not manifest.adapter_version.strip():
        raise BrokerContractError("manifest adapter_version is required")


def assert_adapter_metadata(value: object) -> None:
    if not isinstance(value, dict):
        raise BrokerContractError("adapter metadata must be a dictionary")
    validate_adapter_metadata(value)

