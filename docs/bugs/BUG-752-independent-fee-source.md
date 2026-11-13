# BUG-752: separate fee reserves from an impossible empty-account CLOSE what-if

The new optional Risk-owned source is disabled by default. It does **not** supply
or approve IBKR rates and does not prove that the reported account can trade.
An operator must first obtain and review an actual all-component fee policy,
including commissions, exchange, clearing and regulatory charges for BOTH sides.
The source document hash is provenance, not a cryptographic broker signature.
No example amounts or live account configuration are installed by this change.

`RISK_OPTIONS_REGISTERED_FEE_POLICIES` accepts reviewed definitions matching
`RegisteredOptionFeePolicy`. Definitions include exact execution context,
policy/revision, source reference/document hash, USD, structures, underlying,
expiry/strike/order-price bounds, groups and attempts, separate OPEN/CLOSE
fixed/per-contract cash reserves, and validity dates. Startup retains each exact
revision in the existing immutable policy-definition store under `fee-source:`.
Changing a saved revision fails startup. Removal/replacement/expiry prevents
retained evidence from claiming or dispatching; it never renews old observations.
Explicit complete account funding policies still take precedence.

The first source contract supports only the existing standard paid-long PAPER
scope (LONG_CALL/PUT/STRADDLE/STRANGLE, non-0DTE, intraday, no overnight, no model
pricing or leg fallback). It does not enable LIVE, spreads, shorts, extra risk,
certification, or `CONFIRMED_OPEN`. Unsupported or uncovered configured sources
fail closed, without silently falling back. With no configured source the prior
native behavior remains, including an explicit unsupported CLOSE failure.

A real exact OPEN what-if is still mandatory. Its request hash, scope, clocks,
qualified vector and raw native observation remain bound to the retained proof.
Unknown native commissions remain unknown. The registered fees are independently
labeled `NATIVE_OPEN_REGISTERED_FEES`, not copied into a fictional CLOSE preview.
The model reserves both directions over all frozen attempts, retains native
margin when larger, and leaves all quote, Account, Risk, exposure, Guardian,
order-writer and protective-close checks in place. Initial native freshness stays
five seconds; claim handoff never extends the original observation's validity.

Deploy matching shared SDK and Risk code together. No deployment, broker call,
account policy activation, order or research task is performed by these changes.
Until a real reviewed fee source and deployed native retest exist, BUG-752 remains
partially implemented, not verified resolved.

Validation uses synthetic native observations, actual Risk prepare/Guardian claim
and dispatch-approval methods, no native send, and in-memory SQL models. It is not
MariaDB concurrency/CAS or live source authenticity verification.
