# Native option dispatch recovery

An accepted group, a prepared native order ID and a socket send are separate facts.
An unresolved request keeps its original command, native preparation and idempotency
identity. Receipt recovery never sends or cancels an order.

Runner first returns an existing verified receipt. For IB PAPER on a newer verified
connection to the same account/profile, it can collect native working orders,
completed orders and executions. A matching parent is decoded using the original
order/leg validation and its actual executions, then retained as the original receipt.

Absence requires more than an empty current order list. All three native downloads
must finish on the current connection for the original API client/account. The
expired attempt must predate that connection. A completed parent with a separately
returned execution before the original attempt must establish overlap with IB's
current-day completed-order window. Missing end markers, missing overlap, another
account/client or ambiguous native identities leave the result unknown.

For new failures before a submission gate is consumed, Runner cancels the gate under
its lock before recording that observation. A queued worker cannot consume it later.
A consumed gate can never produce this proof.

`broker_option_no_effect` retains the exact command/native/preparation hashes and
the original observations as an additive recovery fact. It does not replace the
UNKNOWN attempt, invent a broker cancellation, create a fill or discard a prepared
native ID. Orders independently verifies the proof, expiry and absence of native
financial effects under its account transaction before returning a group to its
existing unsent recovery path. Real fills/status/order ownership always prevent it.

The native recovery worker performs these steps automatically through existing
authenticated service APIs. No manual account reconciliation, financial SQL edits,
new MCP action or renewed trading authorization is introduced. Risk, market source
clocks, ownership and the atomic final-send authority remain unchanged.
