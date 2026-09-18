#!/usr/bin/env python3
"""Seed installed Adapter Types and import legacy single-profile environment config.

This command is installer-owned.  It reads credentials only from the process
environment, never from argv, and never prints them.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
from datetime import datetime, timezone
from typing import Mapping
from uuid import uuid4

from dotenv import load_dotenv

load_dotenv(os.environ.get("BACKEND_BASE_ENV", "/app/.env"), override=False)

from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory

from src.broker_runner.account_models import BrokerProfile, ManagementMode, ProfileLifecycle
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_security import BrokerCredentialCipher, config_fingerprint, mask_broker_account_ref
from src.broker_runner.account_service import BrokerAccountProfileService
from src.broker_runner.catalog_manifest import reviewed_adapter_types
from src.broker_runner.database_registry import DatabaseProfileAdapterFactory
from src.broker_runner.profile_settings import parse_enabled_profiles, profile_settings
from src.broker_runner.profile_registry import AdapterProfileRegistry


SECRET_KEYS = {
    "alpaca_paper": {"alpaca_api_key_id", "alpaca_secret_key"},
    "ccxt_crypto": {"api_key", "secret", "passphrase"},
    "projectx_topstep": {"username", "api_key", "account"},
}
PROJECTX_DERIVED_PATHS = {
    "state_path",
    "dry_run_state_path",
    "provider_risk_state_path",
    "provider_pending_state_path",
    "confirmed_account",
}


def _module_installed(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError):
        return False


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--enabled-adapters", default=os.environ.get("BROKER_RUNNER_ENABLED_ADAPTERS"))
    parser.add_argument("--app-version", default=os.environ.get("BROKER_RUNNER_APP_VERSION", "0.1.0"))
    parser.add_argument("--catalog-only", action="store_true")
    return parser.parse_args()


def _missing_adapter_plugins(
    enabled: tuple[str, ...],
    *,
    env: Mapping[str, str] = os.environ,
    discovered: dict[str, str] | None = None,
) -> list[str]:
    """Resolve the effective provider before checking its import target."""

    registry = AdapterProfileRegistry(enabled, env, discovered=discovered)
    return [
        adapter_id
        for adapter_id in enabled
        if not registry.state(adapter_id).installed
        or not _module_installed(
            registry.state(adapter_id).definition.entrypoint.partition(":")[0]
        )
    ]


async def _ensure_deployment_binding(
    *,
    repository: BrokerAccountRepository,
    factory: DatabaseProfileAdapterFactory,
    cipher: BrokerCredentialCipher,
    profile: BrokerProfile,
) -> None:
    """Finish an interrupted deployment-managed bootstrap without duplicating accounts."""

    if profile.current_broker_account_id:
        return
    snapshot = await factory.probe(profile.adapter_type, profile.profile_id, profile.config, {})
    account_id = str(uuid4())
    bound = await repository.bind_broker_account(
        account_id=account_id,
        profile=profile,
        encrypted_ref=cipher.encrypt_account_ref(
            profile.profile_id, snapshot.broker_account_ref
        ),
        account_hash=cipher.account_ref_hash(
            profile.adapter_type, snapshot.broker_account_ref
        ),
        masked=mask_broker_account_ref(snapshot.broker_account_ref),
        currency=snapshot.currency,
        updated_by="installer-legacy-import",
    )
    if not bound:
        current = await repository.get_profile(profile.profile_id)
        if current is None or not current.current_broker_account_id:
            raise RuntimeError(
                f"Profile changed while deployment binding was created: {profile.profile_id}"
            )
        return
    await repository.record_fund_snapshot(account_id, snapshot)


async def _main() -> None:
    args = _arguments()
    enabled = parse_enabled_profiles(args.enabled_adapters)
    manifests = reviewed_adapter_types(args.app_version)
    unknown = sorted(set(enabled).difference(manifests))
    if unknown:
        raise SystemExit(f"Unknown reviewed Adapter Types: {unknown}")
    missing_plugins = _missing_adapter_plugins(enabled)
    if missing_plugins:
        raise SystemExit(
            f"Selected Adapter plugins are not installed in this release: {missing_plugins}"
        )
    engine = create_async_engine(DatabaseSettings.from_env(env=os.environ))
    repository = BrokerAccountRepository(create_session_factory(engine))
    try:
        await repository.mark_uninstalled_adapter_types_unavailable(enabled)
        for adapter_id in enabled:
            await repository.seed_adapter_type(manifests[adapter_id])
        if args.catalog_only:
            print(f"Seeded installed Adapter Catalog: {','.join(enabled)}")
            return

        cipher = BrokerCredentialCipher.from_base64(
            os.environ["BROKER_RUNNER_CREDENTIAL_KEY"],
            kek_version=os.environ.get("BROKER_RUNNER_CREDENTIAL_KEY_VERSION", "v1"),
            hmac_key_base64=os.environ.get("BROKER_RUNNER_ACCOUNT_HMAC_KEY"),
        )
        factory = DatabaseProfileAdapterFactory(
            projectx_state_root=os.environ.get(
                "BROKER_RUNNER_PROFILE_STATE_ROOT", "data/broker-profile-state"
            ),
            deployment_settings={
                "ibkr_paper": profile_settings("ibkr_paper", os.environ)
            },
            provider_env=os.environ,
        )
        service = BrokerAccountProfileService(
            repository, cipher, adapter_factory=factory, allow_controlled=True
        )
        imported: list[str] = []
        for adapter_id in enabled:
            existing = await repository.get_profile(adapter_id)
            if existing is not None:
                if existing.management_mode is ManagementMode.DEPLOYMENT_SINGLETON:
                    await _ensure_deployment_binding(
                        repository=repository,
                        factory=factory,
                        cipher=cipher,
                        profile=existing,
                    )
                elif (
                    not existing.current_broker_account_id
                    or existing.lifecycle_status != ProfileLifecycle.READY
                    or existing.configuration_status != "valid"
                ):
                    await service.validate_profile(
                        existing.profile_id,
                        actor="installer-legacy-import",
                    )
                imported.append(adapter_id)
                continue
            settings = profile_settings(adapter_id, os.environ)
            secrets = {
                key: value for key, value in settings.items() if key in SECRET_KEYS.get(adapter_id, set())
            }
            config = {
                key: value
                for key, value in settings.items()
                if key not in SECRET_KEYS.get(adapter_id, set())
                and key not in PROJECTX_DERIVED_PATHS
            }
            if adapter_id == "projectx_topstep" and config.get("execution_mode") == "provider_api":
                config.update(
                    execution_mode="read_only",
                    market_data_mode="provider_read_only",
                    provider_api_activation_enabled=False,
                )
                for key in (
                    "local_personal_device_attested",
                    "local_device_id",
                    "template_hash",
                    "provider_equity_floor",
                ):
                    config.pop(key, None)
            catalog = manifests[adapter_id]
            now = datetime.now(timezone.utc)
            profile = BrokerProfile(
                id=str(uuid4()),
                profile_id=adapter_id,
                adapter_type=adapter_id,
                display_name=catalog.display_name,
                environment=(
                    "SIMULATED" if adapter_id == "sim" else "PROP_FIRM"
                    if adapter_id == "projectx_topstep" else "PAPER"
                ),
                management_mode=catalog.management_mode,
                enabled=True,
                lifecycle_status=ProfileLifecycle.DRAFT,
                configuration_status="unverified",
                diagnostic_codes=(),
                config_schema_version=catalog.config_schema_version,
                config={} if adapter_id == "ibkr_paper" else config,
                config_fingerprint=config_fingerprint({} if adapter_id == "ibkr_paper" else config),
                current_broker_account_id=None,
                revision=1,
                created_by="installer-legacy-import",
                updated_by="installer-legacy-import",
                created_at=now,
                updated_at=now,
            )
            await repository.insert_profile(profile)
            if secrets:
                await repository.put_encrypted_secrets(
                    profile.id,
                    cipher.encrypt(profile.profile_id, secrets),
                    updated_by="installer-legacy-import",
                )
            if catalog.management_mode is ManagementMode.API_MULTI_ACCOUNT:
                await service.validate_profile(profile.profile_id, actor="installer-legacy-import")
            else:
                await _ensure_deployment_binding(
                    repository=repository,
                    factory=factory,
                    cipher=cipher,
                    profile=profile,
                )
            imported.append(adapter_id)
        await repository.execute(
            """
            INSERT INTO config (config_key, config_value, description)
            VALUES ('broker_profile_database_migration_v1', ?, 'Database-backed Broker Profile migration marker')
            ON DUPLICATE KEY UPDATE config_value = VALUES(config_value), updated_at = CURRENT_TIMESTAMP
            """,
            (datetime.now(timezone.utc).isoformat(),),
        )
        print(f"Database-backed Broker Profiles ready: {','.join(imported)}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
