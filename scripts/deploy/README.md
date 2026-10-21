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
