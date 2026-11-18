"""Application service for safe broker account profile CRUD and account registration."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from .account_errors import BrokerAccountManagementError
from .account_observation import account_identity_status, observe_registered_account
from src.broker_adapters.profile_management import (
    creation_environment, allows_deployment_edits, normalize_update_config,
    normalize_update_secrets, validate_statement_config, require_statement_profile,
    apply_statement_configuration,
)
from .account_models import (
    BrokerProfile,
    ManagementMode,
    ProfileLifecycle,
    ReleaseTier,
)
from .account_security import (
    account_ref_hash,
    config_fingerprint,
    connection_config_fingerprint,
    mask_broker_account_ref,
)
from .database_registry import DatabaseProfileAdapterFactory
from .database_registry import normalize_account_summary
from .profile_models import validate_profile_id


PROHIBITED_CONFIG_KEYS = re.compile(
    r"(?:package|wheel|image|entrypoint|command|volume|host[_-]?path|docker|compose)", re.I
)




class BrokerAccountProfileService:
    def __init__(
        self,
        repository: Any,
        *,
        adapter_factory: DatabaseProfileAdapterFactory | None = None,
        allow_controlled: bool = False,
    ) -> None:
        self.repository = repository
        self.adapter_factory = adapter_factory
        self.allow_controlled = allow_controlled
        self.flex_configuration_lock = asyncio.Lock()
        self.profile_changes = None
        self._fund_locks = {}

    def profile_changed(self, profile_id):
        if self.profile_changes is not None:
            self.profile_changes.notify('runner.profiles.changed', profile_id)

    async def list_adapter_types(self) -> list[dict[str, Any]]:
        return [item.to_view() for item in await self.repository.list_adapter_types(available_only=True)]

    async def list_profiles(
        self, *, active_profile_id: str | None = None, selector: bool = False,
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for profile in await self.repository.list_profiles():
            adapter_type = await self.repository.get_adapter_type(profile.adapter_type)
            stored_secrets = await self.repository.get_profile_secrets(profile.id)
            view = profile.to_view(
                active=profile.profile_id == active_profile_id,
                secrets_configured=stored_secrets is not None,
            )
            view["installed"] = bool(adapter_type and adapter_type.available)
            if selector:
                view.pop("config", None)
            if adapter_type is not None:
                configured = self._is_configured(
                    profile, adapter_type.config_schema, stored_secrets is not None
                )
                view["configured"] = configured
                view["configuration_status"] = "valid" if configured else "invalid"
                if not selector:
                    view["config"] = self._public_config(adapter_type.config_schema, profile.config)
            if profile.current_broker_account_id:
                account = await self.repository.account_view(profile.current_broker_account_id)
                if account:
                    view["broker_account"] = self._public_account(account)
                    if not selector:
                        state = await self.repository.fund_state(profile.current_broker_account_id)
                        if state:
                            view["fund_state"] = self._public_fund_state(state)
            if not selector:
                view["accounts"] = [self._public_account(account)
                                    for account in await self.repository.list_profile_accounts(profile.id)]
            result.append(view)
        return result

    async def get_profile(
        self, profile_id: str, *, active_profile_id: str | None = None
    ) -> dict[str, Any]:
        profile = await self._require_profile(profile_id)
        adapter_type = await self.repository.get_adapter_type(profile.adapter_type)
        stored_secrets = await self.repository.get_profile_secrets(profile.id)
        view = profile.to_view(
            active=profile.profile_id == active_profile_id,
            secrets_configured=stored_secrets is not None,
        )
        view["installed"] = bool(adapter_type and adapter_type.available)
        if adapter_type is not None:
            configured = self._is_configured(
                profile, adapter_type.config_schema, stored_secrets is not None
            )
            view["configured"] = configured
            view["configuration_status"] = "valid" if configured else "invalid"
            view["config"] = self._public_config(
                adapter_type.config_schema, profile.config
            )
        if profile.current_broker_account_id:
            account = await self.repository.account_view(profile.current_broker_account_id)
            if account:
                view["broker_account"] = self._public_account(account)
                state = await self.repository.fund_state(profile.current_broker_account_id)
                if state:
                    view["fund_state"] = self._public_fund_state(state)
        return view

    async def account_group(self, profile_id: str, *, actual_accounts: list[str]) -> dict[str, Any]:
        profile = await self._require_profile(profile_id)
        accounts = await self.repository.list_profile_accounts(profile.id)
        actual = sorted({value.strip() for value in actual_accounts if value.strip()})
        observed = observe_registered_account(accounts, actual)
        # This fingerprint is a stale-observation check, not authentication.
        # Registration re-observes the broker and requires admin + profile CAS.
        if len(actual) == 1:
            observed["identity_hash"] = account_ref_hash(profile.adapter_type, actual[0])
            observed["masked"] = mask_broker_account_ref(actual[0])
        return {
            "profile_id": profile_id, "revision": profile.revision,
            "execution_account_id": profile.current_broker_account_id,
            "observed": observed,
            "accounts": [self._public_account(account) for account in accounts],
        }

    async def register_observed_account(
        self, profile_id: str, *, actual_accounts: list[str], expected_identity_hash: str,
        environment: str, expected_revision: int, actor: str,
    ) -> dict[str, Any]:
        profile = await self._require_profile(profile_id)
        if profile.adapter_type != "ibkr_paper":
            raise BrokerAccountManagementError("IB_PROFILE_REQUIRED", "An IB connection profile is required.")
        actual = {value.strip() for value in actual_accounts if value.strip()}
        if (len(actual) != 1 or not expected_identity_hash
                or account_ref_hash(profile.adapter_type, next(iter(actual))) != expected_identity_hash):
            raise BrokerAccountManagementError("BROKER_OBSERVATION_CHANGED", "Refresh the connected account before confirming it.")
        if profile.revision != expected_revision:
            raise BrokerAccountManagementError("BROKER_PROFILE_REVISION_CONFLICT", "Refresh the account group before confirming it.")
        if environment not in {"PAPER", "LIVE"}:
            raise BrokerAccountManagementError("BROKER_ACCOUNT_ENVIRONMENT_REQUIRED", "Explicitly confirm PAPER or LIVE.", status_code=422)
        account_ref = next(iter(actual))
        try:
            await self.repository.register_observed_account(
                profile=profile, account_ref=account_ref, account_hash=expected_identity_hash,
                masked=mask_broker_account_ref(account_ref), environment=environment, actor=actor,
            )
        except ValueError as exc:
            raise BrokerAccountManagementError("BROKER_ACCOUNT_REGISTRATION_CONFLICT", str(exc)) from exc
        self.profile_changed(profile_id)
        return await self.account_group(profile_id, actual_accounts=list(actual))

    async def create_profile(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        adapter_type_id = str(payload.get("adapter_type") or "").strip()
        adapter_type = await self.repository.get_adapter_type(adapter_type_id)
        if adapter_type is None or not adapter_type.available:
            raise BrokerAccountManagementError(
                "ADAPTER_NOT_INSTALLED",
                "Run the one-click installer in update mode to install this adapter.",
                status_code=422,
            )
        if adapter_type.management_mode is ManagementMode.DEPLOYMENT_SINGLETON:
            raise BrokerAccountManagementError(
                "DEPLOYMENT_MANAGED_ADAPTER",
                "This adapter account is managed by the host deployment.",
            )
        if adapter_type.release_tier is ReleaseTier.CONTROLLED and not self.allow_controlled:
            raise BrokerAccountManagementError(
                "ADAPTER_RELEASE_NOT_APPROVED",
                "This controlled adapter is not enabled for account management.",
                status_code=403,
            )

        try:
            profile_id = validate_profile_id(str(payload.get("profile_id") or ""))
        except Exception as exc:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_ID_INVALID",
                "Profile ID must start with a letter and contain only lowercase letters, digits, and underscores.",
                status_code=422,
            ) from exc
        config = self._validate_config(adapter_type.config_schema, payload.get("config") or {})
        secrets = self._validate_secrets(adapter_type.config_schema, payload.get("secrets") or {})
        now = datetime.now(timezone.utc)
        expected_environment = creation_environment(adapter_type, config, payload)
        profile = BrokerProfile(
            id=str(uuid4()),
            profile_id=profile_id,
            adapter_type=adapter_type.adapter_type,
            display_name=str(payload.get("display_name") or profile_id).strip(),
            environment=expected_environment,
            management_mode=adapter_type.management_mode,
            enabled=True,
            lifecycle_status=ProfileLifecycle.READY,
            configuration_status="valid",
            diagnostic_codes=(),
            config_schema_version=adapter_type.config_schema_version,
            config=config,
            config_fingerprint=config_fingerprint(config),
            current_broker_account_id=None,
            revision=1,
            created_by=actor,
            updated_by=actor,
            created_at=now,
            updated_at=now,
        )
        operation: Mapping[str, Any] | None = None
        if idempotency_key and hasattr(self.repository, "claim_operation"):
            operation, created = await self.repository.claim_operation(
                operation_type="create",
                profile_uuid=None,
                idempotency_key=idempotency_key,
                actor=actor,
                correlation_id=correlation_id,
                target_revision=1,
            )
            if not created:
                existing_uuid = str(operation.get("profile_id") or "")
                existing = (
                    await self.repository.get_profile_by_uuid(existing_uuid)
                    if existing_uuid and hasattr(self.repository, "get_profile_by_uuid")
                    else None
                )
                if existing is not None and str(operation.get("status")) == "completed":
                    return await self.get_profile(existing.profile_id)
                raise BrokerAccountManagementError(
                    "BROKER_PROFILE_OPERATION_IN_PROGRESS",
                    "An operation with this Idempotency-Key already exists.",
                )
        try:
            await self.repository.insert_profile(profile)
        except Exception as exc:  # noqa: BLE001 - normalize uniqueness/storage errors
            if operation is not None:
                await self.repository.fail_operation(
                    str(operation["operation_id"]),
                    code="BROKER_PROFILE_CONFLICT",
                    message="Profile ID is already in use.",
                )
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_CONFLICT", "Profile ID is already in use."
            ) from exc
        if operation is not None:
            await self.repository.attach_operation_profile(
                str(operation["operation_id"]), profile.id
            )
        try:
            if secrets:
                await self.repository.put_profile_secrets(
                    profile.id, secrets, updated_by=actor
                )
            result = await self.get_profile(profile.profile_id)
        except Exception as exc:
            if operation is not None:
                await self.repository.fail_operation(
                    str(operation["operation_id"]),
                    code=str(getattr(exc, "code", "BROKER_PROFILE_CREATE_FAILED")),
                    message="Broker profile creation did not complete.",
                )
            raise
        if operation is not None:
            await self.repository.complete_operation(
                str(operation["operation_id"]), target_revision=int(result["revision"])
            )
            result["operation_id"] = str(operation["operation_id"])
        self.profile_changed(profile.profile_id)
        return result

    async def update_profile(
        self,
        profile_id: str,
        payload: Mapping[str, Any],
        *,
        expected_revision: int,
        actor: str,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        profile = await self._require_profile(profile_id)
        operation, created = await self._claim_profile_operation(
            "update",
            profile,
            idempotency_key=idempotency_key,
            actor=actor,
            correlation_id=correlation_id,
            previous_revision=expected_revision,
        )
        if operation is not None and not created:
            result = await self.get_profile(profile_id)
            result["operation_id"] = str(operation["operation_id"])
            return result
        try:
            result = await self._update_profile(
                profile,
                payload,
                expected_revision=expected_revision,
                actor=actor,
            )
        except Exception as exc:
            await self._fail_claimed_operation(operation, exc, "BROKER_PROFILE_UPDATE_FAILED")
            raise
        await self._complete_claimed_operation(operation, int(result["revision"]))
        if operation is not None:
            result["operation_id"] = str(operation["operation_id"])
        return result

    async def _update_profile(
        self,
        profile: BrokerProfile,
        payload: Mapping[str, Any],
        *,
        expected_revision: int,
        actor: str,
    ) -> dict[str, Any]:
        if profile.management_mode is ManagementMode.DEPLOYMENT_SINGLETON and not allows_deployment_edits(profile.adapter_type) and (
            "config" in payload or "secrets" in payload
        ):
            raise BrokerAccountManagementError(
                "DEPLOYMENT_MANAGED_ADAPTER",
                "Deployment-managed credentials cannot be changed through the API.",
            )
        adapter_type = await self.repository.get_adapter_type(profile.adapter_type)
        if adapter_type is None:
            raise BrokerAccountManagementError("ADAPTER_NOT_INSTALLED", "Adapter is not installed.")
        config = (
            self._validate_config(adapter_type.config_schema, payload["config"])
            if "config" in payload
            else dict(profile.config)
        )
        config = normalize_update_config(profile, config, changed="config" in payload)
        secret_action = str(payload.get("secret_action") or "keep").lower()
        if secret_action not in {"keep", "replace", "clear"}:
            raise BrokerAccountManagementError(
                "BROKER_SECRET_ACTION_INVALID", "secret_action must be keep, replace, or clear.",
                status_code=422,
            )
        secrets = (
            self._validate_secrets(adapter_type.config_schema, payload.get("secrets") or {})
            if secret_action == "replace"
            else None
        )
        if secret_action == "replace":
            secrets = normalize_update_secrets(profile.adapter_type, secrets)
        stored_secrets = await self.repository.get_profile_secrets(profile.id)
        secrets_configured = stored_secrets is not None
        if secret_action == "replace":
            secrets_configured = True
        elif secret_action == "clear":
            secrets_configured = False
        locally_configured = self._configuration_complete(
            adapter_type.config_schema,
            config,
            secrets_configured=secrets_configured,
            deployment_managed=(
                profile.management_mode is ManagementMode.DEPLOYMENT_SINGLETON
            ),
        )
        updated = await self.repository.update_profile(
            profile.profile_id,
            expected_revision=expected_revision,
            display_name=str(payload.get("display_name") or profile.display_name).strip(),
            enabled=bool(payload.get("enabled", profile.enabled)),
            lifecycle_status=(
                ProfileLifecycle.READY if locally_configured else ProfileLifecycle.DRAFT
            ),
            configuration_status="valid" if locally_configured else "invalid",
            diagnostic_codes=(),
            config=config,
            config_fingerprint=config_fingerprint(config),
            connection_changed=(connection_config_fingerprint(config) != connection_config_fingerprint(profile.config)
                                or secret_action != "keep"
                                or bool(payload.get("enabled", profile.enabled)) != profile.enabled),
            updated_by=actor,
        )
        if not updated:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_REVISION_CONFLICT", "Profile was changed by another request.", status_code=412
            )
        # Apply credential mutation only after the optimistic Profile CAS wins;
        # a stale request must never replace current secrets.
        if secret_action == "replace":
            await self.repository.put_profile_secrets(
                profile.id,
                secrets or {},
                updated_by=actor,
            )
        elif secret_action == "clear":
            await self.repository.clear_profile_secrets(profile.id)
        self.profile_changed(profile.profile_id)
        return await self.get_profile(profile.profile_id)

    _validate_flex_config = staticmethod(validate_statement_config)

    async def configure_flex(self, profile_id: str, payload: Mapping[str, Any], *,
                             expected_revision: int, actor: str, idempotency_key: str,
                             correlation_id: str, active_adapter: Any = None) -> dict[str, Any]:
        # Serialize persistence and read-only reader replacement. No gateway
        # connection, trading permission, binding or execution mode is changed.
        async with self.flex_configuration_lock:
            profile = await self._require_profile(profile_id)
            require_statement_profile(profile.adapter_type)
            config = self._validate_flex_config(payload.get("config") or {})
            result = await self.update_profile(
                profile_id, {**payload, "config": config}, expected_revision=expected_revision,
                actor=actor, idempotency_key=idempotency_key, correlation_id=correlation_id,
            )
            if active_adapter is not None:
                current = await self._require_profile(profile_id)
                stored_secrets = await self.repository.get_profile_secrets(current.id)
                secrets = stored_secrets or {}
                apply_statement_configuration(active_adapter, current.config, secrets)
            return result

    async def delete_profile(
        self,
        profile_id: str,
        *,
        expected_revision: int,
        actor: str,
        active_profile_id: str | None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        if (
            idempotency_key
            and hasattr(self.repository, "get_operation_by_idempotency_key")
        ):
            existing = await self.repository.get_operation_by_idempotency_key(
                idempotency_key
            )
            if existing is not None:
                replay = self._resolve_existing_operation(existing, "delete")
                if replay is False:
                    return
        profile = await self._require_profile(profile_id)
        operation, created = await self._claim_profile_operation(
            "delete",
            profile,
            idempotency_key=idempotency_key,
            actor=actor,
            correlation_id=correlation_id,
            previous_revision=expected_revision,
        )
        if operation is not None and not created:
            return
        try:
            await self._delete_profile(
                profile,
                expected_revision=expected_revision,
                actor=actor,
                active_profile_id=active_profile_id,
            )
        except Exception as exc:
            await self._fail_claimed_operation(operation, exc, "BROKER_PROFILE_DELETE_FAILED")
            raise
        await self._complete_claimed_operation(operation, expected_revision + 1)
        self.profile_changed(profile_id)

    async def _delete_profile(
        self,
        profile: BrokerProfile,
        *,
        expected_revision: int,
        actor: str,
        active_profile_id: str | None,
    ) -> None:
        if profile.profile_id == active_profile_id:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_ACTIVE", "The active profile cannot be deleted."
            )
        if profile.management_mode is ManagementMode.DEPLOYMENT_SINGLETON:
            raise BrokerAccountManagementError(
                "DEPLOYMENT_MANAGED_ADAPTER", "Deployment-managed profiles cannot be deleted here."
            )
        if not await self.repository.soft_delete_profile(
            profile.profile_id, expected_revision=expected_revision, updated_by=actor
        ):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_REVISION_CONFLICT", "Profile was changed by another request.", status_code=412
            )

    async def _claim_profile_operation(
        self,
        operation_type: str,
        profile: BrokerProfile,
        *,
        idempotency_key: str | None,
        actor: str,
        correlation_id: str | None,
        previous_revision: int | None,
    ) -> tuple[Mapping[str, Any] | None, bool]:
        if not idempotency_key or not hasattr(self.repository, "claim_operation"):
            return None, True
        operation, created = await self.repository.claim_operation(
            operation_type=operation_type,
            profile_uuid=profile.id,
            idempotency_key=idempotency_key,
            actor=actor,
            correlation_id=correlation_id,
            previous_revision=previous_revision,
        )
        if created:
            return operation, True
        self._resolve_existing_operation(operation, operation_type)
        return operation, False

    @staticmethod
    def _resolve_existing_operation(
        operation: Mapping[str, Any], operation_type: str
    ) -> bool:
        status = str(operation.get("status") or "")
        if str(operation.get("operation_type") or "") != operation_type:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_IDEMPOTENCY_CONFLICT",
                "Idempotency-Key was already used for a different operation.",
            )
        if status == "completed":
            return False
        if status == "failed":
            raise BrokerAccountManagementError(
                str(operation.get("error_code") or "BROKER_PROFILE_OPERATION_FAILED"),
                str(
                    operation.get("secret_free_error_message")
                    or "The previous operation attempt failed."
                ),
            )
        raise BrokerAccountManagementError(
            "BROKER_PROFILE_OPERATION_IN_PROGRESS",
            "An operation with this Idempotency-Key is already running.",
        )

    async def _complete_claimed_operation(
        self, operation: Mapping[str, Any] | None, target_revision: int | None
    ) -> None:
        if operation is not None:
            await self.repository.complete_operation(
                str(operation["operation_id"]), target_revision=target_revision
            )

    async def _fail_claimed_operation(
        self,
        operation: Mapping[str, Any] | None,
        exc: Exception,
        default_code: str,
    ) -> None:
        if operation is not None:
            await self.repository.fail_operation(
                str(operation["operation_id"]),
                code=str(getattr(exc, "code", default_code)),
                message="Broker Profile operation did not complete.",
            )

    async def equity(
        self, profile_id: str, *, start_at: datetime | None = None, end_at: datetime | None = None
    ) -> dict[str, Any]:
        profile = await self._require_profile(profile_id)
        if not profile.current_broker_account_id:
            return {"profile_id": profile_id, "items": []}
        rows = await self.repository.list_equity(
            profile.current_broker_account_id, start_at=start_at, end_at=end_at
        )
        return {
            "profile_id": profile_id,
            "broker_account_id": profile.current_broker_account_id,
            "items": [self._json_safe(row) for row in rows],
        }

    async def account_identity(self, broker_account_id: str) -> dict[str, str]:
        """Read only the account/profile membership, without funds or secrets."""
        account = await self.repository.account_with_profile(broker_account_id)
        if account is None:
            raise BrokerAccountManagementError(
                "BROKER_ACCOUNT_NOT_FOUND", "Broker account was not found.", status_code=404
            )
        return {
            "broker_account_id": str(account["id"]),
            "profile_id": str(account["profile_id"]),
        }

    async def daily_equity_for_account(
        self,
        broker_account_id: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict[str, Any]:
        account = await self.repository.account_with_profile(broker_account_id)
        if account is None:
            raise BrokerAccountManagementError(
                "BROKER_ACCOUNT_NOT_FOUND", "Broker account was not found."
            )
        rows = await self.repository.list_daily_equity(
            broker_account_id, start_date=start_date, end_date=end_date
        )
        items = [self._json_safe(row) for row in rows]
        latest = items[-1] if items else None
        quality_values = {
            str(item.get("metric_quality") or "unknown") for item in items
        }
        quality = (
            "unavailable"
            if not quality_values
            else "degraded"
            if "degraded" in quality_values
            else next(iter(quality_values))
            if len(quality_values) == 1
            else "mixed"
        )
        return {
            "broker_account_id": broker_account_id,
            "profile_id": str(account.get("profile_id") or ""),
            "adapter_type": str(account.get("adapter_type") or ""),
            "profile_display_name": str(account.get("profile_display_name") or ""),
            "masked_account": str(account.get("broker_account_masked") or ""),
            "currency": str((latest or {}).get("currency") or account.get("base_currency") or ""),
            "timezone": "America/New_York",
            "source": "broker_account_equity_daily",
            "source_revision": (latest or {}).get("source_revision"),
            "data_cutoff": (latest or {}).get("last_observed_at"),
            "quality": quality,
            "items": items,
        }

    async def ensure_account_binding(
        self, profile_id: str, rows: list[Any], *, expected_revision: int | None = None,
    ) -> str | None:
        """Register the first account reported by the active connection automatically.

        A changed native account never replaces a known plaintext binding.
        Legacy identities with no readable account are retained as history.
        Selection and account separation use identities, not an approval status.
        """
        async with self._fund_locks.setdefault(profile_id, asyncio.Lock()):
            return await self._ensure_account_binding(profile_id, rows, expected_revision=expected_revision)

    async def _ensure_account_binding(
        self, profile_id: str, rows: list[Any], *, expected_revision: int | None = None,
        observed_connection: bool = False,
    ) -> str | None:
        """Caller holds the profile lock; only unreadable legacy identity is replaced."""
        profile = await self._require_profile(profile_id)
        if expected_revision is not None and profile.revision != expected_revision:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_REVISION_CONFLICT", "Profile changed while reading its account identity.",
                status_code=412,
            )
        accounts = {str(getattr(row, "account", "") or "").strip() for row in rows}
        if len(accounts) != 1 or "" in accounts:
            return None
        actual = next(iter(accounts))
        if profile.current_broker_account_id:
            current = await self.repository.account_view(profile.current_broker_account_id)
            native = (current or {}).get("broker_account_ref")
            if (current and current.get("profile_id") == profile.id
                    and current.get("deleted_at") is None and isinstance(native, str)
                    and native and native == native.strip()):
                if not observed_connection or native == actual:
                    return profile.current_broker_account_id
            # An encrypted legacy identity cannot be assumed to be the
            # connected account. Register fresh identity, retain old history.
        currency = next((str(getattr(row, "currency", "") or "").strip()
                         for row in rows if getattr(row, "currency", None)), "USD")
        account_id = str(uuid4())
        bound = await self.repository.bind_broker_account(
            account_id=account_id, profile=profile,
            account_ref=actual,
            account_hash=account_ref_hash(profile.adapter_type, actual),
            masked=mask_broker_account_ref(actual), currency=currency,
            updated_by="runtime-account-discovery",
        )
        if not bound:
            current = await self._require_profile(profile_id)
            if observed_connection:
                account = (await self.repository.account_view(current.current_broker_account_id)
                           if current.current_broker_account_id else None)
                return current.current_broker_account_id if (account or {}).get("broker_account_ref") == actual else None
            return current.current_broker_account_id
        current = await self._require_profile(profile_id)
        self.profile_changed(profile_id)
        return current.current_broker_account_id

    async def observe_connected_account(
        self, profile_id: str, rows: list[Any], *, expected_revision: int,
    ) -> str | None:
        """Reconcile a fresh native connection snapshot, not a user-supplied ID.

        Environment labels remain optional. The user's Gateway connection is
        authoritative for the current account; no strategy is copied or stopped.
        Stable account rows retain their own funds, orders and risk history.
        """
        async with self._fund_locks.setdefault(profile_id, asyncio.Lock()):
            profile = await self._require_profile(profile_id)
            return await self._ensure_account_binding(
                profile_id, rows, expected_revision=expected_revision,
                observed_connection=profile.adapter_type == "ibkr_paper",
            )

    async def record_active_account_summary(
        self, profile_id: str, rows: list[Any]
    ) -> bool:
        """Persist active runtime account data without publishing a second account scope."""

        profile = await self._require_profile(profile_id)
        account = (await self.repository.account_view(profile.current_broker_account_id)
                   if profile.current_broker_account_id else None)
        if not account or not account.get("broker_account_ref"):
            await self.ensure_account_binding(profile_id, rows)
            profile = await self._require_profile(profile_id)
            if not profile.current_broker_account_id:
                return False
        snapshot = normalize_account_summary(profile.adapter_type, rows)
        account = await self.repository.account_view(profile.current_broker_account_id)
        observed_account_id = profile.current_broker_account_id
        if profile.adapter_type == "ibkr_paper" and (account or {}).get("broker_account_ref") != snapshot.broker_account_ref:
            accounts = await self.repository.list_profile_accounts(profile.id)
            observed = observe_registered_account(accounts, [snapshot.broker_account_ref])
            if observed["account_id"]:
                observed_account_id = observed["account_id"]
                account = next(item for item in accounts if str(item["id"]) == observed_account_id)
        if (account or {}).get("broker_account_ref") != snapshot.broker_account_ref:
            await self.repository.mark_fund_state_stale(profile.current_broker_account_id)
            raise BrokerAccountManagementError(
                "BROKER_ACCOUNT_IDENTITY_MISMATCH",
                "Active Broker account identity differs from the profile binding.",
            )
        return await self.repository.record_fund_snapshot(
            observed_account_id, snapshot
        )

    async def replace_deployment_account(
        self, profile_id: str, rows: list[Any], *, actor: str
    ) -> dict[str, Any]:
        profile = await self._require_profile(profile_id)
        if profile.management_mode is not ManagementMode.DEPLOYMENT_SINGLETON:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_MANAGEMENT_MODE_INVALID",
                "Only a deployment-managed singleton can use deployment rebind.",
            )
        snapshot = normalize_account_summary(profile.adapter_type, rows)
        account_id = str(uuid4())
        bound_account_id = await self.repository.replace_deployment_binding(
            account_id=account_id,
            profile=profile,
            account_ref=snapshot.broker_account_ref,
            account_hash=account_ref_hash(
                profile.adapter_type, snapshot.broker_account_ref
            ),
            masked=mask_broker_account_ref(snapshot.broker_account_ref),
            currency=snapshot.currency,
            updated_by=actor,
        )
        await self.repository.record_fund_snapshot(bound_account_id, snapshot)
        return await self.get_profile(profile_id, active_profile_id=profile_id)

    async def refresh_funds(self, profile_id):
        if self.adapter_factory is None:
            raise BrokerAccountManagementError('BROKER_FUNDS_UNAVAILABLE', 'Native funding source is not configured.', status_code=503)
        profile = await self._require_profile(profile_id)
        if not profile.enabled or profile.management_mode is not ManagementMode.API_MULTI_ACCOUNT or not profile.current_broker_account_id:
            raise BrokerAccountManagementError('BROKER_FUNDS_UNAVAILABLE', 'Fund refresh needs an enabled API profile with an account identity.')
        try:
            await self.collect_profile_funds(profile)
        except BrokerAccountManagementError:
            raise
        except Exception as exc:
            raise BrokerAccountManagementError('BROKER_FUNDS_REFRESH_FAILED',
                'Native funding read failed; retained evidence was not refreshed.', status_code=503) from exc
        return await self.get_profile(profile_id)

    async def collect_profile_funds(self, profile: BrokerProfile) -> None:
        async with self._fund_locks.setdefault(profile.profile_id, asyncio.Lock()):
            await self._collect_profile_funds(profile)

    async def _collect_profile_funds(self, profile: BrokerProfile) -> None:
        if (
            not profile.enabled
            or profile.management_mode is not ManagementMode.API_MULTI_ACCOUNT
            or not profile.current_broker_account_id
        ):
            return
        stored_secrets = await self.repository.get_profile_secrets(profile.id)
        secrets = stored_secrets or {}
        try:
            if self.adapter_factory is None:
                return
            snapshot = await self.adapter_factory.probe(
                profile.adapter_type, profile.profile_id, profile.config, secrets
            )
            current = await self._require_profile(profile.profile_id)
            if (not current.enabled or current.revision != profile.revision or
                    current.config_fingerprint != profile.config_fingerprint or
                    current.current_broker_account_id != profile.current_broker_account_id):
                raise BrokerAccountManagementError('BROKER_PROFILE_REVISION_CONFLICT',
                    'Profile changed during funding collection; refresh its current configuration.', status_code=412)
            account = await self.repository.account_view(profile.current_broker_account_id)
            if not account or not account.get("broker_account_ref"):
                from algo_trader_broker_sdk import AccountSummaryItem
                await self._ensure_account_binding(profile.profile_id, [AccountSummaryItem(
                    account=snapshot.broker_account_ref, tag="NetLiquidation",
                    value=str(snapshot.equity), currency=snapshot.currency,
                )])
                profile = await self._require_profile(profile.profile_id)
                account = await self.repository.account_view(profile.current_broker_account_id)
            if (account or {}).get("broker_account_ref") != snapshot.broker_account_ref:
                raise BrokerAccountManagementError(
                    "BROKER_ACCOUNT_IDENTITY_MISMATCH",
                    "Inactive profile returned a different Broker account identity.",
                )
            await self.repository.record_fund_snapshot(
                profile.current_broker_account_id, snapshot
            )
        except Exception:
            current = await self.repository.get_profile(profile.profile_id)
            if current is not None and current.revision == profile.revision and current.current_broker_account_id == profile.current_broker_account_id:
                await self.repository.mark_fund_state_stale(profile.current_broker_account_id)
            raise

    async def _require_profile(self, profile_id: str) -> BrokerProfile:
        profile = await self.repository.get_profile(profile_id)
        if profile is None:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_NOT_FOUND", "Broker profile was not found.", status_code=404
            )
        return profile

    @staticmethod
    def _schema_secret_fields(schema: Mapping[str, Any]) -> set[str]:
        explicit = schema.get("secret_fields") or schema.get("x-secret-fields") or []
        fields = {str(value) for value in explicit if str(value)}
        for key, value in (schema.get("properties") or {}).items():
            if isinstance(value, Mapping) and value.get("writeOnly") is True:
                fields.add(str(key))
        return fields

    @classmethod
    def _configuration_complete(
        cls,
        schema: Mapping[str, Any],
        config: Mapping[str, Any],
        *,
        secrets_configured: bool,
        deployment_managed: bool,
    ) -> bool:
        if deployment_managed:
            return True
        secret_fields = cls._schema_secret_fields(schema)
        required = {str(key) for key in schema.get("required", [])}
        required_config = required.difference(secret_fields)
        if any(
            key not in config
            or config[key] is None
            or (isinstance(config[key], str) and not config[key].strip())
            for key in required_config
        ):
            return False
        return not required.intersection(secret_fields) or secrets_configured

    @classmethod
    def _is_configured(
        cls,
        profile: BrokerProfile,
        schema: Mapping[str, Any],
        secrets_configured: bool,
    ) -> bool:
        return cls._configuration_complete(
            schema,
            profile.config,
            secrets_configured=secrets_configured,
            deployment_managed=(
                profile.management_mode is ManagementMode.DEPLOYMENT_SINGLETON
            ),
        )

    def _validate_config(self, schema: Mapping[str, Any], value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_CONFIG_INVALID", "config must be an object.", status_code=422
            )
        secret_fields = self._schema_secret_fields(schema)
        properties = {str(key) for key in (schema.get("properties") or {})}
        normalized = {str(key): item for key, item in value.items()}
        forbidden = [key for key in normalized if PROHIBITED_CONFIG_KEYS.search(key)]
        unknown = [key for key in normalized if properties and key not in properties]
        embedded_secrets = [key for key in normalized if key in secret_fields]
        if forbidden or unknown or embedded_secrets:
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_CONFIG_INVALID",
                "Configuration contains unsupported or secret fields.",
                status_code=422,
            )
        required = {
            str(key) for key in schema.get("required", []) if str(key) not in secret_fields
        }
        if missing := sorted(required.difference(normalized)):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_CONFIG_INVALID",
                f"Missing required configuration fields: {', '.join(missing)}",
                status_code=422,
            )
        if empty := sorted(
            key
            for key in required
            if normalized.get(key) is None
            or (isinstance(normalized.get(key), str) and not normalized[key].strip())
        ):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_CONFIG_INVALID",
                f"Required configuration fields cannot be empty: {', '.join(empty)}",
                status_code=422,
            )
        definitions = schema.get("properties") or {}
        coerced: dict[str, Any] = {}
        for key, item in normalized.items():
            definition = definitions.get(key) if isinstance(definitions, Mapping) else None
            expected = definition.get("type") if isinstance(definition, Mapping) else None
            try:
                if expected == "boolean" and isinstance(item, str):
                    lowered = item.strip().lower()
                    if lowered not in {"true", "false", "1", "0"}:
                        raise ValueError
                    item = lowered in {"true", "1"}
                elif expected == "integer" and not isinstance(item, bool):
                    item = int(item)
                elif expected == "number" and not isinstance(item, bool):
                    item = float(item)
                elif expected == "string":
                    item = str(item).strip()
                if isinstance(definition, Mapping) and definition.get("enum"):
                    if item not in definition["enum"]:
                        raise ValueError
            except (TypeError, ValueError) as exc:
                raise BrokerAccountManagementError(
                    "BROKER_PROFILE_CONFIG_INVALID",
                    f"Configuration field {key} has an invalid value.",
                    status_code=422,
                ) from exc
            coerced[key] = item
        return coerced

    def _validate_secrets(self, schema: Mapping[str, Any], value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_SECRET_INVALID", "secrets must be an object.", status_code=422
            )
        allowed = self._schema_secret_fields(schema)
        normalized = {str(key): item for key, item in value.items()}
        if any(key not in allowed for key in normalized):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_SECRET_INVALID", "Unknown credential field.", status_code=422
            )
        required = {str(key) for key in schema.get("required", []) if str(key) in allowed}
        if missing := sorted(
            key
            for key in required
            if key not in normalized or not str(normalized[key] or "").strip()
        ):
            raise BrokerAccountManagementError(
                "BROKER_PROFILE_SECRET_INVALID",
                f"Missing required credential fields: {', '.join(missing)}",
                status_code=422,
            )
        return normalized

    def _public_config(
        self, schema: Mapping[str, Any], config: Mapping[str, Any]
    ) -> dict[str, Any]:
        secret_fields = self._schema_secret_fields(schema)
        return {
            str(key): value
            for key, value in config.items()
            if str(key) not in secret_fields and str(key) != "confirmed_account"
        }

    @staticmethod
    def _public_account(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "identity_status": account_identity_status(row),
            "masked": row.get("broker_account_masked"),
            "display_name": row.get("display_name"),
            "currency": row.get("base_currency"),
            "status": ("active" if row.get("status") in {None, "verified", "unverified", "pending"}
                       else row.get("status")),
            "last_snapshot_at": row.get("last_snapshot_at"),
            "environment": row.get("environment") or "UNKNOWN",
            "environment_source": row.get("environment_source") or "UNKNOWN",
        }

    @classmethod
    def _public_fund_state(cls, row: Mapping[str, Any]) -> dict[str, Any]:
        return cls._json_safe(row)

    @staticmethod
    def _json_safe(row: Mapping[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in row.items():
            if isinstance(value, datetime):
                result[str(key)] = value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
            elif hasattr(value, "as_tuple"):
                result[str(key)] = str(value)
            else:
                result[str(key)] = value
        return result



