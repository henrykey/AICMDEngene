"""Membership's real validation error contract blocks AI planning/execution."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.routers import executions, tasks


@pytest.mark.parametrize('path,body', [('/tasks/', {'goal': '建立工程师岗位'}),
    ('/executions/', {'taskId': 'a'*32, 'taskRevision': 1})])
def test_revoked_or_disabled_actor_cannot_reach_planning_or_execution(monkeypatch, path, body):
    lookup = AsyncMock(return_value=httpx.Response(401, json={'code': 'TOKEN_REVOKED', 'message': 'Token revoked'}))
    client_context = AsyncMock()
    client_context.__aenter__.return_value = SimpleNamespace(get=lookup)
    monkeypatch.setattr('src.mcp.auth_jwt.httpx.AsyncClient', lambda **kwargs: client_context)
    lifecycle = SimpleNamespace(plan=AsyncMock(), execute=AsyncMock())
    engine = SimpleNamespace(planning_engine=SimpleNamespace(plan_task=AsyncMock()), execute_plan=AsyncMock())
    app = FastAPI()
    app.include_router(tasks.router, prefix='/tasks')
    app.include_router(executions.router, prefix='/executions')
    app.dependency_overrides[tasks.get_execution_engine] = lambda: engine
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: lifecycle
    response = TestClient(app).post(path, headers={'Authorization': 'Bearer disabled-test-session'}, json=body)
    assert response.status_code == 401
    assert response.json() == {'detail': 'Validation failed'}
    lookup.assert_awaited_once()
    assert lookup.await_args.args[0].endswith('/v2/auth/validate')
    assert lookup.await_args.kwargs['headers']['Authorization'] == 'Bearer disabled-test-session'
    lifecycle.plan.assert_not_awaited()
    lifecycle.execute.assert_not_awaited()
    engine.planning_engine.plan_task.assert_not_awaited()
    engine.execute_plan.assert_not_awaited()
