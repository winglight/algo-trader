# Strategy Telemetry Runtime Notes

The DOM runtime telemetry service stores a bounded log buffer (`max_logs`) for
both the global session and each phase that a strategy reports. Operators
should treat the buffer as a flight-recorder: once it fills up, older messages
are evicted, so every log entry needs to describe a concrete action the
strategy took.

## Candle subscription strategies

Candle-based strategies split their runtime instrumentation across the
following phases:

- **Aggregation phase** – now only emits logs when a strategy provides a
  summary via the `_format_unified_candle_log` hook. The base implementation
  returns `None`, so there is no automatic "one log per bar" entry; strategies
  that need bar-level visibility should return a message/details payload with
  whatever context is useful (for example bar close, end time, custom signal
  annotations, etc.).
- **Dispatch phase** – now only logs when a candle dispatch triggers actual
  execution work (queued orders or signals). The log entry
  `"Dispatching candle with queued orders"` includes the bar context along with
  queued order counts and the side/quantity of the most recent order so it is
  immediately clear what action was taken.

Because aggregation details live in the aggregation phase, the dispatch log
buffer remains focused on execution events, preserving space for order flow
and preventing per-bar noise from pushing out actionable diagnostics.
