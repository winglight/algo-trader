# Public trading releases

`weekly_public_release.sh` explicitly builds only the build host's architecture,
including the release base and every application image. The standalone public
and base builders use the same native default: `x86_64` maps to `linux/amd64`,
and `aarch64`/`arm64` map to `linux/arm64`. Existing BuildKit caches remain available.

Single-platform releases publish their base under the release and content-derived
tags, preserving the shared `algo-trader-base:latest` tag managed by Studio's
separate dependency-image build.
Each release contains only the architecture of the machine that builds it.

# VPS Cloud and website updates

The independently installed VPS Options frontend/backend also follow the regular
`~/deploy_update.sh` command. Their separate `ati-options-runtime` Compose project
joins the existing public network; the public frontend already proxies
`/options/` and `/options-api/`. No public trading image is replaced by this mode.
Committed Options sources, Shared SDK, shared browser-session sources, build
files, schema, configuration and the existing public backend image form the
deployment fingerprint. Unchanged inputs do not rebuild or restart Options.

```bash
~/deploy_update.sh --options-only --dry-run
~/deploy_update.sh --options-only --enable-options-peers # first installation, idle only
~/deploy_update.sh --options-only                       # later Options-only updates
~/deploy_update.sh                                      # regular Cloud + installed Options updates
```

The explicit first-install flag creates a single deployment-local Options
credential map only if none exists, backs up the original public configuration,
enables Guardian/dispatch, and recreates Broker Runner, Account, Market Data,
Orders and Risk sequentially using their exact existing image IDs. It refuses
active runs/orders/positions or public image drift. Later updates never restart
public peers. No account is selected, no basket or trade is created, and no
broker credentials or strategy configuration is changed. Configuration/backups
live in `~/ati-options-runtime` (0700; env/backups 0600). Schema migration uses
only canonical Options blocks with a bounded metadata-lock wait. A failed build,
schema or health check never records a successful fingerprint. Readiness and
public container/image preservation are verified after deployment.

Overrides: `OPTIONS_PUBLIC_RUNTIME_DIR` (default `~/ati-local-runtime`),
`OPTIONS_RUNTIME_DIR` (default `~/ati-options-runtime`) and
`OPTIONS_PUBLIC_NETWORK` (default `stack`). The narrow mode retains the existing
SDK checkout to avoid changing code mounted into unrelated Cloud services.

Dependency builds select the build host's architecture, including the shared
backend base, Strategy Studio's Python/Chromium base and both frontend dependency
bases. The update entrypoint passes that single platform explicitly so an
inherited multi-platform `PLATFORMS` setting cannot enable extra architectures.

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

## Accepted IB development source and Studio only

After local tests/review and Git submission, use the documented fetch,
fast-forward and `install` steps above to refresh the original VPS entrypoint.
Run its narrow mode with exact reviewed revisions and an absolute public JSON
Compose override:

```bash
~/deploy_update.sh --market-data-studio-only \
  --cloud-revision <reviewed-cloud-main-sha> \
  --sdk-revision <reviewed-sdk-main-sha> \
  --compose-override <absolute-public-json-path> --dry-run
```

Remove `--dry-run` only after active query/job/lease and frozen-source checks.
The override registers only accepted SPY/QQQ RTH1m2021Aug..2025Jul with two
readonly mounts. All default sources remain unchanged. The mode checks clean
main checkouts and exact remote revisions, builds only Studio's code image,
retains the data service dependency image after verifying its Cloud/SDK source
mounts, and recreates only data and Studio with `--no-deps --no-build --pull never`.
It does not run cron/prune, regenerate env files, push images, update unrelated
repositories, touch broker/IB Gateway, or recreate frontend/product services.
Both health gates must pass before recording the successful revisions.


Studio's existing worker pool automatically synchronizes its idle workers to
the Studio image and runtime. This is expected business behavior, confirmed
by the user on 2026-10-09; the named-service Compose command does not disable
that synchronization. Acceptance includes every synchronized worker's image,
workflow contract/runtime version and health, unchanged frozen research plans,
and unchanged container identities for services outside this Studio pool.
Do not roll workers back or change synchronization merely to enforce a count
of two changed containers.

The 2026-10-09 update recreated Market Data and Studio through the original
entrypoint; four Studio workers subsequently synchronized to the same image
and runtime. All five Studio health endpoints passed and their runtime and
contract versions matched. The other 34 containers, including broker and IB
Gateway, retained their identities. The two paused research plans retained
their content hashes and automation remained disabled. No repeat deployment,
manual worker restart, cache flush or deletion was performed.

Registered IB source bindings are available only for accepted SPY/QQQ RTH 1m
development dates. This registration does not itself change the asset-class
default provider route or clean the old canonical cache. Report those actions
separately; preserve frozen source dependencies before any recoverable move.
