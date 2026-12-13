"""Reverification route uses the current verified actor, never a client plan."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.mcp.auth_jwt import MCPJWTAuth
from src.routers import tasks


@pytest.mark.parametrize('body,headers,status', [({'revision': 2}, {}, 200),
    ({'revision': 2, 'plan': []}, {}, 422), ({'revision': 2, 'tenant_id': 8}, {}, 422),
    ({'revision': -1}, {}, 422), ({'revision': 2}, {'X-Tenant-ID': '8'}, 403)])
def test_reverification_route_identity_and_request_contract(monkeypatch, body, headers, status):
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={'valid': True, 'tenant_id': 7, 'member_id': 19}))
    planner = object()
    engine = SimpleNamespace(planning_engine=planner)
    lifecycle = SimpleNamespace(reverify=AsyncMock(return_value={'status': 'running'}))
    app = FastAPI()
    app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: lifecycle
    app.dependency_overrides[tasks.get_execution_engine] = lambda: engine
    response = TestClient(app).post('/tasks/'+'a'*32+'/verify', headers={'Authorization': 'Bearer caller', **headers}, json=body)
    assert response.status_code == status
    if status == 200:
        args = lifecycle.reverify.await_args.args
        assert args[:2] == ('a'*32, 2)
        assert args[2]['tenant_id'] == 7 and args[2]['member_id'] == '19' and args[2]['token'] == 'caller'
        assert args[3:] == (planner, engine)
    else:
        lifecycle.reverify.assert_not_awaited()
