"""API fallback preserves the original compound goal in the durable task."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from fastapi import FastAPI
from src.core.execution_auth import require_execution_actor
from src.models.models import TaskPlanResponse
from src.routers import tasks
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated, ACTOR
from tests.test_direct_goal_coverage import environment

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


def test_compound_goal_falls_back_to_confirmable_persistent_plan_and_idempotent_reply():
    async def scenario(db):
        goal = '创建 Alice 并授予工程师角色，然后列出成员'
        executor, registry = environment({'confidence': 1, 'covers_goal': False, 'params': {}})
        planner = SimpleNamespace(plan_task=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1, plan=[
            {'step': 1, 'command': 'POST /v2/members', 'description': '创建 Alice',
             'params': {'body': {'username': 'alice', 'email': 'alice@example.invalid'}}},
            {'step': 2, 'command': 'POST /v2/members/{id}/roles', 'description': '分配工程师角色',
             'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}},
            {'step': 3, 'command': 'GET /v2/members', 'description': '列出成员', 'params': {}}])))
        service = TaskLifecycle(db)
        app = FastAPI()
        app.direct_mcp_executor = executor
        app.include_router(tasks.router, prefix='/tasks')
        app.dependency_overrides[require_execution_actor] = lambda: ACTOR
        app.dependency_overrides[tasks.get_task_lifecycle] = lambda: service
        app.dependency_overrides[tasks.get_planning_engine] = lambda: planner
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local.test') as api:
            body = {'goal': goal, 'requestId': 'c'*32, 'context': {'planningMode': 'mcp'}}
            response = await api.post('/tasks/', json=body)
            assert response.status_code == 200
            payload = response.json()
            assert payload['taskState'] == 'awaiting_confirmation' and payload['type'] == 'plan_ready'
            assert len(payload['plan']) == 3
            saved = await service.get(payload['taskId'], ACTOR)
            assert saved['goal'] == goal and saved['history'][0]['content'] == goal
            assert await db.executions.count_documents({}) == 0
            registry.execute_command.assert_not_awaited()
            assert planner.plan_task.await_args.args[0].goal == goal
            again = await api.post('/tasks/', json=body)
            assert again.status_code == 200 and again.json()['taskId'] == payload['taskId']
            planner.plan_task.assert_awaited_once()
    asyncio.run(isolated(scenario))
