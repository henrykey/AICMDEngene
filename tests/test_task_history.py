"""Task history API validates identity, shape and owner-scoped search delegation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.mcp.auth_jwt import MCPJWTAuth
from src.routers import tasks


@pytest.mark.parametrize('headers,body,expected', [({}, {}, 401),
    ({'Authorization': 'Bearer caller', 'X-Tenant-ID': '8'}, {}, 403),
    ({'Authorization': 'Bearer caller', 'X-User-ID': '20'}, {}, 403),
    ({'Authorization': 'Bearer caller'}, {'query': '研发', 'limit': 2}, 200),
    ({'Authorization': 'Bearer caller'}, {'tenant_id': 8}, 422),
    ({'Authorization': 'Bearer caller'}, {'limit': 100}, 422),
    ({'Authorization': 'Bearer caller'}, {'query': {'$where': 'injection'}}, 422)])
def test_search_authorization_and_validation(monkeypatch, headers, body, expected):
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={
        'valid': True, 'tenant_id': 7, 'member_id': 19}))
    lifecycle = SimpleNamespace(list_tasks=AsyncMock(return_value={'items': [], 'nextCursor': None}))
    app = FastAPI(); app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: lifecycle
    response = TestClient(app).post('/tasks/search', headers=headers, json=body)
    assert response.status_code == expected
    if expected == 200:
        lifecycle.list_tasks.assert_awaited_once_with({'tenant_id': 7, 'member_id': '19', 'token': 'caller'},
            query='研发', limit=2, cursor=None)
    else: lifecycle.list_tasks.assert_not_awaited()


def test_task_detail_returns_authoritative_read_only_view(monkeypatch):
    from datetime import datetime
    from src.services.task_lifecycle import TaskLifecycle
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={
        'valid': True, 'tenant_id': 7, 'member_id': 19}))
    task_id = 'a'*32
    record = {'_id': task_id, 'tenant_id': 7, 'member_id': '19', 'goal': '在研发部建立成员',
        'status': 'waiting_user', 'revision': 3, 'history': [], 'created_at': datetime.utcnow(), 'updated_at': datetime.utcnow(),
        'response': {'type': 'clarification_needed', 'confidence': 1, 'question': '成员邮箱是什么？'}}
    collection = SimpleNamespace(find_one=AsyncMock(return_value=record))
    lifecycle = TaskLifecycle({'assistant_tasks': collection})
    app = FastAPI(); app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: lifecycle
    response = TestClient(app).get('/tasks/'+task_id, headers={'Authorization': 'Bearer caller'})
    assert response.status_code == 200
    assert response.json()['planResponse']['taskId'] == task_id
    assert response.json()['planResponse']['taskRevision'] == 3
    assert response.json()['planResponse']['question'] == '成员邮箱是什么？'
    assert not response.json()['canContinue']
    assert 'caller' not in response.text
    collection.find_one.assert_awaited_once_with({'_id': task_id, 'tenant_id': 7, 'member_id': '19'})
