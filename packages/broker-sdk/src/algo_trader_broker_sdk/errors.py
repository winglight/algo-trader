"""Broker SDK exception hierarchy."""

from __future__ import annotations

from typing import Any, Mapping


class BrokerError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "broker_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})

    def to_payload(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "details": self.details}


class BrokerCapabilityError(BrokerError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "unsupported_broker_capability",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class BrokerConnectionError(BrokerError):
    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="broker_connection_error", details=details)


class BrokerOrderError(BrokerError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "broker_order_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class BrokerContractError(BrokerError):
    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="broker_contract_error", details=details)


def is_transport_failure(exc: BaseException) -> bool:
    """Only typed transport failures permit timed stream reconnection.

    Native adapters may project a native reset into RECONNECT_STREAM. All
    other broker errors await a real source change; consumers never interpret
    provider messages or native error numbers.
    """
    return isinstance(exc, (BrokerConnectionError, OSError, TimeoutError)) or (
        isinstance(exc, BrokerError) and exc.details.get('recovery') == 'RECONNECT_STREAM')

