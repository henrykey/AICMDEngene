"""Real Membership MCP resource tool with offline HTTP fixtures; no provider or storage calls."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.services.membership_outcomes import describe_effect, describe_mcp_effect
from tests.test_org_creation_contracts import page

BODY = {'system_code': 'ai.resource.test', 'name': 'Synthetic resource', 'type': 'function'}
ROW = dict(BODY, id=51, tenant_id=7, description='Existing description', access_mode='whitelist', active=True)

@pytest.fixture
async def server():
    server = MembershipMCPServer(); await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock())
    return server


@pytest.mark.parametrize('description', ['', 'Requested description'])
async def test_resource_payload_preserves_explicit_description_and_scoped_preflight(server, description):
    server.http_client.execute.side_effect = [page([]), dict(ROW, description=description)]
    result = await server.execute_tool('create_resource', **BODY, description=description, auth_token='caller', tenant_id=7)
    assert not result.is_error and result.data['id'] == 51
    calls = server.http_client.execute.await_args_list
    assert len(calls) == 2
    assert calls[0].kwargs['command'] == 'GET /v2/resources'
    assert calls[0].kwargs['params']['query']['system_code'] == BODY['system_code']
    assert calls[1].kwargs['command'] == 'POST /v2/resources'
    assert calls[1].kwargs['params']['body'] == dict(BODY, description=description, access_mode='whitelist')
    assert all(c.kwargs['auth_token'] == 'caller' and c.kwargs['tenant_id'] == 7 for c in calls)


async def test_exact_owned_resource_is_reused_without_writing(server):
    server.http_client.execute.return_value = page([ROW])
    result = await server.execute_tool('create_resource', **BODY, auth_token='caller', tenant_id=7)
    assert not result.is_error and result.data == ROW
    assert server.http_client.execute.await_count == 1
    assert server.http_client.execute.await_args.kwargs['command'] == 'GET /v2/resources'


async def test_duplicate_code_on_later_page_is_not_hidden_by_first_match(server):
    server.http_client.execute.side_effect = [page([ROW], 2), page([dict(ROW, id=52)], 2)]
    result = await server.execute_tool('create_resource', **BODY, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    assert server.http_client.execute.await_count == 2
    assert all(c.kwargs['command'] == 'GET /v2/resources' for c in server.http_client.execute.await_args_list)


@pytest.mark.parametrize('change', [{'name': 'Other name'}, {'type': 'data'}, {'access_mode': 'blacklist'}, {'active': False}, {'description': 'Different description'}])
async def test_same_code_with_different_requested_attributes_requires_clarification(server, change):
    server.http_client.execute.return_value = page([dict(ROW, **change)])
    result = await server.execute_tool('create_resource', **BODY, description=ROW['description'], auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    assert all(c.kwargs['command'] == 'GET /v2/resources' for c in server.http_client.execute.await_args_list)


@pytest.mark.parametrize('rows', [[dict(ROW, id=True)], [dict(ROW, id=0)], [dict(ROW, tenant_id=8)],
    [dict(ROW, tenant_id=True)], [{k:v for k,v in ROW.items() if k != 'tenant_id'}],
    [dict(ROW, system_code='different.code')], [dict(ROW, id=151, tenant_id=0), ROW]])
async def test_invalid_foreign_or_inconsistent_directory_never_allows_resource_write(server, rows):
    server.http_client.execute.return_value = page(rows)
    result = await server.execute_tool('create_resource', **BODY, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    assert all(c.kwargs['command'] == 'GET /v2/resources' for c in server.http_client.execute.await_args_list)


async def test_incomplete_resource_directory_is_not_absence(server):
    server.http_client.execute.side_effect = [page([ROW], 2), page([], 2)]
    result = await server.execute_tool('create_resource', **BODY, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure'] == {'kind': 'incomplete_directory', 'dispatched': False}
    assert all(c.kwargs['command'] == 'GET /v2/resources' for c in server.http_client.execute.await_args_list)


async def test_global_fallback_is_not_misreported_as_new_tenant_owned_resource(server):
    server.http_client.execute.side_effect = [page([dict(ROW, id=151, tenant_id=0)]), deepcopy(ROW)]
    result = await server.execute_tool('create_resource', **BODY, auth_token='caller', tenant_id=7)
    assert not result.is_error and result.data['tenant_id'] == 7 and result.data['id'] == 51
    assert server.http_client.execute.await_args.kwargs['command'] == 'POST /v2/resources'


@pytest.mark.parametrize('params', [{'system_code': ' '}, {'name': ' '}, {'type': 'unknown'}, {'access_mode': ''},
    {'description': {}}, {'tenant_id': None}, {'auth_token': None}, {'active': False}])
async def test_invalid_or_unsupported_resource_fields_fail_before_any_call(server, params):
    result = await server.execute_tool('create_resource', **{**BODY, 'auth_token': 'caller', 'tenant_id': 7, **params})
    assert result.is_error and result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()


@pytest.mark.parametrize('at', ['preflight', 'write'])
@pytest.mark.parametrize('status', [401, 403, 503, None])
async def test_real_tool_keeps_safe_error_classification_and_dispatch_boundary(server, caplog, at, status):
    request = httpx.Request('POST', 'https://example.invalid/?token=synthetic-private-marker')
    error = (httpx.HTTPStatusError('synthetic-private-body', request=request, response=httpx.Response(status, request=request))
        if status is not None else httpx.ReadTimeout('synthetic-private-body', request=request))
    server.http_client.execute.side_effect = [error] if at == 'preflight' else [page([]), error]
    result = await server.execute_tool('create_resource', **BODY, auth_token='caller', tenant_id=7)
    assert result.is_error and result.error_code == 'CREATE_RESOURCE_FAILED'
    assert result.data['failure']['kind'] == ('http' if status is not None else 'transport')
    assert result.data['failure'].get('status') == status
    assert result.data['failure']['dispatched'] is (at == 'write')
    assert 'synthetic-private' not in result.content and 'synthetic-private' not in caplog.text


@pytest.mark.parametrize('params', [dict(BODY, description=''), dict(BODY, access_mode='')])
def test_mcp_effect_tracks_exact_resource_payload_without_falsey_field_rewriting(params):
    assert describe_mcp_effect('MCP.membership.create_resource', params) == describe_effect('POST /v2/resources', {'body': params})
