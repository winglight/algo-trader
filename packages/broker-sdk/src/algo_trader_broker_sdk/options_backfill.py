"""Bounded native activity acquisition, separate from financial interpretation.

The host stores the original page before asking the adapter to index it. Byte
spans point into those retained bytes; no JSON round trip can recover precision
or replace the broker's complete activity IDs. An empty native page terminates
pagination, but does not certify account reconciliation.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from .options import OptionDTO, OptionScope, check, timestamp


@dataclass(frozen=True, slots=True)
class OptionRecoveryPolicy(OptionDTO):
    """Adapter-owned source declarations, independent of account environment."""
    mode: Literal["NONE", "ACTIVITY_PAGES", "CALLBACK_RECONCILIATION"]
    activity_source: str | None = None
    execution_source: str | None = None
    order_source: str | None = None
    execution_activity_type: str | None = None
    financial_activity_types: tuple[str, ...] = ()

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        values = (self.activity_source, self.execution_source, self.order_source, self.execution_activity_type)
        for value in values:
            check(value is None or (type(value) is str and 0 < len(value) <= 128 and value.strip() == value),
                  "Invalid native recovery source")
        check(all(values) if self.mode == "ACTIVITY_PAGES" else not any(values), "Recovery source declaration is incomplete")
        check(type(self.financial_activity_types) is tuple and len(self.financial_activity_types) <= 32
            and all(type(value) is str and 0 < len(value) <= 128 for value in self.financial_activity_types)
            and len(set(self.financial_activity_types)) == len(self.financial_activity_types),
            'Invalid financial activity source declarations')
        check(self.mode == 'ACTIVITY_PAGES' or not self.financial_activity_types, 'Financial activities require an activity-page source')


@dataclass(frozen=True, slots=True)
class OptionActivityScanPage(OptionScope):
    range_start: str
    range_end: str
    cursor: str | None

    def __post_init__(self):
        OptionScope.__post_init__(self)
        start, end = timestamp(self.range_start), timestamp(self.range_end)
        check(start < end and end - start <= timedelta(days=31), "Activity window must span at most 31 days")
        check(self.cursor is None or (0 < len(self.cursor) <= 128 and self.cursor.strip() == self.cursor), "Invalid activity cursor")


@dataclass(frozen=True, slots=True)
class OptionRawActivityPage:
    request: OptionActivityScanPage
    source: str
    raw_payload: bytes = field(repr=False)

    def __post_init__(self):
        check(type(self.request) is OptionActivityScanPage, "Activity page requires its captured scoped query")
        check(type(self.source) is str and 0 < len(self.source) <= 128 and self.source.strip() == self.source, "Invalid activity source")
        check(type(self.raw_payload) is bytes and 0 < len(self.raw_payload) <= 8 * 1024 * 1024, "Activity page must contain at most 8 MiB of native bytes")


@dataclass(frozen=True, slots=True)
class OptionActivitySpan(OptionDTO):
    activity_id: str
    activity_type: str
    start: int
    end: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(0 < len(value) <= 128 and value.strip() == value for value in (self.activity_id, self.activity_type)), "Invalid native activity reference")
        check(0 <= self.start < self.end <= 8 * 1024 * 1024, "Invalid native activity byte span")


@dataclass(frozen=True, slots=True)
class OptionActivityPageIndex(OptionDTO):
    items: tuple[OptionActivitySpan, ...]
    next_cursor: str | None

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(len(self.items) <= 100, "Native activity page exceeds 100 records")
        check(len({(item.activity_type, item.activity_id) for item in self.items}) == len(self.items), "Duplicate activity type and ID within page")
        check(all(left.end <= right.start for left, right in zip(self.items, self.items[1:])), "Activity byte spans overlap")
        check(self.next_cursor == (self.items[-1].activity_id if self.items else None), "Only an empty native page terminates activity pagination")
