from __future__ import annotations

from ati_shared_sdk.common.license_state import LocalLicenseManager


class MemoryLicenseRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def getex(self, key: str, *, ex: int) -> str | None:
        if key in self.values:
            self.ttls[key] = ex
        return self.values.get(key)

    def set(self, key: str, value: str, *, ex: int) -> None:
        self.values[key] = value
        self.ttls[key] = ex

    def eval(
        self,
        _script: str,
        _numkeys: int,
        canonical_key: str,
        legacy_key: str,
        ttl_seconds: int,
    ) -> str | None:
        current = self.values.get(canonical_key)
        if current is not None:
            self.ttls[canonical_key] = int(ttl_seconds)
            return current
        legacy = self.values.pop(legacy_key, None)
        self.ttls.pop(legacy_key, None)
        if legacy is not None:
            self.values[canonical_key] = legacy
            self.ttls[canonical_key] = int(ttl_seconds)
        return legacy


def make_license_manager(namespace: str) -> LocalLicenseManager:
    del namespace
    return LocalLicenseManager(redis_client=MemoryLicenseRedis())
