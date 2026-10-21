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
import sys
from datetime import datetime, timezone
from typing import Mapping
from uuid import uuid4

from dotenv import load_dotenv

load_dotenv(os.environ.get("BACKEND_BASE_ENV", "/app/.env"), override=True)
load_dotenv(
    os.environ.get(
        "BROKER_RUNNER_ENV",
        "/app/config/broker_runner_service.env",
    ),
    override=True,
)

from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory

from src.broker_runner.account_models import BrokerProfile, ManagementMode, ProfileLifecycle
from src.broker_runner.account_repository import BrokerAccountRepository
from src.broker_runner.account_security import account_ref_hash, config_fingerprint, mask_broker_account_ref
from src.broker_runner.catalog_manifest import reviewed_adapter_types
from src.broker_runner.database_registry import DatabaseProfileAdapterFactory
from src.broker_runner.profile_settings import parse_enabled_profiles, profile_settings
from src.broker_runner.profile_registry import AdapterProfileRegistry


SECRET_KEYS = {
    "ibkr_paper": {"ib_flex_token"},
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


async def _ensure_profile_binding(
    *,
    repository: BrokerAccountRepository,
    factory: DatabaseProfileAdapterFactory,
    profile: BrokerProfile,
) -> None:
    """Bind a successfully probed legacy profile as an explicit migration write."""

    if profile.current_broker_account_id:
        account = await repository.account_view(profile.current_broker_account_id)
        if account and account.get("broker_account_ref"):
            return
    secrets = await repository.get_profile_secrets(profile.id) or {}
    snapshot = await factory.probe(
        profile.adapter_type, profile.profile_id, profile.config, secrets
    )
    account_id = str(uuid4())
    bound = await repository.bind_broker_account(
        account_id=account_id,
        profile=profile,
        account_ref=snapshot.broker_account_ref,
        account_hash=account_ref_hash(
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
    current = await repository.get_profile(profile.profile_id)
    account_id = current.current_broker_account_id if current else None
    account = await repository.account_view(account_id) if account_id else None
    if not account or account.get("broker_account_ref") != snapshot.broker_account_ref:
        raise RuntimeError("Profile account changed during bootstrap funding read")
    await repository.record_fund_snapshot(account_id, snapshot)


async def _try_ensure_profile_binding(
    *,
    repository: BrokerAccountRepository,
    factory: DatabaseProfileAdapterFactory,
    profile: BrokerProfile,
) -> bool:
    """Best-effort legacy binding; unavailable providers must not block import."""

    try:
        await _ensure_profile_binding(
            repository=repository,
            factory=factory,
            profile=profile,
        )
    except Exception as exc:  # noqa: BLE001 - emit only secret-free diagnostics
        print(
            f"Imported {profile.profile_id} without an account binding: "
            f"{getattr(exc, 'code', type(exc).__name__)}",
            file=sys.stderr,
        )
        return False
    return True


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
        await repository.ensure_account_storage()
        await repository.mark_uninstalled_adapter_types_unavailable(enabled)
        for adapter_id in enabled:
            await repository.seed_adapter_type(manifests[adapter_id])
        if args.catalog_only:
            print(f"Seeded installed Adapter Catalog: {','.join(enabled)}")
            return

        factory = DatabaseProfileAdapterFactory(
            projectx_state_root=os.environ.get(
                "BROKER_RUNNER_PROFILE_STATE_ROOT", "data/broker-profile-state"
            ),
            deployment_settings={
                "ibkr_paper": profile_settings("ibkr_paper", os.environ)
            },
            provider_env=os.environ,
        )
        imported: list[str] = []
        for adapter_id in enabled:
            existing = await repository.get_profile(adapter_id)
            if existing is not None:
                if adapter_id == "ibkr_paper" and existing.environment != str(profile_settings(adapter_id, os.environ)["ib_environment"]).upper():
                    raise ValueError("Existing IB profile environment differs from deployment; do not relabel its retained account or trades")
                stored_secrets = await repository.get_profile_secrets(existing.id)
                if stored_secrets is None and not (
                    adapter_id == "ibkr_paper" and "ib_flex_query_id" in existing.config
                ):
                    settings = profile_settings(adapter_id, os.environ)
                    missing_secrets = {
                        key: value
                        for key, value in settings.items()
                        if key in SECRET_KEYS.get(adapter_id, set())
                    }
                    if missing_secrets:
                        await repository.put_profile_secrets(
                            existing.id,
                            missing_secrets,
                            updated_by="installer-legacy-import",
                        )
                account = (await repository.account_view(existing.current_broker_account_id)
                           if existing.current_broker_account_id else None)
                if not account or not account.get("broker_account_ref"):
                    await _try_ensure_profile_binding(
                        repository=repository,
                        factory=factory,
                        profile=existing,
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
            if adapter_id == "ibkr_paper":
                config = {key: value for key, value in config.items()
                          if key in {"ib_flex_query_id", "ib_flex_accounts"}}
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
                    str(settings["ib_environment"]).upper() if adapter_id == "ibkr_paper" else
                    "SIMULATED" if adapter_id == "sim" else "PROP_FIRM"
                    if adapter_id == "projectx_topstep" else "PAPER"
                ),
                management_mode=catalog.management_mode,
                enabled=True,
                lifecycle_status=ProfileLifecycle.READY,
                configuration_status="valid",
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
                await repository.put_profile_secrets(
                    profile.id,
                    secrets,
                    updated_by="installer-legacy-import",
                )
            if catalog.management_mode is ManagementMode.API_MULTI_ACCOUNT:
                await _try_ensure_profile_binding(
                    repository=repository,
                    factory=factory,
                    profile=profile,
                )
            else:
                await _try_ensure_profile_binding(
                    repository=repository,
                    factory=factory,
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
        print(f"Database-backed Broker Profiles imported: {','.join(imported)}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
