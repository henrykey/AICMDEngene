"""Owner-scoped real API routes and audit privacy with UUID Mongo,no business/model calls."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bson import ObjectId
from fastapi import FastAPI
import httpx
import pytest
import os

from src.mcp.auth_jwt import MCPJWTAuth
from src.core.config import settings, setup_logging
from src.models.models import TaskRequest, TaskPlanResponse
from src.routers import tasks, executions
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='Isolated remote Mongo opt-in required')
ACTOR = {'tenant_id': 7, 'member_id': '19', 'token': 'fixture-credential-not-real'}
PRIVATE = 'G45_PRIVATE_TASK_DOCUMENT_PROMPT_RESULT'
PLAN = TaskPlanResponse(type='plan_ready', confidence=1, plan=[
    {'step': 1, 'description': 'Read members', 'command': 'GET /v2/members', 'params': {}}],
    goalReview={'covered': True, 'requirements': [{'requirement': 'Read members', 'steps': [1], 'verification_kind': 'query'}]})


@pytest.mark.parametrize('other', [{'tenant_id': 8, 'member_id': 19}, {'tenant_id': 7, 'member_id': 20}])
def test_foreign_owner_routes_do_not_read_mutate_or_audit_target(monkeypatch, other):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        task = await service.plan(TaskRequest(goal=PRIVATE), ACTOR, AsyncMock(return_value=PLAN))
        execution_id = str(ObjectId())
        await engine.repository.create_execution(7, 'fixture', PLAN.model_dump()['plan'], 60, '19',
            execution_id=execution_id, task_id=task.task_id, task_revision=1, original_goal=PRIVATE)
        await db.assistant_tasks.update_one({'_id': task.task_id}, {'$set': {
            'execution_id': execution_id, 'confirmed_revision': 1, 'execution_status': 'queued'}})
        denied_transport = AsyncMock(side_effect=AssertionError('No business transport allowed'))
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=denied_transport, close=AsyncMock()))
        claims = {'valid': True, **other}
        validation = AsyncMock(side_effect=lambda token: {'valid': True, 'tenant_id': 7, 'member_id': 19}
            if token == 'owner' else claims)
        monkeypatch.setattr(MCPJWTAuth, 'validate_token', validation)
        planner = SimpleNamespace(plan_task=AsyncMock(side_effect=AssertionError('No model allowed')))
        app = FastAPI();app.include_router(tasks.router, prefix='/tasks');app.include_router(executions.router, prefix='/executions')
        app.dependency_overrides[tasks.get_task_lifecycle] = lambda: service
        app.dependency_overrides[tasks.get_execution_engine] = lambda: engine
        app.dependency_overrides[tasks.get_planning_engine] = lambda: planner
        app.dependency_overrides[executions.get_db] = lambda: db
        async def snapshot():
            return {name: await db[name].find({}).sort('_id', 1).to_list(length=100)
                for name in ('assistant_tasks', 'executions', 'step_executions', 'events')}
        before = await snapshot()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://router.test') as client:
            assert (await client.get('/tasks/' + task.task_id, headers={'Authorization': 'Bearer owner'})).status_code == 200
            assert (await client.get('/executions/' + execution_id, headers={'Authorization': 'Bearer owner'})).status_code == 200
            assert (await client.post('/executions/' + execution_id + '/rollback', headers={'Authorization': 'Bearer owner'},
                json={'rollback_from_step': 1})).status_code == 409
            routes = [('GET', '/tasks/' + task.task_id, None),
                ('POST', '/tasks/' + task.task_id + '/cancel', {'revision': 1}),
                ('POST', '/tasks/' + task.task_id + '/continue', {'revision': 1}),
                ('POST', '/tasks/' + task.task_id + '/verify', {'revision': 1}),
                ('POST', '/tasks/', {'goal': PRIVATE, 'taskId': task.task_id, 'taskRevision': 1}),
                ('POST', '/executions/', {'taskId': task.task_id, 'taskRevision': 1}),
                ('GET', '/executions/' + execution_id, None),
                ('POST', '/executions/' + execution_id + '/resume', None),
                ('POST', '/executions/' + execution_id + '/reconcile', None),
                ('POST', '/executions/' + execution_id + '/rollback', {'rollback_from_step': 1})]
            for method, path, body in routes:
                response = await client.request(method, path, json=body, headers={'Authorization': 'Bearer foreign'})
                assert response.status_code == 404
                assert PRIVATE not in response.text
            assert (await client.get('/executions/', headers={'Authorization': 'Bearer foreign'})).json() == []
            assert (await client.post('/tasks/search', json={}, headers={'Authorization': 'Bearer foreign'})).json()['items'] == []
        assert await snapshot() == before
        denied_transport.assert_not_awaited();planner.plan_task.assert_not_awaited()
    asyncio.run(isolated(scenario))


def test_execution_audit_uses_trusted_actor_and_excludes_prompt_result_credentials(monkeypatch, caplog):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        transport = AsyncMock(return_value={'data': [{'content': PRIVATE}], 'meta': {'total': 1}})
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=transport, close=AsyncMock()))
        task = await service.plan(TaskRequest(goal=PRIVATE), ACTOR, AsyncMock(return_value=PLAN))
        result = await service.execute(task.task_id, 1, ACTOR, engine)
        for _ in range(200):
            saved = await service.get(task.task_id, ACTOR)
            if saved['status'] == 'completed': break
            await asyncio.sleep(.01)
        assert saved['status'] == 'completed'
        events = await db.events.find({}).to_list(length=20)
        assert {'run_started', 'step_completed'} <= {event['action'] for event in events}
        assert all(event['tenant_id'] == 7 and event['subject'] == '19' for event in events)
        assert all(result.execution_id in event['resource'] for event in events)
        assert PRIVATE not in str(events) and ACTOR['token'] not in str(events)
        assert PRIVATE not in caplog.text and ACTOR['token'] not in caplog.text
        assert (await db.assistant_tasks.find_one({'_id': task.task_id}))['goal'] == PRIVATE
    setup_logging(settings)
    with caplog.at_level(logging.DEBUG): asyncio.run(isolated(scenario))
