"""Public Broker SDK 1.x surface."""

# ruff: noqa: F401 - this module intentionally defines the package re-export surface.

from .adapter import BrokerAdapter, BrokerAdapterV2Extension, BrokerOptionsExtension, BrokerSessionCalendarExtension
from .options import OptionExecutionRequest, OptionScope, OptionContextRequest, OptionConnectionContext, option_from_payload
from .options_capabilities import OptionCapabilities, require_options_extension
from .capabilities import BrokerAdapterManifest, BrokerCapabilities, BrokerConnectionState
from .dto import (
    AccountSummaryItem, BrokerFundamentalReport, BrokerHistoricalNewsItem,
    BrokerHistoricalNewsRequest, BrokerNewsProvider, BrokerStreamEnvelope,
    DOMLevel, DOMSnapshot,
    FutureOrderRequest, HistoricalBar, HistoricalTickBidAsk, HistoricalTickLast,
    OptionOrderRequest, OrderResult, PositionItem, RealTimePrice,
    ScreenerDiscoveryRequest, ScreenerPhysicalTask, ScreenerSnapshot, ScreenerSymbolRow,
    StockOrderRequest, TickByTickBidAsk, TickByTickLast, TickByTickMidPoint,
    TradeUpdate,
)
from .errors import (
    BrokerCapabilityError, BrokerConnectionError, BrokerContractError,
    BrokerError, BrokerOrderError,
)
from .metadata import (
    JSONValue, MAX_ADAPTER_METADATA_BYTES, empty_adapter_metadata,
    validate_adapter_metadata, validate_adapter_parameters,
)
from .serialization import (
    dataclass_from_payload, dataclass_to_payload, parse_datetime,
    screener_snapshot_from_payload,
    trade_update_from_payload, trade_update_to_payload,
)
from .contract_testing import assert_manifest_compatible
from .submission_gate import BrokerGuardedStockExtension, SubmissionGate

__version__ = "1.1.0rc1"

__all__ = [name for name in globals() if not name.startswith("_")]
