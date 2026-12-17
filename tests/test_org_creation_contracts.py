"""Creation must preserve the requested organization identity and attributes."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.services.planning_engine import PlanningEngine

ROOT = {'id': 7, 'tenantId': 7, 'name': '总部', 'type': 'company', 'parentId': None, 'isTemporary': False}
DEPT = {'id': 12, 'tenantId': 7, 'name': '财务部', 'type': 'dept', 'parentId': 7, 'isTemporary': False}

@pytest.fixture
async def server():
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock())
    return server


def page(rows, total=None):
    return {'data': deepcopy(rows), 'meta': {'total': len(rows) if total is None else total}}


async def test_distinct_chinese_department_is_created_not_reused(server):
    server.http_client.execute.side_effect = [page([ROOT, DEPT]), {'id': 13, 'name': '研发部'}]
    result = await server.execute_tool('create_org', name='研发部', parent_id=7, auth_token='caller', tenant_id=7)
    assert not result.is_error and result.data['id'] == 13
    assert server.http_client.execute.await_args.kwargs['command'] == 'POST /v2/orgs'


async def test_existing_target_on_later_page_is_found_before_any_write(server):
    server.http_client.execute.side_effect = [page([ROOT], 2), page([DEPT], 2)]
    result = await server.execute_tool('create_org', name='财务部', parent_id=7, auth_token='caller', tenant_id=7)
    assert not result.is_error and result.data['id'] == 12
    assert server.http_client.execute.await_count == 2
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


@pytest.mark.parametrize('rows', [[ROOT, dict(DEPT, type='team')], [ROOT, dict(DEPT, description='different')],
                                [ROOT, DEPT, dict(DEPT, id=14)], [ROOT, dict(DEPT, tenantId=8)]])
async def test_conflicting_duplicate_or_foreign_target_is_not_silently_reused(server, rows):
    server.http_client.execute.return_value = page(rows)
    result = await server.execute_tool('create_org', name='财务部', parent_id=7, description='requested', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


async def test_incomplete_directory_never_becomes_permission_to_create(server):
    server.http_client.execute.side_effect = [page([ROOT], 2), page([], 2)]
    result = await server.execute_tool('create_org', name='研发部', parent_id=7, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['kind'] == 'incomplete_directory'
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


@pytest.mark.parametrize('parent', [0, -1, True, 999])
async def test_invalid_or_out_of_scope_parent_never_dispatches_a_write(server, parent):
    server.http_client.execute.return_value = page([ROOT])
    result = await server.execute_tool('create_org', name='研发部', parent_id=parent, auth_token='caller', tenant_id=7)
    assert result.is_error
    assert all(call.kwargs['command'].startswith('GET ') for call in server.http_client.execute.await_args_list)


async def test_unimplemented_expiry_is_explicitly_rejected_before_write(server):
    result = await server.execute_tool('create_org', name='研发部', valid_until='2099-01-01T00:00:00Z', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()


@pytest.mark.parametrize('failure_at', ['preflight', 'write'])
async def test_failure_keeps_dispatch_boundary_and_safe_error(server, caplog, failure_at):
    request = httpx.Request('POST', 'https://example.invalid/?token=synthetic-secret')
    error = httpx.HTTPStatusError('sensitive-payload', request=request, response=httpx.Response(503, request=request))
    server.http_client.execute.side_effect = [error] if failure_at == 'preflight' else [page([ROOT]), error]
    result = await server.execute_tool('create_org', name='研发部', parent_id=7, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['status'] == 503
    assert result.data['failure']['dispatched'] is (failure_at == 'write')
    assert 'sensitive-payload' not in caplog.text and 'synthetic-secret' not in caplog.text


def test_planner_similarity_never_rewrites_create_or_downstream_identity():
    planner = object.__new__(PlanningEngine)
    plan = {'plan': [{'command': 'MCP.membership.create_org', 'params': {'name': 'Engineering Platform', 'parent_id': 7}},
                     {'command': 'MCP.membership.assign_member_to_org', 'params': {'org_query': 'Engineering Platform'}}]}
    before = deepcopy(plan)
    question = planner._apply_org_creation_safeguard(plan, [dict(DEPT, name='Engineering Platforms')])
    assert question and plan == before


def test_planner_chinese_name_identity_is_preserved():
    planner = object.__new__(PlanningEngine)
    assert planner._org_name_semantic_key('财务部') != planner._org_name_semantic_key('研发部')


async def test_first_company_has_explicit_null_parent(server):
    server.http_client.execute.side_effect = [page([dict(ROOT, type="container", isTenant=True)]), {'id': 19}]
    result = await server.execute_tool('create_org', name='出版社', type='company', auth_token='caller', tenant_id=7)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['body']['parentId'] is None
