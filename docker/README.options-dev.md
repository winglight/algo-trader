# Local options UI source iteration

Run the options frontend in a container with mounted source and Vite HMR:

This is an override file, so always load the base Compose file first. Running
`docker compose -f docker/docker-compose.options-dev.yml up -d` alone fails
because the override does not define the main frontend image or build context.

Both frontend builds and this development container use Node.js 24 LTS. If the
Options environment has not been generated yet, run
`python3 scripts/env/generate_options_env.py` first.

```bash
docker compose -f docker/docker-compose.yml \
  -f docker/docker-compose.options-dev.yml --profile options \
  up -d --no-build --no-deps frontend frontend-options
```

The command assumes the base services and main frontend image already exist.
The Node image is pulled automatically when missing.

Options and the main frontend share the session manager in
`frontend/src/utils/auth-session/`. The development override mounts that directory
read-only, and the Options image includes the same source. Both restore access
from the existing HttpOnly refresh cookie and keep access tokens in memory;
opening `/options/` does not require a second login.

The unified Local entry remains `http://127.0.0.1:5173/options/`. Port 5175's
root continues to redirect to Studio research. APIs still use Local backend;
the main Nginx proxy forwards Vite's WebSocket upgrades. This command only
recreates the two frontend containers, leaving broker and trading services intact.

The initial start installs locked frontend dependencies into a named Linux volume.
Source edits then hot-update without rebuilding an image. When dependencies
change, run `npm ci --ignore-scripts` inside `docker-frontend-options-1` and
restart that frontend container. Production Compose and Nginx image builds stay
unchanged; use this override for local development.

For an existing local database created before Options was installed, apply the
canonical Options schema from the running backend container. This preserves
existing records and installs no sample portfolios or orders:

```bash
docker compose -f docker/docker-compose.yml exec -T backend \
  python -m scripts.maintenance.install_options_schema
```

Runner stores local broker account data directly and needs no encryption or
account HMAC key. Account indexes are stable keyless SHA-256 fingerprints.
Existing encrypted identities remain historical records; the connected account
is registered automatically without decrypting them. For the installed IB Paper
Options adapter, use `BROKER_RUNNER_IBKR_PAPER_PROVIDER=package`; retain the
existing verified Paper profile and its connection settings.

Saved Studio combinations import through the existing bound Cloud login, without
manual pairing. Their public signing key and exact owner/installation/environment
scope are obtained through the authenticated Gateway and retained with the import.
Direct signed-file reception and automatic package reception require trusted
pairing. Reading Local pages and the retained inbox does not. Research upload
stays disabled until pairing and explicit consent. A new account without a Risk
budget displays an unconfigured limit state; no numeric defaults or trading
permission are inferred. Configure its explicit Risk policy before activation.
