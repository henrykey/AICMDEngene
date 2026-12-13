"""A direct read must reserve a durable execution before any tool dispatch."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from src.mcp.auth_jwt import MCPJWTAuth
from src.models.models import TaskRequest, TaskPlanResponse
from src.routers import tasks
from tests.test_direct_goal_coverage import environment
from tests.test_task_lifecycle import setup, ACTOR


@pytest.mark.asyncio
async def test_direct_selection_prepares_a_read_without_tool_dispatch():
    direct, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}})
    result = await direct.try_execute('List members', 7, 'caller', '19')
    registry.execute_command.assert_not_awaited()
    assert result.type == 'read_plan'
    assert result.plan[0].command == 'MCP.membership.list_members'
    assert result.goal_review.requirements[0].verification_kind == 'query'
    assert 'auth_token' not in result.plan[0].params and 'tenant_id' not in result.plan[0].params


@pytest.mark.asyncio
async def test_direct_entry_uses_task_reservation_and_shared_execution_with_current_identity(monkeypatch):
    direct, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}})
    service, collection = setup();service.mcp_registry = registry
    engine = SimpleNamespace(execute_plan=AsyncMock(return_value=SimpleNamespace()))
    planner = SimpleNamespace(plan_task=AsyncMock())
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={'valid': True, 'tenant_id': 7, 'member_id': 19}))
    monkeypatch.setattr(tasks, 'get_execution_engine', lambda request: engine)
    app = FastAPI();app.direct_mcp_executor = direct;app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: service
    app.dependency_overrides[tasks.get_planning_engine] = lambda: planner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        body={'goal':'List members','requestId':'d'*32,'context':{'planningMode':'mcp'}}
        response = await client.post('/tasks/',json=body,headers={'Authorization':'Bearer caller'})
        assert response.status_code == 200
        data=response.json();assert data['taskState']=='running' and data['executionId']
        call=engine.execute_plan.await_args
        assert call.args[1:] == (7,'19') and call.args[0].auth_token=='caller'
        assert call.kwargs['task_id']==data['taskId'] and call.kwargs['execution_id']==data['executionId']
        assert call.kwargs['task_revision']==1
        assert call.args[0].plan[0]['command']=='MCP.membership.list_members'
        registry.execute_command.assert_not_awaited();planner.plan_task.assert_not_awaited()
        again=await client.post('/tasks/',json=body,headers={'Authorization':'Bearer caller'})
        assert again.status_code==200 and again.json()['executionId']==data['executionId']
        engine.execute_plan.assert_awaited_once()
        assert 'caller' not in str(collection.rows)


@pytest.mark.asyncio
async def test_interrupted_direct_read_reservation_uses_existing_continue_path():
    direct,registry=environment({'confidence':1,'covers_goal':True,'params':{}})
    service,collection=setup();service.mcp_registry=registry
    result=await direct.try_execute('List members',7,ACTOR['token'],'19')
    first=await service.plan(TaskRequest(goal='List members',requestId='e'*32),ACTOR,AsyncMock(return_value=result))
    assert first.auto_continue and first.task_state=='awaiting_confirmation'
    collection.rows[first.task_id]['automatic_execution_lease_until']=datetime.utcnow()-timedelta(seconds=1)
    engine=SimpleNamespace(execute_plan=AsyncMock(return_value=SimpleNamespace()))
    resumed=await service.continue_task(first.task_id,first.task_revision,ACTOR,object(),engine)
    assert resumed['status']=='running' and resumed['execution_id']
    registry.execute_command.assert_not_awaited();engine.execute_plan.assert_awaited_once()


@pytest.mark.asyncio
async def test_unclassified_or_write_read_plan_cannot_be_auto_admitted():
    service,_=setup()
    result=TaskPlanResponse(type='read_plan',confidence=1,plan=[{'step':1,'command':'POST /v2/members','params':{},'description':'Create member'}],goalReview={'covered':True,'requirements':[{'requirement':'Create member','verification_kind':'query','steps':[1]}]})
    with pytest.raises(HTTPException) as error:
        await service.plan(TaskRequest(goal='Create member'),ACTOR,AsyncMock(return_value=result))
    assert error.value.status_code==409


@pytest.mark.asyncio
async def test_amending_unstarted_direct_read_clears_automatic_execution_admission():
    direct,registry=environment({'confidence':1,'covers_goal':True,'params':{}})
    service,collection=setup();service.mcp_registry=registry
    read=await direct.try_execute('List members',7,ACTOR['token'],'19')
    first=await service.plan(TaskRequest(goal='List members',requestId='1'*32),ACTOR,AsyncMock(return_value=read))
    write=TaskPlanResponse(type='plan_ready',confidence=1,plan=[{'step':1,'command':'POST /v2/members','params':{},'description':'Create member'}])
    changed=await service.plan(TaskRequest(goal='Also create a member',taskId=first.task_id,taskRevision=first.task_revision,requestId='2'*32),ACTOR,AsyncMock(return_value=write))
    assert changed.task_state=='awaiting_confirmation' and not changed.auto_continue
    assert collection.rows[first.task_id].get('automatic_execution_lease_until') is None


@pytest.mark.asyncio
async def test_tool_no_longer_readonly_is_rejected_before_automatic_execution():
    direct,registry=environment({'confidence':1,'covers_goal':True,'params':{}})
    service,_=setup();service.mcp_registry=registry
    read=await direct.try_execute('List members',7,ACTOR['token'],'19')
    first=await service.plan(TaskRequest(goal='List members'),ACTOR,AsyncMock(return_value=read))
    registry.get_tool_info=lambda *args:{'tags':['update'],'input_schema':{}}
    engine=SimpleNamespace(execute_plan=AsyncMock())
    with pytest.raises(HTTPException) as error:
        await service.execute(first.task_id,first.task_revision,ACTOR,engine)
    assert error.value.status_code==409
    engine.execute_plan.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed',[True,False])
async def test_shared_step_preserves_direct_read_failure_or_success_and_actor_audit(allowed):
    from src.services.execution_engine import ExecutionEngine
    from src.models.execution import StepExecution
    from src.mcp.result import ToolResult
    direct,registry=environment({'confidence':1,'covers_goal':True,'params':{}})
    prepared=await direct.try_execute('List members',7,'caller','19')
    registry.execute_command.assert_not_awaited()
    result=ToolResult.success('Read complete',{'members':[]}) if allowed else ToolResult.error('Denied','MEMBERSHIP_FORBIDDEN',{'failure':{'status':403,'retryable':False,'dispatched':True}})
    registry.execute_command.return_value=result
    engine=ExecutionEngine.__new__(ExecutionEngine);engine.mcp_registry=registry
    engine.repository=SimpleNamespace(update_step=AsyncMock(),write_audit_log=AsyncMock())
    step=StepExecution(_id='s',execution_id='owned-execution',step_number=1,command=prepared.plan[0].command,description='List members')
    if allowed:
        await engine._execute_step(step,[prepared.plan[0].model_dump()],[],7,'caller',user_id='19')
        assert step.status=='success' and step.response_data=={'members':[]}
        expected='step_completed'
    else:
        with pytest.raises(Exception):
            await engine._execute_step(step,[prepared.plan[0].model_dump()],[],7,'caller',user_id='19')
        assert step.status=='failed' and not step.retryable
        expected='step_failed'
    registry.execute_command.assert_awaited_once()
    args=registry.execute_command.await_args.kwargs
    assert args['tenant_id']==7 and args['auth_token']=='caller'
    event=engine.repository.write_audit_log.await_args.kwargs
    assert event['action']==expected and event['subject']=='19' and event['tenant_id']==7
    assert event['resource']=='execution:owned-execution:step:1'
    assert 'caller' not in str(event) and 'members' not in event['payload']


async def pending_direct_read():
    direct, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}})
    service, collection = setup()
    service.mcp_registry = registry
    read = await direct.try_execute('List members', 7, ACTOR['token'], '19')
    response = await service.plan(TaskRequest(goal='List members'), ACTOR, AsyncMock(return_value=read))
    return service, collection, registry, response


@pytest.mark.asyncio
async def test_failed_plan_persistence_never_starts_a_tool_or_execution(monkeypatch):
    direct, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}})
    service, collection = setup()
    service.mcp_registry = registry
    original_update = collection.update_one
    async def fail_plan_save(query, update, **kwargs):
        if update.get('$set', {}).get('status') == 'awaiting_confirmation':
            raise RuntimeError('simulated persistence failure')
        return await original_update(query, update, **kwargs)
    monkeypatch.setattr(collection, 'update_one', fail_plan_save)
    read = await direct.try_execute('List members', 7, ACTOR['token'], '19')
    response = await service.plan(TaskRequest(goal='List members'), ACTOR, AsyncMock(return_value=read))
    assert response.type == 'planning_failed' and response.task_state == 'failed'
    assert not response.auto_continue and response.execution_id is None
    registry.execute_command.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('foreign_actor', [dict(ACTOR, tenant_id=8), dict(ACTOR, member_id='20')])
async def test_another_tenant_or_member_cannot_start_a_saved_automatic_read(foreign_actor):
    service, _, registry, response = await pending_direct_read()
    engine = SimpleNamespace(execute_plan=AsyncMock())
    with pytest.raises(HTTPException) as error:
        await service.execute(response.task_id, response.task_revision, foreign_actor, engine)
    assert error.value.status_code == 404
    engine.execute_plan.assert_not_awaited()
    registry.execute_command.assert_not_awaited()
    own = await service.get(response.task_id, ACTOR)
    assert own['status'] == 'awaiting_confirmation' and not own.get('execution_id')


@pytest.mark.asyncio
async def test_cancellation_before_automatic_start_prevents_execution():
    service, _, registry, response = await pending_direct_read()
    cancelled = await service.cancel(response.task_id, response.task_revision, ACTOR)
    engine = SimpleNamespace(execute_plan=AsyncMock())
    with pytest.raises(HTTPException) as error:
        await service.execute(response.task_id, response.task_revision, ACTOR, engine)
    assert error.value.status_code == 409 and cancelled['status'] == 'cancelled'
    engine.execute_plan.assert_not_awaited()
    registry.execute_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_interrupted_automatic_read_uses_fresh_credential_without_persisting_it():
    service, collection, registry, response = await pending_direct_read()
    collection.rows[response.task_id]['automatic_execution_lease_until'] = datetime.utcnow()-timedelta(seconds=1)
    current_actor = dict(ACTOR, token='fresh-test-session')
    engine = SimpleNamespace(execute_plan=AsyncMock(return_value=SimpleNamespace()))
    result = await service.continue_task(response.task_id, response.task_revision, current_actor, object(), engine)
    assert result['status'] == 'running'
    call = engine.execute_plan.await_args
    assert call.args[0].auth_token == 'fresh-test-session' and call.args[1:] == (7, '19')
    assert ACTOR['token'] not in str(collection.rows) and 'fresh-test-session' not in str(collection.rows)
    registry.execute_command.assert_not_awaited()
