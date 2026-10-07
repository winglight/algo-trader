# Option Guardian foundation

`OptionProtectionRepository` owns `option_protection_session` and immutable
`option_protection_command` receipts. Apply `ATI_OPTIONS_V9_PROTECTION` after
the shared exposure schema; the public installer contains the same block.

`OptionGuardian.prepare` is an internal Risk entry point for a server-verified
`ExposureRequest` and frozen `OptionExecutionSpec`. It obtains the actual Orders
writer lease, then commits the existing shared-account HELD reservation,
PREPARED session, request receipt and Risk outbox in one Risk transaction.
It does not expose a balance/plan installation API to callers. A round has one
session; retrying the original command returns the original receipt. An Orders
lease acquired before a failed Risk transaction does not reserve money or send
an order.

Protection controls use the dedicated service credentials:

| Path under `/internal/options/v1/protection-sessions/{id}` | Caller | Behavior |
| --- | --- | --- |
| GET | Options, Orders | Complete scoped session, frozen plan and health reasons |
| POST `/tighten` | Options | CAS; only increases effective signed stop; retained reason/receipt |
| POST `/close-requests` | Options | 202 durable request; one accepted pending intent, all triggers retained |

The shared `OptionProtectionClient` carries full context, exact decimal strings
and stable command IDs without automatic write retries. Controls cannot change
the plan, actual legs, epoch, broker group or permit. A close request is not a
submitted order or evidence of a fill.

The existing Risk application installs the repository and Guardian. Setting
`RISK_OPTIONS_GUARDIAN_ENABLED=true` (or the corresponding injected resource)
starts its independent five-second lease loop. It discovers Orders through the
existing service registry with the explicit Risk credential. The loop reads
persisted active sessions, renews Orders' 15-second writer leases, and stops
before clients/database shutdown. It does not call Options or Studio. Missing
credentials/discovery cannot create writer authority. The switch is off by
default and does not enable an account or certify an adapter.

A replacement process has a new instance ID. Orders prevents takeover while
the previous lease is active and advances epoch after expiry. The replacement
records RECOVERING and retains the prior stop and pending close intent; no new
broker group is created. Neither lease expiry nor process shutdown releases
money or marks a session CLOSED.

Current preparation records `PROTECTION_INPUTS_REQUIRED`: actual Orders facts,
Account/Market input consumption, exit evaluation, permit/dispatch and terminal
reconciliation are subsequent R02/O01 work. This foundation alone is not an
entry readiness proof. No production reservation endpoint or broker writer is
enabled by this stage. The MariaDB/HTTP flow uses explicit synthetic execution
context and estimate inputs; it is not Paper/Live certification.
