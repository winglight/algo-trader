"""Bounded projection of genuine Risk-owned request and entry evidence."""
def subject(request,evidence,*,current_account=None):
    from ati_shared_sdk.common.copilot_assessments import digest
    spec=request.spec
    account=current_account or evidence.account
    observation=account.observation.model_dump(mode='json')
    ownership=account.ownership
    quote_times=([evidence.underlying.as_of] if evidence.model is not None and evidence.underlying is not None
        else [quote.as_of for quote in evidence.market.quotes])
    projected=dict(
        evidenceHash=evidence.evidence_hash,evaluatedAt=evidence.evaluated_at,expiresAt=evidence.expires_at,
        metrics=evidence.metrics.model_dump(mode='json'),market=evidence.market.model_dump(mode='json'),policy=evidence.policy.model_dump(mode='json'),
        accountObservation=observation,accountOwnership=dict(checkpoint=ownership.checkpoint,asOf=ownership.as_of,complete=ownership.complete),
        accountCapabilities=account.capabilities.model_dump(mode='json'),accountComplete=account.complete,
        sourceTimes=[account.observation.as_of,ownership.as_of,*quote_times],
        model=evidence.model.model_dump(mode='json') if evidence.model is not None else None,
        underlying=evidence.underlying.model_dump(mode='json') if evidence.underlying is not None else None)
    # Only observation clocks and proof identities are removed for comparison.
    # Original bytes/clocks stay in the frozen evidence. Economic values,
    # contracts, policy IDs/revisions, permissions and binding generations stay.
    ignored={'as_of','broker_as_of','observed_at','received_at','recorded_at','snapshot_at','expires_at','valid_until','evaluated_at','snapshot_id','evidence_hash','snapshot_hash','observation_hash','ownership_hash','market_hash','calendar_hash','preview_hash','source_checkpoint','source_ref','preview_id','request_id','checkpoint','account_sequence','financial_sequence','sequence',
        'sourceTimes','evidenceHash','evaluatedAt','expiresAt','asOf'}
    def material(value):
        if isinstance(value,dict):return {key:material(child) for key,child in value.items() if key not in ignored}
        if isinstance(value,list):return [material(child) for child in value]
        return value
    projected['materialVersion']=digest(material(projected))
    return dict(instrument=spec.legs[0].contract.underlying,request=request.model_dump(mode='json'),ownerEvidence=projected)
