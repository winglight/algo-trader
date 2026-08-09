"""Public Broker SDK 1.0 surface."""

from .adapter import BrokerAdapter, BrokerAdapterV2Extension
from .capabilities import BrokerAdapterManifest, BrokerCapabilities, BrokerConnectionState
from .dto import (
    AccountSummaryItem, BrokerStreamEnvelope, DOMLevel, DOMSnapshot,
    FutureOrderRequest, HistoricalBar, HistoricalTickBidAsk, HistoricalTickLast,
    OptionOrderRequest, OrderResult, PositionItem, RealTimePrice,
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
    trade_update_from_payload, trade_update_to_payload,
)
from .contract_testing import assert_manifest_compatible

__version__ = "1.0.0"

__all__ = [name for name in globals() if not name.startswith("_")]
