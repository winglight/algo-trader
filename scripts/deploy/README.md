# VPS Cloud and website updates

The VPS entrypoint `~/deploy_update.sh` is installed from
`scripts/deploy/deploy_update_cloud.sh`. Update this tracked source locally,
commit and push it, then fast-forward the VPS root repository and install it:

```bash
git -C ~/algo-trader-intelligence/algo-trader fetch origin main
git -C ~/algo-trader-intelligence/algo-trader merge --ff-only origin/main
install -m 0755 ~/algo-trader-intelligence/algo-trader/scripts/deploy/deploy_update_cloud.sh ~/deploy_update.sh
```

```bash
~/deploy_update.sh                       # Cloud plus all three product websites
~/deploy_update.sh --product-sites       # Only the three sites and Cloud adapters
~/deploy_update.sh --product-sites --dry-run
~/deploy_update.sh --product-sites --skip-git  # Rebuild the current checkouts
```

The product repositories are sibling directories `broyustudio`,
`edge-under-test` and `setup-atlas`. Updates follow their `main` branches using
fast-forward-only Git operations. Clean detached checkouts from the initial
release are migrated to `main`. Dirty files, unpublished commits and other
branches stop the update instead of being overwritten.

Cloud owns the product Compose configuration, Dockerfiles, adapters and Caddy
routes. BroYu and Edge images consume their committed `dist/` and `dist/static/`
release bundles respectively, so frontend releases must commit rebuilt bundles
along with source changes. SetupAtlas is built from source inside Docker.

Frontend-only changes rebuild the three site containers without restarting
Cloud, the adapters, Caddy or the trading installation. Cloud changes also
recreate the product adapters because their Python sources are mounted from
Cloud. The scoped command never restarts Cloud core or the trading installation.

Successful Git revisions are recorded only after build, health and routing
checks pass, under `~/.local/state/ati-cloud-deploy/product-sites-revisions`.
Failures leave that record unchanged so the next run retries. Deployment logs
are written under `~/deploy-logs/`; both full and scoped updates use deployment
locks. Cloud's initial product release lock remains unchanged.
