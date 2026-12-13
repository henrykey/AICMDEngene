"""Actual MCP read invocations can finish query goals without treating mixed tools as globally safe."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.models.execution import StepExecution
from src.services.execution_engine import ExecutionEngine
from src.services.execution_replanning import read_only_command


def registry():
    return SimpleNamespace(get_tool_info=lambda server, tool: {'tags': ['task_tool', 'sensitive_tool']})


def test_mixed_auth_tool_is_only_read_only_with_its_executed_check_action():
    command = 'MCP.membership.manage_auth_session'
    assert not read_only_command(command, registry())
    assert read_only_command(command, registry(), params={'action': 'check_authz'})


@pytest.mark.parametrize('params', [None, {}, {'action': 'login'}, {'action': 'refresh_token'},
    {'action': 'issue_token'}, {'action': 'request_otp'}, {'action': 'otp_login'}, {'action': 'auto_login'},
    {'action': 'check_authz '}, {'action': ['check_authz']}])
def test_other_auth_invocations_are_never_query_evidence(params):
    assert not read_only_command('MCP.membership.manage_auth_session', registry(), params=params)


@pytest.mark.asyncio
@pytest.mark.parametrize('nested', [False, True])
async def test_successful_authorization_query_closes_from_persisted_request_without_dispatch(monkeypatch, nested):
    query = {'action': 'check_authz', 'resource': 'member', 'permission_action': 'read', 'on_behalf_of': 20}
    params = {'body': query} if nested else query
    step = StepExecution(execution_id='execution', step_number=1, command='MCP.membership.manage_auth_session',
        description='Check member.read', status='success', request_data=params, response_data={'allowed': False})
    review = {'covered': True, 'requirements': [{'requirement': 'Check access', 'verification_kind': 'query', 'steps': [1]}]}
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.mcp_registry = registry()
    engine.repository = SimpleNamespace(assert_run_owner=AsyncMock())
    engine.db = {'assistant_tasks': SimpleNamespace(find_one=AsyncMock(return_value={'response': {'goalReview': review}}))}
    http = SimpleNamespace(close=AsyncMock(), execute=AsyncMock(side_effect=AssertionError('Verification must not replay a tool')))
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: http)
    result = await engine._verify_effects([step], 1, 'test-token', 'run', '1')
    assert result['status'] == 'verified'
    assert result['operation_status'] == 'verified'
    assert result['goal']['requirements'][0]['status'] == 'query_completed'
    http.execute.assert_not_awaited()


def test_member_org_read_metadata_is_recognized_by_existing_classifier():
    import asyncio
    from src.mcp_servers.membership_mcp import MembershipMCPServer
    server = MembershipMCPServer()
    try:
        registered = SimpleNamespace(get_tool_info=lambda name, tool: server.get_tool(tool).get_info())
        assert read_only_command('MCP.membership.get_member_orgs', registered)
        assert not read_only_command('MCP.membership.assign_member_to_org', registered)
    finally:
        asyncio.run(server.http_client.close())
