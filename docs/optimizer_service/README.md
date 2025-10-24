# Optimizer Service Runtime Reference

This document highlights recent runtime enhancements for the optimizer service and
summarises the configuration knobs that control batch execution and response
payloads.

## Startup banner and runtime diagnostics

Starting the FastAPI application or invoking the CLI now prints a concise
runtime banner. The banner surfaces the following context so that operators can
validate the deployment quickly:

- The selected execution backend, scheduler and worker count, including whether
  GPU execution is enabled.
- The estimated batch capacity derived from `OPTIMIZER_CHUNK_MAX_COMBINATIONS`
  and `OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS`, paired with the configured
  memory target (`OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB`).
- The active Top-N limit (from `OPTIMIZER_TOPK_SUMMARY_LIMIT`) together with the
  response schema identifier (`optimizer-plan-report.v2`).

The banner appears in the application logs during startup and on `stderr` when
running `python -m src.optimizer_service.cli --dom-coverage …`, making it easy
for both service operators and data consumers to inspect the runtime profile.

## Configuration highlights and recommended values

| Environment variable | Description | Recommended baseline |
| -------------------- | ----------- | -------------------- |
| `OPTIMIZER_EXECUTION_BACKEND` | Execution backend used by grid search (e.g. `synchronous`, `thread`, `process`, `dask`). | `synchronous` for single-host deployments; switch to `thread`/`process` when CPU saturation is observed. |
| `OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB` | Desired memory budget (MiB) for vectorised backtests; influences the computed batch size. | `1024` (1 GiB) for most workloads; lower this value if worker hosts have limited RAM. |
| `OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS` | Hard ceiling for the number of parameter combinations per batch. Set to an empty string to disable the cap. | `128` keeps batches responsive on commodity hardware. |
| `OPTIMIZER_TOPK_SUMMARY_LIMIT` | Maximum number of combinations returned via `top_combinations`. | `50` balances response size and visibility; tighten for memory-constrained clients. |

These settings work together: the batch estimator honours both the memory budget
and the explicit combination ceiling, while the Top-N limit controls the volume
of combinations exposed over the API and CLI.

## API and CLI payload updates

- All plan report payloads now advertise the schema identifier
  `optimizer-plan-report.v2` via a `meta` block. The block also echoes the
  service version (when available) and the configured Top-N limit so that
  downstream consumers can detect capability changes.
- The normalised report body (`report.report`) always includes
  `top_combinations` and `combinations_uri` keys, even when the values are empty
  or unavailable. The `compatibility` marker inside the report summarises the
  minimum client revision that understands these fields.
- CLI responses produced by `--dom-coverage` embed the same schema version and
  compatibility hints in each entry, ensuring parity with the HTTP API for
  automation workflows.

Clients pinned to older schemas can check the `meta.schema_version` or
`report.compatibility` values to decide whether they need to upgrade.
