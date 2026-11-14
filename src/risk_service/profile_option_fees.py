"""Risk consumption of current-bound IB profile assumptions, without fee authority.

Each side uses its own real BBO premium scenario. A net combination limit is
never split into invented leg prices, and incomplete charges cannot fund entry.
"""
import asyncio

from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import decimal_value, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.schedule import entry_day


def build_profile_fee_proof(**values):
    from ati_shared_sdk.common.options.profile_fee_evidence import NativeOpenProfileFeeEvidence
    try:
        return NativeOpenProfileFeeEvidence(**values)
    except ValidationError as exc:
        # Pydantic wraps ValueError subclasses raised by source validators.
        # Preserve their stable domain reason instead of leaking inputs or500.
        for issue in exc.errors(include_input=False):
            cause = (issue.get('ctx') or {}).get('error')
            if isinstance(cause, OptionDomainError):
                raise cause from exc
        raise OptionDomainError('PROFILE_FEE_EVIDENCE_INVALID',
            'Native OPEN and profile fee sources do not match the installed evidence contract.') from exc


async def current_profile_source(runner, target):
    # Old in-process providers without this optional integration retain their
    # original native path; deployed typed Runner clients always implement it.
    read = getattr(runner, 'current_option_fee_source', None)
    if read is None:
        return None
    result = await read()
    require(result.profile_id == target.profile_id,
        'FEE_PROFILE_SOURCE_INVALID', 'Fee assumptions belong to another broker profile.')
    if not result.configured:
        return None
    source = result.profile_source
    require(source is not None and source.context == target,
        'EXECUTION_TARGET_CHANGED', 'Current fee profile changed its exact execution context.')
    return source


async def collect_profile_fees(runner, market, request, source, *, now):
    from ati_shared_sdk.common.options.ibkr_fees import IBKROptionFeeQuery
    spec = request.spec
    query = OptionMarketQuery(context=request.context, legs=spec.legs, bindings=spec.bindings,
        purpose='ENTRY' if request.assessment_phase == 'ENTRY' else 'RESEARCH',
        max_age_ms=spec.entry_policy.max_quote_age_ms,
        max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms)
    snapshot = await market.snapshot(query)
    require(snapshot.query == query and not snapshot.missing_contract_ids,
        'PROFILE_FEE_PREMIUM_UNAVAILABLE', 'Fee estimation needs each exact option leg quotation.')
    quoted = {quote.contract_id: quote for quote in snapshot.quotes}
    premiums = {}
    for action in ('OPEN', 'CLOSE'):
        rows = []
        for leg in spec.legs:
            quote = quoted.get(leg.contract.contract_id)
            buy = leg.ratio > 0 if action == 'OPEN' else leg.ratio < 0
            premium = None if quote is None else (quote.ask if buy else quote.bid)
            require(premium is not None and decimal_value(premium) >= 0,
                'PROFILE_FEE_PREMIUM_UNAVAILABLE', 'A fee scenario requires a real price for each leg and side.')
            rows.append(dict(leg_id=leg.leg_id, premium=premium))
        premiums[action] = rows
    estimates = await asyncio.gather(*(runner.estimate_option_fees(IBKROptionFeeQuery(
        legs=spec.legs, premiums=premiums[action], groups=spec.groups,
        attempts=1 if action == 'OPEN' else spec.order_policy.max_attempts,
        action=action, trade_date=entry_day(spec, now, review=request.assessment_phase == 'PLAN_REVIEW'),
        # Future venue, liquidity and participant facts are deliberately unknown.
        # Continuous-session DAY LMT is the scenario; it is not an auction order.
        order_kind='SIMPLE' if len(spec.legs) == 1 else 'COMPLEX', auction='NONE',
    )) for action in ('OPEN', 'CLOSE')))
    require(all(item.profile_source == source for item in estimates),
        'FEE_PROFILE_SOURCE_CHANGED', 'Profile fee assumptions changed while collecting the scenarios.')
    if not all(item.estimate.complete for item in estimates):
        # Only installed component names/codes are exposed, never source account
        # payloads. The refusal tells the user which assumptions are missing.
        missing = []
        for action, item in zip(('OPEN', 'CLOSE'), estimates):
            components = getattr(item.estimate, 'components', ())
            codes = sorted({reason for component in components if component.cash is None
                for reason in component.reason_codes})
            missing.append(action + '[' + ','.join(codes or ['UNKNOWN_CHARGES']) + ']')
        raise OptionDomainError('PROFILE_FEE_ESTIMATE_INCOMPLETE',
            'IB profile fee scenarios are incomplete: ' + '; '.join(missing) + '.',
            next_action='Open the current IB profile options fee assumptions and inspect the itemized fee sources. Unknown charges cannot be treated as zero.')
    return snapshot, estimates[0].estimate, estimates[1].estimate


async def validate_profile_fees(runner, request, retained, *, now):
    from ati_shared_sdk.common.options.contract import content_hash
    proof = retained.profile_fee_model
    require(proof is not None and request.model_policy is None
        and retained.context == request.context
        and retained.plan_hash == content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json')),
        'EXPOSURE_POLICY_CHANGED', 'The retained fee model differs from this exact execution.')
    require(proof.purpose == request.assessment_phase,
        'PLAN_PREPARATION_SCOPE_INVALID', 'A retained read-only fee proof cannot become entry authority.')
    current = await current_profile_source(runner, request.context)
    require(current is not None and current == proof.profile_source,
        'FEE_PROFILE_SOURCE_CHANGED', 'The original profile fee assumptions changed or were withdrawn.')
    require(utc_datetime(retained.as_of) <= now < utc_datetime(retained.expires_at),
        'EXPOSURE_ESTIMATE_EXPIRED', 'The original native and quote observations expired; they were not renewed.')
