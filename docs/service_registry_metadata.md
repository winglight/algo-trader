# Service Registry Metadata Contract

Services register themselves in Redis using the `ServiceRegistrationConfig` payload. The
`metadata` field now exposes a consistent schema that downstream consumers can rely on.

## Common Envelope

Each service publishes the following top-level keys:

- `version`: Semantic version of the running service release.
- `docs_url`: Optional path to the interactive documentation.
- `openapi_url`: Path to the OpenAPI document served by the service.
- `config`: Structured configuration describing how to communicate with the service and
  the default pub/sub channels it exposes.

### `config.rest`

The REST configuration contains the public base URL for the service. The value is derived
from the service registry settings and is trimmed so that clients can append route
segments safely.

```json
{
  "config": {
    "rest": {
      "base_url": "http://127.0.0.1:8100"
    }
  }
}
```

### `config.rest.remote_ip`

`remote_ip` is an optional external address advertised for cross-host deployments. When
set, discovery clients prefer the `remote_ip`-derived address before falling back to
`config.rest.base_url` and the registered `url`/`host` fields. This is useful when a
service runs inside Docker or on a private subnet but must be reached from another
machine.

```json
{
  "config": {
    "rest": {
      "base_url": "http://127.0.0.1:8106",
      "remote_ip": "203.0.113.10"
    }
  }
}
```

### `config.redis`

Redis metadata exposes the channel prefix used by the service and a dictionary of
well-known channels. The prefix may be an empty string when the service does not use one.

```json
{
  "config": {
    "redis": {
      "channel_prefix": "orders.",
      "channels": {
        "status": "orders.status",
        "fills": "orders.fill",
        "snapshot": "orders.snapshot"
      }
    }
  }
}
```

## Service Specific Details

- **Account service** – Publishes account snapshots and position updates under the
  `account` and `positions` channels.
- **Orders service** – Publishes order status and fill events under the `status` and
  `fills` channels, and exposes an `orders.snapshot` channel with coalesced order list
  payloads for UI consumers.
- **Market Data API** – Publishes depth of market, ticker, and bar updates under the
  `dom`, `ticker`, and `bar` channels respectively.
- **Risk service** – Publishes risk alerts and metrics under the `alerts` and `metrics`
  channels.
- **Strategy service** – Publishes strategy status and metric streams and also describes
  dependencies for the Orders and Market Data services. Dependency entries include their
  own Redis channel mappings and optional REST base URLs.

Consumers can use the Redis channel map to subscribe to the correct streams and the REST
base URL to construct HTTP clients without hard-coding service addresses.

## Remote-IP Usage Guide

- **Single-machine / local development**: leave `remote_ip` empty so discovery falls back
  to the service `url` or `host`/`port` values (typically `localhost` or container DNS).
- **Dual-machine / cross-host setups**: set `remote_ip` to the reachable external IP or
  DNS name of the service host. Clients will resolve addresses in this order:
  `remote_ip` → `config.rest.base_url` → `url`/`host`/`port`.

### `orders.snapshot` payload

The snapshot broadcaster queries the Orders service using the default paging parameters
(`page=1`, `page_size=50`, `include_deleted=false`) and publishes the latest list of
orders together with metadata so clients can reason about the applied filters. A typical
payload emitted on the WebSocket channel looks like the following:

```json
{
  "orders": [
    {
      "id": 1,
      "symbol": "AAPL",
      "status": "FILLED",
      "side": "BUY",
      "quantity": 1,
      "filled_quantity": 1
    }
  ],
  "total": 1,
  "page": 1,
  "page_size": 50,
  "has_next": false,
  "metadata": {
    "timestamp": "2024-06-01T12:00:00+00:00",
    "query": {
      "page": 1,
      "page_size": 50,
      "filters": {
        "include_deleted": false
      }
    },
    "total": 1,
    "has_next": false
  }
}
```

Front-end subscribers can use the metadata to determine whether additional pages need to
be fetched and to confirm which filters were applied when the snapshot was generated.

### Restart Metadata

Services may optionally publish restart hints alongside the standard payload. Operators
can use these keys to automate restarts or surface richer diagnostics:

- `restart_mode` – Declares how the process should be restarted (`docker`, `command`,
  `auto`, etc.).
- `docker_container` – Identifies the container that should receive Docker restart
  commands when `restart_mode` resolves to Docker.
- `docker_host` – Specifies the Docker API host or socket that exposes the container.

All restart keys are optional. Service definitions and discovery helpers gracefully
ignore them when they are absent.

## Shared Environment Defaults

Environment generation scripts can optionally resolve shared settings from the service
registry before falling back to local configuration files. When
`SERVICE_REGISTRY_SHARED_SETTINGS_NAME` is set (and the service advertises a
`config.environment.shared` payload) the scripts attempt to load values such as `LOG_DIR`
and `MARIADB_URL` directly from Redis. If Redis is unreachable or the registration is
missing, the helpers gracefully fall back to the root `.env` file and, as a final
fallback, to `.env.example` defaults.
