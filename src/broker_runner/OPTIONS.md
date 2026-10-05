# Options Runner read boundary

`/broker/options/v1` is a private service API, separate from the legacy broker routes. All requests use closed `options/1.0` DTOs from `algo-trader-broker-sdk`; all monetary values are decimal strings. The shared `BrokerRunnerClient` has typed methods for every read route and never falls back to the legacy float/symbol endpoints.

## Identity and deployment prerequisites

- Enable the existing database profile registry with its verified account binding and an explicit active profile in Redis. Missing registry, account verification, selection or switch-gate evidence fails closed.
- Configure `BROKER_RUNNER_ACCOUNT_HMAC_KEY` explicitly. Do not derive options financial identity from the rotating credential encryption key. This stable HMAC key must survive profile recreation, runner restart and credential-key rotation. Changing it requires a controlled account-identity migration; deleting identity/history rows is not a reset procedure.
- Apply the `ATI_OPTIONS_V9_RUNNER_CONTEXT` schema block in `data/algo_trader.sql` (also shipped in the public installer). Identity is unique per broker/environment/native-account hash. No raw native account reference is stored in these tables or returned by the API.
- Inject distinct per-service bearer credentials through `ATI_OPTIONS_SERVICE_TOKENS`. The caller's role comes from its credential, never from caller-supplied headers or JSON. The client must explicitly receive its own `options_service_token`.
- The active adapter must explicitly declare and implement the optional `options/1.0` extension. Legacy `supports_options` or method existence alone does not enable this API or certify trading.

## Read flow

1. Account, Orders or Market calls `establish_option_context(OptionContextRequest)`, specifying broker/environment, profile ID, verified profile-account alias and profile revision from the existing account-management registry.
2. Runner matches fresh native account identifiers from the connected adapter to that verified binding. It never chooses the first returned account. It maps the match to a durable stable account ID and acquires the connection generation under an account row lock.
3. Every subsequent request carries the returned scope: stable execution-target hash, account, environment, profile and expected generation. Runner checks local connection state, current Redis selection, switch gate, profile revision and the durable generation before and after each read. Reconnect events invalidate in-flight reads even when the adapter reuses a timestamp.
4. Runner supplies `OptionVerifiedAccount` to the adapter internally. Native account references cannot be injected by HTTP callers. The adapter must bind requests using this verified mapping.
5. Repeating the same active connection returns the same generation; replacing the process, profile or connection increments it. A retired connection cannot reclaim a newer generation. Late shutdown of the old process cannot retire its replacement.

| POST suffix | Client method | Allowed services |
|---|---|---|
| `/context` | `establish_option_context` | Account, Orders, Market |
| `/guard` | `guard_option_context` | Account, Orders, Market |
| `/capabilities` | `option_capabilities` | Account, Orders, Market |
| `/account/permissions` | `option_account_permissions` | Account |
| `/account/state` | `option_account_state` | Account |
| `/contracts/query` | `list_option_contracts` | Market |
| `/contracts/qualify` | `qualify_option_contracts` | Market |
| `/snapshots` | `option_snapshot` | Market |
| `/history` | `option_history` | Market |
| `/reconciliation` | `reconcile_options` | Account, Orders |
| `/lifecycle/query` | `option_lifecycle_events` | Account |

Responses are revalidated at both ends. Contract economic hashes and query filters must match; qualification accounts for every requested contract; snapshots account for each contract exactly once as quoted or missing and preserve the requested feed. History preserves data kind, contract set, time bounds and feed. Missing lifecycle evidence remains incomplete. These checks do not replace Market's executable-price freshness, calendar or entitlement gates.

The account evidence routes preserve full contracts, raw carrying-cost units, native buying-power fields and lifecycle correction lineage. Account performs exact normalization and reconciles against Orders ownership. The adapter must retain raw references/hashes and report independent completeness of positions, orders, executions and lifecycle activity.

This slice implements identity, generation and read transport, including application startup/shutdown wiring and Account financial collector integration. Order preview/submission/replacement, stream leases, durable execution/event correlation, Orders ownership HTTP and vendor extensions remain separate work packages. Synthetic adapter tests are fixture evidence only; no broker or account is certified by these tests.
