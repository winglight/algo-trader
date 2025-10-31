"""Interactive Brokers scanner client built on top of :mod:`ib_async`."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence
from xml.etree import ElementTree

from .models import ScannerSelection, ScannerSubscriptionSpec

__all__ = ["IBScannerClient", "IBScannerError", "ScannerMetadataUnavailable"]

try:  # pragma: no cover - prefer real library when available
    from ib_async import IB, ScannerSubscription, TagValue  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - fallback for test environments
    IB = None  # type: ignore

    class ScannerSubscription:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    @dataclass
    class TagValue:  # type: ignore[no-redef]
        tag: str
        value: str


DEFAULT_STREAM_DURATION = 60.0
DEFAULT_STREAM_INTERVAL = 15.0

_SCANNER_METADATA_CACHE: dict[str, Any] | None = None
_SCANNER_METADATA_LOCK = asyncio.Lock()


class IBScannerError(RuntimeError):
    """Raised when scanner requests fail even after retries."""


class ScannerMetadataUnavailable(RuntimeError):
    """Raised when scanner metadata could not be retrieved from IB."""


class IBScannerClient:
    """Thin asynchronous wrapper around :class:`ib_async.IB` scanner APIs."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 4002,
        client_id: int = 83,
        connect_timeout: float = 15.0,
        read_only: bool = True,
        logger: logging.Logger | None = None,
        max_retries: int = 3,
        retry_delay: float = 1.5,
        min_interval: float = 1.0,
        ib_factory: Callable[[], Any] | None = None,
        monitor: Any | None = None,
        metadata_cache_path: str | Path | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._client_id = client_id
        self._connect_timeout = connect_timeout
        self._read_only = read_only
        self._logger = logger or logging.getLogger(__name__)
        self._max_retries = max(1, max_retries)
        self._retry_delay = max(0.1, retry_delay)
        self._min_interval = max(0.0, min_interval)
        self._ib_factory = ib_factory or self._default_factory
        self._ib: Any | None = None
        self._ib_lock = asyncio.Lock()
        self._throttle_lock = asyncio.Lock()
        self._last_request: float = 0.0
        self._monitor = monitor
        self._metadata_cache_path = (
            Path(metadata_cache_path).expanduser() if metadata_cache_path else None
        )

    # ------------------------------------------------------------------
    async def fetch_once(self, spec: ScannerSubscriptionSpec) -> list[ScannerSelection]:
        """Fetch a single batch of scanner results using ``spec``."""

        await self._throttle()
        ib = await self._ensure_connected()
        subscription = self._build_subscription(spec)

        async def _execute() -> list[ScannerSelection]:
            await self._ensure_parameters(ib)
            rows = await self._request_scanner_data(ib, subscription, spec)
            return self._convert_rows(rows)

        start = time.perf_counter()
        try:
            selections = await self._call_with_retries(_execute)
        except Exception as exc:  # pragma: no cover - defensive
            duration = time.perf_counter() - start
            monitor = self._monitor
            if monitor is not None:
                try:
                    monitor.record_ib_call(
                        "scanner.fetch_once", duration=duration, success=False, error=str(exc)
                    )
                except Exception:  # pragma: no cover - defensive metrics path
                    self._logger.debug("Failed to record IB call metrics", exc_info=True)
            raise IBScannerError(f"failed to fetch scanner data: {exc}") from exc
        duration = time.perf_counter() - start
        monitor = self._monitor
        if monitor is not None:
            try:
                monitor.record_ib_call(
                    "scanner.fetch_once", duration=duration, success=True
                )
            except Exception:  # pragma: no cover - defensive metrics path
                self._logger.debug("Failed to record IB call metrics", exc_info=True)
        return selections

    # ------------------------------------------------------------------
    async def stream(
        self,
        spec: ScannerSubscriptionSpec,
        handler: Callable[[list[ScannerSelection]], Awaitable[Any] | Any],
        *,
        duration: float = DEFAULT_STREAM_DURATION,
        interval: float = DEFAULT_STREAM_INTERVAL,
    ) -> None:
        """Stream scanner data for ``duration`` seconds, invoking ``handler`` on each batch."""

        end = time.monotonic() + max(1.0, duration)
        interval = max(0.5, interval)
        while time.monotonic() < end:
            selections = await self.fetch_once(spec)
            result = handler(selections)
            if inspect.isawaitable(result):
                await result
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))

    # ------------------------------------------------------------------
    async def close(self) -> None:
        """Disconnect the underlying IB client if it is connected."""

        async with self._ib_lock:
            ib = self._ib
            self._ib = None
        if ib is None:
            return
        disconnect = getattr(ib, "disconnect", None)
        if callable(disconnect):
            try:
                await asyncio.get_running_loop().run_in_executor(None, disconnect)
            except RuntimeError:  # pragma: no cover - defensive fallback
                disconnect()

    # ------------------------------------------------------------------
    async def fetch_scanner_metadata(self) -> dict[str, list[str]]:
        """Fetch and cache IB scanner enumerations."""

        cached = self.get_cached_scanner_metadata()
        if cached is not None:
            return copy.deepcopy(cached)

        async with _SCANNER_METADATA_LOCK:
            cached = self.get_cached_scanner_metadata()
            if cached is not None:
                return copy.deepcopy(cached)

            try:
                ib = await self._ensure_connected()
                xml_payload = await self._request_scanner_parameters(ib)
            except asyncio.TimeoutError as exc:
                raise ScannerMetadataUnavailable(
                    "Timed out while fetching scanner metadata"
                ) from exc
            except TimeoutError as exc:
                raise ScannerMetadataUnavailable(
                    "Timed out while fetching scanner metadata"
                ) from exc

            try:
                metadata = self._parse_scanner_parameters(xml_payload)
            except ScannerMetadataUnavailable:
                self._logger.warning(
                    "Scanner metadata payload returned no results; skipping cache update"
                )
                raise
            if any(metadata.values()):
                global _SCANNER_METADATA_CACHE
                _SCANNER_METADATA_CACHE = copy.deepcopy(metadata)
                self._persist_metadata_snapshot(metadata)
            return copy.deepcopy(metadata)

    # ------------------------------------------------------------------
    def get_cached_scanner_metadata(self) -> dict[str, Any] | None:
        """Return cached metadata from memory or disk, if available."""

        global _SCANNER_METADATA_CACHE

        cached = _SCANNER_METADATA_CACHE
        if cached is not None:
            return copy.deepcopy(cached)

        snapshot = self._load_metadata_snapshot()
        if snapshot is None:
            return None

        _SCANNER_METADATA_CACHE = copy.deepcopy(snapshot)
        return copy.deepcopy(snapshot)

    # ------------------------------------------------------------------
    async def _call_with_retries(self, func: Callable[[], Awaitable[list[ScannerSelection]]]) -> list[ScannerSelection]:
        delay = self._retry_delay
        last_exc: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                return await func()
            except Exception as exc:  # pragma: no cover - defensive
                last_exc = exc
                self._logger.warning("Scanner request failed (attempt %s/%s): %s", attempt + 1, self._max_retries, exc)
                if attempt + 1 >= self._max_retries:
                    break
                await self._reconnect()
                await asyncio.sleep(delay)
                delay *= 2
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    async def _ensure_connected(self) -> Any:
        async with self._ib_lock:
            ib = self._ib
            if ib is None:
                ib = self._ib_factory()
                self._ib = ib
            if not self._is_connected(ib):
                await self._connect(ib)
        return ib

    async def _reconnect(self) -> None:
        async with self._ib_lock:
            ib = self._ib
            if ib is None:
                return
            disconnect = getattr(ib, "disconnect", None)
            if callable(disconnect):
                try:
                    await asyncio.get_running_loop().run_in_executor(None, disconnect)
                except RuntimeError:  # pragma: no cover - fallback when no loop
                    disconnect()
            await self._connect(ib)

    async def _connect(self, ib: Any) -> None:
        if IB is None:
            raise ModuleNotFoundError(
                "ib_async package is required to use IBScannerClient"
            )
        connect_async = getattr(ib, "connectAsync", None)
        if connect_async is not None and inspect.iscoroutinefunction(connect_async):
            await connect_async(
                self._host,
                self._port,
                clientId=self._client_id,
                timeout=self._connect_timeout,
                readonly=self._read_only,
            )
        else:
            connect = getattr(ib, "connect", None)
            if connect is None:
                raise RuntimeError("IB client instance does not expose connect/connectAsync")
            await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: connect(
                    self._host,
                    self._port,
                    self._client_id,
                    timeout=self._connect_timeout,
                    readonly=self._read_only,
                ),
            )

    def _is_connected(self, ib: Any) -> bool:
        connected = getattr(ib, "isConnected", None)
        if callable(connected):
            try:
                return bool(connected())
            except Exception:  # pragma: no cover - defensive
                return False
        connected_attr = getattr(ib, "connected", None)
        if isinstance(connected_attr, bool):
            return connected_attr
        return False

    async def _ensure_parameters(self, ib: Any) -> None:
        fetch_async = getattr(ib, "reqScannerParametersAsync", None)
        if fetch_async is not None:
            result = fetch_async()
            if inspect.isawaitable(result):
                await result
            return

        fetch = getattr(ib, "reqScannerParameters", None)
        if fetch is None:
            return
        await asyncio.get_running_loop().run_in_executor(None, fetch)

    async def _request_scanner_data(
        self,
        ib: Any,
        subscription: Any,
        spec: ScannerSubscriptionSpec,
    ) -> Sequence[Any]:
        number_of_rows = getattr(subscription, "numberOfRows", None)
        if number_of_rows is None:
            number_of_rows = spec.number_of_rows
            setattr(subscription, "numberOfRows", number_of_rows)

        options = self._build_tag_values(spec.options)
        filter_options = self._build_tag_values(spec.filters)

        request = getattr(ib, "reqScannerDataAsync", None)
        if request is not None:
            try:
                return await request(
                    subscription,
                    scannerSubscriptionOptions=options,
                    scannerSubscriptionFilterOptions=filter_options,
                )
            except TypeError as exc:  # pragma: no cover - compatibility path
                if "numberOfRows" not in str(exc):
                    raise
                return await request(
                    subscription,
                    numberOfRows=number_of_rows,
                    scannerSubscriptionOptions=options,
                    scannerSubscriptionFilterOptions=filter_options,
                )
        request = getattr(ib, "reqScannerData", None)
        if request is None:
            raise RuntimeError("IB client does not provide reqScannerData API")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: self._call_sync_scanner_request(
                request,
                subscription,
                number_of_rows,
                options,
                filter_options,
            ),
        )

    def _call_sync_scanner_request(
        self,
        request: Callable[..., Sequence[Any]],
        subscription: Any,
        number_of_rows: int,
        options: Sequence[Any],
        filter_options: Any,
    ) -> Sequence[Any]:
        try:
            return request(
                subscription,
                scannerSubscriptionOptions=options,
                scannerSubscriptionFilterOptions=filter_options,
            )
        except TypeError as exc:  # pragma: no cover - compatibility path
            if "numberOfRows" not in str(exc):
                raise
            return request(
                subscription,
                numberOfRows=number_of_rows,
                scannerSubscriptionOptions=options,
                scannerSubscriptionFilterOptions=filter_options,
            )

    async def _throttle(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._throttle_lock:
            now = time.monotonic()
            elapsed = now - self._last_request
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
                now = time.monotonic()
            self._last_request = now

    def _build_subscription(self, spec: ScannerSubscriptionSpec) -> Any:
        payload = spec.to_ib_payload()
        if ScannerSubscription is not None:
            subscription = ScannerSubscription()
            for key, value in payload.items():
                setattr(subscription, key, value)
            return subscription
        return SimpleNamespace(**payload)

    def _build_tag_values(self, filters: Mapping[str, Any]) -> list[Any]:
        if not filters:
            return []
        tag_values: list[Any] = []
        for key, value in filters.items():
            if isinstance(value, (list, tuple, set)):
                value = ",".join(str(item) for item in value)
            tag_values.append(TagValue(tag=str(key), value=str(value)))
        return tag_values

    def _convert_rows(self, rows: Iterable[Any]) -> list[ScannerSelection]:
        selections: list[ScannerSelection] = []
        for index, row in enumerate(rows):
            selection = ScannerSelection.from_row(row, fallback_rank=index)
            selections.append(selection)
        return selections

    def _default_factory(self) -> Any:
        if IB is None:
            raise ModuleNotFoundError(
                "ib_async package is required to use IBScannerClient"
            )
        return IB()

    async def _request_scanner_parameters(self, ib: Any) -> str:
        fetch_async = getattr(ib, "reqScannerParametersAsync", None)
        if fetch_async is not None:
            result = fetch_async()
            if inspect.isawaitable(result):
                payload = await result
            else:
                payload = result
            return self._normalise_metadata_payload(payload)

        fetch = getattr(ib, "reqScannerParameters", None)
        if fetch is None:
            raise RuntimeError("IB client does not provide reqScannerParameters API")

        loop = asyncio.get_running_loop()
        payload = await loop.run_in_executor(None, fetch)
        return self._normalise_metadata_payload(payload)

    def _load_metadata_snapshot(self) -> dict[str, Any] | None:
        path = self._metadata_cache_path
        if path is None:
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            self._logger.debug("Failed to read scanner metadata snapshot", exc_info=True)
            return None
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            self._logger.debug("Invalid JSON in scanner metadata snapshot", exc_info=True)
            return None
        return self._validate_metadata_snapshot(payload)

    def _persist_metadata_snapshot(self, metadata: Mapping[str, Any]) -> None:
        path = self._metadata_cache_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_suffix(f"{path.suffix}.tmp")
            tmp_path.write_text(json.dumps(metadata, sort_keys=True), encoding="utf-8")
            tmp_path.replace(path)
        except OSError:
            self._logger.debug("Failed to persist scanner metadata snapshot", exc_info=True)

    def _validate_metadata_snapshot(self, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, Mapping):
            return None

        instruments = self._ensure_string_list(payload.get("instruments"))
        locations = self._ensure_string_list(payload.get("locations"))
        scan_codes = self._ensure_string_list(payload.get("scanCodes"))
        filters = self._ensure_filter_definitions(payload.get("filterDefinitions"))

        if not any((instruments, locations, scan_codes, filters)):
            return None

        return {
            "instruments": instruments,
            "locations": locations,
            "scanCodes": scan_codes,
            "filterDefinitions": filters,
        }

    def _ensure_string_list(self, values: Any) -> list[str]:
        if isinstance(values, str) or values is None:
            return []
        result: list[str] = []
        try:
            iterator = iter(values)
        except TypeError:
            return []
        for value in iterator:
            if isinstance(value, str):
                text = value.strip()
                if text:
                    result.append(text)
        return result

    def _ensure_filter_definitions(self, values: Any) -> list[dict[str, Any]]:
        if values is None:
            return []
        result: list[dict[str, Any]] = []
        try:
            iterator = iter(values)
        except TypeError:
            return []
        for value in iterator:
            if isinstance(value, Mapping):
                result.append(dict(value))
        return result

    def _normalise_metadata_payload(self, payload: Any) -> str:
        if isinstance(payload, bytes):
            return payload.decode("utf-8", "ignore")
        if isinstance(payload, str):
            return payload
        return ""

    def _parse_scanner_parameters(self, xml_payload: str) -> dict[str, Any]:
        instruments: list[str] = []
        locations: list[str] = []
        scan_codes: list[str] = []
        filter_definitions: list[dict[str, Any]] = []

        if not xml_payload.strip():
            return {
                "instruments": instruments,
                "locations": locations,
                "scanCodes": scan_codes,
                "filterDefinitions": filter_definitions,
            }

        try:
            root = ElementTree.fromstring(xml_payload)
        except ElementTree.ParseError:
            self._logger.warning("Failed to parse scanner metadata payload", exc_info=True)
            return {
                "instruments": instruments,
                "locations": locations,
                "scanCodes": scan_codes,
                "filterDefinitions": filter_definitions,
            }

        def append_unique(collection: list[str], candidate: str | None) -> None:
            if not candidate:
                return
            value = candidate.strip()
            if value and value not in collection:
                collection.append(value)

        def normalise_tag(name: str) -> str:
            if not name:
                return ""
            if "}" in name:
                name = name.rsplit("}", 1)[1]
            return name

        def find_text(element: ElementTree.Element, *names: str) -> str | None:
            if not names:
                return None
            lower_names = {name.lower() for name in names}
            for child in element.iter():
                if child is element:
                    continue
                tag = normalise_tag(child.tag).lower()
                if tag in lower_names:
                    text = (child.text or "").strip()
                    if text:
                        return text
            for attr_name, attr_value in element.attrib.items():
                if attr_name.lower() in lower_names:
                    text = str(attr_value).strip()
                    if text:
                        return text
            return None

        def to_number(value: str | None) -> float | int | None:
            if value is None:
                return None
            text = value.strip()
            if not text:
                return None
            try:
                return int(text, 10)
            except ValueError:
                try:
                    return float(text)
                except ValueError:
                    return None

        def to_bool(value: str | None) -> bool | None:
            if value is None:
                return None
            text = value.strip().lower()
            if not text:
                return None
            if text in {"true", "1", "yes", "y", "required"}:
                return True
            if text in {"false", "0", "no", "n"}:
                return False
            return None

        def coerce_scalar(value: str | None) -> Any:
            if value is None:
                return None
            text = value.strip()
            if not text:
                return None
            boolean = to_bool(text)
            if boolean is not None:
                return boolean
            number = to_number(text)
            if number is not None:
                return number
            return text

        def parse_options(element: ElementTree.Element) -> list[dict[str, Any]]:
            option_tags = {
                "value",
                "option",
                "choice",
                "enum",
                "enumvalue",
                "item",
                "entry",
            }
            options: dict[tuple[str, Any], dict[str, Any]] = {}

            def extract_option_value(node: ElementTree.Element) -> Any:
                for key, raw in node.attrib.items():
                    if key.lower() in {"value", "code", "id", "name", "key"}:
                        text = str(raw).strip()
                        if text:
                            return coerce_scalar(text)
                text = (node.text or "").strip()
                if text:
                    return coerce_scalar(text)
                return None

            def extract_option_label(node: ElementTree.Element, value: Any) -> str | None:
                for key, raw in node.attrib.items():
                    if key.lower() in {"label", "displayname", "display_name", "name", "title"}:
                        text = str(raw).strip()
                        if text:
                            return text
                text = (node.text or "").strip()
                if text:
                    return text
                if isinstance(value, str):
                    return value
                if value is not None:
                    return str(value)
                return None

            for node in element.iter():
                if node is element:
                    continue
                tag = normalise_tag(node.tag).lower()
                if tag not in option_tags:
                    continue
                option_value = extract_option_value(node)
                if option_value is None:
                    continue
                option_label = extract_option_label(node, option_value)
                key = (type(option_value).__name__, option_value)
                if key not in options:
                    option_payload: dict[str, Any] = {"value": option_value}
                    if option_label:
                        option_payload["label"] = option_label
                    options[key] = option_payload

            if options:
                return list(options.values())

            csv_values = find_text(element, "values", "options", "enumvalues")
            if not csv_values:
                return []
            parsed: list[dict[str, Any]] = []
            for raw in csv_values.split(","):
                text = raw.strip()
                if not text:
                    continue
                value = coerce_scalar(text)
                option_payload: dict[str, Any] = {"value": value if value is not None else text}
                option_payload["label"] = text if text else str(value)
                parsed.append(option_payload)
            return parsed

        def parse_filter(element: ElementTree.Element) -> dict[str, Any] | None:
            key_source = find_text(
                element,
                "name",
                "key",
                "field",
                "identifier",
                "code",
                "id",
                "param",
                "parameter",
                "tag",
                "tagname",
                "tag_name",
            )
            if not key_source:
                key_source = find_attribute(
                    element,
                    "name",
                    "key",
                    "field",
                    "identifier",
                    "code",
                    "id",
                    "param",
                    "parameter",
                    "tag",
                    "tagname",
                    "tag_name",
                )
            key = key_source.strip() if key_source else ""
            if not key:
                return None

            label = find_text(
                element,
                "label",
                "displayname",
                "display_name",
                "title",
            )
            if label is None:
                label = find_text(element, "name")
            description = find_text(
                element,
                "description",
                "help",
                "hint",
                "details",
                "text",
            )
            data_type = find_text(
                element,
                "type",
                "datatype",
                "data_type",
                "input_type",
                "kind",
                "value_type",
            )
            placeholder = find_text(element, "placeholder", "placeholdertext", "placeholder_text")
            default_raw = find_text(
                element,
                "defaultvalue",
                "default_value",
                "default",
                "initialvalue",
                "initial",
            )
            min_raw = find_text(element, "min", "minvalue", "min_value", "minimum")
            max_raw = find_text(element, "max", "maxvalue", "max_value", "maximum")
            step_raw = find_text(element, "step", "stepvalue", "step_value", "interval")
            required_raw = find_text(element, "required", "isrequired", "mandatory")

            definition: dict[str, Any] = {"key": key}
            if label:
                definition["label"] = label
            if data_type:
                definition["type"] = data_type.strip().lower()
            if description:
                definition["description"] = description
            if placeholder:
                definition["placeholder"] = placeholder

            default_value = coerce_scalar(default_raw)
            if default_value is not None:
                definition["defaultValue"] = default_value

            min_value = to_number(min_raw)
            if min_value is not None:
                definition["min"] = min_value
            max_value = to_number(max_raw)
            if max_value is not None:
                definition["max"] = max_value
            step_value = to_number(step_raw)
            if step_value is not None:
                definition["step"] = step_value

            required = to_bool(required_raw)
            if required is not None:
                definition["required"] = required

            options = parse_options(element)
            if options:
                definition["options"] = options

            return definition

        def find_attribute(
            element: ElementTree.Element, *names: str
        ) -> str | None:
            if not names:
                return None
            lower_names = {name.lower() for name in names}
            for attr_name, attr_value in element.attrib.items():
                if attr_name.lower() in lower_names:
                    text = str(attr_value).strip()
                    if text:
                        return text
            return None

        for node in root.iter():
            tag = normalise_tag(node.tag).lower()
            if tag == "instrument":
                append_unique(
                    instruments,
                    find_text(
                        node,
                        "name",
                        "type",
                        "value",
                        "sectype",
                        "securitytype",
                        "id",
                    )
                    or find_attribute(
                        node,
                        "name",
                        "type",
                        "value",
                        "sectype",
                        "securitytype",
                        "id",
                    )
                    or (node.text or ""),
                )
                continue
            if tag == "location":
                append_unique(
                    locations,
                    find_text(
                        node,
                        "code",
                        "locationcode",
                        "id",
                        "value",
                        "name",
                    )
                    or find_attribute(
                        node,
                        "code",
                        "locationcode",
                        "id",
                        "value",
                        "name",
                    )
                    or (node.text or ""),
                )
                continue
            if tag in {"scantype", "scancode"}:
                append_unique(
                    scan_codes,
                    find_text(
                        node,
                        "scancode",
                        "code",
                        "name",
                        "id",
                        "value",
                    )
                    or find_attribute(
                        node,
                        "scancode",
                        "code",
                        "name",
                        "id",
                        "value",
                    )
                    or (node.text or ""),
                )
                continue
            if tag == "filter":
                definition = parse_filter(node)
                if definition is not None:
                    filter_definitions.append(definition)

        instruments.sort()
        locations.sort()
        scan_codes.sort()
        filter_definitions.sort(key=lambda item: item.get("key", ""))

        if not any((instruments, locations, scan_codes, filter_definitions)):
            raise ScannerMetadataUnavailable("Scanner metadata payload was empty")

        return {
            "instruments": instruments,
            "locations": locations,
            "scanCodes": scan_codes,
            "filterDefinitions": filter_definitions,
        }
