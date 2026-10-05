"""In-process raw evidence callback; never a caller-supplied HTTP DTO.

Adapters capture the verified scope when a native record is received, before
queueing it. The async handler must complete only after durable persistence.
Neither delivery nor an empty queue proves reconciliation complete.
"""

from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .options import OptionScope, check


@dataclass(frozen=True, slots=True)
class OptionRawEvent:
    scope: OptionScope
    source: str
    raw_payload: bytes = field(repr=False)
    native_event_id: str | None = None

    def __post_init__(self):
        check(type(self.scope) is OptionScope, "Raw evidence requires a verified option scope")
        check(type(self.source) is str and 0 < len(self.source) <= 128 and self.source.strip() == self.source,
              "Raw evidence source is required")
        check(type(self.raw_payload) is bytes and 0 < len(self.raw_payload) <= 8 * 1024 * 1024,
              "Raw evidence must contain at most 8 MiB of native bytes")
        check(self.native_event_id is None or (type(self.native_event_id) is str
              and 0 < len(self.native_event_id) <= 128 and self.native_event_id.strip() == self.native_event_id),
              "Invalid native event identity")


OptionEventHandler = Callable[[OptionRawEvent], Awaitable[None]]
