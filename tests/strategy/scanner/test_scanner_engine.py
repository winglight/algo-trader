import asyncio
import threading
from pathlib import Path
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.strategy.scanner.engine import IBScannerClient, parse_scanner_metadata_xml
from src.strategy.scanner import engine
from src.strategy.scanner.models import ScannerSubscriptionSpec


class AsyncFakeIB:
    def __init__(self) -> None:
        self._connected = False
        self.parameters_calls = 0
        self.parameter_threads: list[int] = []
        self.requests: list[tuple[object, int, list[object], list[object]]] = []
        self.parameters_payload = """<?xml version='1.0' encoding='UTF-8'?>
<Parameters>
  <InstrumentList>
    <Instrument name='STK' />
    <Instrument name='FUT' />
  </InstrumentList>
  <LocationList>
    <Location code='STK.US.MAJOR' />
    <Location code='STK.US.MINOR' />
  </LocationList>
  <ScanCodeList>
    <ScanType scanCode='TOP_PERC_GAIN' />
    <ScanType scanCode='HOT_BY_VOLUME' />
  </ScanCodeList>
  <FilterList>
    <Filter name='marketCap' type='Double' min='0' max='1000000000' step='5000000' required='true' defaultValue='25000000'>
      <DisplayName>Market Capitalisation</DisplayName>
      <Description>Minimum market cap threshold</Description>
    </Filter>
    <Filter name='sector' type='Enum'>
      <Label>Sector</Label>
      <Description>Target sector selection</Description>
      <Value value='TECH' label='Technology' />
      <Value value='FIN' label='Finance' />
    </Filter>
  </FilterList>
</Parameters>
"""

    async def connectAsync(self, host: str, port: int, *, clientId: int, timeout: float, readonly: bool) -> None:  # noqa: N802 - mimic IB API
        self._connected = True

    def isConnected(self) -> bool:  # noqa: N802 - mimic IB API
        return self._connected

    async def reqScannerParametersAsync(self) -> None:  # noqa: N802 - mimic IB API
        self.parameters_calls += 1
        self.parameter_threads.append(threading.get_ident())
        return self.parameters_payload

    async def reqScannerDataAsync(
        self,
        subscription: object,
        *,
        scannerSubscriptionOptions: list[object],
        scannerSubscriptionFilterOptions: object,
    ) -> list[object]:  # noqa: N802 - mimic IB API
        number_of_rows = getattr(subscription, "numberOfRows", None)
        if number_of_rows is None:
            raise AssertionError("subscription missing numberOfRows attribute")
        options = list(scannerSubscriptionOptions or [])
        filter_options = list(scannerSubscriptionFilterOptions or [])
        self.requests.append((subscription, number_of_rows, options, filter_options))
        mapping_row = {
            "symbol": "AAPL",
            "rank": 7,
            "score": "4.2",
            "contract": {"conId": 101, "localSymbol": "AAPL"},
        }
        contract = SimpleNamespace(conId=202, localSymbol="MSFT")
        object_row = SimpleNamespace(rank=3, contract=contract, score=None, symbol="")
        return [mapping_row, object_row]

    def disconnect(self) -> None:
        self._connected = False


class SyncFakeIB:
    def __init__(self) -> None:
        self._connected = False
        self.parameter_calls = 0
        self.requests: list[tuple[object, int, list[object], list[object]]] = []
        self.parameters_payload = """<?xml version='1.0' encoding='UTF-8'?>
<Parameters>
  <InstrumentList>
    <Instrument name='STK' />
  </InstrumentList>
  <LocationList>
    <Location code='STK.US.MINOR' />
  </LocationList>
  <ScanCodeList>
    <ScanType scanCode='HOT_BY_VOLUME' />
  </ScanCodeList>
  <FilterList>
    <Filter name='priceAbove' type='double' min='0' max='200'>
      <Label>Price Above</Label>
    </Filter>
  </FilterList>
</Parameters>
"""

    def connect(self, host: str, port: int, client_id: int, *, timeout: float, readonly: bool) -> None:  # noqa: N802 - mimic IB API
        self._connected = True

    def isConnected(self) -> bool:  # noqa: N802 - mimic IB API
        return self._connected

    def reqScannerParameters(self) -> None:  # noqa: N802 - mimic IB API
        self.parameter_calls += 1
        return self.parameters_payload

    def reqScannerData(
        self,
        subscription: object,
        *,
        scannerSubscriptionOptions: list[object],
        scannerSubscriptionFilterOptions: object,
    ) -> list[object]:  # noqa: N802 - mimic IB API
        number_of_rows = getattr(subscription, "numberOfRows", None)
        if number_of_rows is None:
            raise AssertionError("subscription missing numberOfRows attribute")
        options = list(scannerSubscriptionOptions or [])
        filter_options = list(scannerSubscriptionFilterOptions or [])
        self.requests.append((subscription, number_of_rows, options, filter_options))
        mapping_row = {
            "rank": 1,
            "contract": {"conId": 303, "localSymbol": "TSLA"},
        }
        contract = SimpleNamespace(conId=404, localSymbol="NFLX")
        object_row = SimpleNamespace(rank=2, contract=contract, score=9.1, symbol=None)
        return [mapping_row, object_row]

    def disconnect(self) -> None:
        self._connected = False


@pytest.mark.asyncio
async def test_fetch_once_uses_async_ib_request(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ib = AsyncFakeIB()
    monkeypatch.setattr(engine, "IB", object())

    spec = ScannerSubscriptionSpec(
        instrument="STK",
        location_code="STK.US.MAJOR",
        scan_code="TOP_PERC_GAIN",
        number_of_rows=5,
        filters={"foo": [1, 2]},
        options={"manual": True},
    )
    payload = spec.to_ib_payload()
    assert payload["numberOfRows"] == spec.number_of_rows
    client = IBScannerClient(ib_factory=lambda: fake_ib, min_interval=0.0, max_retries=1)

    selections = await client.fetch_once(spec)

    assert [selection.symbol for selection in selections] == ["AAPL", "MSFT"]
    assert selections[0].contract_id == 101
    assert selections[1].contract_id == 202
    assert fake_ib.parameters_calls == 1
    assert len(fake_ib.requests) == 1
    _, rows_requested, options, filter_options = fake_ib.requests[0]
    assert rows_requested == spec.number_of_rows
    assert {tag.tag: tag.value for tag in filter_options} == {"foo": "1,2"}
    assert {tag.tag: tag.value for tag in options} == {"manual": "True"}

    await client.close()


@pytest.mark.asyncio
async def test_request_scanner_parameters_awaits_async_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ib = AsyncFakeIB()
    monkeypatch.setattr(engine, "IB", object())

    client = IBScannerClient(ib_factory=lambda: fake_ib, min_interval=0.0, max_retries=1)

    payload = await client._request_scanner_parameters(fake_ib)

    assert payload == fake_ib.parameters_payload
    assert fake_ib.parameters_calls == 1
    assert fake_ib.parameter_threads
    assert fake_ib.parameter_threads[0] == threading.get_ident()

    await client.close()


@pytest.mark.asyncio
async def test_fetch_scanner_metadata_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ib = AsyncFakeIB()
    monkeypatch.setattr(engine, "IB", object())
    engine._SCANNER_METADATA_CACHE = None

    client = IBScannerClient(ib_factory=lambda: fake_ib, min_interval=0.0, max_retries=1)

    metadata = await client.fetch_scanner_metadata()
    assert metadata == {
        "instruments": ["FUT", "STK"],
        "locations": ["STK.US.MAJOR", "STK.US.MINOR"],
        "scanCodes": ["HOT_BY_VOLUME", "TOP_PERC_GAIN"],
        "filterDefinitions": [
            {
                "key": "marketCap",
                "label": "Market Capitalisation",
                "type": "double",
                "description": "Minimum market cap threshold",
                "defaultValue": 25000000,
                "min": 0,
                "max": 1000000000,
                "step": 5000000,
                "required": True,
            },
            {
                "key": "sector",
                "label": "Sector",
                "type": "enum",
                "description": "Target sector selection",
                "options": [
                    {"value": "TECH", "label": "Technology"},
                    {"value": "FIN", "label": "Finance"},
                ],
            },
        ],
    }
    assert fake_ib.parameters_calls == 1

    metadata_again = await client.fetch_scanner_metadata()
    assert metadata_again == metadata
    assert fake_ib.parameters_calls == 1

    await client.close()


def test_build_tag_values_uses_fixture_filters() -> None:
    fixture_path = Path(__file__).with_name("mock_ib_tag_filters.json")
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    filters = data["filters"]

    client = IBScannerClient(ib_factory=lambda: SyncFakeIB(), min_interval=0.0, max_retries=1)
    tag_values = client._build_tag_values(filters)
    asyncio.run(client.close())

    assert [(entry.tag, entry.value) for entry in tag_values] == [
        ("volumeAbove", "750000"),
        ("sector", "TECH,FIN"),
        ("rating", "4"),
        ("marketCapAbove", "1500000000"),
    ]


@pytest.mark.asyncio
async def test_fetch_scanner_metadata_timeout_raises_custom_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ib = AsyncFakeIB()
    monkeypatch.setattr(engine, "IB", object())
    engine._SCANNER_METADATA_CACHE = None

    client = IBScannerClient(ib_factory=lambda: fake_ib, min_interval=0.0, max_retries=1)

    async def _timeout(_: object) -> str:
        raise asyncio.TimeoutError

    monkeypatch.setattr(client, "_request_scanner_parameters", _timeout)

    with pytest.raises(engine.ScannerMetadataUnavailable):
        await client.fetch_scanner_metadata()

    await client.close()


def test_parse_scanner_parameters_handles_default_namespace() -> None:
    client = IBScannerClient(ib_factory=lambda: AsyncFakeIB(), min_interval=0.0, max_retries=1)

    xml_payload = """<?xml version='1.0' encoding='UTF-8'?>
<ib:Parameters xmlns:ib='http://example.com/ib'>
  <ib:InstrumentList>
    <ib:Instrument secType='STK' />
    <ib:Instrument id='FUT' />
  </ib:InstrumentList>
  <ib:LocationList>
    <ib:Location locationCode='STK.US.MAJOR' />
    <ib:Location>STK.US.EUROPE</ib:Location>
  </ib:LocationList>
  <ib:ScanCodeList>
    <ib:ScanType id='HOT_BY_VOLUME' />
    <ib:ScanCode>TOP_PERC_GAIN</ib:ScanCode>
  </ib:ScanCodeList>
  <ib:FilterList>
    <ib:Filter>
      <ib:Name>priceAbove</ib:Name>
      <ib:Label>Price Above</ib:Label>
      <ib:Type>Double</ib:Type>
      <ib:DefaultValue>10</ib:DefaultValue>
    </ib:Filter>
  </ib:FilterList>
</ib:Parameters>
"""

    metadata = parse_scanner_metadata_xml(xml_payload)

    assert metadata["instruments"] == ["FUT", "STK"]
    assert metadata["locations"] == ["STK.US.EUROPE", "STK.US.MAJOR"]
    assert metadata["scanCodes"] == ["HOT_BY_VOLUME", "TOP_PERC_GAIN"]
    assert metadata["filterDefinitions"] == [
        {
            "key": "priceAbove",
            "label": "Price Above",
            "type": "double",
            "defaultValue": 10,
        }
    ]


def test_parse_scanner_parameters_reads_nested_elements() -> None:
    client = IBScannerClient(ib_factory=lambda: AsyncFakeIB(), min_interval=0.0, max_retries=1)

    xml_payload = """<?xml version='1.0' encoding='UTF-8'?>
<Parameters>
  <InstrumentList>
    <Instrument>
      <Type>FUT</Type>
    </Instrument>
    <Instrument>
      <Details>
        <SecType>STK</SecType>
      </Details>
    </Instrument>
  </InstrumentList>
  <LocationList>
    <Location>
      <Code>STK.US.MAJOR</Code>
    </Location>
    <Location name="ignored">
      <Metadata>
        <LocationCode>STK.US.MINOR</LocationCode>
      </Metadata>
    </Location>
  </LocationList>
  <ScanCodeList>
    <ScanType>
      <ScanCode>TOP_PERC_GAIN</ScanCode>
    </ScanType>
    <ScanCode>
      <Code>HOT_BY_VOLUME</Code>
    </ScanCode>
  </ScanCodeList>
</Parameters>
"""

    metadata = parse_scanner_metadata_xml(xml_payload)

    assert metadata["instruments"] == ["FUT", "STK"]
    assert metadata["locations"] == ["STK.US.MAJOR", "STK.US.MINOR"]
    assert metadata["scanCodes"] == ["HOT_BY_VOLUME", "TOP_PERC_GAIN"]


def test_parse_scanner_parameters_supports_filter_attribute_keys() -> None:
    client = IBScannerClient(ib_factory=lambda: AsyncFakeIB(), min_interval=0.0, max_retries=1)

    fixture_path = Path(__file__).with_name("metadata_with_filter_id.xml")
    xml_payload = fixture_path.read_text(encoding="utf-8")

    metadata = parse_scanner_metadata_xml(xml_payload)

    definitions = metadata["filterDefinitions"]
    keys = [entry["key"] for entry in definitions]
    assert keys == sorted({"priceAbove", "volumeAbove"})

    volume = next(entry for entry in definitions if entry["key"] == "volumeAbove")
    assert volume["label"] == "Volume Above"
    assert volume["type"] == "integer"
    assert volume["min"] == 0

    price = next(entry for entry in definitions if entry["key"] == "priceAbove")
    assert price["label"] == "Price Above"
    assert price["type"] == "double"


def test_parse_scanner_parameters_supports_tag_key_names() -> None:
    client = IBScannerClient(ib_factory=lambda: AsyncFakeIB(), min_interval=0.0, max_retries=1)

    fixture_path = Path(__file__).with_name("metadata_with_tag_filters.xml")
    xml_payload = fixture_path.read_text(encoding="utf-8")

    metadata = parse_scanner_metadata_xml(xml_payload)

    definitions = metadata["filterDefinitions"]
    keys = {entry["key"] for entry in definitions}
    assert {"percentChangeAbove", "floatSharesBelow"}.issubset(keys)

    percent_change = next(
        entry for entry in definitions if entry["key"] == "percentChangeAbove"
    )
    assert percent_change["label"] == "Percent Change Above"
    assert percent_change["type"] == "double"
    assert percent_change["min"] == 0
    assert percent_change["max"] == 25

    float_shares = next(entry for entry in definitions if entry["key"] == "floatSharesBelow")
    assert float_shares["label"] == "Float Shares Below"
    assert float_shares["type"] == "integer"
    assert float_shares["min"] == 0
    assert float_shares["max"] == 100000000


def test_parse_scanner_parameters_supports_abstract_fields() -> None:
    client = IBScannerClient(ib_factory=lambda: AsyncFakeIB(), min_interval=0.0, max_retries=1)

    fixture_path = Path(__file__).with_name("metadata_with_abstract_fields.xml")
    xml_payload = fixture_path.read_text(encoding="utf-8")

    metadata = client._parse_scanner_parameters(xml_payload)

    definitions = metadata["filterDefinitions"]
    keys = {entry["key"] for entry in definitions}
    assert {"percentChangeAbove", "floatSharesBelow", "changePercAbove"} <= keys

    percent_change = next(entry for entry in definitions if entry["key"] == "percentChangeAbove")
    assert percent_change["label"] == "Percent Change Above"
    assert percent_change["type"] == "double"
    assert percent_change["min"] == 0
    assert percent_change["max"] == 100
    assert percent_change["step"] == 0.5

    float_shares = next(entry for entry in definitions if entry["key"] == "floatSharesBelow")
    assert float_shares["label"] == "Float Shares Below"
    assert float_shares["type"] == "integer"
    assert float_shares["min"] == 0
    assert float_shares["max"] == 100000000


@pytest.mark.asyncio
async def test_fetch_scanner_metadata_raises_when_payload_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ib = AsyncFakeIB()
    fake_ib.parameters_payload = """<?xml version='1.0' encoding='UTF-8'?>
<Parameters>
  <InstrumentList />
  <LocationList />
  <ScanCodeList />
  <FilterList />
</Parameters>
"""
    monkeypatch.setattr(engine, "IB", object())
    engine._SCANNER_METADATA_CACHE = None

    client = IBScannerClient(ib_factory=lambda: fake_ib, min_interval=0.0, max_retries=1)

    with pytest.raises(engine.ScannerMetadataUnavailable):
        await client.fetch_scanner_metadata()

    await client.close()


@pytest.mark.asyncio
async def test_fetch_once_uses_sync_ib_request(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ib = SyncFakeIB()
    monkeypatch.setattr(engine, "IB", object())

    spec = ScannerSubscriptionSpec(
        instrument="STK",
        location_code="STK.US.MINOR",
        scan_code="HOT_BY_VOLUME",
        number_of_rows=3,
    )
    payload = spec.to_ib_payload()
    assert payload["numberOfRows"] == spec.number_of_rows
    client = IBScannerClient(ib_factory=lambda: fake_ib, min_interval=0.0, max_retries=1)

    selections = await client.fetch_once(spec)

    assert [selection.symbol for selection in selections] == ["TSLA", "NFLX"]
    assert [selection.contract_id for selection in selections] == [303, 404]
    assert fake_ib.parameter_calls == 1
    assert len(fake_ib.requests) == 1
    _, rows_requested, options, filter_options = fake_ib.requests[0]
    assert rows_requested == spec.number_of_rows
    assert options == []
    assert filter_options == []

    await client.close()


@pytest.mark.asyncio
async def test_get_cached_scanner_metadata_uses_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ib = AsyncFakeIB()
    monkeypatch.setattr(engine, "IB", object())
    engine._SCANNER_METADATA_CACHE = None

    cache_path = tmp_path / "metadata.json"

    client = IBScannerClient(
        ib_factory=lambda: fake_ib,
        min_interval=0.0,
        max_retries=1,
        metadata_cache_path=cache_path,
    )

    metadata = await client.fetch_scanner_metadata()
    assert cache_path.exists()

    engine._SCANNER_METADATA_CACHE = None

    cached = client.get_cached_scanner_metadata()
    assert cached == metadata

    await client.close()
