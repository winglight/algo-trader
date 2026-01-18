# Optimizer Service Operations Playbook

This playbook walks through the complete workflow for installing the optimizer
service, preparing the runtime configuration, and executing an optimization
plan until you obtain the highest-scoring parameter combination. Each section
maps to an actionable step so that operators can follow along on the command
line or by using the service's FastAPI UI.

---

## 1. Workflow goals at a glance

1. Install Python dependencies plus optional GPU libraries on the chosen
   platform.
2. Generate and customise the optimizer environment file so credentials,
   market-data paths, queue channels, and concurrency knobs are defined.
3. (Optional) Enable multi-worker execution and GPU acceleration before
   starting the service.
4. Launch the FastAPI application via CLI, confirm the runtime banner, and make
   sure the DOM data directory is reachable.
5. Use the FastAPI web page or `curl` to create, run, and monitor an optimizer
   plan.
6. Retrieve the final report and confirm the top parameter set that maximises
   the objective metric.

---

## 2. Prerequisites

### 2.1 Hardware sizing and worker recommendations

| Host profile | Example hardware | Queue workers | Execution workers | Notes |
| ------------ | ---------------- | ------------- | ----------------- | ----- |
| Lightweight dev | 4 vCPUs / 16 GB RAM | `1` | `2` (thread backend) | Baseline values from the generated env file are sufficient for debugging runs. |
| Mid-size workstation | 8 vCPUs / 32 GB RAM | `2` | `4` (thread backend) | Keeps one queue worker per 4 cores while leaving headroom for the FastAPI event loop. |
| High-end server | ≥16 vCPUs / 64 GB RAM | `3` | `8` (process backend) | Increase queue concurrency cautiously—each worker loads market data and should match available RAM/IO bandwidth. |

`Queue workers` corresponds to `OPTIMIZER_WORKER_CONCURRENCY`, while
`Execution workers` maps to `OPTIMIZER_EXECUTION_MAX_WORKERS`.

**Tip:** always monitor CPU and memory usage during the first full run. If the
system remains underutilised, gradually raise the execution workers (per task
parallelism) before increasing queue consumers (per-plan parallelism).

### 2.2 Software prerequisites (all platforms)

1. Python 3.10+ with `pip` and `venv`.
2. Git, Redis, and MariaDB endpoints reachable using the URLs that will be
   specified in the environment file.
3. DOM market data staged under `data/market-data/dom` (or another directory
   referenced by `OPTIMIZER_MARKET_DATA_ROOT` and
   `OPTIMIZER_MARKET_DATA_DOM_SUBDIR`).

Create a dedicated virtual environment and install the base dependencies:

```bash
python -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -r requirements.txt
```

### 2.3 Optional GPU stack

The optimizer automatically switches to CuPy/Numba when GPU support is enabled
and the libraries are available. Use the instructions below to prepare each
platform.

#### Windows 11/10 with NVIDIA GPUs

1. Install the latest NVIDIA Game Ready or Studio driver that matches your
   GPU.
2. Install CUDA Toolkit 12.x (matching the driver) and select the default
   components; this provides `nvcc`, CUDA runtime, and cuBLAS/cuDNN binaries.
3. Install [Microsoft Visual C++ Build Tools](https://visualstudio.microsoft.com/visual-cpp-build-tools/)
   for Python package compilation.
4. Activate the project virtual environment and install GPU wheels:

   ```powershell
   pip install cupy-cuda12x numba
   ```

5. Validate GPU visibility:

   ```powershell
   python - <<'PY'
   import cupy
   print("CUDA devices:", cupy.cuda.runtime.getDeviceCount())
   PY
   ```

   A non-zero device count confirms the CUDA stack is usable. If the call
   fails, re-run the CUDA installer and ensure that the `CUDA_PATH` environment
   variable is set.

#### macOS 13+ (Apple M-series GPUs)

1. Install Xcode Command Line Tools: `xcode-select --install`.
2. Install [Homebrew](https://brew.sh) and then the OpenMP runtime used by
   NumPy: `brew install libomp`.
3. Create/activate the Python virtual environment and install Metal-backed
   CuPy and Numba (Numba provides CPU JIT, CuPy handles GPU arrays):

   ```bash
   pip install cupy-metal numba
   ```

4. Validate the Metal backend:

   ```bash
   python - <<'PY'
   import cupy
   arr = cupy.ones((4, 4))
   print("Backend:", cupy.get_array_module(arr).__name__)
   PY
   ```

   The output should include `cupy`, indicating that GPU-backed arrays are in
   use. Note that Numba's CUDA APIs are not available on macOS; CuPy's Metal
   backend alone enables the optimizer's GPU code path.

---

## 3. Environment configuration

### Step 1 – Generate the optimizer env file

Run the helper script to create `config/optimizer_service.env` with sensible
defaults for your machine:

```bash
python scripts/env/generate_optimizer_env.py --output config/optimizer_service.env --overwrite
```

The script composes values from `.env.example` and writes the optimizer-specific
settings, including queue policy, Redis/MariaDB endpoints, and market-data
paths. Edit the generated file to match your infrastructure (hostnames,
credentials, etc.).

### Step 2 – Populate required keys

Double-check the following keys in `config/optimizer_service.env`:

- `REDIS_URL`, `MARIADB_URL`: point to running services accessible from the
  optimizer host.
- `OPTIMIZER_MARKET_DATA_ROOT`, `OPTIMIZER_MARKET_DATA_DOM_SUBDIR`: point to the
  directory containing DOM Parquet files.
- `OPTIMIZER_PROGRESS_CHANNEL`, `OPTIMIZER_RESULT_CHANNEL`: ensure they match
  the channels consumed by any downstream UI components.
- `OPTIMIZER_QUEUE_*` settings: keep defaults unless your queue backend has a
  different visibility timeout policy.

Export the configuration before running any command that imports the optimizer
service:

```bash
set -a
source config/optimizer_service.env
set +a
```

On Windows PowerShell:

```powershell
Get-Content config/optimizer_service.env | foreach {
  if ($_ -match '^#' -or $_ -eq '') { return }
  $name, $value = $_ -split '=', 2
  setx $name $value
}
```

Restart the shell after running `setx` so the variables are picked up.

### Step 3 – Optional: adjust worker concurrency

If the default worker counts do not match your hardware, update the following
variables in the env file:

- `OPTIMIZER_WORKER_CONCURRENCY`: number of queue workers pulling plans.
- `OPTIMIZER_WORKER_POLL_INTERVAL`: delay (seconds) between queue polls.
- `OPTIMIZER_EXECUTION_BACKEND`: `synchronous`, `thread`, `process`, or `dask`.
- `OPTIMIZER_EXECUTION_MAX_WORKERS`: size of the per-plan execution pool.

The CLI startup banner reflects these values, making it easy to confirm the
configuration after launching the service.

### Step 4 – Optional: enable GPU execution

1. Ensure the GPU libraries from §2.3 are installed.
2. Set `OPTIMIZER_ENABLE_GPU=true` in `config/optimizer_service.env`.
3. Start the service (next section) and verify the runtime banner prints
   `gpu=enabled`. If CuPy cannot initialise, the optimizer automatically falls
   back to NumPy, so investigate missing dependencies if you still see
   `gpu=disabled`.

---

## 4. Launching the optimizer service

With the environment variables exported, start the service:

```bash
PYTHONPATH=src python -m optimizer_service.cli --host 0.0.0.0 --port 8001
```

The CLI prints a three-line banner summarising the backend, scheduler, worker
count, GPU state, batch estimate, and Top-N limit before binding Uvicorn on the
specified port. Keep this terminal running while you submit plans.

Verify access to the FastAPI UI by visiting `http://localhost:8001/docs`. The UI
exposes every endpoint required to create and run optimizer plans, and it will
reuse the schema metadata embedded in the runtime banner.

---

## 5. Executing an optimizer plan end-to-end

### Step 5.1 – Inspect DOM coverage (CLI)

Before submitting a plan, confirm that DOM snapshots are available:

```bash
PYTHONPATH=src python -m optimizer_service.cli --dom-coverage BTCUSDT --dom-limit 3
```

The JSON output lists recent DOM files for the symbol and mirrors the schema
version used in plan reports, ensuring data readiness.

### Step 5.2 – Create a plan (UI or API)

**Using the FastAPI page:**

1. Open `POST /optimize/plans` in the `/docs` interface.
2. Click "Try it out" and paste a payload similar to:

   ```json
   {
     "name": "btc-grid-4h",
     "symbol": "BTCUSDT",
     "algorithm": "grid",
     "base_metrics": ["obi5", "ofi"],
     "feature_metrics": ["stacking", "sweep"],
     "parameters": {
       "objective": "sharpe",
       "parameter_space": {
         "base": {
           "lookback_minutes": [120, 240, 360],
           "threshold": [0.1, 0.15]
         },
         "features": {
           "enable_depth": [true, false]
         }
       }
     },
     "start_date": "2023-01-01",
     "end_date": "2023-03-31",
     "frequency_minutes": 240,
     "iterations": 200
   }
   ```

3. Execute the request and note the returned `plan.id`.

**Using `curl`:**

```bash
curl -X POST http://localhost:8001/optimize/plans \
  -H "Content-Type: application/json" \
  -d @plan.json
```

Where `plan.json` contains the same payload shown above. The API validates the
plan and returns an identifier you will use in subsequent steps.

### Step 5.3 – Run the plan

Trigger execution using the plan identifier:

```bash
curl -X POST http://localhost:8001/optimize/plans/<PLAN_ID>/run
```

The response contains both the plan metadata and the first report snapshot. The
service internally builds an `OptimizerJobRequest`, submits it to the worker
pool, and persists the resulting report with the same Top-N limit configured in
the environment.

### Step 5.4 – Track execution progress (optional)

- Poll `GET /optimize/plans/<PLAN_ID>` to view status flags such as
  `is_active` and `last_run_at`.
- Query `GET /optimize/plans/<PLAN_ID>/reports` to list all stored reports
  ordered by completion time.
- Consume progress messages from `OPTIMIZER_PROGRESS_CHANNEL` if you have a UI
  or dashboard wired to Redis pub/sub.

### Step 5.5 – Validate the results

1. Download the latest report:

   ```bash
   curl http://localhost:8001/optimize/plans/<PLAN_ID>/reports | jq '.["reports"][0]'
   ```

2. Inspect the `report.top_combinations` array. Entries are sorted by the
   configured objective (e.g. Sharpe ratio), so the first element represents the
   highest-scoring parameter set.
3. Record the `metrics` and `parameters` fields from that entry—these are the
   values you should deploy.
4. Verify the `compatibility.schema` and `top_limit` fields match the runtime
   banner so downstream consumers decode the payload correctly.

If the output does not contain `top_combinations`, ensure the plan payload
included a valid parameter grid and that `OPTIMIZER_TOPK_SUMMARY_LIMIT` is set
high enough to retain the best scores.

### Step 5.6 – Iterating on concurrency and GPU (optional)

- Increase `OPTIMIZER_EXECUTION_MAX_WORKERS` by one step and re-run the plan; if
  the completion time decreases without saturating CPU, keep the higher value.
- Toggle `OPTIMIZER_ENABLE_GPU` and rerun the plan with a small iteration count
  to confirm the GPU pipeline produces identical `top_combinations` while
  reducing runtime.
- When GPU mode is active, monitor GPU memory usage (e.g. `nvidia-smi` on
  Windows/Linux or `powermetrics` on macOS) to ensure batch sizes fit in VRAM.

---

## 6. Troubleshooting checklist

| Symptom | Possible cause | Resolution |
| ------- | -------------- | ---------- |
| Startup banner shows `gpu=disabled` after enabling the flag | CuPy/Numba missing or GPU driver not initialised | Reinstall GPU wheels (`cupy-cuda12x` or `cupy-metal`) and confirm device visibility using the validation snippets from §2.3. |
| Plan run returns HTTP 400 with "PyArrow is required" | `pyarrow` not installed | Install `pyarrow` into the virtualenv: `pip install pyarrow`. |
| Reports contain zero `top_combinations` | DOM data unavailable or `iterations` too low | Verify DOM coverage with the CLI (`--dom-coverage`) and increase plan iterations to test more parameter combinations. |
| Queue workers idle despite available tasks | `OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT` too high or insufficient worker concurrency | Lower the visibility timeout and raise `OPTIMIZER_WORKER_CONCURRENCY` within the recommended envelope from §2.1. |

Once the above steps are complete, you will have a repeatable process for
running optimizer plans with multi-worker and GPU acceleration configured upfront
and a clear method to validate that the highest-performing parameter set has
been captured in the report payload.
