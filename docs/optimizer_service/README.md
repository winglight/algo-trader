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
running `PYTHONPATH=src python -m optimizer_service.cli --dom-coverage …`, making it easy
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

## Local validation matrix

The following combinations cover the most common configuration questions when
operating the CLI locally. Each scenario records the environment overrides and
the expected banner to confirm that scheduling knobs are wired correctly.

| Scenario | Overrides | Expected banner summary |
| -------- | --------- | ----------------------- |
| Baseline sanity check | _(none)_ | `backend=synchronous`, `workers=3`, `gpu=disabled`, estimated batch `<=128`, Top-N `50`.【e7f71d†L3-L6】 |
| GPU toggle smoke test | `OPTIMIZER_ENABLE_GPU=1` | Same as baseline but with `gpu=enabled` to verify GPU mode is advertised in the banner.【4404e6†L3-L6】 |
| Memory/batch throttling | `OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB=256`, `OPTIMIZER_CHUNK_MAX_COMBINATIONS=64`, `OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS=32` | Banner reports a `<=32` batch cap and a reduced Top-N limit of `32`, confirming both constraints are enforced.【3fbd3e†L3-L6】 |
| Threaded backend with unbounded vector batches | `OPTIMIZER_EXECUTION_BACKEND=thread`, `OPTIMIZER_EXECUTION_MAX_WORKERS=6`, `OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS=none` | Banner switches to `backend=thread`, raises worker count to `6`, and marks `vector_max=unbounded` with the batch estimator capped by `chunk_max=200`.【cf1e07†L3-L6】 |

Record the outcome of these runs whenever deployment parameters change so that
future adjustments (e.g. raising the worker pool size) have a baseline for
comparison.

### CLI usage example

Run the following command from the repository root to inspect DOM coverage and
emit the diagnostics banner:

```bash
PYTHONPATH=src python -m optimizer_service.cli --dom-coverage --dom-limit 0
```

The command prints the runtime banner to `stderr` followed by the JSON coverage
payload on `stdout`. With no DOM snapshots on disk the coverage payload is an
empty list, matching the examples captured above.【e7f71d†L3-L6】
