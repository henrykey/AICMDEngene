import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer


@pytest.fixture
async def server():
    value = MembershipMCPServer()
    await value.http_client.close()
    value.http_client = SimpleNamespace(execute=AsyncMock())
    return value


async def test_regular_member_default_and_virtual_member_payload_match_api(server):
    server.http_client.execute.return_value = {'id': 41}
    result = await server.execute_tool('create_member', username='alice', email='a@example.invalid', auth_token='caller', tenant_id=7)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['body'] == {
        'username': 'alice', 'email': 'a@example.invalid', 'isVirtual': False}
    result = await server.execute_tool('create_member', username='assistant', email='agent@example.invalid',
        is_virtual=True, agent_type='membership_assistant', owner_member_id=19, full_name='Tenant assistant',
        auth_token='caller', tenant_id=7)
    assert not result.is_error
    body = server.http_client.execute.await_args.kwargs['params']['body']
    assert body['isVirtual'] is True and body['agentType'] == 'membership_assistant' and body['ownerMemberId'] == 19
    assert body['fullName'] == 'Tenant assistant' and 'is_virtual' not in body


async def test_virtual_member_missing_required_details_never_dispatches(server):
    result = await server.execute_tool('create_member', username='agent', email='a@example.invalid',
        is_virtual=True, auth_token='caller', tenant_id=7)
    assert result.is_error
    assert result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()
    schema = server.get_tool('create_member').input_schema
    assert schema['properties']['is_virtual']['default'] is False
    assert {'agent_type', 'owner_member_id'} <= schema['properties'].keys()
    assert 'auto-generated' not in schema['properties']['password']['description']


async def test_member_lookup_reads_all_pages_before_declaring_unique(server):
    server.http_client.execute.side_effect = [
        {'data': [{'id': 1, 'fullName': '王经理'}], 'meta': {'total': 2}},
        {'data': [{'id': 2, 'fullName': '王经理'}], 'meta': {'total': 2}},
    ]
    result = await server.execute_tool('get_member_id', query='王经理', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['status'] == 'multiple'
    assert server.http_client.execute.await_count == 2
    assert server.http_client.execute.await_args.kwargs['params']['query']['page'] == 2


async def test_incomplete_member_directory_never_becomes_unique(server):
    server.http_client.execute.side_effect = [
        {'data': [{'id': 1, 'username': 'alice'}], 'meta': {'total': 2}},
        {'data': [], 'meta': {'total': 2}},
    ]
    result = await server.execute_tool('get_member_id', query='alice', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['status'] == 'incomplete'


async def test_member_listing_uses_canonical_paging_and_search(server):
    server.http_client.execute.return_value = {'data': [], 'meta': {'total': 0}}
    result = await server.execute_tool('list_members', page=2, limit=30, search='alice', auth_token='caller', tenant_id=7)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['query'] == {'page': 2, 'page_size': 30, 'keyword': 'alice'}


async def test_mcp_errors_preserve_safe_retry_classification_without_logging_payload(server, caplog):
    request = httpx.Request('GET', 'http://test.invalid/v2/members?keyword=private-member')
    server.http_client.execute.side_effect = httpx.HTTPStatusError('private-response-content',
        request=request, response=httpx.Response(503, request=request))
    with caplog.at_level(logging.DEBUG):
        result = await server.execute_tool('list_members', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['status'] == 503
    assert result.data['failure']['kind'] == 'http'
    assert 'private-response-content' not in caplog.text and 'private-member' not in caplog.text


async def test_incomplete_role_directory_never_reaches_assignment(server):
    server.http_client.execute.side_effect = [
        {'data': [{'id': 5, 'name': 'Engineer'}], 'meta': {'total': 2}},
        {'data': [{'id': 5, 'name': 'Engineer'}], 'meta': {'total': 2}},
    ]
    result = await server.execute_tool('assign_role', member_id='41', role_query='Engineer', auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    assert result.data['failure']['kind'] == 'incomplete_directory'
    assert all(call.kwargs['command'] == 'GET /v2/roles' for call in server.http_client.execute.await_args_list)


async def test_explicit_empty_candidates_do_not_broaden_to_tenant_directory(server):
    result = await server.execute_tool('get_member_id', query='alice', members=[], auth_token='caller', tenant_id=7)
    assert result.is_error and result.error_code == 'MEMBER_NOT_FOUND'
    server.http_client.execute.assert_not_awaited()


async def test_unmatched_identity_does_not_trigger_a_model_guess(server, monkeypatch):
    guess = AsyncMock()
    monkeypatch.setattr('src.mcp_servers.membership_mcp.llm_client.generate_response', guess)
    result = await server.execute_tool('get_member_id', query='alice', members=[{'id': 1, 'username': 'bob'}], auth_token='caller', tenant_id=7)
    assert result.is_error and result.error_code == 'MEMBER_NOT_FOUND'
    guess.assert_not_awaited()


async def test_misspelled_virtual_fields_never_fall_back_to_regular_member(server):
    result = await server.execute_tool('create_member', username='agent', email='a@example.invalid',
        isVirtual=True, agentType='assistant', ownerMemberId=19, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()


async def test_unsupported_member_filter_never_broadens_the_read(server):
    result = await server.execute_tool('list_members', org_id=12, auth_token='caller', tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()


@pytest.mark.parametrize('relation', [None, 'primary', 'secondary', 'guest', 'external'])
async def test_affiliation_type_preserves_explicit_request_or_omission(server, relation):
    from src.services.membership_outcomes import describe_mcp_effect
    params = {'member_id': '41', 'org_id': '12'}
    expected = {'org_id': '12'}
    if relation is not None:
        params['relation_type'] = expected['relation_type'] = relation
    server.http_client.execute.return_value = {'org_id': 12, 'relation_type': relation or 'primary'}
    result = await server.execute_tool('assign_member_to_org', **params, auth_token='caller', tenant_id=7)
    assert not result.is_error
    server.http_client.execute.assert_awaited_once_with(
        command='POST /v2/members/{member_id}/orgs', auth_token='caller', tenant_id=7,
        params={'path': {'member_id': '41'}, 'body': expected})
    assert result.data['relation_type'] == (relation or 'primary')
    effect = describe_mcp_effect('MCP.membership.assign_member_to_org', params)
    assert effect['expected'] == dict(expected, org_id=12)
    prop = server.get_tool('assign_member_to_org').input_schema['properties']['relation_type']
    assert set(prop['enum']) == {'primary', 'secondary', 'guest', 'external'}
    assert 'default' not in prop


@pytest.mark.parametrize('relation', ['PRIMARY', '', 'invalid'])
async def test_invalid_affiliation_type_rejected_before_lookup(server, relation):
    result = await server.execute_tool('assign_member_to_org', member_id='41', org_query='Example',
                                       relation_type=relation, auth_token='caller', tenant_id=7)
    assert result.is_error
    server.http_client.execute.assert_not_awaited()
