# IB Paper/Live account switching

Account Management → IB account group now includes a connection switch. Viewing
an account and labeling an observed account remain separate controls.

Only an administrator can change the connection. LIVE requires an explicit
real-money confirmation. The request captures the current native identity hash
and mode; a stale dialog cannot switch a different connection. An idempotency
key and a persistent operation record make lost HTTP responses inspectable.

The coordinator uses the same admission gate and lock as broker adapter switches.
Running strategies, native positions, open orders, scanners or an unavailable
preflight block the operation before its Gateway mutation. Strategies are never
resumed automatically. Existing account histories, fills and risk ledgers remain
separate.

The watchdog changes only the configured Gateway container's `TRADING_MODE`
and its persistent Compose declaration. It retains the exact image, mounts,
credentials, networking and restart configuration. Credentials are never returned
to the dialog or operation receipt. Broker Runner reads the durable selected IB
environment and configured PAPER/LIVE ports at startup. The coordinator verifies
the native connection and execution ledger, then refreshes dependent services.
Failures restore the previous environment; an unverified rollback retains the
order admission gate. The dialog's recovery action restores the previous mode
after an interrupted API process, without resuming strategies.

Deployment requirements:

- Mount the Gateway's Compose **directory** into watchdog, for example at
  `/app/ib-gateway-deployment`, so atomic replacement retains file permissions.
- Set `SERVICE_WATCHDOG_IB_MODE_COMPOSE_PATH` to the mounted Compose file. It
  must contain exactly one literal `TRADING_MODE=paper`/`live` or YAML equivalent.
- Give watchdog the existing `BROKER_RUNNER_ADMIN_TOKEN` and Redis connection.
  Account-mode operations require the internal token and a matching native gate.
- Optional `BROKER_RUNNER_IB_PAPER_PORT` and `BROKER_RUNNER_IB_LIVE_PORT` default
  to container ports 4004 and 4003. Configure the installed Gateway host normally.
- Gateway login may require IB's usual authentication. Failed login is a failed
  switch, not confirmation of an active target account.

Deploying this feature does not switch environments. PAPER can be read back and
its already-active operation tested without connecting to LIVE. Mocked LIVE
tests verify control flow; they are not evidence of an actual LIVE switch.
