"""Rate-bounded read-only funding collector for inactive API profiles."""

from __future__ import annotations

import asyncio
import logging

from .account_service import BrokerAccountProfileService


LOGGER = logging.getLogger(__name__)


class InactiveProfileFundCollector:
    def __init__(
        self,
        service: BrokerAccountProfileService,
        *,
        active_profile_id: str,
        interval_seconds: float = 60.0,
    ) -> None:
        self._service = service
        self._active_profile_id = active_profile_id
        self._interval = max(5.0, float(interval_seconds))
        self._stop = asyncio.Event()

    async def run(self) -> None:
        while not self._stop.is_set():
            profiles = await self._service.repository.list_profiles()
            for profile in profiles:
                if self._stop.is_set():
                    return
                if profile.profile_id == self._active_profile_id:
                    continue
                try:
                    await self._service.poll_inactive_profile(profile)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one profile must not stop others
                    LOGGER.warning(
                        "Inactive broker account funding poll failed",
                        extra={
                            "event": "broker.account.poll_failed",
                            "broker.profile_id": profile.profile_id,
                            "broker.error_code": getattr(exc, "code", "broker_account_poll_failed"),
                        },
                    )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
