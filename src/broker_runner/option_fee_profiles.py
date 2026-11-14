"""IB fee assumptions in the native profile, separate from execution authority."""
from __future__ import annotations

import json
from typing import Any

from ati_shared_sdk.common.options.canonical import digest
from .account_errors import BrokerAccountManagementError
from .account_security import config_fingerprint

FEE_KEY = "ib_options_fees"
FEE_SOURCE_KEY = "options_fee_source"


def fee_sdk():
    from ati_shared_sdk.common.options import ibkr_fees
    return ibkr_fees


class IBOptionFeeProfiles:
    def __init__(self, service):
        self.service = service

    async def source(self, profile_id: str) -> dict[str, Any]:
        profile = await self.service._require_profile(profile_id)
        self._require_ib(profile)
        sdk = fee_sdk()
        raw = profile.config.get(FEE_KEY)
        config = sdk.IBKROptionFeeConfig.model_validate(raw) if raw is not None else None
        return {
            "configured": config is not None,
            "profile_id": profile.profile_id,
            "profile_revision": profile.revision,
            "connection_revision": profile.effective_connection_revision,
            "config": config.model_dump(mode="json") if config else None,
            "config_hash": sdk.config_hash(config) if config else None,
        }

    async def settings(self, profile_id: str) -> dict[str, Any]:
        sdk = fee_sdk()
        profile = await self.service._require_profile(profile_id)
        return {**await self.source(profile_id), "catalog": sdk.catalog(), "default_draft": sdk.default_draft(),
            "options_fee_source": "BROKER", "options_fee_source_saved": profile.config.get(FEE_SOURCE_KEY) == "BROKER",
            "local_fee_usage": "BACKTEST_ONLY"}

    async def configure(self, profile_id: str, config, *, expected_revision: int,
                        actor: str, idempotency_key: str, correlation_id: str, options_fee_source: str | None = None) -> dict[str, Any]:
        profile = await self.service._require_profile(profile_id)
        self._require_ib(profile)
        sdk = fee_sdk()
        if options_fee_source not in {None, "BROKER"}:
            raise BrokerAccountManagementError("IB_OPTION_FEE_SOURCE_INVALID",
                "Runtime transaction fees are provided directly by the broker; local rules are backtest-only.", status_code=422)
        if config is None and options_fee_source is None:
            raise BrokerAccountManagementError("IB_OPTION_FEE_CONFIG_REQUIRED",
                "Provide the broker source mode or backtest assumptions.", status_code=422)
        validated = sdk.IBKROptionFeeConfig.model_validate(config) if config is not None else None
        if validated is not None and validated.source_version != sdk.catalog()["source_version"]:
            raise BrokerAccountManagementError("IB_OPTION_FEE_SOURCE_UNSUPPORTED",
                "Choose an installed official fee source version.", status_code=422)
        data = validated.model_dump(mode="json") if validated is not None else None
        request_body = {"profile_id": profile_id, "revision": expected_revision, "config": data}
        if options_fee_source is not None:
            request_body["options_fee_source"] = options_fee_source
        request_hash = digest(request_body)
        operation, created = await self.service.repository.claim_operation(
            operation_type="option-fees", profile_uuid=profile.id, idempotency_key=idempotency_key,
            actor=actor, correlation_id=correlation_id, previous_revision=expected_revision,
            request_hash=request_hash)
        if not created:
            recovery = operation.get("recovery_json") or {}
            if isinstance(recovery, (str, bytes)):
                recovery = json.loads(recovery)
            if operation.get("profile_id") != profile.id or recovery.get("request_hash") != request_hash:
                raise BrokerAccountManagementError("BROKER_PROFILE_IDEMPOTENCY_CONFLICT",
                    "Idempotency-Key belongs to another exact profile fee request.", status_code=409)
            if str(operation.get("status")) != "running":
                self.service._resolve_existing_operation(operation, "option-fees")
                result = await self.service.get_profile(profile_id)
                result["operation_id"] = str(operation["operation_id"])
                return result
        merged = dict(profile.config)
        if options_fee_source is not None:
            merged[FEE_SOURCE_KEY] = options_fee_source
        if data is not None:
            merged[FEE_KEY] = data
        # An uncertain SQL exception retains the operation for the same exact
        # retry. The repository transaction rolls back the CAS and receipt together.
        updated = await self.service.repository.commit_option_fee_configuration(
            operation_id=str(operation["operation_id"]), profile_id=profile_id,
            expected_revision=expected_revision, config=merged,
            config_fingerprint=config_fingerprint(merged), updated_by=actor)
        if not updated:
            await self.service.repository.fail_operation(str(operation["operation_id"]),
                code="BROKER_PROFILE_REVISION_CONFLICT", message="Profile changed; reload before saving new assumptions.",
                only_running=True)
            raise BrokerAccountManagementError("BROKER_PROFILE_REVISION_CONFLICT",
                "Profile changed; reload before saving new assumptions.", status_code=412)
        self.service.profile_changed(profile_id)
        result = await self.service.get_profile(profile_id)
        result["operation_id"] = str(operation["operation_id"])
        return result

    @staticmethod
    def _require_ib(profile):
        if profile.adapter_type != "ibkr_paper":
            raise BrokerAccountManagementError("IB_OPTION_FEE_PROFILE_REQUIRED",
                "IB options fee assumptions require an IB profile.", status_code=422)
