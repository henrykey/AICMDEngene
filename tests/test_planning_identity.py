import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.mcp.auth_jwt import MCPJWTAuth
from src.routers import tasks
from src.services.direct_mcp_executor import DirectMCPExecutor
from src.models.models import TaskPlanResponse


@pytest.mark.parametrize('mode', ['cmdengine', 'mcp'])
def test_planning_and_direct_entry_use_same_verified_actor(monkeypatch, mode):
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', AsyncMock(return_value={
        'valid': True, 'tenant_id': 7, 'member_id': 19}))
    result = TaskPlanResponse(type='plan_ready', confidence=1, plan=[])
    planner = SimpleNamespace(plan_task=AsyncMock(return_value=result))
    direct = SimpleNamespace(try_execute=AsyncMock(return_value=result))
    app = FastAPI()
    app.direct_mcp_executor = direct
    app.include_router(tasks.router, prefix='/tasks')
    app.dependency_overrides[tasks.get_planning_engine] = lambda: planner
    async def persist(request, actor, callback, **kwargs):
        return await callback(request)
    app.dependency_overrides[tasks.get_task_lifecycle] = lambda: SimpleNamespace(plan=persist)
    api = TestClient(app)
    response = api.post('/tasks/', headers={'Authorization': 'Bearer trusted'},
                        json={'goal': 'show members', 'context': {'planningMode': mode}})
    assert response.status_code == 200
    call = direct.try_execute.await_args if mode == 'mcp' else planner.plan_task.await_args
    assert call.kwargs['user_id'] == '19'
    assert call.kwargs['auth_token'] == 'trusted'
    assert (call.kwargs['tenant_id'] if mode == 'mcp' else call.args[1]) == 7
    response = api.post('/tasks/', headers={'Authorization': 'Bearer trusted', 'X-Tenant-ID': '8'},
                        json={'goal': 'show members'})
    assert response.status_code == 403


def test_direct_mcp_cannot_override_identity_or_return_token():
    retriever = SimpleNamespace(retrieve=AsyncMock(return_value={
        'prompt_candidates': [{'command': 'MCP.membership.list_members', 'riskLevel': 'normal'}]}))
    registry = SimpleNamespace(get_tool_info=lambda *args: {'tags': ['list'], 'input_schema': {'properties': {
        'auth_token': {'type': 'string'}, 'tenant_id': {'type': 'integer'}}, 'required': []}},
        execute_command=AsyncMock(return_value=SimpleNamespace(is_error=False, content='done', data={})))
    executor = DirectMCPExecutor(retriever, registry)
    executor._extract_params = AsyncMock(return_value={'confidence': 1, 'covers_goal': True, 'params': {
        'auth_token': 'forged', 'tenant_id': 99}})
    result = asyncio.run(executor.try_execute('list members', 7, 'trusted', '19'))
    registry.execute_command.assert_not_awaited()
    assert result.type == 'read_plan'
    assert 'auth_token' not in result.plan[0].params and 'tenant_id' not in result.plan[0].params
    assert retriever.retrieve.await_args.kwargs['tenant_id'] == 7
    assert retriever.retrieve.await_args.kwargs['auth_token'] == 'trusted'


@pytest.mark.parametrize('command,tags', [('MCP.membership.create_member', ['create']),
    ('MCP.membership.assign_role', ['assign']), ('MCP.other.unknown', [])])
def test_direct_fast_path_never_dispatches_writes_or_unclassified_tools(command, tags):
    retriever = SimpleNamespace(retrieve=AsyncMock(return_value={
        'prompt_candidates': [{'command': command, 'riskLevel': 'normal'}]}))
    registry = SimpleNamespace(get_tool_info=lambda *args: {'tags': tags, 'input_schema': {
        'properties': {}, 'required': []}}, execute_command=AsyncMock())
    executor = DirectMCPExecutor(retriever, registry)
    executor._extract_params = AsyncMock(return_value={'confidence': 1, 'covers_goal': True, 'params': {}})
    assert asyncio.run(executor.try_execute('建立成员并授权', 7, 'caller', '19')) is None
    executor._extract_params.assert_not_awaited()
    registry.execute_command.assert_not_awaited()
