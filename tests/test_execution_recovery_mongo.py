"""Opt-in real Mongo recovery tests; HTTP and planning are local stubs."""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import httpx
import pytest
from bson import ObjectId
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorClient
from src.core.config import settings
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.execution_repository import ExecutionRunLost
from src.services.task_lifecycle import TaskLifecycle

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='Explicit opt-in required for isolated remote MongoDB writes')
ACTOR = {'tenant_id': 7, 'member_id': '19', 'token': 'test-token-not-persisted'}
PLAN = TaskPlanResponse(type='plan_ready', confidence=.9, plan=[
    {'step': 1, 'command': 'POST /v2/members', 'description': 'create', 'params': {'body': {'username': 'test-member'}}},
    {'step': 2, 'command': 'GET /v2/members/{id}', 'description': 'verify', 'params': {'path': {'id': '$.steps[0].response.id'}}},
])


async def wait_for_task(service, task_id, state, attempts=0):
    for _ in range(200):
        record = await service.get(task_id, ACTOR)
        execution = await service.tasks.database['executions'].find_one({'_id': ObjectId(record['execution_id'])})
        if record['status'] == state and execution['attempts'] >= attempts and execution['status'] not in {'queued', 'running'} and record['execution_run_id'] == execution['run_id']: return record
        await asyncio.sleep(.01)
    raise AssertionError(f'Expected {state}, got {record["status"]}')


async def isolated(scenario):
    client = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=15000)
    name = 'codex_execution_recovery_test_' + uuid4().hex
    existing = set(asyncio.all_tasks())
    try:
        await scenario(client[name])
    finally:
        # Stop only background work created in this isolated test before deleting its database.
        for _ in range(4):
            pending = [task for task in asyncio.all_tasks() if task not in existing and not task.done()]
            if not pending: break
            for task in pending: task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await client.drop_database(name)
        assert name not in await client.list_database_names()
        client.close()


def http_error(code):
    request = httpx.Request('GET', 'http://test.invalid/v2/members/41')
    return httpx.HTTPStatusError('simulated upstream status', request=request,
                                response=httpx.Response(code, request=request))


@pytest.mark.parametrize('read_failures,expected_attempts,state', [(1, 2, 'awaiting_verification'), (10, 3, 'partial'), (0, 1, 'failed')])
def test_safe_read_recovery_preserves_created_member_and_enforces_budget(monkeypatch, read_failures, expected_attempts, state):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        counts = {'POST': 0, 'GET': 0}
        async def execute(command, **kwargs):
            method = command.split()[0]
            counts[method] += 1
            if method == 'POST': return {'id': 41}
            assert kwargs['params']['path']['id'] == 41
            if read_failures == 0: raise http_error(403)
            if counts['GET'] <= read_failures: raise http_error(503)
            return {'id': 41, 'username': 'test-member'}
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=execute, close=AsyncMock()))
        task = await service.plan(TaskRequest(goal='建立成员并核对'), ACTOR, AsyncMock(return_value=PLAN))
        response = await service.execute(task.task_id, 1, ACTOR, engine)
        # A successful write followed by permission denial remains partial, never retried.
        desired_state = 'partial' if read_failures == 0 else state
        await wait_for_task(service, task.task_id, desired_state, expected_attempts)
        record = await engine.repository.get_execution(response.execution_id, tenant_id=7, user_id='19')
        assert record.attempts == expected_attempts
        assert counts['POST'] == 1 and counts['GET'] == expected_attempts
        assert await db.step_executions.count_documents({}) == 2
        steps = await engine.repository.get_steps(response.execution_id)
        assert steps[0].status == 'success' and steps[0].response_data == {'id': 41}
        if desired_state == 'partial':
            with pytest.raises(HTTPException) as error:
                await engine.resume_execution(record.id, 7, '19', ACTOR['token'])
            assert error.value.status_code == 409
        assert ACTOR['token'] not in str(await db.executions.find_one({}))
        if expected_attempts > 1:
            stale = record.model_copy(update={'run_generation': record.run_generation - 1})
            with pytest.raises(ValueError):
                await service.start_run(stale, 'late-old-run')
            saved_task = await service.get(task.task_id, ACTOR)
            assert saved_task['execution_run_id'] == record.run_id
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('interrupted_command,exhausted', [('POST /v2/members', False), ('GET /v2/members/{id}', False), ('GET /v2/members/{id}', True)])
def test_expired_worker_is_fenced_and_unknown_write_is_not_replayed(monkeypatch, interrupted_command, exhausted):
    async def scenario(db):
        service, old_engine, new_engine = TaskLifecycle(db), ExecutionEngine(db), ExecutionEngine(db)
        blocked, release, old_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_run = old_engine._execute_plan_async
        async def observed_run(*args, **kwargs):
            try: return await original_run(*args, **kwargs)
            finally: old_finished.set()
        old_engine._execute_plan_async = observed_run
        calls = []
        async def execute(command, **kwargs):
            calls.append(command)
            if command == interrupted_command and calls.count(command) == 1:
                blocked.set()
                await release.wait()
                return {'id': 999, 'origin': 'late-old-worker'}
            return {'id': 41, 'origin': 'new-worker'}
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=execute, close=AsyncMock()))
        task = await service.plan(TaskRequest(goal='建立成员并核对'), ACTOR, AsyncMock(return_value=PLAN))
        response = await service.execute(task.task_id, 1, ACTOR, old_engine)
        await asyncio.wait_for(blocked.wait(), timeout=5)
        old = await old_engine.repository.get_execution(response.execution_id)
        with pytest.raises(HTTPException) as error:
            await new_engine.resume_execution(old.id, 7, '19', ACTOR['token'])
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await new_engine.resume_execution(old.id, 7, '20', ACTOR['token'])
        assert error.value.status_code == 404
        expired = {'lease_until': datetime.utcnow() - timedelta(seconds=1)}
        if exhausted: expired['attempts'] = 3
        await db.executions.update_one({'_id': ObjectId(old.id)}, {'$set': expired})
        resumes = await asyncio.gather(*(new_engine.resume_execution(old.id, 7, '19', ACTOR['token']) for _ in range(2)), return_exceptions=True)
        assert any(not isinstance(result, Exception) for result in resumes)
        assert all(not isinstance(result, Exception) or (isinstance(result, HTTPException) and result.status_code == 409) for result in resumes)
        target = 'partial' if exhausted else ('needs_review' if interrupted_command.startswith('POST') else 'awaiting_verification')
        await wait_for_task(service, task.task_id, target)
        current = await new_engine.repository.get_execution(old.id)
        assert current.run_id != old.run_id
        release.set()
        await asyncio.wait_for(old_finished.wait(), timeout=5)
        saved = await new_engine.repository.get_steps(old.id)
        assert calls.count('POST /v2/members') == 1
        if interrupted_command.startswith('POST'):
            assert saved[0].status == 'unknown'
            assert calls.count('GET /v2/members/{id}') == 0
        elif exhausted:
            assert calls.count('GET /v2/members/{id}') == 1
            assert saved[1].status == 'skipped' and current.attempts == 3
            assert not new_engine._can_resume(current, saved)
        else:
            assert calls.count('GET /v2/members/{id}') == 2
            assert saved[1].response_data['origin'] == 'new-worker'
        assert (await new_engine.repository.get_execution(old.id)).run_id == current.run_id
        with pytest.raises(ExecutionRunLost):
            await old_engine.repository.update_execution(old.id, run_id=old.run_id, status='completed')
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('blocked_method,target,attempts', [('POST', 'needs_review', 1), ('GET', 'awaiting_verification', 2)])
def test_timeout_classifies_unknown_write_and_safely_retries_read(monkeypatch, blocked_method, target, attempts):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        counts = {'POST': 0, 'GET': 0}
        async def execute(command, **kwargs):
            method = command.split()[0]
            counts[method] += 1
            if method == blocked_method and counts[method] == 1:
                await asyncio.Event().wait()
            return {'id': 41}
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=execute, close=AsyncMock()))
        task = await service.plan(TaskRequest(goal='建立成员并核对'), ACTOR, AsyncMock(return_value=PLAN))
        response = await service.execute(task.task_id, 1, ACTOR, engine, timeout=1)
        await wait_for_task(service, task.task_id, target, attempts)
        record = await engine.repository.get_execution(response.execution_id)
        assert record.attempts == attempts and counts['POST'] == 1
        if blocked_method == 'POST':
            assert record.unknown_steps == 1 and counts['GET'] == 0
    asyncio.run(isolated(scenario))


def test_restart_after_all_steps_succeeded_only_rechecks_without_spending_write_attempt(monkeypatch):
    async def scenario(db):
        service, old_engine, new_engine = TaskLifecycle(db), ExecutionEngine(db), ExecutionEngine(db)
        blocked, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []
        async def execute(command, **kwargs):
            calls.append(command)
            assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
            return {'id': 41, 'username': 'test-member'}
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=execute, close=AsyncMock()))
        original = old_engine._verify_effects
        async def held(*args, **kwargs):
            blocked.set()
            try:
                await release.wait()
                return await original(*args, **kwargs)
            finally:
                finished.set()
        old_engine._verify_effects = held
        task = await service.plan(TaskRequest(goal='建立成员并核对'), ACTOR, AsyncMock(return_value=PLAN))
        response = await service.execute(task.task_id, 1, ACTOR, old_engine)
        await asyncio.wait_for(blocked.wait(), 5)
        old = await old_engine.repository.get_execution(response.execution_id)
        assert all(step.status == 'success' for step in await old_engine.repository.get_steps(old.id))
        for tenant, member, status in [(8, '19', 404), (7, '20', 404), (7, '19', 409)]:
            with pytest.raises(HTTPException) as error:
                await new_engine.resume_execution(old.id, tenant, member, ACTOR['token'])
            assert error.value.status_code == status
        await db.executions.update_one({'_id': ObjectId(old.id)}, {'$set': {
            'lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        await new_engine.resume_execution(old.id, 7, '19', ACTOR['token'])
        await wait_for_task(service, task.task_id, 'awaiting_verification')
        release.set()
        await asyncio.wait_for(finished.wait(), 5)
        current = await new_engine.repository.get_execution(old.id)
        assert current.run_generation == 2 and current.run_id != old.run_id
        assert current.attempts == 1
        assert calls.count('POST /v2/members') == 1
        assert calls.count('GET /v2/members/{id}') == 1
        assert await db.executions.count_documents({}) == 1
        assert (await service.get(task.task_id, ACTOR))['execution_run_id'] == current.run_id
    asyncio.run(isolated(scenario))
