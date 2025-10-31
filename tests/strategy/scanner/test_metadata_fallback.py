from __future__ import annotations

from pathlib import Path

from src.strategy.scanner import metadata_fallback


def test_load_fallback_metadata_contains_expected_filters() -> None:
    metadata_fallback._load_fallback_metadata_cached.cache_clear()
    fallback = metadata_fallback.load_fallback_metadata()

    assert isinstance(fallback.get("filterDefinitions"), list)
    keys = {entry.get("key") for entry in fallback["filterDefinitions"] if isinstance(entry, dict)}
    assert {"percentChangeAbove", "floatSharesBelow", "changePercAbove"}.issubset(keys)


def test_load_fallback_metadata_prefers_xml(tmp_path: Path) -> None:
    original_xml_path = metadata_fallback._FALLBACK_XML_PATH
    original_json_path = metadata_fallback._FALLBACK_METADATA_PATH
    xml_path = tmp_path / "scanner_metadata.xml"
    xml_path.write_text(
        """<?xml version='1.0' encoding='UTF-8'?>
<Parameters>
  <AbstractFieldList>
    <AbstractField>
      <code>bondBidAbove</code>
      <friendlyName>Bond Bid Above</friendlyName>
      <type>Double</type>
    </AbstractField>
  </AbstractFieldList>
</Parameters>
""",
        encoding="utf-8",
    )
    json_path = tmp_path / "scanner_metadata_fallback.json"
    json_path.write_text("{}", encoding="utf-8")

    metadata_fallback._FALLBACK_XML_PATH = xml_path
    metadata_fallback._FALLBACK_METADATA_PATH = json_path
    metadata_fallback._load_fallback_metadata_cached.cache_clear()

    try:
        fallback = metadata_fallback.load_fallback_metadata()
    finally:
        metadata_fallback._FALLBACK_XML_PATH = original_xml_path
        metadata_fallback._FALLBACK_METADATA_PATH = original_json_path
        metadata_fallback._load_fallback_metadata_cached.cache_clear()

    keys = {entry.get("key") for entry in fallback["filterDefinitions"] if isinstance(entry, dict)}
    assert "bondBidAbove" in keys
