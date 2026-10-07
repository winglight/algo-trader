"""Legacy entrypoint for the installed IBKR Paper package implementation."""

from dataclasses import replace
from typing import Any, Mapping

from algo_trader_broker_adapter_ibkr_paper.adapter import (
    IBKRPaperAdapter as PackageIBKRPaperAdapter,
    _ib_datetime_payload,
    _map_ib_order_result,
)


class IBKRPaperAdapter(PackageIBKRPaperAdapter):
    def manifest(self):
        return replace(super().manifest(), entrypoint="src.broker_adapters.ibkr_paper:create_adapter")


def create_adapter(settings: Mapping[str, Any]) -> IBKRPaperAdapter:
    return IBKRPaperAdapter(settings)
