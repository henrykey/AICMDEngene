"""Cancellation transport always uses the established verified actor."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.mcp.auth_jwt import MCPJWTAuth
from src.routers import tasks


@pytest.mark.parametrize('headers,expected', [({}, 401),
    ({'Authorization': 'Bearer caller', 'X-Tenant-ID': '8'}, 403),
    ({'Authorization': 'Bearer caller', 'X-User-ID': '20'}, 403),
    ({'Authorization': 'Bearer caller'}, 200)])
def test_cancel_uses_current_verified_actor(monkeypatch, headers, expected):
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={
        'valid': True, 'tenant_id': 7, 'member_id': 19}))
    lifecycle = SimpleNamespace(cancel=AsyncMock(return_value={'status': 'cancelling', 'revision': 3}))
    app = FastAPI()
    app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: lifecycle
    response = TestClient(app).post('/tasks/' + 'a'*32 + '/cancel', headers=headers, json={'revision': 2})
    assert response.status_code == expected
    if expected == 200:
        lifecycle.cancel.assert_awaited_once_with('a'*32, 2, {'tenant_id': 7, 'member_id': '19', 'token': 'caller'})
    else: lifecycle.cancel.assert_not_awaited()


@pytest.mark.parametrize('headers,expected', [({}, 401),
    ({'Authorization': 'Bearer caller', 'X-Tenant-ID': '8'}, 403),
    ({'Authorization': 'Bearer caller', 'X-User-ID': '20'}, 403),
    ({'Authorization': 'Bearer caller'}, 200)])
def test_continue_uses_current_verified_actor(monkeypatch, headers, expected):
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={
        'valid': True, 'tenant_id': 7, 'member_id': 19}))
    lifecycle = SimpleNamespace(continue_task=AsyncMock(return_value={'status': 'recovering', 'revision': 3}))
    engine = SimpleNamespace(planning_engine='planner')
    app = FastAPI(); app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: lifecycle
    app.dependency_overrides[tasks.get_execution_engine] = lambda: engine
    response = TestClient(app).post('/tasks/' + 'a'*32 + '/continue', headers=headers, json={'revision': 2})
    assert response.status_code == expected
    if expected == 200:
        lifecycle.continue_task.assert_awaited_once_with('a'*32, 2,
            {'tenant_id': 7, 'member_id': '19', 'token': 'caller'}, 'planner', engine)
    else: lifecycle.continue_task.assert_not_awaited()
