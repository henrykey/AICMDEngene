"""Durable cooperative cancellation; business HTTP is stubbed, Mongo isolated."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import os

import pytest
from bson import ObjectId
from fastapi import HTTPException
from src.models.models import TaskRequest, TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from tests.test_execution_recovery_mongo import isolated, wait_for_task, ACTOR, PLAN, http_error

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('mode', ['write_success', 'write_unknown', 'read_transient', 'read_success', 'read_interrupted'])
def test_cancel_stops_successors_preserves_results_and_never_retries(monkeypatch, mode):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def execute(command, **kwargs):
            calls.append(command)
            if (command.startswith('POST') and mode.startswith('write')) or command.startswith('GET'):
                entered.set()
                await release.wait()
                if mode == 'write_unknown': raise TimeoutError('simulated lost write response')
                if mode == 'read_transient': raise http_error(503)
            return {'id': 41}
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=execute, close=AsyncMock()))
        plan = PLAN.model_copy(deep=True)
        plan.plan.append(type(plan.plan[0])(step=3, command='POST /v2/members/{id}/roles',
            description='role', params={'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}))
        task = await service.plan(TaskRequest(goal='建立成员并配置角色'), ACTOR, AsyncMock(return_value=plan))
        response = await service.execute(task.task_id, 1, ACTOR, engine)
        await entered.wait()
        record = await service.get(task.task_id, ACTOR)
        for actor in (dict(ACTOR, tenant_id=8), dict(ACTOR, member_id='20')):
            with pytest.raises(HTTPException) as error: await service.cancel(task.task_id, record['revision'], actor)
            assert error.value.status_code == 404
        with pytest.raises(HTTPException): await service.cancel(task.task_id, 1, ACTOR)
        assert not (await engine.repository.get_execution(response.execution_id)).cancel_requested
        cancelled = await service.cancel(task.task_id, record['revision'], ACTOR)
        assert cancelled['status'] == 'cancelling' and cancelled['cancel_requested']
        assert (await service.cancel(task.task_id, record['revision'], ACTOR))['revision'] == cancelled['revision']
        if mode == 'read_interrupted':
            worker = next(task for task in asyncio.all_tasks()
                if task.get_coro().__qualname__ == 'ExecutionEngine._execute_plan_async')
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        else:
            release.set()
        desired = 'needs_review' if mode == 'write_unknown' else 'cancelled'
        saved = await wait_for_task(service, task.task_id, desired, 1)
        execution = await engine.repository.get_execution(response.execution_id)
        assert execution.attempts == 1 and execution.cancel_requested
        assert calls.count('POST /v2/members') == 1 and 'POST /v2/members/{id}/roles' not in calls
        assert calls.count('GET /v2/members/{id}') == (0 if mode.startswith('write') else 1)
        steps = sorted(await engine.repository.get_steps(response.execution_id), key=lambda step: step.step_number)
        assert steps[0].status == ('unknown' if mode == 'write_unknown' else 'success')
        assert steps[-1].status == 'skipped'
        assert not engine._can_resume(execution, steps)
        if mode != 'write_unknown': assert saved['execution_summary']['succeeded'] >= 1
        with pytest.raises(HTTPException): await service.execute(task.task_id, 1, ACTOR, engine)
        assert ACTOR['token'] not in str(await db.assistant_tasks.find_one({'_id': task.task_id}))
    asyncio.run(isolated(scenario))


def test_cancel_survives_gap_before_execution_row_is_created(monkeypatch):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        client = SimpleNamespace(execute=AsyncMock(return_value={'id': 41}), close=AsyncMock())
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: client)
        entered, release = asyncio.Event(), asyncio.Event()
        async def deferred(*args, **kwargs):
            entered.set(); await release.wait()
            return await engine.execute_plan(*args, **kwargs)
        task = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=PLAN))
        confirming = asyncio.create_task(service.execute(task.task_id, 1, ACTOR, SimpleNamespace(execute_plan=deferred)))
        await entered.wait()
        await service.cancel(task.task_id, 2, ACTOR)
        assert await db.executions.count_documents({}) == 0
        release.set()
        await confirming
        await wait_for_task(service, task.task_id, 'cancelled', 1)
        client.execute.assert_not_awaited()
    asyncio.run(isolated(scenario))


def test_expired_cancelled_worker_is_finalized_after_service_recreation(monkeypatch):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        client = SimpleNamespace(execute=AsyncMock(), close=AsyncMock())
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: client)
        task = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=PLAN))
        capture = SimpleNamespace(execute_plan=AsyncMock(return_value=None))
        await service.execute(task.task_id, 1, ACTOR, capture)
        call = capture.execute_plan.await_args
        request = call.args[0]
        execution = await engine.repository.create_execution(7, 'plan', request.plan, 60, '19',
            execution_id=call.kwargs['execution_id'], task_id=task.task_id, task_revision=1)
        assert await engine.repository.claim_execution(execution, 'old-worker')
        execution.run_generation = 1
        await service.start_run(execution, 'old-worker')
        await service.cancel(task.task_id, 2, ACTOR)
        await db.executions.update_one({'_id': ObjectId(execution.id)}, {'$set': {'lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        await ExecutionEngine(db).resume_execution(execution.id, 7, '19', ACTOR['token'])
        await wait_for_task(TaskLifecycle(db), task.task_id, 'cancelled', 1)
        client.execute.assert_not_awaited()
    asyncio.run(isolated(scenario))


def test_native_mcp_cancellation_preserves_member_and_never_dispatches_role(monkeypatch):
    from src.mcp.registry import MCPRegistry
    from src.mcp_servers.membership_mcp import MembershipMCPServer
    async def scenario(db):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def execute(command, **kwargs):
            calls.append(command)
            if command == 'GET /v2/members': return {'data': [], 'meta': {'total': 0}}
            assert command == 'POST /v2/members'
            entered.set(); await release.wait()
            return {'id': 41, **kwargs['params']['body']}
        client = SimpleNamespace(execute=execute, close=AsyncMock())
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: client)
        monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: client)
        registry = MCPRegistry(); registry.register_mcp(MembershipMCPServer())
        service, engine = TaskLifecycle(db, registry), ExecutionEngine(db, registry)
        plan = TaskPlanResponse(type='plan_ready', confidence=1, plan=[
            {'step': 1, 'command': 'MCP.membership.create_member', 'description': 'create',
             'params': {'username': 'alice', 'email': 'a@example.invalid'}},
            {'step': 2, 'command': 'MCP.membership.assign_role', 'description': 'role',
             'params': {'member_id': '$.steps[0].response.id', 'role_id': 5}}])
        task = await service.plan(TaskRequest(goal='建立成员并分配角色'), ACTOR, AsyncMock(return_value=plan))
        response = await service.execute(task.task_id, 1, ACTOR, engine)
        await entered.wait()
        await service.cancel(task.task_id, response.current_task_revision, ACTOR)
        release.set()
        await wait_for_task(service, task.task_id, 'cancelled', 1)
        steps = sorted(await engine.repository.get_steps(response.execution_id), key=lambda step: step.step_number)
        assert steps[0].status == 'success' and steps[0].response_data['id'] == 41
        assert steps[1].status == 'skipped'
        assert calls.count('POST /v2/members') == 1
        assert all('/roles' not in command for command in calls)
    asyncio.run(isolated(scenario))


def test_cancelled_unknown_create_can_be_reconciled_without_continuing_writes(monkeypatch):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        entered, release = asyncio.Event(), asyncio.Event()
        member, calls, state = {}, [], {'available': False}
        async def execute(command, **kwargs):
            calls.append(command)
            if command == 'GET /v2/members':
                if member and not state['available']: raise http_error(503)
                return {'data': [dict(member)] if member else [], 'meta': {'total': 1 if member else 0}}
            if command.endswith('/orgs'):
                return {'data': [{'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True}]}
            assert command == 'POST /v2/members'
            member.update(id=41, isVirtual=False, **kwargs['params']['body'])
            entered.set(); await release.wait()
            raise TimeoutError('simulated lost create response')
        client = SimpleNamespace(execute=execute, close=AsyncMock())
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: client)
        plan = TaskPlanResponse(type='plan_ready', confidence=1, plan=[
            {'step': 1, 'command': 'POST /v2/members', 'description': 'create',
             'params': {'body': {'username': 'alice', 'email': 'a@example.invalid'}}},
            {'step': 2, 'command': 'POST /v2/members/{id}/roles', 'description': 'role',
             'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}}])
        task = await service.plan(TaskRequest(goal='建立成员并分配角色'), ACTOR, AsyncMock(return_value=plan))
        response = await service.execute(task.task_id, 1, ACTOR, engine)
        await entered.wait()
        await service.cancel(task.task_id, response.current_task_revision, ACTOR)
        release.set()
        await wait_for_task(service, task.task_id, 'needs_review', 1)
        state['available'] = True
        await ExecutionEngine(db).reconcile_execution(response.execution_id, 7, '19', ACTOR['token'])
        saved = await wait_for_task(service, task.task_id, 'cancelled', 1)
        assert saved['execution_summary']['succeeded'] == 1 and saved['execution_summary']['unknown'] == 0
        assert calls.count('POST /v2/members') == 1
        assert all('/roles' not in command for command in calls)
        assert (await engine.repository.get_execution(response.execution_id)).attempts == 1
    asyncio.run(isolated(scenario))


def test_late_cancel_wins_over_stale_completion_snapshot():
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        task = await service.plan(TaskRequest(goal='建立成员并读取'), ACTOR, AsyncMock(return_value=PLAN))
        capture = SimpleNamespace(execute_plan=AsyncMock(return_value=None))
        await service.execute(task.task_id, 1, ACTOR, capture)
        call = capture.execute_plan.await_args
        execution = await engine.repository.create_execution(7, 'plan', call.args[0].plan, 60, '19',
            execution_id=call.kwargs['execution_id'], task_id=task.task_id, task_revision=1)
        assert await engine.repository.claim_execution(execution, 'worker')
        execution.run_generation = 1
        await service.start_run(execution, 'worker')
        await engine.repository.update_execution(execution.id, status='partial_failed', run_generation=1,
            run_id='worker', completed_steps=1, failed_steps=1)
        stale = await engine.repository.get_execution(execution.id)
        assert not stale.cancel_requested
        await service.cancel(task.task_id, 2, ACTOR)
        await service.finish_execution(stale)
        assert (await service.get(task.task_id, ACTOR))['status'] == 'cancelled'
        assert (await engine.repository.get_execution(execution.id)).status == 'cancelled'
    asyncio.run(isolated(scenario))
