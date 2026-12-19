import asyncio
import ast
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,Mock
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.options_context_repository import VerifiedOptionConnection


def setup():
    when=datetime(2026,10,28,12,tzinfo=timezone.utc)
    observed=N(connected=True,connected_since=when)
    adapter=N(connection_state_snapshot=Mock(return_value=observed),set_option_event_handler=Mock(),
        option_account_identities=AsyncMock(return_value=['synthetic-native']))
    profile=N(profile_id='paper',current_broker_account_id='alias',revision=1,environment='PAPER')
    proof=VerifiedOptionConnection(broker='IBKR',environment='PAPER',native_identity_hash='a'*64,
        profile_id='paper',profile_account_id='alias',profile_revision=1,runner_instance_id='runner',
        connection_nonce='nonce',connected_at='2026-10-28T12:00:00Z')
    target=ExecutionTarget(account_id='synthetic-account',broker='IBKR',environment='PAPER',profile_id='paper',expected_generation=38)
    context=object.__new__(RunnerOptionContext)
    context._bound=(proof,target,'synthetic-native');context._bound_adapter=adapter;context._nonce='nonce'
    context._recoveries={'existing':'unchanged'};context._event_binding=(adapter,'existing-events');context._lock=asyncio.Lock()
    context.instance='runner';context.journal=None
    context.ib_account_mode=None
    context.active_adapter=lambda:adapter;context.active_profile=lambda:'paper';context.selected_profile=AsyncMock(return_value='paper')
    async def current(_):
        from ati_shared_sdk.common.options.canonical import utc_string
        return adapter,profile,{},'IBKR',profile.environment,utc_string(observed.connected_since),context._nonce
    context._current=current
    counter=[38]
    async def activate(new_proof):
        counter[0]+=1
        return target.model_copy(update={'expected_generation':counter[0]})
    context.repository=N(activate=AsyncMock(side_effect=activate),guard=AsyncMock())
    payload=dict(code=1102,reconnect_reason='ib_error_1102',connected_since=when)
    return context,adapter,observed,profile,payload


def test_maintained_ib1102_and_repeated_reads_do_not_change_generation_or_event_binding():
    context,adapter,observed,profile,payload=setup();before=context._bound
    async def check():
        for _ in range(5):
            context.connection_notice('restored',payload)
            target=await context.current_target()
            assert target.expected_generation==38
    asyncio.run(check())
    assert context._bound==before and context._nonce=='nonce'
    assert context._recoveries=={'existing':'unchanged'}
    adapter.set_option_event_handler.assert_not_called();context.repository.activate.assert_not_awaited()


@pytest.mark.asyncio
async def test_current_binding_checks_registry_once_and_still_fences_reconnect_during_db_read():
    context, _, _, _, _ = setup()
    context._current = AsyncMock(wraps=context._current)
    target = await context.current_target()
    context._current.assert_awaited_once_with('paper')
    context.repository.guard.assert_awaited_once_with(target, context._bound[0].connection_id)

    async def reconnect(*args):
        context.connection_changed()

    context.repository.guard.side_effect = reconnect
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await context.current_target()


@pytest.mark.parametrize('change',[
    lambda c,a,o,p,d: d.update(code=1101),
    lambda c,a,o,p,d: d.update(reconnect_reason='real_reconnect'),
    lambda c,a,o,p,d: d.update(connected_since=o.connected_since+timedelta(seconds=1)),
    lambda c,a,o,p,d: d.pop('connected_since'),
    lambda c,a,o,p,d: setattr(o,'connected_since',o.connected_since+timedelta(seconds=1)),
    lambda c,a,o,p,d: setattr(o,'connected',False),
    lambda c,a,o,p,d: setattr(c,'_nonce','already-invalidated'),
    lambda c,a,o,p,d: setattr(c,'_bound_adapter',object()),
    lambda c,a,o,p,d: setattr(c,'active_profile',lambda:'other'),
    lambda c,a,o,p,d: setattr(a.connection_state_snapshot,'side_effect',RuntimeError('unknown')),
])
def test_uncertain_or_changed_session_still_fences(change):
    c,a,o,p,d=setup();change(c,a,o,p,d);old=c._nonce
    c.connection_notice('restored',d)
    assert c._nonce!=old and not c._recoveries and c._event_binding is None
    a.set_option_event_handler.assert_called_once()


@pytest.mark.parametrize('notice',['disconnected','reconnecting','connected'])
def test_real_connection_notices_fence_even_when_timestamp_reused(notice):
    c,a,o,p,d=setup();c.connection_notice(notice,d)
    assert c._nonce!='nonce'
    target=asyncio.run(c.current_target())
    assert target.expected_generation==39 and c.repository.activate.await_count==1


def test_profile_revision_change_and_new_runner_still_acquire_new_generation():
    c,a,o,p,d=setup();p.revision=2
    c.connection_notice('restored',d)
    target=asyncio.run(c.current_target())
    assert target.expected_generation==39 and c._bound[0].profile_revision==2
    c._bound=None;c._bound_adapter=None;c.instance='new-runner';c._nonce='new-runner-nonce'
    target=asyncio.run(c.current_target())
    assert target.expected_generation==40 and c._bound[0].runner_instance_id=='new-runner'


def test_runner_callback_delivers_notice_metadata_without_inventing_reconnect():
    source=Path(__file__).parents[2]/'src/broker_runner/application.py'
    tree=ast.parse(source.read_text());handler=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='_handle_connection')
    context=N(connection_notice=Mock());payload={'code':1102,'reconnect_reason':'ib_error_1102'}
    scope=dict(Mapping=dict,Any=object,app=N(state=N(option_context=context)),
        asyncio=N(create_task=lambda x:None),_publish=lambda *a,**k:None,dataclass_to_payload=lambda x:x)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[handler],type_ignores=[])),str(source),'exec'),scope)
    scope['_handle_connection']('restored',payload)
    context.connection_notice.assert_called_once_with('restored',payload)


def test_actual_runner_notice_to_context_chain_keeps_1102_generation():
    c,a,o,p,payload=setup()
    source=Path(__file__).parents[2]/'src/broker_runner/application.py'
    tree=ast.parse(source.read_text());handler=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='_handle_connection')
    scope=dict(Mapping=dict,Any=object,app=N(state=N(option_context=c)),asyncio=N(create_task=lambda x:None),
        _publish=lambda *a,**k:None,dataclass_to_payload=lambda x:x)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[handler],type_ignores=[])),str(source),'exec'),scope)
    scope['_handle_connection']('restored',payload)
    target=asyncio.run(c.current_target())
    assert target.expected_generation==38
    c.repository.activate.assert_not_awaited()


def test_packaged_ib_callback_delivers_native_datetime_and_preserves_session():
    """Use the actual adapter submodule callback, not a serialized fixture."""
    import inspect
    import logging
    c,a,o,p,_=setup();root=Path(__file__).parents[2]
    adapter_source=root/'adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper/client.py'
    adapter_tree=ast.parse(adapter_source.read_text())
    notify=next(n for n in ast.walk(adapter_tree) if isinstance(n,ast.FunctionDef) and n.name=='_notify_connection_state')
    application=ast.parse((root/'src/broker_runner/application.py').read_text())
    handler=next(n for n in ast.walk(application) if isinstance(n,ast.FunctionDef) and n.name=='_handle_connection')
    scope=dict(Mapping=dict,Any=object,datetime=datetime,inspect=inspect,LOGGER=logging.getLogger(__name__),
        app=N(state=N(option_context=c)),asyncio=N(create_task=lambda x:None),
        _publish=lambda *a,**k:None,dataclass_to_payload=lambda x:x)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[notify,handler],type_ignores=[])),'actual-native-callback','exec'),scope)
    delivered=[]
    def listener(state,payload):
        delivered.append(payload);scope['_handle_connection'](state,payload)
    client=N(_settings=N(host='fixture',port=1),_connected_host='fixture',_client_id=1,
        _connected_since=o.connected_since,_pending_reconnect_reason=None,_connection_state_listeners=[listener])
    scope['_notify_connection_state'](client,'restored',code=1102,reconnect_reason='ib_error_1102')
    assert isinstance(delivered[0]['connected_since'],datetime)
    assert asyncio.run(c.current_target()).expected_generation==38
    c.repository.activate.assert_not_awaited()
