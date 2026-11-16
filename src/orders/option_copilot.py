"""Optional evaluations follow native option submission/fill commits."""
import asyncio
import logging
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from .options_store import row,rows
from .options_ownership import payload

LOGGER=logging.getLogger(__name__)

class OptionCopilot:
    def __init__(self,sessions,gate,risk):self.sessions,self.gate,self.risk=sessions,gate,risk

    async def before(self,request):
        if self.gate is not None and await self.gate.covers('OPTIONS',required=True):
            return await self.risk.copilot_assessment(request)

    async def _after(self,request,event_key,order_ids,event_data):
        try:await self.risk.copilot_assessment(request,event_type='ORDER_EVENT',event_key=event_key,order_ids=order_ids,event_data=event_data)
        except Exception:LOGGER.exception('copilot.options.post_assessment.unavailable',extra={'copilot.subject_id':request.command_id,'copilot.event_type':event_key})

    async def changed(self,target,*,group_id=None,event='FILL',event_data=None):
        if self.gate is None or self.risk is None:return
        policy=await self.gate.repository.policy()
        if policy.mode=='OFF' or (event=='SUBMITTED' and policy.mode!='ADVISORY'):return
        async with self.sessions() as session:
            groups=await rows(session,"""SELECT g.* FROM option_order_group g
                WHERE g.account_key=:key AND g.action='OPEN'"""+
                (' AND g.group_id=:group' if group_id else " AND EXISTS (SELECT 1 FROM option_order_leg l WHERE l.group_id=g.group_id AND l.filled_contracts>0)")+
                ' ORDER BY g.created_at DESC LIMIT 100',{'key':account_key(target),**({'group':group_id} if group_id else {})})
            selected=[]
            for group in groups:
                legs=await rows(session,'SELECT order_id,filled_contracts FROM option_order_leg WHERE group_id=:id ORDER BY leg_id',{'id':group['group_id']})
                selected.append((group,legs))
        for group,legs in selected:
            if len(self.gate.tasks)>=16:return
            try:
                request=OptionEntryRequest(context=target,spec=OptionExecutionSpec.model_validate(payload(group['frozen_spec'])),
                    command_id=group['command_id'],round_id=group['round_id'],order_group_id=group['group_id'],intent_id=group['intent_id'])
                from ati_shared_sdk.common.copilot_assessments import digest
                key=event+':'+digest(event_data or group['command_id'])
                task=asyncio.create_task(self._after(request,key,[leg['order_id'] for leg in legs],event_data or {}))
                self.gate.tasks.add(task);task.add_done_callback(self.gate.tasks.discard)
            except Exception:LOGGER.exception('copilot.options.post_assessment.invalid',extra={'copilot.subject_id':group['command_id']})

    async def fill(self,target,group_id,fill_id):
        from .options_fills import OptionFillRepository
        native=await OptionFillRepository(self.sessions).get_fill(target,fill_id)
        if native is not None:await self.changed(target,group_id=group_id,event='FILL',event_data=native)
