"""Compatibility exports for broker contract construction.

The implementation lives under ``ati_shared_sdk.common.broker`` so services that do not
ship the IB integration package can still build contract metadata.
"""

from __future__ import annotations

from ati_shared_sdk.common.broker import contract_builder as _contract_builder

for _name in dir(_contract_builder):
    if _name.startswith("__"):
        continue
    globals()[_name] = getattr(_contract_builder, _name)

__all__ = list(getattr(_contract_builder, "__all__", ()))
