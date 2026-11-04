# ATI Algotrading System · Broker SDK

Vendor-neutral protocol, DTOs, validation helpers and contract assertions used by
algo-trader broker adapters. The package deliberately has no dependency on the
algo-trader core application or on a broker vendor SDK.

Protocol compatibility is declared through `BrokerAdapterManifest.protocol_version`.
The 1.x line uses opaque string adapter order and execution identifiers.
# Independent options extension

`BrokerOptionsExtension` is an optional `options/1.0` interface implemented by an
existing adapter instance. The legacy `BrokerAdapter` interface is unchanged.
Adapters opt in with `BrokerCapabilities.options_protocol_version`; the legacy
manifest wire omits this field when it is unset. A method or `supports_options`
flag alone never enables the extension.

Use `option_from_payload` for every options request and response. It recursively
rejects unknown fields, missing execution context, floats, coercion, noncanonical
Decimal strings, invalid leg ratios and binding scope mismatches. The old
`dataclass_from_payload` is intentionally not used for this protocol. Transport
DTOs remain standard-library dataclasses; the broker SDK has no dependency on
the private shared SDK, Pydantic, or vendor SDKs.

`option_contract_id(OptionContractKey)` computes the V9.2 economic identity from
the fixed key fields using only the standard library. Runner's existing shared
schema validation independently checks the resulting hash; native symbols and
asset IDs remain broker bindings rather than economic identities.

`OptionHistoryRequest.timeframe` is an additive field defaulting to `1Min`.
It uses canonical provider-neutral interval labels (minute/hour/day/week/month)
and applies to BAR requests. History intervals are `[time_from, time_to)`;
adapters translate a vendor's inclusive upper bound. Page exhaustion and
time-series coverage remain separate response fields.

`OptionCapabilities` separately describes discovery, feeds, Greeks, each history
kind, lifecycle, exercise, account permissions, calendar and route/structure
certification. `IMPLEMENTED` and `FIXTURE_VERIFIED` cannot authorize Paper/Live
entry. Evidence, exact scope, validity and environment-specific certification
are required; adapters and the runner must also revalidate live state at dispatch.

Native acquisition is separate from financial interpretation. The extension's
`read_option_activity_page(OptionActivityScanPage)` returns an immutable
`OptionRawActivityPage` with its captured scope/query and original bytes; the
host persists it before calling `index_option_activity_page`. The latter returns
at most 100 `OptionActivitySpan` entries and the full last ID as continuation.
Spans are UTF-8 byte offsets into the retained response, not reserialized JSON.
Only an empty page ends pagination, and pagination alone is not reconciliation.
The host owns durable cursors, overlap scheduling and source-completeness policy.

`read_option_order_evidence(OptionNativeOrderQuery)` returns original scoped order
bytes for independently checking a retained activity. A decoder may request that
proof through its optional `OptionOrderResolver`; it must not fabricate a native
order from a symbol. Explicit non-option classification uses
`OptionNonOptionActivity`. `OptionNativeExecution.origin`, when available, carries
the actual native order/asset/symbol/source for the Orders financial authority to
verify cross-source references. The adapter preserves the complete native
execution ID and never chooses a replacement financial identity itself.
