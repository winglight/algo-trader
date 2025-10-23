# Optimizer Benchmark Baseline

This benchmark captures representative optimizer workloads to provide a baseline for later comparisons (stage E).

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

| Scenario      | Runtime (s) | Peak Memory (MiB) | Combinations | Chunk Mode |
|---------------|-------------|-------------------|--------------|------------|
| small-grid    | 0.0519      | 0.011             | 20           | No         |
| chunked-grid  | 0.0651      | 0.330             | 500          | Yes        |

Values are measured with `tracemalloc` while running the benchmark script.

## Raw Data

- JSON snapshot: [`data/benchmarks/optimizer_benchmark_20251023T124834Z.json`](../../data/benchmarks/optimizer_benchmark_20251023T124834Z.json)
- Reproduction command: `python scripts/run_optimizer_benchmark.py`

The JSON file preserves the complete measurement payload for future comparisons.
