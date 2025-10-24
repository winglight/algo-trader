# Optimizer Benchmark Baseline

This benchmark captures representative optimizer workloads to provide a baseline for later comparisons (stage E). The
utility scripts now prepare staging DOM samples, generate environment overrides, and emit richer metrics (Top-N,
best-combination parity, chunk success/failure counts) so that threaded backends can be validated against the
historical single-batch implementation.

## Staging preparation

1. Generate the DOM snapshots and staging environment overrides:

   ```bash
   python scripts/prepare_staging_optimizer_inputs.py --overwrite \
     --symbol ES-STAGING --points 7200 --frequency-seconds 1 \
     --backend thread --max-workers 6 --worker-concurrency 2 \
     --vector-target-mb 768 --vector-max 96 --topk-limit 40 \
     --chunk-threshold 256 --chunk-size 128
   ```

   The command writes Parquet snapshots under `data/market-data/dom/` and produces
   `config/optimizer_service.staging.env` with the target thread backend, batch limits, and staging Redis channels.

2. Run the benchmark with staging parameters and enable baseline comparison:

   ```bash
   python scripts/run_optimizer_benchmark.py \
     --execution-backend thread \
     --execution-max-workers 6 \
     --worker-concurrency 2 \
     --vector-batch-target-memory-mb 768 \
     --vector-batch-max-combinations 96 \
     --topk-summary-limit 40 \
     --chunk-combination-threshold 256 \
     --chunk-max-combinations 128 \
     --compare-baseline
   ```

   Passing `--compare-baseline` executes a second run with chunking disabled, allowing the script to assert that the
   staging Top-N list and best combination match the legacy single-batch results.

## Baseline Configuration

- **Benchmark timestamp**: 2025-10-23T12:48:34.554034+00:00
- **Scenario coverage**:
  - `small-grid`: 20 parameter combinations (non-chunked)
  - `chunked-grid`: 500 parameter combinations (chunk mode active above the 400 combination threshold)
- **Market data length**: Not applicable (the `SimpleOptimizerEngine` evaluates combinations without historical price input).
- **Optimizer settings**:
  - `chunk_combination_threshold`: 400
  - `chunk_max_combinations`: 200
- **Hardware snapshot**:
  - Platform: Linux-6.12.13-x86_64-with-glibc2.39
  - Processor: x86_64 (3 logical CPUs available)
  - Python: 3.12.10
  - Total/available memory: unavailable in container (psutil not installed)

## Measurement Results

| Scenario      | Runtime (s) | Peak Memory (MiB) | Combinations | Chunk Mode | Top-N | Chunk Success/Total |
|---------------|-------------|-------------------|--------------|------------|-------|---------------------|
| small-grid    | 0.0512      | 0.010             | 20           | No         | 0     | –                   |
| chunked-grid  | 0.0622      | 0.396             | 500          | Yes        | 0     | 4/4                 |

Values are measured with `tracemalloc` while running the benchmark script. The synthetic parameter space used for the
baseline relies on the lightweight `SimpleOptimizerEngine`, hence the Top-N list is empty; more complex backtest
scenarios populate the `top_combinations` array in the generated JSON. For chunked workloads the script reports the
number of successful chunks versus the total chunk target and prints the baseline parity summary directly to the
console output.

## Raw Data

- JSON snapshot: [`data/benchmarks/optimizer_benchmark_20251023T124834Z.json`](../../data/benchmarks/optimizer_benchmark_20251023T124834Z.json)
- Reproduction command: `python scripts/run_optimizer_benchmark.py --compare-baseline`

The JSON file preserves the complete measurement payload for future comparisons, including the Top-N entries,
best-combination summary, chunk statistics, and the optional baseline comparison block.
