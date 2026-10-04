# Scripts Directory

This directory contains utility scripts for the Algo Trader project, organized by function.

## Directory Structure

### 1. Environment (`scripts/env/`)
Scripts for generating configuration and environment files.
- `generate_*.py`: Generate specific service environment files (e.g., account, market_data).
- `generate_all_envs.sh`: Master script to generate all environment files.
- `_env_shared.py`: Shared utilities for environment generation.

### 2. Deployment (`scripts/deploy/`)
Scripts for building, pushing, and deploying Docker images and services.
- `build_and_push_*.sh`: Build and push Docker images.
- `update_dockerfiles.py`: Update Dockerfiles with new base image versions.

### 3. Execution (`scripts/run/`)
Scripts for running services locally or in specific modes.
- `backend.sh`: Control script for backend services (start, stop, restart).
- `frontend.sh`: Frontend development and build script.
- `run_local_compose.sh`: Run the full stack locally using Docker Compose.

### 4. Data Operations (`scripts/data/`)
Scripts for data management, backfilling, and verification.
- `run_backfill.py`: Backfill historical data.
- `verify_*.py`: Verify data integrity and coverage.
- `check_mariadb_connection.py`: Check database connectivity.

### 5. Debug & Test (`scripts/debug/`)
Scripts for debugging, testing, and benchmarking.
- `debug_*.py`: Debugging helpers for contracts, paths, etc.
- `pubsub_channels.py`: Redis Pub/Sub channel configuration helpers.

### 6. Maintenance (`scripts/maintenance/`)
Scripts for system maintenance, cleanup, and migration.
- `cleanup_old_logs.sh`: Rotate and clean logs.
- `migrate_*.py`: Database or configuration migration scripts.
- `sync_market_data_to_vps.sh`: One-way manual `rsync` push of `data/market-data/` to `ubuntu@144.217.243.52:/home/ubuntu/algo-trader/data/market-data`; it is not run by the watchdog.
- `sync_cloud_market_data_from_vps.sh`: One-way manual incremental `rsync` pull from the VPS Cloud cache into local `cloud/data/studio-market-data/`; repeated runs are idempotent, local-only files are preserved, and no scheduled job is installed.
- `switch_ib_account_mode.sh`: Switch the broker runner IB adapter between `paper` (port 4004) and `live` (port 4003) by updating only `config/broker_runner_service.env`. It force-recreates and waits for `broker-runner-service` so Compose reloads the env file, then force-recreates `market-data-service` to reconnect long-lived subscriptions. It preserves disk market-data cache by default; pass `--clear-redis-cache` only when market_data Redis history cache must be cleared explicitly.

## Usage

Most scripts are designed to be run from the project root directory.

```bash
# Example: Generate environments
./scripts/env/generate_all_envs.sh

# Example: Run backend
./scripts/run/backend.sh start
```

## Note on Python Path
Some python scripts depend on the project root being in `sys.path`. The scripts have been updated to automatically detect the project root relative to their new locations.
