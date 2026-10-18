"""Options requests Market-owned model inputs; it never reads reference bytes."""
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.model_pricing import UnderlyingThreshold, TargetProfitCap
from ati_shared_sdk.common.options.stress_pricing import StressScenarioCap
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.models import CreateProposal


class CreateServerResearchProposal(EvidenceModel):
    proposal: CreateProposal
    threshold: UnderlyingThreshold | None = None
    profit_cap: TargetProfitCap | None = None
    stress_cap: StressScenarioCap | None = None


class LocalModelSource:
    def __init__(self, path=None, content_sha256=None):
        if path is None and content_sha256 is None:
            self.content_sha256 = None
            return
        require(bool(path) and isinstance(content_sha256,str) and len(content_sha256)==64 and
            all(c in '0123456789abcdef' for c in content_sha256),
            'MODEL_SOURCE_CONFIG_INVALID','Model reference file and its SHA256 must be configured together.')
        self.content_sha256 = content_sha256

    async def inputs(self, market, spec, groups, terms, *, feed):
        query = OptionModelInputQuery(context=spec.execution_target,legs=spec.legs,bindings=spec.bindings,
            purpose='ENTRY',feed=feed,max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,groups=groups,
            risk_budget_cash=spec.risk_policy.max_loss_cash,expected_reference_sha256=self.content_sha256,
            threshold=terms.threshold,profit_cap=terms.profit_cap,stress_cap=terms.stress_cap)
        result = await market.model_inputs(query)
        return result.model_inputs, result.source, result.market
