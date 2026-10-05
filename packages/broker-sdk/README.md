# algo-trader Broker SDK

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

`OptionCapabilities` separately describes discovery, feeds, Greeks, each history
kind, lifecycle, exercise, account permissions, calendar and route/structure
certification. `IMPLEMENTED` and `FIXTURE_VERIFIED` cannot authorize Paper/Live
entry. Evidence, exact scope, validity and environment-specific certification
are required; adapters and the runner must also revalidate live state at dispatch.

