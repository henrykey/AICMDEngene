"""Offline transport contracts: no model, service, or database calls."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.models.execution import StepExecution, StepStatus
from src.services.execution_engine import ExecutionEngine


def fixture(monkeypatch, registry=True):
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.repository = SimpleNamespace(update_step=AsyncMock(), write_audit_log=AsyncMock())
    engine.mcp_registry = SimpleNamespace(
        execute_command=AsyncMock(return_value=SimpleNamespace(is_error=False, data={'id': 41}, content='done')),
        get_tool_info=lambda *args: {'input_schema': {}},
    ) if registry else None
    client = SimpleNamespace(execute=AsyncMock(return_value={'id': 41}), close=AsyncMock())
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: client)
    return engine, client


def run_step(engine, command, params=None):
    step = StepExecution(_id='step', execution_id='execution', step_number=1,
                         command=command, description='test')
    asyncio.run(engine._execute_step(step, [{'params': params or {}}], [], 7, 'caller-token'))
    return step


@pytest.mark.parametrize('command', [
    'POST /v2/members/{id}/roles', 'POST /v2/members/{id}/password',
    'POST /v2/members', 'GET /v1/members',
])
def test_http_commands_never_guess_mcp_tool(monkeypatch, command):
    engine, client = fixture(monkeypatch)
    step = run_step(engine, command, {'path': {'id': 41}, 'body': {'role_id': 5}})
    assert step.status == StepStatus.SUCCESS
    assert client.execute.await_args.kwargs['command'] == command
    assert client.execute.await_args.kwargs['tenant_id'] == 7
    assert client.execute.await_args.kwargs['auth_token'] == 'caller-token'
    engine.mcp_registry.execute_command.assert_not_awaited()
    client.close.assert_awaited_once()


def test_explicit_mcp_preserves_verified_execution_identity(monkeypatch):
    engine, client = fixture(monkeypatch)
    run_step(engine, 'MCP.membership.assign_role', {'body': {
        'member_id': 41, 'role_id': 5, 'auth_token': 'forged', 'tenant_id': 99}})
    call = engine.mcp_registry.execute_command.await_args.kwargs
    assert call == {'mcp_name': 'membership', 'tool_name': 'assign_role',
                    'member_id': 41, 'role_id': 5, 'auth_token': 'caller-token', 'tenant_id': 7}
    client.execute.assert_not_awaited()


@pytest.mark.parametrize('command,registry', [
    ('MCP.membership.assign_role', False), ('MCP.membership', True),
    ('MCP.membership.assign_role.extra', True),
])
def test_unavailable_or_malformed_mcp_never_falls_back_to_http(monkeypatch, command, registry):
    engine, client = fixture(monkeypatch, registry)
    with pytest.raises(ValueError):
        run_step(engine, command)
    client.execute.assert_not_awaited()
    if engine.mcp_registry:
        engine.mcp_registry.execute_command.assert_not_awaited()


def test_create_member_assign_department_role_and_readback(monkeypatch):
    """Real HTTPClient + JSONPath resolution; simulated Membership HTTP boundary."""
    import httpx
    from src.services.http_client import HTTPClient
    requests = []
    member = {}

    async def respond(request):
        import json
        requests.append(request)
        assert request.headers['authorization'] == 'Bearer caller-token'
        assert request.headers['x-tenant-id'] == '7'
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        if request.method == 'GET' and path == '/v2/members':
            return httpx.Response(200, json={'data': [member] if member else [], 'meta': {'total': 1 if member else 0}})
        if request.method == 'POST' and path == '/v2/members':
            member.update(id=41, **body)
            return httpx.Response(201, json=member)
        if request.method == 'POST' and path == '/v2/members/41/orgs':
            member['org_id'] = body['org_id']
            return httpx.Response(201, json=body)
        if request.method == 'POST' and path == '/v2/members/41/roles':
            member['role_id'] = body['role_id']
            return httpx.Response(204)
        if request.method == 'GET' and path == '/v2/members/41':
            return httpx.Response(200, json=member)
        raise AssertionError(f'Unexpected call: {request.method} {path}')

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(
        transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(HTTPClient, '_is_token_expired', lambda *args: False)
    engine, _ = fixture(monkeypatch)
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', HTTPClient)
    plan = [
        {'command': 'POST /v2/members', 'params': {'body': {'username': 'test-member', 'email': 'test@example.invalid'}}},
        {'command': 'POST /v2/members/{id}/orgs', 'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'org_id': 12}}},
        {'command': 'POST /v2/members/{id}/roles', 'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}},
        {'command': 'GET /v2/members/{id}', 'params': {'path': {'id': '$.steps[0].response.id'}}},
    ]
    steps = [StepExecution(_id=str(i), execution_id='execution', step_number=i+1,
                          command=definition['command'], description='test') for i, definition in enumerate(plan)]
    asyncio.run(engine._execute_all_steps('execution', plan, steps, 7, 'caller-token', '19'))
    assert all(s.status == StepStatus.SUCCESS for s in steps)
    assert steps[-1].response_data == dict(id=41, username='test-member', email='test@example.invalid', org_id=12, role_id=5)
    assert len(requests) == 5
    engine.mcp_registry.execute_command.assert_not_awaited()
    assert all(call.kwargs['subject'] == '19' for call in engine.repository.write_audit_log.await_args_list)


def test_unknown_write_result_is_not_marked_as_confirmed_failure(monkeypatch):
    engine, http = fixture(monkeypatch)
    http.execute.side_effect = TimeoutError('outcome unknown')
    step = StepExecution(_id='s', execution_id='e', step_number=1,
                         command='POST /v2/members', description='test')
    with pytest.raises(TimeoutError):
        asyncio.run(engine._execute_step(step, [{'params': {'body': {'username': 'test-member'}}}], [], 7, 'token', '19'))
    assert step.status == StepStatus.UNKNOWN
    http.execute.assert_awaited_once()


def test_result_resolution_does_not_log_response_content(caplog):
    import logging
    engine = ExecutionEngine.__new__(ExecutionEngine)
    step = StepExecution(_id='s', execution_id='e', step_number=1, command='GET /v2/members',
        description='test', status=StepStatus.SUCCESS, response_data={'id': 'private-member-data'})
    with caplog.at_level(logging.DEBUG, logger='src.services.execution_engine'):
        resolved = engine._resolve_params({'id': '$.steps[0].response.id'}, [step])
    assert resolved['id'] == 'private-member-data'
    assert 'private-member-data' not in caplog.text


def test_conflicting_member_alias_never_dispatches(monkeypatch):
    engine, client = fixture(monkeypatch)
    with pytest.raises(ValueError, match='成员标识'):
        run_step(engine, 'MCP.membership.assign_role', {'id': 41, 'member_id': 42, 'role_id': 5})
    engine.mcp_registry.execute_command.assert_not_awaited()
    client.execute.assert_not_awaited()


def test_matching_member_alias_is_canonicalized(monkeypatch):
    engine, _ = fixture(monkeypatch)
    assert engine._normalize_mcp_params('membership', 'assign_role',
        {'id': 41, 'member_id': '41', 'role_id': 5}) == {'member_id': 41, 'role_id': 5}
