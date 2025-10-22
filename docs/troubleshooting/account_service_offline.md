# Account service offline warnings

When the account microservice becomes unreachable, the server falls back to a
static payload for the summary, positions, and subscription endpoints. The
first request that hits the fallback emits a warning log with the
`account_service.warning` context so operators can see why the service is
offline.

Subsequent fallback requests reuse the cached warning state and do **not**
repeat the warning log. This keeps the log volume manageable while the service
remains down. Once the account service responds again, a single warning log is
written to indicate the warning has been cleared and the service is healthy.

If you rely on alerting, keep listening for the warning message to appear. It
will still fire exactly once when the service goes offline and once when it
recovers.

When timeouts or 5xx errors occur the server now invalidates its cached
account service client and forces a fresh discovery pass on the next request.
This rebuild is logged with the same warning key so operators can confirm the
client was refreshed before the system attempts to talk to the new endpoint
again.
