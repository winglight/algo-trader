# algo-trader Broker SDK

Vendor-neutral protocol, DTOs, validation helpers and contract assertions used by
algo-trader broker adapters. The package deliberately has no dependency on the
algo-trader core application or on a broker vendor SDK.

Protocol compatibility is declared through `BrokerAdapterManifest.protocol_version`.
The 1.x line uses opaque string adapter order and execution identifiers.

