# Retained log queries

The administrator Logs summary API (`GET /system/logs?summary_only=true`)
includes the selected module's current `.log` plus native
`TimedRotatingFileHandler` date-suffixed backups. This does not extend retention
or recover deleted files. The shared SDK remains current-file-only unless
explicitly opted in. Legacy non-summary responses and SSE remain current-only.

## Bounded scans and the all-modules view

Each summary request shares a budget across all selected modules: **256 physical
files (at most 32 per module, opened and closed one module at a time), 32 MiB of frozen file sizes, 4,096 directory entries**; an individual
record is at most 1 MiB. Hardlinks are deduplicated within a source; repeated real
messages are not removed. Symlinks and nonregular files are rejected. No
compressed archives or arbitrary prefix-matching files are scanned.

A normal five-module installation with seven daily backups plus one active file
each has 40 files and fits the file budget. Requests above the global or
per-module budgets return **HTTP 413 `log_query_scan_limit`**, not an empty page
or a misleading partial total. To reduce an all-modules request, select a single module using the **Module** dropdown in Logs and apply the
filters again (equivalent API: `module=strategy_spec_service`). Each eight-file
module fits the file budget, provided it also fits the byte and directory-entry
budgets. Pagination limits response size, not the scan budget.

**Narrowing the time range does not reduce physical scanning.** File suffixes
use the logger's local timezone and cannot safely stand in for record timestamps.
Filtering, ordering, total count, and pagination use parsed record timestamps
only after the bounded scan. If even one module exceeds the byte/file/record
budget, this API intentionally refuses the query; an administrator must use
existing operator-managed archive/log export facilities outside this UI. Do not
delete logs or increase permissions merely to make the query pass. This change
does not add an unbounded archive export or a date-partition selection control.

A concurrent rename before files can be opened returns a retryable 409
`log_query_source_changed`; permission/path validation failures are not bypassed.
Signed detail IDs use module-bound content fingerprints, so after a rename the
same record can be located in allowed retained files without trusting an obsolete
line number. Detail and list share the allowed-file enumeration and size limits.

## Verification

Synthetic tests cover a real `TimedRotatingFileHandler.doRollover()` through list,
signed ID, and redacted details; same-line replacement after rename; timezone,
filters, pagination and empty pages; authentication; symlinks; file/byte/record
limits; five modules with seven backups and single-module recovery; and no
archived replay through the current-file SSE cursor. No production data or trading
operations are needed for these tests.
