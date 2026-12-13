"""Role/position creation follows current Membership payload and tenant uniqueness."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer
from tests.test_org_creation_contracts import ROOT, DEPT, page

ROLE = {'id': 5, 'org_id': 12, 'name': '研发工程师', 'is_position': True, 'active': True,
        'headcount': 3, 'is_unique': False, 'description': '负责研发'}

@pytest.fixture
async def server():
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock())
    return server


async def test_position_payload_preserves_supported_fields_without_inventing_role_code(server):
    server.http_client.execute.side_effect = [page([ROOT, DEPT]), page([]), deepcopy(ROLE)]
    result = await server.execute_tool('create_role', name=ROLE['name'], org_id=12, description='负责研发',
        is_position=True, headcount=3, is_unique=False, auth_token='caller', tenant_id=7)
    assert not result.is_error
    payload = server.http_client.execute.await_args.kwargs['params']['body']
    assert payload == {key: value for key, value in ROLE.items() if key != 'id'}
    assert server.http_client.execute.await_count == 3


async def test_existing_role_on_later_page_is_reused_only_with_exact_requested_attributes(server):
    server.http_client.execute.side_effect = [page([ROOT, DEPT]), page([dict(ROLE, id=6, name='测试')], 2), page([ROLE], 2)]
    result = await server.execute_tool('create_role', name=ROLE['name'], org_id=12, is_position=True,
        headcount=3, is_unique=False, description='负责研发', auth_token='caller', tenant_id=7)
    assert not result.is_error and result.data['id'] == 5
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


@pytest.mark.parametrize('change', [{'org_id': 7}, {'is_position': False}, {'active': False},
    {'headcount': 99}, {'is_unique': True}, {'description': '不同职责'}])
async def test_same_name_different_scope_or_attributes_requires_clarification(server, change):
    server.http_client.execute.side_effect = [page([ROOT, DEPT]), page([dict(ROLE, **change)])]
    result = await server.execute_tool('create_role', name=ROLE['name'], org_id=12, is_position=True,
        headcount=3, is_unique=False, description='负责研发', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


@pytest.mark.parametrize('rows', [[ROLE, dict(ROLE, id=6)], [dict(ROLE, org_id=999)], [dict(ROLE, orgId=7)]])
async def test_duplicate_foreign_or_conflicting_organization_identity_is_rejected(server, rows):
    server.http_client.execute.side_effect = [page([ROOT, DEPT]), page(rows)]
    result = await server.execute_tool('create_role', name=ROLE['name'], org_id=12, auth_token='caller', tenant_id=7)
    assert result.is_error
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


async def test_partial_role_directory_never_authorizes_creation(server):
    server.http_client.execute.side_effect = [page([ROOT, DEPT]), page([ROLE], 2), page([], 2)]
    result = await server.execute_tool('create_role', name='CTO', org_id=12, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['kind'] == 'incomplete_directory'


@pytest.mark.parametrize('params', [{'code': 'OLD_CODE'}, {'headcount': True}, {'headcount': -1},
    {'is_unique': 'yes'}, {'active': 'yes'}, {'org_id': True}, {'org_id': 0}, {'name': ' '}])
async def test_invalid_or_obsolete_fields_are_not_silently_dropped(server, params):
    result = await server.execute_tool('create_role', **dict({'name': 'CTO', 'org_id': 12,
        'auth_token': 'caller', 'tenant_id': 7}, **params))
    assert result.is_error
    server.http_client.execute.assert_not_awaited()


@pytest.mark.parametrize('failure_at', ['preflight', 'write'])
async def test_creation_failure_preserves_dispatch_and_hides_payload(server, caplog, failure_at):
    request = httpx.Request('POST', 'https://example.invalid/?token=synthetic-secret')
    error = httpx.HTTPStatusError('sensitive-payload', request=request, response=httpx.Response(503, request=request))
    server.http_client.execute.side_effect = [error] if failure_at == 'preflight' else [page([ROOT, DEPT]), page([]), error]
    result = await server.execute_tool('create_role', name='CTO', org_id=12, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['status'] == 503
    assert result.data['failure']['dispatched'] is (failure_at == 'write')
    assert 'sensitive-payload' not in caplog.text and 'synthetic-secret' not in caplog.text
