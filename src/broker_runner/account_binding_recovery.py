"""Recover persisted reporting identity from a connected adapter's initial snapshot."""

from __future__ import annotations

import asyncio
import logging

from .account_errors import BrokerAccountManagementError

LOGGER = logging.getLogger(__name__)


async def recover_account_binding(
    service, *, startup, active_adapter, active_profile, binding_available,
    recovered, initial_delay=1.0, max_delay=30.0, read_timeout=15.0,
    sleep=asyncio.sleep,
):
    """Read once after startup, retrying missing identity without restarting the broker.

    Initial account data may arrive before native update listeners are attached.
    Reporting GETs continue to read persistence only, including during recovery.
    """
    try:
        await asyncio.shield(startup)
    except asyncio.CancelledError:
        raise
    except Exception:
        # The startup task owns its diagnostic; unsupported adapters cannot be
        # repaired by reading account data.
        return
    delay = initial_delay
    # Even a valid persisted binding may belong to the previous Gateway login.
    # Read the newly connected native identity once; persistence is not proof of
    # the current connection after the user's external switching script runs.
    while True:
        try:
            adapter = active_adapter()
            profile_id = active_profile()
            profile = await service.repository.get_profile(profile_id)
            if (profile is None or profile.adapter_type != adapter.adapter_id
                    or getattr(profile, "deleted_at", None) is not None):
                raise BrokerAccountManagementError(
                    "BROKER_PROFILE_REVISION_CONFLICT", "Active profile changed during account recovery.",
                    status_code=412,
                )
            expected_revision = profile.revision
            rows = list(await asyncio.wait_for(adapter.get_account_summary(None), timeout=read_timeout))
            if active_adapter() is not adapter or active_profile() != profile_id:
                raise BrokerAccountManagementError(
                    "BROKER_PROFILE_REVISION_CONFLICT", "Active adapter changed during account recovery.",
                    status_code=412,
                )
            observe = getattr(service, "observe_connected_account", service.ensure_account_binding)
            account_id = await observe(
                profile_id, rows, expected_revision=expected_revision,
            )
            if account_id:
                await recovered(rows)
            if account_id and binding_available():
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Initial broker account identity unavailable; retrying in the background",
                extra={"event": "broker.account.recovery_pending",
                       "broker.error_type": type(exc).__name__},
            )
        await sleep(delay)
        delay = min(delay * 2, max_delay)

