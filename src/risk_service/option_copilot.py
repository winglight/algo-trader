"""Risk-owned evidence for optional direct-option assistance; no order authority."""
from ati_shared_sdk.common.copilot_assessments import AssessmentError,digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from .copilot_assessment import subject

async def assess(service,request,*,event_type='ORDER_INTENT',event_key=None,order_ids=(),event_data=None):
    gate=getattr(service.guardian,'assessment_gate',None)
    if gate is None or not await gate.covers('OPTIONS'):return dict(enabled=False,executionAuthority=False)
    policy=await gate.repository.policy()
    if event_type=='ORDER_INTENT' and policy.mode!='REQUIRED':return dict(enabled=True,deferred=True,executionAuthority=False)
    try:
        evidence=await service.evidence(request)
        payload=subject(request,evidence)
    except OptionDomainError:
        if event_type=='ORDER_INTENT':raise
        payload=dict(instrument=request.spec.legs[0].contract.underlying,request=request.model_dump(mode='json'))
    payload.update(orderReference=request.command_id,orderIds=list(order_ids),orderEvent=event_data or {})
    if order_ids:payload['orderId']=order_ids[0]
    identity=request.command_id if event_type=='ORDER_INTENT' else 'option-event:'+digest([request.command_id,event_key])
    try:
        receipt=await gate.admit('OPTIONS',identity,payload,event_type=event_type)
        if receipt is not None:
            current=subject(request,await service.evidence(request))
            current.update(orderReference=request.command_id,orderIds=list(order_ids),orderEvent=event_data or {})
            if order_ids:current['orderId']=order_ids[0]
            await gate.validate('OPTIONS',identity,current,receipt)
        return dict(enabled=True,assessmentId=receipt['id'] if receipt else None,executionAuthority=False)
    except AssessmentError as error:
        if event_type == 'ORDER_INTENT':
            service.guardian.copilot_notifications.interception(request.spec.legs[0].contract.underlying, None, error.code)
        raise OptionDomainError(error.code,'Copilot entry assessment refused this order.',status=409) from None
