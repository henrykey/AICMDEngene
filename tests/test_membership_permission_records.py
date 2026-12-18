"""Member grant records must never be presented as effective authorization."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from src.mcp.result import ToolResult
from src.mcp_servers.membership_mcp import MembershipMCPServer


@pytest.fixture
async def server():
    value = MembershipMCPServer()
    await value.http_client.close()
    value.http_client = SimpleNamespace(execute=AsyncMock())
    value.get_member = AsyncMock(return_value=ToolResult.success('Member found', {
        'resolved_member_id': '41', 'resolved_member': {'id': 41, 'username': 'alice'}}))
    return value


@pytest.mark.parametrize('direct,role', [
    ([{'id': 1, 'effect': 'deny', 'action': 'read'}], [{'id': 2, 'effect': 'allow', 'action': 'read'}]),
    ([{'id': 1, 'expires_at': '2000-01-01T00:00:00Z'}], []),
    ([], []),
])
async def test_grants_remain_unevaluated_even_with_conflicts_expiry_or_empty_results(server, direct, role):
    records = {'member_id': 41, 'direct_permissions': direct,
               'role_permissions': [{'role': {'id': 5, 'active': False}, 'permissions': role}]}
    server.http_client.execute.return_value = deepcopy(records)
    result = await server.execute_tool('get_member_effective_permissions', member_id='41', org_id=12,
                                      auth_token='caller', tenant_id=7)
    assert not result.is_error
    assert result.data['effective_permissions'] is None
    assert result.data['effective_permissions_verified'] is False
    assert result.data['direct_permissions'] == direct
    assert result.data['role_permissions'] == records['role_permissions']
    assert result.data['limitations']
    assert 'not evaluated' in result.content.lower()
    assert server.http_client.execute.await_count == 1
    assert server.http_client.execute.await_args.kwargs['params'] == {'path': {'id': 41}, 'query': {'org_id': 12}}
    assert records == server.http_client.execute.return_value


@pytest.mark.parametrize('response', [[], {}, {'member_id': 99, 'direct_permissions': [], 'role_permissions': []},
    {'member_id': 41, 'direct_permissions': None, 'role_permissions': []},
    {'member_id': 41, 'direct_permissions': [], 'role_permissions': [{'role': {}, 'permissions': 'invalid'}]}])
async def test_incomplete_or_wrong_member_response_is_not_an_empty_permission_result(server, response):
    server.http_client.execute.return_value = response
    result = await server.execute_tool('get_member_effective_permissions', member_id='41', auth_token='caller', tenant_id=7)
    assert result.is_error
    assert 'effective_permissions' not in result.data


async def test_permission_read_failure_keeps_status_and_does_not_log_sensitive_error(server, caplog):
    request = httpx.Request('GET', 'https://example.invalid/private?token=synthetic-secret')
    server.http_client.execute.side_effect = httpx.HTTPStatusError('sensitive-payload', request=request,
        response=httpx.Response(403, request=request))
    result = await server.execute_tool('get_member_effective_permissions', member_id='41', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['status'] == 403
    assert 'sensitive-payload' not in caplog.text and 'synthetic-secret' not in caplog.text
    assert 'sensitive-payload' not in result.content


async def test_permission_tool_metadata_does_not_promise_effective_authorization(server):
    tool = server.get_tool('get_member_effective_permissions')
    assert 'grant records' in tool.description.lower()
    assert 'not' in tool.description.lower()
    assert tool.input_schema.get('additionalProperties') is False


@pytest.mark.parametrize('params', [{'unexpected_scope': 8}, {'auth_token': ''}])
async def test_permission_query_rejects_unknown_arguments_or_empty_identity(server, params):
    result = await server.execute_tool('get_member_effective_permissions', member_id='41',
                                      **dict({'auth_token': 'caller', 'tenant_id': 7}, **params))
    assert result.is_error
    server.get_member.assert_not_awaited()
    server.http_client.execute.assert_not_awaited()


async def test_direct_read_result_preserves_unevaluated_authorization_boundary(server):
    from src.services.direct_mcp_executor import DirectMCPExecutor
    command = 'MCP.membership.get_member_effective_permissions'
    tool = server.get_tool('get_member_effective_permissions')
    server.http_client.execute.return_value = {'member_id': 41, 'direct_permissions': [], 'role_permissions': []}
    async def dispatch(mcp_name, tool_name, **params):
        assert mcp_name == 'membership'
        return await server.execute_tool(tool_name, **params)
    registry = SimpleNamespace(get_tool_info=lambda *args: {'tags': tool.tags, 'input_schema': tool.input_schema},
                               execute_command=AsyncMock(side_effect=dispatch))
    retriever = SimpleNamespace(retrieve=AsyncMock(return_value={
        'prompt_candidates': [{'command': command, 'riskLevel': 'normal'}]}))
    executor = DirectMCPExecutor(retriever, registry)
    executor._extract_params = AsyncMock(return_value={'confidence': 1, 'covers_goal': True, 'params': {'member_id': '41'}})
    result = await executor.try_execute('Alice 有哪些访问权？', 7, 'caller', '19')
    assert result.type == 'read_plan'
    assert 'auth_token' not in result.plan[0].params
    registry.execute_command.assert_not_awaited()
    from src.models.execution import StepExecution
    from src.services.execution_engine import ExecutionEngine
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.mcp_registry = registry
    engine.repository = SimpleNamespace(update_step=AsyncMock(), write_audit_log=AsyncMock())
    step = StepExecution(_id='s', execution_id='e', step_number=1, command=command, description='Read grants')
    await engine._execute_step(step, [result.plan[0].model_dump()], [], 7, 'caller', user_id='19')
    assert step.response_data['effective_permissions_verified'] is False
    assert step.response_data['effective_permissions'] is None
    assert 'not evaluated' in step.result_content.lower()
    registry.execute_command.assert_awaited_once()


@pytest.mark.parametrize("goal", ["List permissions", "查询权限"])
async def test_permissions_use_task_language_not_lookup_value(server, goal):
    from src.services.task_language import task_language
    import re

    zh = goal == "查询权限"
    records = {"member_id": 41, "direct_permissions": [{"id": 1}], "role_permissions": []}
    server.http_client.execute.return_value = deepcopy(records)
    with task_language(goal):
        direct = await server.get_subject_permissions(subject_type="member", subject_id="41",
            auth_token="fixture", tenant_id=7)
        grants = await server.get_member_effective_permissions(member_id="41", auth_token="fixture", tenant_id=7)
    assert direct.data["permissions"] == grants.data["direct_permissions"] == records["direct_permissions"]
    assert grants.data["effective_permissions_verified"] is False
    for text in [direct.content, grants.content, *grants.data["limitations"]]:
        assert bool(re.search(r"[一-龥]", text)) == zh
        if zh:
            assert not re.search(r"[a-zA-Z]{4,}", text)
