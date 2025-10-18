# Persistence Layer Audit

This document summarises which modules currently implement CRUD access against the shared MariaDB layer and which remain in-memory only. The audit covers the modules that expose persistence primitives in the repository.

## Modules with MariaDB-backed repositories

| Module | Repository | Notes |
| --- | --- | --- |
| Orders | `src/orders/repository.py` | Implements create/read/update/delete operations against the `orders` table using the shared `BaseRepository`. |
| Risk rules | `src/risk/repository.py` | Persists risk rule definitions with upsert and delete support on the `risk_rules` table. |
| Optimizer jobs | `src/optimizer_service/repository.py` | Manages optimizer job lifecycle records in the `optimizer_jobs` table, including the associated `plan_id` for each job. |
| Strategy | `src/strategy/repository.py` | Stores strategy configurations, including schedules and parameter snapshots, so they survive restarts and can be reloaded. |
| Notification | `src/server/notifications.py` | Provides a MariaDB-backed repository with CRUD helpers for the notification center, trimming history to the configured retention. |

## Modules lacking MariaDB persistence

At present all primary application modules expose MariaDB-backed repositories for their mutable state.

## Observations

- The shared database layer in `src/database/engine.py` already supports MariaDB DSNs through SQLAlchemy wrappers, so the new repositories reuse the existing infrastructure without additional drivers.
- Database initialisation scripts (`data/mariadb_init.sql` and `demo/db.sql`) should be kept in sync with the repository schemas to ensure new environments receive the required tables during bootstrap.
