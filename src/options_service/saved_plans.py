"""Persist executable settings directly; saving is not an order or market approval."""
from uuid import uuid4
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import PlanVersion
from ati_shared_sdk.common.options.plan_profiles import require_execution_algorithm
from .repository import wire, row
from .plan_snapshot import freeze_references


async def publish_saved_plan(repository, session, basket, draft):
    from .plan_binding import plan_spec
    reviewed_spec = draft['spec']
    spec = plan_spec(reviewed_spec).model_dump(mode='json')
    require_execution_algorithm(spec)
    plan = dict(plan_id='plan_' + str(uuid4()), basket_id=spec['basket_id'], version=spec['plan_version'],
        spec=spec, content_hash='0'*64, resource_version=basket['resource_version']+1, status='CONFIRMED')
    plan['content_hash'] = content_hash('PlanVersion', plan)
    plan = PlanVersion.model_validate(plan).model_dump(mode='json')
    references = freeze_references(plan, reviewed_spec, draft, draft.get('model_policy'), saved_configuration=True)
    from .grants import DailyGrantRepository
    await DailyGrantRepository(repository).revoke_available(session, spec['basket_id'], 'PLAN_CHANGED')
    await session.execute('''INSERT INTO option_local_plan
        (plan_id,basket_id,version,payload,payload_hash,reference_snapshot,reference_snapshot_hash)
        VALUES (:id,:basket,:version,:payload,:hash,:references,:references_hash)''',
        dict(id=plan['plan_id'],basket=spec['basket_id'],version=plan['version'],payload=wire(plan),hash=digest(plan),
             references=wire(references),references_hash=digest(references)))
    await session.execute('''UPDATE option_local_basket SET current_plan_id=:plan,plan_version=:version,
        resource_version=resource_version+1,status=:status WHERE basket_id=:basket''',
        dict(plan=plan['plan_id'],version=plan['version'],basket=spec['basket_id'],
             status='RUNNING' if basket['status']=='RUNNING' else 'READY'))
    await session.execute('DELETE FROM option_local_draft WHERE basket_id=:basket',dict(basket=spec['basket_id']))
    active=await row(session,'SELECT round_id FROM option_local_round WHERE active_basket_id=:id',dict(id=spec['basket_id']))
    return dict(basket_id=spec['basket_id'],resource_version=plan['resource_version'],saved=True,plan=plan,active_round_id=active['round_id'] if active else None)
