## Broker-independent research imports

Studio delivery, definition review and acceptance into a Local draft do not read or validate a broker connection, account permissions or native contract qualification. Cloud login, installation audience, immutable selection hashes, delivery expiry, ownership and idempotency still apply. A RESEARCH storage context identifies an unexecuted draft; configuring execution replaces it with the current account and fresh native contract mappings. It is never an execution authority.

Broker approval and trading entitlement observations remain visible but do not veto plan preparation, opening or closing. The connected native account takes precedence over a stale profile account reference. Native submission returns broker rejection reasons through the retained receipt and the order details; uncertain transport outcomes still require reconciliation. Economic identity, user risk limits, quantities, connection generations and duplicate-send protection remain enforced.

## Server model research inputs

POST `/options-api/v1/baskets/{basket_id}/server-research-proposals` accepts
`{proposal, threshold, profit_cap}` with the original proposal/CAS/idempotency
fields. By default Market obtains low-frequency inputs from the **local** Broker
Runner, then reads scoped native option/underlying snapshots and inverts the
current exact leg bid/ask mid to IV. Both Local and Cloud import the acquisition
and cache code from `ati_shared_sdk.common.options.reference_collection`; each
uses its own provider credentials, Redis namespace and receipt store. Local never
calls a Studio/Gateway market-data endpoint or reads Cloud configuration.

The existing local `BROKER_RUNNER_ALPACA_*` configuration supplies calendar and
corporate-action reads; public SOFR is fetched without sending broker credentials.
Rates/dividends refresh after 24 hours and calendars after 7 days. First receipt
and raw response hashes remain unchanged on cache hits; account, connection,
credential revision, symbol and date window partition cache entries. Source
acquisition completes before native quotes are read, so a cold cache does not
consume quote freshness. Requests coalesce while a cache entry is being fetched.

The short-term rate is an explicitly identified SOFR flat **research** curve,
converted from ACT/360 to continuous ACT/365F. Dividend references cover currently
received announcements, with receipt time as known-at evidence, not a guarantee
of every future announcement. The query includes earlier process dates and then
filters actual ex dates. These assumptions are retained in each reference and
model receipt; the page identifies them when returning model suggestions. A
provider error, incomplete action, invalid calendar, failed IV inversion or stale
quote does not become a zero price or an executable quote.

An administrator may still explicitly select an immutable local reference file
with `ATI_OPTIONS_MODEL_REFERENCE_FILE` and `ATI_OPTIONS_MODEL_REFERENCE_SHA256`.
Both values must match in Market and Options. This optional file uses
`{"schema":"ati.option.local-model-references.v1","documents":[...]}` and the
shared `option.reference-input/v1` schema. Its maximum size is 1 MiB; documents
must belong to the current profile/account, and hash changes are rejected. The
normal provider-backed path requires no reference file.

Normalized inputs, source pins, assumptions and model results are retained in the
existing proposal/workspace receipt. Same-key replay does not refresh sources.
Calculation alone grants no execution authority; current trading checks remain
independent of displayed model suggestions.

## Adapter-declared quote policy

Market and Options read the selected adapter's `default_feed`; each adapter owns
its native feed names and configuration. The previous service-specific
`ATI_OPTIONS_IMPORT_FEED` and `ATI_OPTIONS_ALPACA_PAPER_FEED` defaults are no longer
used by bootstrap. An explicit quote query may select an advertised feed.
Alpaca declares INDICATIVE by default and accepts `alpaca_options_feed` as an
adapter setting; IB declares its native feed.

Account management exposes separate schema-driven dropdowns: stock data uses
`alpaca_data_feed` (`iex`/`sip`), while option quotes use
`alpaca_options_feed` (`INDICATIVE`/`OPRA`). Existing profiles without an option
setting retain the adapter's INDICATIVE default. The saved option choice becomes
the Runner adapter's `default_feed`; it does not change stock bars or IB feeds.
All native reads remain inside broker runner.

Account environment is retained for identity and audit. PAPER and LIVE use the
same feature and price validation rules. A native adapter may explicitly set
`reference_pricing_allowed=true` for a reference quote. Its original quality and
feed remain visible, and pricing records `INDICATIVE_REFERENCE`. This does not
alter freshness, size, crossed-market, provider/account, funding or ownership
checks. DELAYED and FROZEN inputs remain unsuitable for execution pricing.
The settings belong to the selected adapter; Options and Market contain no
provider-specific default selection.

Market exposes POST `/internal/options/v1/model-inputs` only to authenticated
Options and Risk service callers. `OptionModelInputQuery` includes the full
context, fixed legs/bindings, feed, freshness limits, groups, cash tolerance and
fixed T03/T05 terms. The response binds current option evidence, the native
underlying snapshot, complete model inputs and source pins with a content hash
and expiry bounded by the original quotes. Risk can read this independently
without a proposal ID or importing Options implementation. The response remains
research-only and grants no execution authority.

# Local options orchestration

The optional POST `/options-api/v1/baskets/{basket_id}/research-proposals`
accepts `CreateResearchProposal` (`proposal` and `model_inputs`) and returns
the existing durable proposal job. It retains normalized declared inputs and
uses Shared SDK model pricing for B, T03 and T05 research results. These results
carry `execution_authority=false`; T03/T05 have no executable spec. The draft workspace can load declared model inputs and edit the
T03/T05 terms; server reference inputs can also be read via the endpoint below. Model execution remains gated.

### Reviewed model adoption

Select a matching installed T03/T05 PRICING template in the existing template list,
then adopt the calculated variant using `model_template_pin`. Local binds the
retained calculation's fixed target, terms and selected groups to the candidate
SPEC and asks Risk for a fresh `PLAN_REVIEW`. Risk independently reads Market and
requires current server model approval; research inputs alone cannot authorize
adoption. This phase checks model limits, sources, account and funding, without
requiring the current T03 trigger or price crossing. It cannot prepare an order.

The saved draft retains `model_policy`; preview must submit the same policy.
Confirmation retains it in the existing `PlanReferenceSnapshot` JSON, rebinding
only its SPEC hash to the confirmed version. Start and daily grants load those
frozen terms and request fresh `ENTRY` evaluation. Unmet underlying/price triggers
retain a PREPARING round with WAITING resolution, an unconsumed grant and no order
or reservation. Recovery reuses that round; cancellation and expiry keep the
existing terminal fences. Quote refresh cannot move an adopted model's target.
The desktop workspace displays the frozen terms and waiting state; template
lists are still loaded only on request. Numerical/license/account certification
and market-dependent broker verification remain required before release.

The existing isolated six-service main-flow fixture supports
`ATI_OPTIONS_MODEL_ENTRY_FLOW_TEST=true`: the original primary basket adopts T05
instead of CUSTOM and runs its existing 11 synthetic submissions, opening
replacement, protection/closing, recovery, reports and real Cloud research peer.
Its frozen 1.5 cap permits replacement at 1.5, and its explicitly declared 7.8
round-trip costs cover the existing two-attempt fee bound. The fixture refreshes
the original Account source before the separate rollback-readiness check; it does
not extend old timestamps. Installed model approvals remain synthetic fixtures.
This supplements the spare basket's T03 wait/recover/cancel proof and does not
certify actual accounts or authorize real broker orders.

The independent service owns local baskets, immutable confirmed plans, manual
single-round and explicit daily-first grants, and durable opening work. It uses Shared SDK contracts and
HTTP clients. It does not import Account, Market, Risk or Orders implementations,
write their tables, send broker orders or author normal exits.

Run the application factory with
`uvicorn src.options_service.bootstrap:create_runtime --factory` after installing
the `ATI_OPTIONS_V9_LOCAL_ORCHESTRATION` and `ATI_OPTIONS_V9_LOCAL_IMPORTS` blocks from `data/algo_trader.sql`.
The Public installer SQL contains the identical block. Runtime requires the
existing `MARIADB_URL`, `REDIS_URL`, `JWT_SECRET` and an `options` credential in
`ATI_OPTIONS_SERVICE_TOKENS`. Private Risk, Orders and Runner endpoints resolve
through service discovery. Import qualification/quotes use Market's existing
typed Runner reads. This change does not deploy or enable a live account.

For local execution, `scripts/env/generate_all_envs.sh` now includes
`generate_options_env.py`. It copies the shared credentials and storage URLs
from the root environment into `config/options_service.env`, retains existing
pairing settings when regenerated, and writes the file with mode 0600. It never
creates a separate credential map. Missing credentials still prevent startup.

Enable the existing Orders/Risk background work explicitly for the reviewed
local Options runtime: `ORDERS_OPTIONS_DISPATCH_ENABLED=true` in
`config/orders_service.env` and `RISK_OPTIONS_GUARDIAN_ENABLED=true` in
`config/risk_service.env`, then restart those services. The root environment can
carry these same flags before generating service files. Keep these workers on
while options positions, unknown orders or retained recovery work exist;
pause new entries with `ATI_OPTIONS_NEW_ENTRY_ENABLED=false` in Options and Risk.
The flags start journal/recovery/emergency and independent Guardian tasks; they
do not provide account certificates, admission policies or trading permission.
Risk's production assembly refuses new entry preparation and send authority
with `GUARDIAN_NOT_RUNNING` unless both Guardian tasks are running. `/healthz`
reports `options_guardian_workers_ready` (Risk) and
`options_dispatch_enabled/options_dispatch_workers_ready` (Orders). Readiness
does not replace current Account/Market/policy/lease checks.

```bash
docker exec -w /app algo-trader-backend python scripts/env/generate_options_env.py --overwrite
docker compose -f docker/docker-compose.yml --profile options up -d options-service frontend-options
docker compose -f docker/docker-compose.yml restart options-service
```

The launcher recognizes `options` and `options-service`, uses the independent
`config/options_service.env`, and supports the existing `BACKEND_OPTIONS_ENV`,
`BACKEND_OPTIONS_HOST`, `BACKEND_OPTIONS_PORT` and `BACKEND_PYTHON` overrides.
Unqualified `start` and `main` keep their existing service set. On the host,
the template's Compose advertise URL is replaced with the selected host/port;
an explicitly customized advertise URL is preserved. Options remains a local,
opt-in process; starting it grants no account certification or trading permission.

The existing Local Compose `options` profile builds the same independent
service/UI containers. The service is advertised as `options-service:8118`
inside that network and is reached through the Gateway. The main frontend
proxies `/options/` to `frontend-options`. The public installer and its image
publishing list are unchanged; this stage is for local execution only.

The local trading system, Cloud, frontends and debugging processes run in their
Compose containers. Options publishes `127.0.0.1:8118`; its frontend publishes
`127.0.0.1:5175` and is also available at the main frontend `/options/` path.
Use the main frontend path to retain the existing same-origin Local login.

`scripts/maintenance/configure_options_studio_pairing.py` runs in a maintenance
container with Local mounted at `/app`, Cloud at `/cloud`, and Shared at
`/app/packages/ati-shared-sdk`. It verifies the real licensed installation and
its Cloud owner, retains the existing Ed25519 key/token on reruns, and configures
only the PAPER audience. Pass `--cloud-root /cloud --feed IBKR_LIVE`; that feed
name means IB's current quotes, while the account scope remains PAPER. Optional
`--indicative-source` reuses existing Alpaca credentials for this owner's private
indicative research source. Secrets remain in ignored mode-0600 files and Cloud's
existing encrypted provider store. Recreate Studio/Options to load their env files.

For a legacy installation without registered accounts, run
`scripts/maintenance/prepare_options_paper_profile.py` in the existing Runner
image with the same Local/Shared mounts. It preserves existing keys, uses the
original profile installer with a separate read-only IB probe client, and enables
the database registry only after a real PAPER account is verified. Restart Runner
and the main API, then run the command with `--establish-context` after explicitly
selecting IB Paper. This binds its verified account and durable generation;
new entries remain disabled and no orders are sent.

The original M3 engineering flow can run with the sibling workspace mounted at
`/workspace` using `scripts/maintenance/run_options_m3_container_flow.py`. Run
`--only cloud` in the Studio image and `--only local` in the Runner image. Each
uses fresh owned UUID databases in the existing test MariaDB and removes them
afterwards; all HTTP peers run inside the test container. Local verification stops
after JSON reception, review, draft acceptance, proposal and confirmed plan,
before any submission. Use `--only local --full-local` in the Runner image to
continue through the full original daily-grant, order, protection and research
return regression with the same synthetic broker facts. Its execution acceptance
is separate from the pre-order checkpoint and from actual Paper certification.
Use `--only m4` in the same Runner image for the original two-broker lifecycle/
fee attribution flow and existing fill correction/bust regression. These retain
the original controlled sources and do not query real Flex reports or place orders.
Use `--only templates` for the same JSON reception/acceptance/template installation
flow through installed-version pagination, ending before model plan research.

The checked local dependency set is `requirements-options.lock` (Python 3.11,
macOS arm64). It preserves the tested Local versions and adds Shared SDK runtime
dependencies, the existing Alpaca client and pinned wheel build tools. Cloud
continues using its own lock. Install into a new environment with hashes, then
build/install the four local wheels instead of adding SDK/adapter source paths.
The Options candidate versions are Broker SDK `1.1.0rc1`, Shared SDK `0.2.0rc10`,
Alpaca adapter `0.3.0rc3` and IBKR adapter `0.4.0rc1`. Adapter manifests and native
bindings use the same package version; these versions do not grant account
certification or execution authority.

Install and run from the Local repository:

```bash
task_options_env=$(mktemp -d /private/tmp/ati-options-env.XXXXXX)
task_options_artifacts=$(mktemp -d /private/tmp/ati-options-artifacts.XXXXXX)
task_options_root=$PWD
uv venv "$task_options_env" --python 3.11
uv pip sync --python "$task_options_env/bin/python" --require-hashes requirements-options.lock
"$task_options_env/bin/python" scripts/adapters/build_options_local_artifacts.py --output "$task_options_artifacts"
cd "$task_options_artifacts"
uv pip install --python "$task_options_env/bin/python" --no-deps --require-hashes -r requirements-wheels.lock
uv pip check --python "$task_options_env/bin/python"
cd "$task_options_root"
OPTIONS_SERVICE_ADVERTISE_URL=http://127.0.0.1:8118 "$task_options_env/bin/python" -m uvicorn src.options_service.bootstrap:create_runtime --factory --env-file config/options_service.env --host 127.0.0.1 --port 8118
```

The artifact builder requires clean repositories and the existing Cloud-pinned
Orchestrator commit. Its `options-release-manifest.json` retains all seven source
commits, actual wheel versions/SHA256, SQL/schema markers and Python/UI lock
hashes. Wheel timestamps use the package's last source change. It rejects mixed
artifact directories and source changes during construction. `--allow-dirty` is
only for engineering inspection and preserves dirty flags. These local artifacts
also retain a `feature_manifest` with the checked-in Options/Risk entry flags,
Guardian opt-in, empty Runner certificates/cutoff rules and Studio experiment
backend/dispatch defaults, plus each example's SHA256. The builder reads only
these example keys, never installed `.env` files or credentials. Defaults are
labelled `CHECKED_IN_CONFIGURATION_DEFAULTS` and `runtime_activation_proven=false`;
they do not describe a user's active settings or enable trading.
These local artifacts
do not publish new package versions or certify Paper/Live accounts; image digests
and certified scopes remain empty, and production release readiness stays false.
Resolve and verify a separate lock before using another platform.

The original six-service Local integration flow can use an actual Cloud
Gateway/Studio subprocess with `ATI_OPTIONS_CLOUD_LOCAL_PEER_TEST=true`, alongside
its existing `ATI_OPTIONS_NETWORK_TEST=true` and isolated test database settings.
Set `ATI_OPTIONS_CLOUD_RUNTIME_SITE_PACKAGES` to the installed Shared SDK runtime
site-packages directory. The Cloud peer fixture remains in the Cloud repository;
Local interacts with it through HTTP and an owned process control channel.
It seeds only the original frozen selection/bundle, then prepares plain JSON,
three-stage receipt persistence and research intake. Strategy generation and
final user confirmation retain their separate Studio flow. The original native
broker fixtures, eleven synthetic submissions and financial assertions remain;
this does not certify Paper/Live trading or activate accounts.

The original full Local/public SQL new-install, legacy-main upgrade and repeated
execution have been checked on isolated MariaDB. Their 22 Options initialization
blocks match, and the retained frozen PlanVersion reads identically through the
actual Local repository after upgrading. This is schema/data retention evidence;
it does not claim the full operator installation, live market network or actual
Paper account certification is complete.

Saved research combinations reuse the bound Cloud account's authenticated Gateway
session. The Gateway supplies the licensed installation, owner and tenant; Options
checks that account scope and receives a plain JSON definition (`options.exchange/2.0`,
transport `2.0`). No data-export license, signing keys, signature verification or
manual file import is required. Cloud and Local use their own market-data sources.
Only the combination definition is delivered. Contract qualification, Local quotes,
draft acceptance, Risk review and final plan confirmation remain independent.

Previous JWS formats are removed without compatibility decoding. Update both Cloud
and Local with the shared SDK when deploying this contract. Existing Local account
licensing, user authentication and service credentials retain their protection.
Optional background delivery uses its existing authorization credentials and explicit
account/environment scope; it does not sign the transferred content.

The API verifies existing Local user JWTs and scopes each basket to its original
user and explicit execution target. Writes require `Idempotency-Key`; mutation
requests carry `expected_version`. A reused command with changed input is a
conflict. Basket revision conflicts return HTTP 409.

|Endpoint|Input / behavior|
|---|---|
|POST `/options-api/v1/imports`|Production `SelectionEnvelope`, optional `context`; verify signature/issuer/audience/claims/rights/hash and retain original; without context wait for explicit review|
|GET `/options-api/v1/imports`|User-scoped summary page, `cursor` and `limit` 1..200; no definition payload or selection details|
|GET `/options-api/v1/imports/{id}`|User-scoped original envelope/bundle, context, current immutable review and latest ImportReceipt|
|POST `/options-api/v1/imports/{id}/review`|Complete `context`, `expected_version`; invalidate the old review and queue fresh read-only qualification/quote observations|
|POST `/options-api/v1/imports/{id}/accept`|Complete `context`, `expected_version`, `review_version`, `review_hash`, unique `item_ids`; explicit user acceptance creates only DRAFT baskets|
|GET `/options-api/v1/import-conflicts/{id}`|User-scoped retained conflict envelope and replay-conflict evidence|
|POST `/options-api/v1/baskets`|`basket_id`, complete `execution_target`; create DRAFT|
|GET `/options-api/v1/baskets/{id}`|Current resource version, status and confirmed plan|
|POST `/{id}/plans/preview` under the baskets prefix|`expected_version`, strict `OptionExecutionSpec`; retain independent Risk/Account/Market review, no reservation or order|
|POST `/{id}/plans/confirm`|`expected_version`, `review_id`, `review_hash`; enforce server preview expiry and save immutable PlanVersion; authenticated user, confirmation time and quote evidence are server derived|
|POST `/{id}/start`|Frozen `StartBasket`; return 202 with unique PREPARING round|
|POST `/{id}/grants/daily-first` under the baskets prefix|Frozen `StartBasket` scope; separate explicit approval, return 201 AVAILABLE grant; does not reserve funds or send orders|
|GET `/options-api/v1/grants/{id}`|User-scoped grant, immutable evaluation request, current status/round, latest read-only decision and reasons|
|POST `/{id}/stop` under the baskets prefix|`execution_target`, basket `expected_version`, current New York `trade_date`, audit `reason`; revoke unused automatic grants and suppress today's automatic entry; leave active rounds protected|
|GET `/options-api/v1/rounds/{id}`|User-scoped durable entry/grant/preparation/intake/protection projection|
|POST `/options-api/v1/rounds/{id}/cancel`|Complete `context`, round `expected_version`, audit `reason`; persist the authenticated user intent, return 202|
|POST `/options-api/v1/rounds/{id}/close`|`context`, round `expected_version`, audit `reason`, `expected_protection_version`, optional `requested_groups`; Guardian USER exit request|
|POST `/options-api/v1/rounds/{id}/tighten`|Same scope/audit/versions plus `new_stop_value`; Risk enforces that the effective stop cannot decrease|
|POST `/options-api/v1/rounds/{id}/reprice`|`context`, round `expected_version`, audit `reason`, `group_id`, `expected_group_version`, `new_signed_limit`, `quote_snapshot_hash`; only this round's OPEN/CLOSE groups|
|POST `/options-api/v1/rounds/{id}/emergency-close`|`context`, round `expected_version`, audit `reason`, `expected_writer_version`, explicit `confirmed: true`; persist user-authorized Orders takeover|
|GET `/options-api/v1/rounds/{id}/writer`|Current Orders writer lease/version and latest emergency status, scoped to the frozen round and authenticated owner|
|GET `/options-api/v1/controls/{id}`|User-scoped retained request, authenticated audit, phase, backend evidence/result and error codes|

The inbox binds the source, definition identity and account/environment scope.
Exact replays return the original receipt. A changed definition under the same
identity is quarantined. Closed DTOs, option expiry and immutable content hashes
remain validated; no signature or export-permission mechanism is involved.

The review worker reads each selection's exact contracts through Market/Runner,
retains native qualifications and current research quote observations, and blocks
an entire selection when any leg cannot resolve exactly. Quote gaps are visible
review reasons; they confer no execution authority. Review snapshots have an
independent version/hash and expire no later than the bundle. Acceptance verifies
the bundle again and refreshes exact mapping identities before a CAS transaction.
Each item returns its own accepted/blocked result. The transaction writes immutable
origin bindings, DRAFT baskets, a frozen ImportReceipt and outbox event together.
Issuer/selection origins are unique; changed content or another owner/target cannot
silently replace them. Import acceptance does not reserve funds, create a plan,
grant entry permission or call Orders. Imported baskets expose their source
selection and native mappings; later plan previews must keep those legs/hash and
mapping identities and pass ordinary independent Risk checks.

Each explicit Start is manual even when a plan requests DAILY_FIRST_APPROVED.
It claims one new manual grant under the basket lock, superseding any unused
automatic permission. Confirming creates no orders. Start
enforces the current New York trading date, plan window, daily/total round limits
and one unresolved round per basket. Replay returns the original round receipt.

A DAILY_FIRST_APPROVED plan requires the separate daily-first approval endpoint.
The grant pins the exact plan, account context and trading date, and is finite.
The worker waits for its entry window, performs a read-only independent Risk
preflight, and checks executable signed entry quotes against the frozen trigger.
Debit uses price at or below the limit; credit compares positive receipt at or
above its threshold. Missing capability/data, blocked policy or an unmet trigger
retains AVAILABLE without allocating a round or consuming the day opportunity.

Under the same basket lock, an eligible worker checks the fresh preflight expiry,
current plan/context, stop gate, quotas and absence of any earlier round that day;
then claims the grant/day opportunity and persists the unique PREPARING round in
one transaction. Actual preparation and dispatch independently reassess inputs.
The day opportunity stays consumed through rejection or proven unsent cancellation
even when the trading round count is refunded. Restart and new plan versions cannot
reset it. Later rounds require new manual Start commands. Grant status follows the
retained round's CLAIMED/CONSUMED/REVOKED state. Plan confirmation revokes unused
older grants, expiry ends unused permissions, and a new trading day requires its
own approval. Stop suppresses automatic entry for the current day and revokes
unused future grants; it never initiates cancellation or exit of an active round.

The durable round row is the opening work queue. The worker restores the exact
entry IDs after restart, calls Risk prepare, persists the full verified preparation
before Orders intake, and resumes intake using the same frozen command. A lost
response retains PREPARING/OPEN_REQUESTED and the active basket slot. It never
automatically creates a replacement native order. Orders' existing worker owns
claim and dispatch; Guardian owns protection and every normal exit.

The preparation outcome API returns the original PREPARED receipt or a permanent
REJECTED/CANCELED fence for this exact request/round. Risk stores that fence under
the same account lock as reservation/preparation; its prepare transaction checks
the fence before committing. Explicit rejection ends the Local attempt as BLOCKED
and releases only its local round count/slot. Transport errors remain pending.
An unprepared cancellation ends as CANCELED. If Risk had already prepared (even
when the response was lost), cancellation recovers that receipt and persists a
Guardian USER close request with stable command/version before sending it.
Only explicit version rejection permits refreshing its internal Risk version;
uncertain responses replay the original request. Guardian cancels still-active
openings on an exit intent or entry deadline, then uses ordinary terminal evidence
and owned-lot protection. Local never classifies prepared exposure as absent.

Round mutations use persisted resource versions as well as state CAS, preventing
a stale worker from overwriting a concurrent user cancellation. A terminal proof
of no Orders intake or only NOT_SENT groups refunds the pending daily/total round
count; broker-sent rounds keep their count. There is no automatic restart.

The worker projects Guardian states into the same round. CLOSED requires its
retained terminal reconciliation and no active close group, then the Local
transaction clears the active basket slot and returns the basket to READY.
It does not release Risk reservations itself or infer closure from zero positions.
One unavailable round is retained with an explicit error code while other baskets
continue. Current confirmations and grants cannot be edited in place.

User controls have a separate durable queue and immutable acceptance receipts.
All three return 202 with a control status URL. A SUCCEEDED close/reprice control
means the intent was accepted; the round/Orders status carries actual completion.
Round CAS prevents stale user changes, while backend protection/group CAS uses the
user's explicit observed version without automatically refreshing it. Replays
return the original acceptance even after the group changes. Known version/policy
rejections appear as FAILED; unavailable or uncertain responses retain the exact
backend request and command IDs for recovery.

OPEN repricing first persists Orders' cancellation receipt, waits for terminal
group status, then asks Risk to independently reconcile and reassess the remaining
quantity and reservation. The full COMMITTED successor preparation is saved before
Orders intake; a restart resumes the same successor. User cancellation prevents
further opening. CLOSE repricing is forwarded through Risk; Guardian owns its
terminal reconciliation and successor. Local never supplies positions, leases,
replacement quantities or native send authorization.

Emergency takeover requires explicit confirmation and the observed Orders writer
version. Local rejects an unexpired Guardian lease before accepting the command;
Orders independently rechecks expiry and version under its own lock. Local records
the authenticated subject, a stable confirmation ID and database confirmation time
with the exact backend command. This entry uses the retained preparation and
Orders ports, so it does not require a live Risk response. Orders retains sole
emergency dispatch authority, reconciles any inherited close before sending the
remaining exit, and reports ACTIVE/CLOSED through the writer endpoint. Guardian
resumes reservation release after the existing emergency terminal proof. The
control receipt records acceptance; the emergency/round states record completion.

The existing HTTP/MariaDB Guardian main flow now creates, previews, confirms and
starts its ordinary successful round through this API, reconstructs the Local
service, consumes the work queue, then verifies the original open/close and
reservation release plus Local CLOSED/READY. Broker and account certification
inputs remain explicit fixtures, not live certification.

The Local proposal flow uses the existing frozen `CreateProposal` request and
returns a durable `JobAccepted` (HTTP 202, SUCCEEDED for the bounded quote
calculation), with an owner-scoped job/result URL. First save explicit next-plan
preferences using POST `/baskets/{id}/draft`: expected_version, complete spec,
one A/MANUAL price input per leg, nonnegative adverse_buffer and an explicit
assumed total_fee_bound_cash. This is a draft snapshot, not confirmation.
GET `/proposal-templates` exposes the installed T01 version and hash. POST
`/baskets/{id}/proposals` freezes current local Market evidence and returns T01
and CUSTOM variants plus unavailable T03/T05 research variants, with quote/model/manual sources, certified net tick,
valuation time and estimated expiry risk. Fee assumptions are labeled; Risk
independently obtains its authoritative funding/fee policy at preview/start.

POST `/baskets/{id}/proposals/{id}/adopt` carries expected_version,
proposal_hash and variant_id. Adoption checks freshness/version and updates
only the durable draft; quote refresh/generation preserves manual values.
Preview the adopted spec using the returned resource_version, then confirm
through the existing server-held Risk review. Neither generation nor adoption
creates a plan, grant, reservation or order. T01 includes its buffer once and
sets max_adverse_slippage=0; CUSTOM preserves explicit execution preferences.
B/T03/T05 model entry remains blocked with MODEL_NOT_CERTIFIED_FOR_ENTRY per
the original M6 boundary. Research variants and per-leg B show the specific
missing qualified IV, underlying quote, rate curve, dividend coverage and model
calendar inputs; no model premium or executable spec is fabricated. T03 also
reports missing underlying trigger/validity; T05 reports missing target view,
profit and round-trip fee/exit-spread bounds. The saved imported view's absolute
target is retained when the client omits target_at and cannot be moved by a
proposal request. Refresh changes valuation_at only. An expired model target
blocks research variants, while T01/CUSTOM still use current quote expiry and
the unchanged execution gates. Template lifecycle/policy-template installation is
handled by the original T01 work package, not inferred from arbitrary pins.

## Workbench summaries and event recovery

GET `/options-api/v1/baskets` and GET `/options-api/v1/rounds` return only
authenticated-owner summaries, with `items`, `next_cursor`, `as_of` and the
durable user event `projection_revision`. Limits are 1–200 and pagination uses
`(created_at,id)`; cursors bind the user, list kind and filters. Supported filters
are broker, environment, account_id, basket_id, plan_id, plan_version, underlying,
status and from_date/to_date (trade dates for rounds, creation dates for baskets).
An imported DRAFT can be filtered by its original selection underlying before
it has a plan. A round's plan reference comes from its frozen execution spec,
so publishing or confirming another version cannot relabel its historical row.

Basket summaries omit origin, draft and spec; round summaries omit entry
requests, preparation and full Risk/Orders evidence. Existing ID detail APIs
provide those after explicit selection. Lists do not contact a broker, create
a plan or start an order. Local/public LOCAL_ORCHESTRATION SQL adds a basket
creation timestamp and owner/creation index for fresh install and upgrade.

GET `/options-api/v1/events` keeps its JSON durable replay behavior. With
`Accept: text/event-stream`, it emits `option_event` frames whose SSE `id` is
the persisted sequence. `Last-Event-ID` resumes after a committed sequence;
an unknown future cursor is rejected before streaming. `follow=false` provides
bounded replay; the default follows committed updates with keepalive comments.
The stream stops when the user's JWT expires or the client disconnects. No
Redis-only event authority or browser-generated state is introduced.

Use the selected adapter’s declared default feed to assemble the Local
Market proposal port even if exchange trust is absent. New installations and
upgrades need option_local_draft and option_local_proposal from the synchronized
LOCAL_ORCHESTRATION SQL block.

L01 now has Local event and receipt delivery ports; production Exchange intake
and frontend projections remain dependent on S03/F02.
Compose/registry publication and
UI are handled in their original REL01/F02 work packages.

Local durable events are appended in the same transaction as command receipts
and authoritative import/round/control/grant changes. GET `/options-api/v1/events`
uses the authenticated user's permanent integer cursor and limit 1..200; replay
of the same cursor returns retained events. Per-user cursor locks serialize
commits, so a reconnect cannot skip an uncommitted lower sequence. Events carry
aggregate version, execution target (null before inbox account selection), causation and payload hashes. Round
heartbeat-only updates do not emit business changes. Consumers use events to
refresh authoritative projections; receipt success never implies a fill.

Reception, completed review and explicit acceptance each retain a monotonically
versioned frozen ImportReceipt in the effect transaction. The receipt relay
sends only these ImportReceipt objects, using the configured
paired Studio endpoint and credential. Set ATI_OPTIONS_EXCHANGE_URL and
ATI_OPTIONS_PAIRING_TOKEN together to enable it. HTTP completion is insufficient:
the peer ACK must match receipt_id, revision and content_hash and report
ACCEPTED/DUPLICATE. Outbox originals remain; ACKs and delivery failures are
persisted, failed attempts wait 30 seconds, and restart resumes unacknowledged
receipts. No pairing configuration means no outbound calls. Studio's S03 endpoint
receives these receipts and the separate consent-scoped research exchange.
Install the Local/Public LOCAL_IMPORTS event cursor, event and delivery tables
before using this runtime.

To enable automatic reception, also configure ATI_OPTIONS_EXCHANGE_SUBJECT with
the intended Local username and install the LOCAL_IMPORTS exchange_pull and
exchange_pull_item tables. Trust, paired endpoint and credential must already be
configured. The scope binds endpoint, trusted installation audience and Local
user; the pairing token is never retained in the polling tables or events.
An independent exchange worker runs bounded page/download and relay operations;
cloud network latency does not block the trading orchestration loop.
Discovery IDs, page cursor, lease, original downloaded envelopes and outcomes are
durable; restart deduplicates received bundles. Transient failures retry after
30 seconds; invalid signatures, mismatched scope/hash or expired bundles remain
quarantined without creating a basket. One failed item does not block other IDs.

Automatic reception verifies the signature without contacting Runner and leaves
context null, status RECEIVED. GET the inbox summary, open its detail, then POST
review with the chosen account and current resource_version. Only this explicit
step binds the target and queues current local qualification/quotes. The existing
accept step creates DRAFT baskets. No pull operation confirms a plan, grants
entry, reserves funds or submits an order.


Research consent and actual execution samples
-------------------------------------------
The same paired installation/user configuration enables GET/POST
/options-api/v1/consent. Research starts disabled. A Local user explicitly saves
ROUND_FACTS and optionally FEES / EXECUTION_QUALITY, using expected_version and
Idempotency-Key. Consent versions, receipts and exact Cloud ACKs remain durable.
Revocation blocks new samples and suppresses unsent older batches. Previously
acknowledged facts are retained under RETAIN_ACKNOWLEDGED_FACTS.

The exchange worker reads only imported baskets owned by this user and reads
exact round executions and latest fees through the authenticated Orders research
snapshot API. It derives quantities and cash from shared algorithms, preserves
unknown/provisional fees, and publishes a new revision of the same round when
facts change. Successful close/stop-tighten/emergency controls are included only
with EXECUTION_QUALITY consent. No broker account identifier or credential is
included in the sample wire format.

Four research tables in the Local/Public LOCAL_IMPORTS SQL block retain consent,
round production checkpoints and immutable delivery batches. Network I/O runs
outside transactions; a bounded scope lease, exact batch/event/hash ACK matching
and delayed retries support service reconstruction without duplicate rounds.
Consent GET exposes the saved version, matching peer ACK, pending count and last
exchange error; queued/delivery events are also available in the Local event feed.
No research action changes a plan, grant, order, reservation or Guardian state.


Lifecycle attribution review now uses the Shared LifecycleReviewQuery/Evidence
private Orders port. Local filters candidate rounds/lots to the authenticated
owner, exact context and frozen economic legs. The explicit user choice is
stored as a LIFECYCLE control with reviewed subject/reason and a derived stable
Orders command ID before execution. Existing control recovery and exact Orders
receipt validation handle response loss/restarts. Review hashes exclude only
observation time/checkpoint churn, preserving current native revision, previous
attribution, eligible quantities and round version. Native cash and shares stay
server-owned; this operation never submits a broker order. Delivered stock exit
and complete lifecycle reporting remain required follow-up work.

Lifecycle history includes zero-effect reversals via bounded affected-lot
identities from retained earlier allocations. Local exposes only the selected
round's identities and zero current amounts; original cash/shares are not copied
into a reversal receipt.

GET /options-api/v1/rounds/{id}/delivery-lots reads the frozen prepared round's
latest attributed delivery effects from the private Orders lifecycle port.
Shared projection replaces revisions per native activity; event and lot IDs stay
stable across corrections and a zero revision removes the active effect. The
page is owner-scoped, bounded and checkpointed, with original Decimal cash and
native date precision. This remains a lifecycle-derived view, separate from
independent broker inventory. Its current close balances and explicit manual
stock exit are described below; merely reading the page never clears review.

Confirmed plans retain a separate hashed reference_snapshot in the same Local
transaction as PlanVersion. It binds the plan ID/version and final execution
spec hash; only references from the exact reviewed draft are copied. Adopted
quote/manual references remain display metadata, never individual fill prices
or per-leg SL/TP authorizations. PlanVersion and its existing execution hash
are unchanged. Historical plans without snapshots preserve null; subsequent
drafts cannot overwrite a confirmed snapshot. Local/Public schema includes
idempotent nullable-column upgrades.

GET /audit supports owner-checked basket_id filtering over that basket's
commands, rounds, grants, controls and execution research events. Cursor scope
includes the basket. Summaries remain bounded and omit full event payloads;
existing explicit /audit/{sequence} retains details. The workspace reads the
first 20 only when its event area is visible, with explicit older-page/refresh
actions and request cancellation on navigation or page hiding.

Confirmed workspace market reads:
- GET /baskets/{id}/market/history accepts plan_id, bounded UTC window (default
  frozen trade date in New York), timeframe 1/5/15/30Min, limit<=500 and scoped
  cursor. Owner, current plan, frozen native bindings and Runner generation are
  checked. Existing typed Market history returns raw trade OHLC only; coverage
  remains independent of exhausted acquisition pagination. No net OHLC is made.
- GET /baskets/{id}/market/events opens the existing Market/Runner quote lease
  through public PubSubChannel. Quotes are reduced with Shared quote_value in
  LIQUIDATION mode: signed ratios, bid/ask side, source, age and leg skew are
  checked. Missing or stale valuation stays null. It is display-only, not an
  entry/protection certificate, and does not alter execution authorization.
  JWT expiry, disconnect and cancellation close the remote owner lease.
  follow=false ends after all legs and an underlying observation/status arrive, or five seconds.
The UI only subscribes while visible and expanded; leaving the viewport, page
  hiding or navigation aborts the stream. Historical reads/next pages are
  bounded explicit operations. Live owned PnL remains required; chart references
  do not stand in for owned quantity or active protection evidence.

Underlying history/quotes use private Shared DTOs and the existing native stock
read methods through Market and the same verified Runner context. History
returns raw stock OHLC within the chart window (max 1500 bars); native history
coverage is PARTIAL or UNAVAILABLE, never assumed complete from nonempty rows.
Realtime uses a separate stock owner lease on the existing stream manager,
listener-before-activation, heartbeat, strict stream sequence and full context
checks. Scope/connection nonce is checked before native reads and publishing.
Local multiplexes both sources into the existing workspace SSE and closes both
on cancellation. Stock quotes that age out become null independently; source
errors do not become synthetic stock prices. Legacy stock DTO float values are
converted to strings for display only, not option price/financial authority.
Top underlying metrics update only while the market pane is observed; live
owned quantity, PnL, active protection and the full prototype still require work.

### Owned workspace valuation (2026-10-09)

- GET `/baskets/{id}/workspace?plan_id=...` reads the owner-checked active/latest
  round, exact frozen plan, existing scoped Orders research evidence and Guardian
  details. It does not evaluate Guardian, refresh broker accounts, submit orders,
  or change protection. A latest round from another plan requires inspection;
  it is never treated as zero inventory for the current plan.
- The existing Market SSE adds a bounded workspace summary. Orders and Guardian
  are read at most once per three seconds while that page stream is observed,
  rather than once per quote. Quote pricing still uses current source, age and
  skew checks; plan/context changes and cancellation retain the existing guards.
- Shared `position_value` uses actual owned lots, unique fill revisions and actual
  fees. Remaining cost follows the opening fill lot identity. Display separates
  remaining-position gross unrealized PnL, round gross realized PnL, and round net
  liquidation PnL (actual opening/closing cash + owned liquidation cash - known
  incurred fees). Unknown fees remain null; no future closing fee is estimated.
  Lifecycle/quantity disagreement, incomplete ownership or stale quotes cannot
  fabricate a current PnL. Unrepresentable entry averages remain unknown.
- Effective SL is active only for exposed, reconciled quantities matching the
  Guardian, a live owned Guardian lease and an appropriate active session state.
  Retained stop, status and lease are separate from activation. Flat/prepared or
  recovering states cannot turn a planned/retained stop into active protection.
- Top summary, expanded holding metrics and visible charts share the existing
  quote transport. Native history is requested only for visible charts. Holding
  layout prioritizes owned positions, underlying/net charts, protection, all
  option charts and events. When no observed region is visible, or the page backgrounds/navigates, the stream is canceled;
  disconnected values retain quantity/as-of facts but clear current valuation
  and activation. Operations link to the existing round controls and receipts.


### Completed workspace and next-plan observation (2026-10-09)

The visible workspace response adds a backend-derived `stage` and an `archive`
summary. Archive requires Local and Guardian CLOSED, the original validated
terminal receipt for this exact round, current complete and flat owned lots,
no close reservations, terminal order groups and no valuation quality gaps.
Late quantities or unresolved terminal facts return the position/review stage.
Fees may remain unknown or provisional; archive does not invent a zero fee.

A subsequent confirmed plan may observe an older completed round only after
that same proof succeeds against its original spec and exact execution context.
The new plan returns NOT_STARTED with no position and a separate `previous_round`
identity. Old lots, fills, costs and fees never become new-plan observations.
The final read also checks round identity and resource version. This is display
state; all existing start, reservation and risk gates remain in force.

The overview first performs one visible owner-scoped workspace GET. Completed
facts therefore do not depend on successful native quote qualification or an
available quote subscription. The archive panel reads the existing retained
`/performance` projection for the basket/environment only while visible and
expanded; refresh and pagination are explicit, hiding/navigating cancels reads.
No request collects remote performance or generates a new round. The original
start button is moved into the archive actions, retaining its CAS/idempotency
handler. Revaluation opens the existing editor; confirmation and start remain
separate actions. Historical results do not change with subsequent market quotes.

### Manual delivery-stock exit (2026-10-09)

The delivery-lot view now includes original, remaining, reserved, closed and
available shares from Orders. The user selects one exact lot/revision, whole
shares, a stock limit price and a reason. POST `/rounds/{id}/delivery-close`
uses the current round CAS, owner JWT and permanent idempotency key. The original
Local control worker retains the approval and frozen request before calling
Orders. Restarted workers read the same request/result; a native acknowledgement
or unknown outcome is never resent as a new order.

Orders reserves the selected delivery quantity under its existing account lock
and submits a MANUAL stock CLOSE through the existing stock order service,
shared cash admission and guarded Runner. Long deliveries sell, short deliveries
buy back. Risk independently verifies the delivery reservation and current native
stock inventory, including other live reductions; it permits only the attributed
delivery-review discrepancy, preserving all other Account gates. Short buyback
reserves full limit notional plus the configured closing fee bound.

The original terminal/reflection worker consumes actual independently matched
stock fills, releases unused quantity, and advances option ownership/event
checkpoints in the same transaction. It does not create option fills or an option
OrderGroup. Account delivery review clears only when no owned delivery balance
or close reservation remains and the other reconciliation checks pass.
Native corrections conflicting with reserved/executed stock exits require review;
they cannot silently erase an exit. Full lifecycle performance remains pending.


Local lifecycle performance and New York daily view (2026-10-09)
---------------------------------------------------------------
The existing Orders snapshot now retains only this round's latest attributed
native exercise/assignment/expiry effects, current delivery balances and settled
stock-exit executions. Native corrections replace older effects; zero reversals
remove them. Stock prices/quantities come from independently verified retained
reflection evidence. No synthetic option closing fill is created.

Shared round cash combines option entry/exit, native lifecycle cash and actual
attributed stock exits. Delivery stock fees retain the native reported value in
the existing commission_decimal field before legacy display rounding; late
reports revise the same execution and preserve commission currency. Only known
USD fees are included; absence/unknown currency keeps net cash unknown. Native
stock commission DTOs retain their existing numeric transport precision; no
extra precision is claimed. Reported fees remain provisional without source finality.

Realized results still require CLOSED, terminal orders, complete ownership and
flat option/delivery quantities/reservations. Date-only native events retain the
New York date and unknown exact close time/holding minutes. Background projection
remains independent of research consent. The page exposes option/native/stock
cash components; view=days groups each realized round once by New York close date,
with scoped pagination, explicit day drilldown and daily CSV. No page request
collects remote financial evidence or issues a trade.

Lifecycle rounds now use option.execution-sample/v2 in the original research
outbox. Pure option rounds retain the frozen v1 wire. The producer exports only
current native attributions linked to actual opening fills, scoped opaque activity
and stock-exit identities, actual delivery executions and pending/reserved shares.
Private account context/approval/raw events are omitted. FEES consent filters both
option and stock fees; missing fees preserve unknown net. Shared validation runs
before queueing. CLOSED requires complete, terminal, flat option/delivery facts;
closed_ny_date retains date-only closure without manufacturing an exact time.
Cloud reuses the same cash algorithm and updates the same source_event_id/round
revision with an exactly matching ACK. No new consent or user confirmation step
is introduced. This replaces the temporary RESEARCH_LIFECYCLE_CONTRACT_REQUIRED
guard; broader Studio statistics/UI and the full goal remain in progress.


### Owner-scoped diagnostic download

GET `/operations/diagnostics` downloads `option.local-diagnostics/v1` JSON from
current Local process/retained database facts only. Optional round_id first
checks that round's basket owner and includes its retained preparation, Risk
input/market/plan hashes, protection version/lease, checkpoint references and
market observation age. Missing evidence remains null; this does not probe a
broker or certify current protection. The general report has the first 50
owner-visible rounds and latest 50 audit summaries; a round report scopes those
lists to its basket. Coverage explicitly reports further rows and separate
observation times; it is not an atomic snapshot.

The export uses an explicit field allowlist, per-user hashed object/command
references, sanitized error codes and a canonical content_hash. It omits raw
account/profile/user identities, endpoint URLs, pairing/consent payloads,
credentials, raw broker events, complete entry specs, balances and audit bodies.
Cache-Control is no-store. The existing health page offers general and per-round
download buttons, reads only on click, and cancels on navigation/visibility loss.
It does not upload the report, issue trades, retry commands or alter consent.


## Workbench filters and summary CSV

GET `/baskets/export`, `/rounds/export`, `/calendar/export`, and `/audit/export`
reuse their list query objects and authenticated owner scope. The Orders page
uses `/rounds`; it exports round summaries, with execution details still under
the original explicit round tabs. Common filters include broker/environment,
account, underlying, basket, plan ID/version, template ID/version, state and
inclusive date bounds. Template version requires its ID; CUSTOM matches an
empty template pin list. Historical rounds and active calendar entries use the
frozen plan. Audit plan/template filters match bound rounds, controls, grants
or the original plan confirmation receipt, never the basket's latest plan.
Audit state means a state stored in that event; events without one do not match.
Creation/audit dates are UTC; rounds use the NY trade date; calendar uses the
plan trade date, falling back to expiry when no plan exists.

The UTF-8/BOM CSV contains summary columns, report_as_of, projection_revision
and report_filters, including all filtered rows rather than the current page.
Page cursors are rejected. The export reads bounded pages, rejects more than
10000 rows and returns EXPORT_SOURCE_CHANGED/409 if the owner's event revision
changes during the read. CSV text cells protect spreadsheet formula prefixes.
Headers include no-store, X-Options-As-Of, X-Options-Projection-Revision and
X-Options-Row-Count, including empty exports. The existing Gateway forwards
these headers and Content-Disposition. Date-only expiry at remains empty.
Unbound import audit events retain empty account/plan fields in full exports.
No raw audit payload, broker request, trading command, retry or consent write is
performed. Other detail-list exports and account/template settings remain in
the original implementation scope.

## Current account capabilities and installed rules

Authenticated GET `/accounts/current` reads the existing current execution context,
Account capabilities and Market adapter capabilities. It rechecks the context after
the independent reads, preserves source timestamps and reports UNKNOWN/STALE
without exposing upstream exception details. Structure readiness is a read-only
capability observation, never entry authorization. It does not switch accounts,
activate certification, fetch funds or submit orders.

GET `/templates/installed` lists the actual Local release T01 pin and owner-scoped
confirmed/current-plan references. GET `/templates/installed/{id}/{version}`
explicitly reads the matching definition; unsupported versions return 404.
Confirmed plans remain immutable. Account-level limit editing remains open. JSON policy installation is described below.

## JSON policy templates

POST `/templates/install` requires the authenticated Local administrator role and a
plain JSON template definition. Account/environment scope, supported algorithms,
expiry and immutable version hashes are checked. The definition and publication
basis are retained. Installation is owner scoped, durable, idempotent and audited;
it does not change baskets, confirmed plans or trades.

GET `/templates/installed` returns owner-scoped summary pages; details are explicit.
The list accepts the original `ListOptions` filters and policy kind. Account,
environment, basket and plan filters match immutable confirmed-plan references;
date filters use the stored installation UTC date. The built-in release has no
installation date and does not match a date filter. Cursors bind owner and filters.
GET `/templates/installed/export` returns up to 10000 matching summary rows from
the same read transaction, with as-of/revision/filters and CSV formula protection.
It rejects page cursors, contains no definitions or signatures, and does not
install/apply templates or change confirmed plans.
PRICING, TIMING and EXIT definitions share the same restricted schemas with Studio.
POST `/baskets/{id}/templates/apply` copies defaults and permitted explicit overrides
only to the next saved draft, pins the exact version/hash and requires basket CAS.
Active rounds retain their plan. Generation preserves timing/exit pins and uses
the installed pricing pin for its quote variant. CUSTOM pricing removes its pricing
pin; saving edited preferences clears template pins. Valuation, precheck, user
confirmation and start remain independent. Research publication stays RESEARCH_ONLY;
installation does not certify models or broker capabilities.

`GET /accounts/current/limits` reads Risk's current shared-account limits and
usage after guarding the established execution context. `POST` requires Local
administrator authority, explicit context, expected setting version and an
Idempotency-Key. It forwards only maximum open risk cash and buying-power
claim limit, with the authenticated actor, to Risk's durable command boundary.
No caller-supplied balances, certification or account activation flags are
accepted. The account and research settings pages expose this panel only after
a user click, including when Studio pairing is unavailable.

Account risk settings are independent of runtime admission budgets. GET returns
persistent user values and their CAS version; unconfigured amounts are null,
not synthetic defaults. An authorized Local administrator can save for the same
stable broker/environment/account across reconnect generations, without an
activated budget or installed activation policy. A dialog for a different
current account is rejected, and ordinary users remain read-only. Saved user
limits are the authoritative configured risk/BP bounds; actual broker funds,
permissions and independent admission evidence still govern later execution.
Saving never activates, switches an account, renews proof or submits an order.

`GET /accounts/current?include_permissions=false` reads the current identity
and Adapter metadata without a remote broker permission request. The UI uses
this for the account shell and loads permissions only on an explicit click;
the default API/MCP read retains the full permission observation. Late UI
results must match all account/context fields, including generation.

Page visibility owns only live subscriptions, not the route or editor lifetime.
Streams resume from the acknowledged event cursor without reconstructing an
open dialog. Initial workspace reads never trigger valuation commands. Cloud
frozen references are separate on-demand reads with bounded leg concurrency.
See `docs/options/UI_Loading_Refactor_20261026.zh-CN.md` for measurements and
the loading/refetch design.

## Pause new option entries while retaining protection

`ATI_OPTIONS_NEW_ENTRY_ENABLED` is a startup setting in both
`config/options_service.env` and `config/risk_service.env`. It accepts only
`true` or `false` (case insensitive); an invalid value rejects startup. Omitted
means `true` for existing installations. It never grants broker/account
certification, activation or entry-policy permission.

To pause, set Risk's value to `false` and restart Risk normally, keeping its
Guardian loop enabled. Then set Options to `false` and restart Options. Keep
Orders, Runner, Account and Market running. Risk rejects new preparation,
opening replacements, reservation claims and final opening dispatch authority
with `OPTIONS_NEW_ENTRY_DISABLED` / HTTP 503. Existing opening orders already
sent to the broker still reconcile; pausing does not cancel them or assume
they were unfilled.

Options rejects new manual starts, new daily-first approvals and opening
reprices. Existing daily approval is not consumed during pause; its original
expiry and user stop rules remain effective. Pending preparation/intake and
opening-reprice controls retain their original IDs and retryable state.
Unknown effects and existing exposure are not released because of the flag.
Previously committed start/approval/preparation/replacement receipts remain
available through their original idempotency keys.

Queries, reconciliation, imports, audit, research exchange, cancellation,
Guardian lease recovery, close requests, tightened stops, closing reprices and
emergency exits continue. The flag does not liquidate existing positions.
Options `/health`, authenticated operations health and the redacted diagnostic
package expose `new_entry_enabled`; the health page shows the local process
setting, not a claim about Risk or broker connectivity.

To resume, set Risk to `true` and restart it, then set Options to `true` and
restart it. Existing pending requests resume with their retained identities
and normal current-policy/data/deadline checks. Do not create substitute
commands for unknown submissions or extend expired daily approvals.

## Legacy-schema downgrade gate

The public updater runs `scripts/options_upgrade_guard.sh` before stopping
the current applications or replacing files. Both authoritative Local/public
SQL files declare `ATI_OPTIONS_SCHEMA_VERSION: 1`. A target without a supported
version or without the required option tables must pass a read-only check in
the current Orders container. The updater prefers the installed guard over a
downloaded one; missing tooling, partial schema, unavailable services or stale
evidence reject the downgrade and leave current protection running.

The check reads all accounts' current round/protection/order/reservation/lot,
unknown dispatch, inbox, recovery and daily-grant facts. It validates the latest
Account snapshots using the existing checkpoint and five-second freshness
rules, including unowned native options. Delivery balances reuse Orders'
existing attribution and independently proven stock-settlement reader.
Nonzero quantities and unresolved facts block the old schema. For a flat
installation, running Risk `/healthz` and Options `/health` must explicitly
report disabled option entry; the database is checked again after this proof.
An edited env file alone is insufficient.

This gate neither submits orders nor cancels/rewrites stored facts. Compatible
schema upgrades keep the original backup/upgrade path. Reproducible artifacts,
image compatibility, deployed container/network checks and the complete
new-install/upgrade acceptance remain in the original release work.

### Archived workspace report

The retained performance pane provides an explicit “导出本组合轮次报告 CSV”
action. It uses the existing authenticated `/performance/export` endpoint with
the current basket ID, its execution environment and `view=rounds`, without a
page cursor or limit. The file contains all retained round summaries for that
basket, including cashflow, fee quality and source timestamps; it does not
collect new broker data or depend on research-upload consent. The download is
requested only on click and canceled when its pane or page becomes hidden or
navigation aborts the workspace.

### Workbench start integration

The `/baskets/{basket_id}/start` receipt identifies the created round with
`round_id`; the workbench navigates to that round and reads its frozen plan.
To drive this same operation through the formal UI in the existing two-leg
Local/Guardian MariaDB scenario, start `frontend-options` with Vite, set
`ATI_OPTIONS_UI_TEST_URL` to its origin and run
`tests/risk_service/test_options_guardian_inputs_mariadb.py` with the existing
isolated `ATI_OPTIONS_TEST_DB_URL`. Playwright is a test-only dependency.
Browser API requests reach the scenario's actual authenticated ASGI app;
retained SSE frames use `follow=false` to bound reads. This check covers the
start action and round navigation, not continuous streaming or broker
certification. It preserves the original financial scenario and order count.

The same existing main flow can use real loopback HTTP for Local, Risk, Orders,
Account, Market and Runner by setting `ATI_OPTIONS_NETWORK_TEST=true`. Run from
the Local repository with the original isolated `ATI_OPTIONS_TEST_DB_URL`:

```bash
ATI_OPTIONS_NETWORK_TEST=true python -m pytest -q -s tests/risk_service/test_options_guardian_inputs_mariadb.py
```

The fixture allocates temporary loopback listeners and prints per-service request
counts, preserves the original bodies, credentials and assertions, and closes
the servers on exit. Fixture jobs remain manually driven; provider responses,
quote pubsub and paired exchange still use their original synthetic boundaries.
This verifies HTTP transport of the existing business flow, not complete process
deployment, continuous streaming or actual broker-account certification.

Guardian late-exposure recovery explicitly renews the claimed writer lease
before reading Orders and restoring protection. A same-owner claim alone retains
the old deadline; renewal uses the returned owner/epoch and the ordinary Orders
lease rules. Expired or fenced renewals remain pending for the next recovery pass.

### IB deployment environment

The IB candidate 0.4.0rc1 supports explicit `BROKER_RUNNER_IB_ENVIRONMENT`
(`paper` by default, or `live`) with the existing Gateway host/port and
`BROKER_RUNNER_IB_ACCOUNT`. Live requires the exact configured native account;
the adapter checks the current managed account on every read. Orders require a
certified shape matching that environment and raw callbacks retain their scope.
Gateway login credentials remain deployment-owned. A fresh deployment profile
records the selected environment; the initialization command rejects an
environment change on an existing profile, preserving its accounts and trades.
The Flex configuration API cannot change connection environment. Completing
this configuration code does not satisfy the original actual-account Live
certification, limit and emergency-exit requirements.


### 接收箱筛选与导出

`GET /options-api/v1/imports` 使用与其他业务列表相同的 `ListOptions`：日期按接收创建 UTC 日，状态按导入状态，环境来自组合定义；账户/券商来自已经保存的本地复核绑定。标的匹配包中方案，组合/计划匹配同一方案已经接受后的当前本地组合，模板匹配其当前计划或草案 pins。尚未绑定/接受的方案不冒充本地账户或模板。游标绑定用户与完整查询范围，列表只返回摘要，打开详情才返回原件。

`GET /options-api/v1/imports/export` 复用相同查询/权限与既有有界 CSV 导出（最多10000行），带读取时刻、投影版本和筛选条件；发生本地事件版本变更则409。导出不含组合定义、复核正文、完整方案或凭据。前端按当前已提交查询条件导出，不读取未提交筛选，不触发复核、交易或研究上传。

导入列表默认每页 10 包，在 SQL 分页之前隐藏全部方案都已关联到当前用户已归档组合的包；未接受或仅部分归档的包继续显示。`include_archived=true` 可包含归档包，该条件绑定分页游标和 CSV 导出范围。列表返回 `selection_leg_counts`，按原始方案逐项保留腿数，不使用组数或合约张数推算，也不返回组合定义正文。前端滚动到底部追加下一页，并在导入/组合状态推送后更新已加载范围。列表顶部只保留归档筛选及其右侧的已加载数量数字，页面标题与主操作统一放入顶部标题栏，其他期权页面使用相同布局。

导入详情自动读取当前账户；待复核、复核失效或同账户连接代次变化时自动请求复核，待完成后通过事件推送刷新。连接失败自动退避重试；不同账户不重新绑定。逐项 `REVIEWED` 表示合约精确匹配通过，报价完整性由留存快照及原因码单独说明；界面据此区分“合约与报价已复核”“合约已核对 · 报价不完整/不可用”，不将缺报价描述成完整通过。报价缺失时，已接受方案按留存回执的逐项 basket_id 提供组合详情入口；尚未接受的方案可手动重新获取报价，沿用当前账户及资源版本发起复核，并由事件推送刷新结果，不触发接受或开始交易。已经接受的回执保持原账户和复核事实；已经创建草案的导入详情不再显示账户与复核操作区。用户仍需明确确认接受方案，系统只创建本地草案。回执由后端留存并自动回传 Studio，导入详情不显示回执和手工导出入口。


### 保护观察失败与运行健康

Local 的轮次刷新失败现在保留 `local_observation` 的最近尝试、错误码及最近成功读取时刻。已开仓轮次的 Risk 状态、实际持仓和 health reasons 保持原观察事实；失败不会将保护改为 CLOSED、伪造平仓或改变权限。下一次实际保护读取成功后清除本地错误，更新成功读取时刻。

轮次摘要仅附留存保护状态/版本/租约到期、最近保护评估、行情观察/有效期/feed/能力版本及是否已有退出意图。健康页、轮次及订单详情显示读取失败和“退出已触发、尚未确认平仓”，EXIT_BLOCKED_PRICE 明确显示当前价格不可用；读取时刻不当作 Guardian 心跳。脱敏诊断仅加入允许的本地错误码和时刻，不输出服务错误正文、writer身份或完整行情。页面仍按需读取现有 API，不探测券商、不重试交易或改变保护。


### 运行健康轮次筛选与导出

`GET /options-api/v1/operations/health` 使用原 `ListOptions`，默认50/上限200；轮次可按账户/环境/券商、标的、组合、冻结计划/模板版本、状态及纽约交易日筛选，复用原 owner/query-bound 游标。响应 `round_filters` 表示已查询条件，`summary_scope=ALL_OWNED_ROUNDS_AND_CURRENT_PROCESS` 表示进程、队列和状态总计仍为整个当前用户范围；这些摘要不随轮次列表缩小。

健康页的 CSV 复用 `/rounds/export`，移除分页参数并导出当前已查询范围；原有 as_of/事件版本/10000行上限和事件变化409保持。轮次 CSV 附本地读取/保护观察摘要，并保证 `resource_version` 为列表的 Local 轮次版本，不被保护 session 版本覆盖。页面点击才请求，隐藏/离开沿原取消逻辑；不触发券商读取、重查保护、交易控制或研究上传。脱敏 JSON 诊断仍是独立既有入口。


### Current local RC10 runtime preparation (2026-10-12)

The existing `.venv` uses Python 3.9.6 and is kept unchanged. The independent
Python 3.11.14 environment is
`dist/options-local-20261012-sdk-rc10/.venv-options-v9`. Its 72 packages pass
`uv pip check`; the four wheels were installed from the existing hash lock.

The Options environment has been generated with existing Local JWT/database/
Redis values. One new six-identity Options private HTTP credential map is stored
consistently in the root and six service environments; other values are unchanged.
Credentials remain untracked, are not included in the release manifest, and must
not be printed. Options new entries remain disabled. Existing service processes
have not been restarted, so this preparation does not prove that they have loaded
the new map or SDK.

Use the dedicated interpreter for subsequent Local runs:

```bash
export BACKEND_PYTHON="$PWD/dist/options-local-20261012-sdk-rc10/.venv-options-v9/bin/python"
```

Before starting the real stack, apply the original documented SQL install/upgrade
procedure and coordinate loading this same map in all participating services.
This preparation validated `create_runtime` with actual Options configuration
without starting its lifespan or accessing the database, Redis or broker.
It did not perform an actual stack startup or certify any account.

Studio trust/pairing and licensed model reference file/hash are not configured.
Their existing interfaces remain implemented; install actual authorized inputs
before validating those paths. Do not substitute fixture authorization credentials or reference
papers for a real installation. Market-hour Paper, lifecycle/Live and original
vendor/PIT qualifications remain pending.


### Actual Local Options service startup (2026-10-12)

The `LOCAL_ORCHESTRATION` and `LOCAL_IMPORTS` blocks of authoritative
`data/algo_trader.sql` have now been installed in the actual Local database.
Only 27 previously absent `option_local_*` tables were created; all were empty,
no fixture rows were inserted, and existing business tables were unchanged.

`ati-options-local-rc10` is running on the existing `stack` network using
`ati-options-local-service:engineering-7cc25c36-rc10` and the original Options
Dockerfile. The image uses the already verified dependency base and SDK named
context. Its 40 Options / 376 Shared / 16 Broker SDK Python files match the current
source. Health at `http://127.0.0.1:8118/health` is 200 and reports new entry disabled;
actual service registration is present, with no process restart after successful
startup. This is only the Options component; the remaining participating processes
and Gateway have not been started or restarted by this step.

Compose parses dotenv quotes. A direct `docker run --env-file` treats them
literally, so the direct startup rendered `dotenv_values` into a temporary 0600
Docker env file and removed it after injection. Do not pass the shell-quoted JSON
map directly to Docker CLI or print it. The failed first container was stopped
and removed before the corrected instance was created.

The service stays running with new entries disabled. Studio pairing and model
references remain unconfigured; whole-stack and native Paper certification remain
pending. No broker call, order or model-reference substitution was made.


### Stage-based workspace and chart price revisions (2026-10-23)

The basket detail uses preparation, trading and records views. The existing
preferences, AI/template/research, review and confirmation contracts remain in
the unified plan dialog. Saving a draft does not confirm it. While a round is
active, save/adopt can revise only the next plan version; the round retains its
frozen plan and confirmation remains blocked until it completes. The execution
details dialog retains close, cancel, carry, emergency takeover and receipts.

The market view subscribes on mount to the underlying and every fixed leg;
chart visibility only controls history loading. Hiding the browser or leaving
the detail cancels its lease. Transport/lease failures reconnect with backoff;
non-retryable errors retain an explicit retry action. Frames retain timestamps,
stale/error state and provider-backed display-only market-session evidence.
Nested combination windows isolate DOM events, quotes and price targets.

Chart edits distinguish unsaved per-leg plan references, active order limits and
current holding protection. Net plan references remain derived from leg inputs.
Dragging an active order or protection line opens a review dialog and does not
send a command until explicitly submitted. Optional `leg_prices` on `reprice`
are validated against the exact frozen signed ratios; execution remains a group
order. Receipts retain the round, target group and CAS versions through refresh,
cancellation, replacement and reconciliation; acceptance is not a fill.

POST `/options-api/v1/rounds/{round_id}/revise-prices` uses the existing durable
control receipt flow and the shared SDK `ProtectionTighten.price_revision`
flag. It permits price changes only for reconciled ARMED holdings, retaining the
confirmed algorithm and original risk floor. Trailing checkpoints cannot move
backwards. Exit-price changes invalidate a prior overnight review/approval.
The original monotone `tighten` operation remains available. Local Options and
Risk must run the updated shared SDK together; this source change does not
restart services or assert deployed SDK parity.

The holdings strip requests `open_positions_only` before pagination, excludes
fully closed rows, preserves unknown/residual/reconciling ownership, and folds
market-closed rows only when provider calendar evidence establishes closure.
Legs, fills, fees and historical attribution remain in details and records.

### ETH charts and premarket workspace references (2026-10-24)

Date-selected workspace history covers 04:00–20:00 America/New_York and
retains native stock ETH bars even when the option tape is empty. Runner stock
history continues to request `use_rth=False`; feed coverage still depends on
the configured broker source. No bars are fabricated from quotes.
An option-history permission/capability refusal is returned as `option_error`
and does not suppress the separately authorized underlying chart. Context,
ownership and binding failures still fail the whole request.

The price editor sends `purpose=RESEARCH` to workspace estimates. A retains
the last native option quote, its original clock and stale/skew warnings. B
uses the native option IV with the newer underlying snapshot, including ETH,
and current rate/dividend/calendar references. Missing native IV cannot be
replaced by inverting a stale option premium against a different stock clock.
Research receipts and model evidence remain nonexecutable and retain separate
quote, IV, stock and calculation timestamps. The endpoint's default ENTRY
mode and the independent Risk entry path retain their original freshness and
synchrony limits. Saving research references never authorizes an opening.

