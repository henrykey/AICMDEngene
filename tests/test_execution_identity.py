"""Execution API identity and tenant isolation contracts, with auth service stubbed."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.routers import executions
from src.mcp.auth_jwt import MCPJWTAuth


def client(monkeypatch, claims=None):
    validate = AsyncMock(return_value=claims or {'valid': True, 'tenant_id': 7, 'member_id': 19})
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', validate)
    engine = SimpleNamespace(
        execute_plan=AsyncMock(return_value={'execution_id': 'exec', 'status': 'running',
            'total_steps': 1, 'started_at': datetime.utcnow()}),
        get_execution=AsyncMock(return_value=None), rollback_execution=AsyncMock(),
        reconcile_execution=AsyncMock(return_value={"execution_id": "exec", "status": "running", "total_steps": 1, "started_at": datetime.utcnow()}),
        resume_execution=AsyncMock(return_value={"execution_id": "exec", "status": "running", "total_steps": 1, "started_at": datetime.utcnow()}),
    )
    app = FastAPI()
    app.include_router(executions.router, prefix='/executions')
    app.dependency_overrides[executions.get_engine] = lambda: engine
    async def execute(task_id, revision, actor, engine, timeout):
        from src.models.execution import ExecutionRequest
        return await engine.execute_plan(ExecutionRequest(plan=[{'command': 'GET /v2/members'}],
            auth_token=actor['token']), actor['tenant_id'], actor['member_id'])
    app.dependency_overrides[executions.get_task_lifecycle] = lambda: SimpleNamespace(execute=execute)
    return TestClient(app), engine, validate


def test_execute_uses_verified_actor(monkeypatch):
    api, engine, validate = client(monkeypatch)
    response = api.post('/executions/', headers={'Authorization': 'Bearer trusted', 'X-Tenant-ID': '7'},
                        json={'taskId': 'a'*32, 'taskRevision': 1, 'auth_token': 'trusted'})
    assert response.status_code == 200
    validate.assert_awaited_once_with('trusted')
    args = engine.execute_plan.await_args.args
    assert args[1:] == (7, '19')
    assert args[0].auth_token == 'trusted'


@pytest.mark.parametrize('headers,body_token,expected', [
    ({}, None, 401),
    ({'Authorization': 'Bearer trusted', 'X-Tenant-ID': '8'}, None, 403),
    ({'Authorization': 'Bearer trusted', 'X-User-ID': '20'}, None, 403),
    ({'Authorization': 'Bearer trusted'}, 'forged', 403),
])
def test_identity_mismatch_cannot_start_execution(monkeypatch, headers, body_token, expected):
    api, engine, _ = client(monkeypatch)
    response = api.post('/executions/', headers=headers,
                        json={'taskId': 'a'*32, 'taskRevision': 1, 'auth_token': body_token})
    assert response.status_code == expected
    engine.execute_plan.assert_not_awaited()


@pytest.mark.parametrize('path,method,body', [
    ('/executions/foreign', 'get', None),
    ('/executions/foreign/rollback', 'post', {'rollback_from_step': 1}),
])
def test_inaccessible_execution_is_not_found(monkeypatch, path, method, body):
    api, engine, _ = client(monkeypatch)
    response = api.request(method, path, headers={'Authorization': 'Bearer trusted', 'X-Tenant-ID': '7'}, json=body)
    assert response.status_code == 404
    engine.get_execution.assert_awaited_once_with('foreign', tenant_id=7, user_id='19')
    engine.rollback_execution.assert_not_awaited()


@pytest.mark.parametrize('claims', [
    {'valid': False, 'tenant_id': 7, 'member_id': 19},
    {'valid': True, 'tenant_id': 0, 'member_id': 19},
    {'valid': True, 'tenant_id': 7, 'member_id': True},
    {'valid': True, 'tenant_id': '7', 'member_id': 19},
])
def test_invalid_verified_scope_is_rejected(monkeypatch, claims):
    api, engine, _ = client(monkeypatch, claims)
    response = api.post('/executions/', headers={'Authorization': 'Bearer trusted'},
                        json={'taskId': 'a'*32, 'taskRevision': 1})
    assert response.status_code == 403
    engine.execute_plan.assert_not_awaited()


def test_repository_filters_tenant_before_loading_steps():
    import asyncio
    from bson import ObjectId
    from src.services.execution_repository import ExecutionRepository
    collection = SimpleNamespace(find_one=AsyncMock(return_value=None))
    repo = ExecutionRepository.__new__(ExecutionRepository)
    repo.db = {'executions': collection}
    identifier = str(ObjectId())
    assert asyncio.run(repo.get_execution(identifier, tenant_id=7)) is None
    collection.find_one.assert_awaited_once_with({'_id': ObjectId(identifier), 'tenant_id': 7})
    collection.find_one.reset_mock()
    assert asyncio.run(repo.get_execution('invalid', tenant_id=7)) is None
    collection.find_one.assert_not_awaited()


def test_rollback_receives_current_token_and_verified_tenant(monkeypatch):
    api, engine, _ = client(monkeypatch)
    engine.get_execution.return_value = object()
    engine.rollback_execution.return_value = {'status': 'success', 'rolled_back_steps': 1, 'message': 'done'}
    response = api.post('/executions/owned/rollback', headers={'Authorization': 'Bearer trusted'},
                        json={'rollback_from_step': 1})
    assert response.status_code == 200
    args = engine.rollback_execution.await_args.args
    assert args[2:] == ('19', 'trusted', 7)


def test_engine_rollback_keeps_actor_distinct_from_credential(monkeypatch):
    import asyncio
    from src.models.execution import StepExecution, StepStatus, RollbackRequest
    from src.services.execution_engine import ExecutionEngine
    step = StepExecution(_id='s', execution_id='e', step_number=1, description='test',
                         command='POST /v2/members', status=StepStatus.SUCCESS,
                         rollback_command='DELETE /v2/members/41')
    repo = SimpleNamespace(get_execution=AsyncMock(return_value=SimpleNamespace(tenant_id=7, task_id=None, repair_sealed=False, source_execution_id=None)),
        get_steps=AsyncMock(return_value=[step]), update_step=AsyncMock(),
        update_execution=AsyncMock(), write_audit_log=AsyncMock())
    http = SimpleNamespace(execute=AsyncMock(return_value={}), close=AsyncMock())
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: http)
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.repository = repo
    result = asyncio.run(engine.rollback_execution('e', RollbackRequest(rollback_from_step=1), '19', 'trusted', 7))
    assert result.rolled_back_steps == 1
    assert http.execute.await_args.kwargs['auth_token'] == 'trusted'
    assert repo.write_audit_log.await_args.kwargs['subject'] == '19'
    repo.get_execution.assert_awaited_once_with('e', tenant_id=7, user_id='19')


def test_arbitrary_client_command_list_cannot_bypass_confirmed_task(monkeypatch):
    api, engine, _ = client(monkeypatch)
    response = api.post('/executions/', headers={'Authorization': 'Bearer trusted'},
        json={'taskId': 'a'*32, 'taskRevision': 1, 'plan': [{'command': 'DELETE /v2/members/41'}]})
    assert response.status_code == 422
    engine.execute_plan.assert_not_awaited()


def test_resume_requires_current_verified_identity(monkeypatch):
    api, engine, validate = client(monkeypatch)
    response = api.post('/executions/owned/resume', headers={'Authorization': 'Bearer trusted'})
    assert response.status_code == 200
    validate.assert_awaited_once_with('trusted')
    engine.resume_execution.assert_awaited_once_with('owned', 7, '19', 'trusted')
    engine.resume_execution.reset_mock()
    assert api.post('/executions/owned/resume').status_code == 401
    engine.resume_execution.assert_not_awaited()


def test_reconcile_requires_current_verified_identity(monkeypatch):
    api, engine, validate = client(monkeypatch)
    response = api.post('/executions/owned/reconcile', headers={'Authorization': 'Bearer trusted'})
    assert response.status_code == 200
    validate.assert_awaited_once_with('trusted')
    engine.reconcile_execution.assert_awaited_once_with('owned', 7, '19', 'trusted')
    engine.reconcile_execution.reset_mock()
    assert api.post('/executions/owned/reconcile').status_code == 401
    engine.reconcile_execution.assert_not_awaited()


def test_unbound_repair_endpoint_is_removed(monkeypatch):
    api, engine, _ = client(monkeypatch)
    assert api.post('/executions/owned/repair', headers={'Authorization': 'Bearer trusted'},
                    json={'goal': 'replay'}).status_code == 404
    engine.execute_plan.assert_not_awaited()


@pytest.mark.parametrize('header,first,second', [
    ('Authorization', 'Bearer trusted', 'Bearer trusted'),
    ('Authorization', 'Bearer trusted', 'Bearer other'),
    ('X-Tenant-ID', '7', '7'), ('X-Tenant-ID', '7', '8'),
    ('X-User-ID', '19', '19'), ('X-User-ID', '19', '20'),
])
def test_duplicate_identity_headers_are_rejected_before_execution(monkeypatch, header, first, second):
    api, engine, _ = client(monkeypatch)
    headers = [('Authorization', 'Bearer trusted')] if header != 'Authorization' else []
    headers += [(header, first), (header, second)]
    response = api.post('/executions/', headers=headers, json={'taskId': 'a' * 32, 'taskRevision': 1})
    assert response.status_code == 403
    engine.execute_plan.assert_not_awaited()
