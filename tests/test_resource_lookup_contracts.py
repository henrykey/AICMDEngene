"""Resource lookup is scoped to complete API results or explicitly unverified supplied candidates."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer
from tests.test_org_creation_contracts import page

ROW={'id':51,'tenant_id':7,'system_code':'target.read','name':'Target','type':'function','access_mode':'whitelist','active':True}
OTHER=dict(ROW,id=52,system_code='other.read',name='Other')

@pytest.fixture
async def server():
    value=MembershipMCPServer();await value.http_client.close();value.http_client=SimpleNamespace(execute=AsyncMock())
    return value

async def test_target_on_later_page_is_found_and_current_identity_is_rechecked(server):
    server.http_client.execute.side_effect=[page([OTHER],2),page([ROW],2),page([ROW])]
    result=await server.execute_tool('lookup_resource',query='Target',auth_token='caller',tenant_id=7)
    assert not result.is_error and result.data['resource_id']==51
    assert result.data['directory_complete'] is True and result.data['verified_against_api'] is True
    calls=server.http_client.execute.await_args_list
    assert len(calls)==3 and calls[-1].kwargs['params']['query']['system_code']=='target.read'
    assert all(c.kwargs['command']=='GET /v2/resources' and c.kwargs['tenant_id']==7 and c.kwargs['auth_token']=='caller' for c in calls)

async def test_later_page_duplicate_name_is_not_reported_unique(server):
    server.http_client.execute.side_effect=[page([ROW],2),page([dict(OTHER,name='Target')],2)]
    result=await server.execute_tool('lookup_resource',query='Target',auth_token='caller',tenant_id=7)
    assert result.is_error and result.data['status']=='multiple'

async def test_exact_code_has_priority_over_another_resource_display_name(server):
    alias=dict(OTHER,name='target.read')
    server.http_client.execute.side_effect=[page([ROW,alias]),page([ROW])]
    result=await server.execute_tool('lookup_resource',query='target.read',auth_token='caller',tenant_id=7)
    assert not result.is_error and result.data['resource_id']==51

@pytest.mark.parametrize('change',['duplicate','changed','missing'])
async def test_canonical_read_cannot_reuse_ambiguous_stale_or_missing_identity(server,change):
    rows=[ROW,dict(ROW,id=53)] if change=='duplicate' else [dict(ROW,name='Renamed')] if change=='changed' else []
    server.http_client.execute.side_effect=[page([ROW]),page(rows)]
    result=await server.execute_tool('lookup_resource',query='target.read',auth_token='caller',tenant_id=7)
    assert result.is_error

@pytest.mark.parametrize('rows',[[dict(ROW,tenant_id=8)],[dict(ROW,id=True)],[dict(ROW,id=0)],[{k:v for k,v in ROW.items() if k!='tenant_id'}]])
async def test_invalid_or_foreign_live_directory_is_not_a_unique_match(server,rows):
    server.http_client.execute.return_value=page(rows)
    result=await server.execute_tool('lookup_resource',query='Target',auth_token='caller',tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False

async def test_incomplete_api_directory_is_distinct_from_not_found(server):
    server.http_client.execute.side_effect=[page([OTHER],2),page([],2)]
    result=await server.execute_tool('lookup_resource',query='Target',auth_token='caller',tenant_id=7)
    assert result.is_error and result.data['status']=='incomplete'
    assert result.data['failure']['kind']=='incomplete_directory'

@pytest.mark.parametrize('status',[401,403,503])
async def test_lookup_keeps_safe_http_failure_and_never_says_not_found(server,status):
    request=httpx.Request('GET','https://example.invalid/?token=synthetic-private')
    server.http_client.execute.side_effect=httpx.HTTPStatusError('synthetic-private',request=request,response=httpx.Response(status,request=request))
    result=await server.execute_tool('lookup_resource',query='Target',auth_token='caller',tenant_id=7)
    assert result.is_error and result.data['failure']['status']==status and result.data['status']!='not_found'
    assert 'synthetic-private' not in result.content

@pytest.mark.parametrize('rows',[[ROW],[]])
async def test_supplied_candidates_are_never_claimed_api_verified_or_globally_complete(server,rows):
    result=await server.execute_tool('lookup_resource',query='Target',resources=deepcopy(rows))
    assert result.data['scope']=='provided_candidates' and result.data['verified_against_api'] is False
    assert result.data['directory_complete'] is False
    server.http_client.execute.assert_not_awaited()

@pytest.mark.parametrize('rows',[[{'name':'Target'}],[dict(ROW,id=True)],['Target'],[ROW,deepcopy(ROW)]])
async def test_malformed_or_duplicate_supplied_identities_are_not_silently_matched(server,rows):
    result=await server.execute_tool('lookup_resource',query='Target',resources=rows)
    assert result.is_error
    server.http_client.execute.assert_not_awaited()

async def test_explicit_filters_are_preserved_on_directory_and_canonical_reads(server):
    server.http_client.execute.side_effect=[page([ROW]),page([ROW])]
    result=await server.execute_tool('lookup_resource',query='Target',system_code='target.read',resource_type='function',auth_token='caller',tenant_id=7)
    assert not result.is_error
    for call in server.http_client.execute.await_args_list:
        assert call.kwargs['params']['query']['system_code']=='target.read'
        assert call.kwargs['params']['query']['type']=='function'

async def test_type_filter_does_not_claim_uniqueness_outside_its_scope(server):
    server.http_client.execute.side_effect=[page([ROW]),page([ROW])]
    result=await server.execute_tool('lookup_resource',query='Target',resource_type='function',auth_token='caller',tenant_id=7)
    assert not result.is_error and result.data['filters']=={'type':'function'}

@pytest.mark.parametrize('params',[{'query':' '},{'query':True},{'query':'Target','match_fields':'name'},{'query':'Target','system_code':' '}, {'query':'Target','force':True}])
async def test_invalid_lookup_arguments_are_rejected_without_any_api_call(server,params):
    result=await server.execute_tool('lookup_resource',**dict(params,auth_token='caller',tenant_id=7))
    assert result.is_error and result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()

async def test_shared_template_remains_explicitly_system_owned(server):
    template=dict(ROW,id=151,tenant_id=0)
    server.http_client.execute.side_effect=[page([template]),page([template])]
    result=await server.execute_tool('lookup_resource',query='target.read',auth_token='caller',tenant_id=7)
    assert not result.is_error and result.data['matched_resource']['tenant_id']==0
    assert result.data['scope']=='tenant_visible' and result.data['verified_against_api'] is True

async def test_private_query_resolver_reuses_the_same_complete_lookup(server):
    server.http_client.execute.side_effect=[page([ROW]),page([ROW])]
    identifier,row=await server._resolve_resource_id(None,'Target','caller',7)
    assert identifier=='51' and row==ROW and server.http_client.execute.await_count==2


@pytest.mark.parametrize('rows', [[], [OTHER]])
async def test_complete_resource_query_with_no_match_is_a_valid_negative_answer(server, rows):
    server.http_client.execute.return_value = page(rows)
    result = await server.execute_tool('lookup_resource', query='Absent', auth_token='caller', tenant_id=7)
    assert not result.is_error
    assert result.data['status'] == 'not_found' and result.data['candidates'] == []
    assert result.data['scope'] == 'tenant_visible'
    assert result.data['directory_complete'] is True and result.data['verified_against_api'] is True
    assert 'resource_id' not in result.data and 'failure' not in result.data
    assert server.http_client.execute.await_count == 1


async def test_empty_supplied_resource_scope_is_a_normal_but_unverified_negative_answer(server):
    result = await server.execute_tool('lookup_resource', query='Absent', resources=[])
    assert not result.is_error and result.data['status'] == 'not_found'
    assert result.data['scope'] == 'provided_candidates'
    assert result.data['verified_against_api'] is False and result.data['directory_complete'] is False
    server.http_client.execute.assert_not_awaited()


async def test_id_resolution_still_requires_a_unique_actual_resource(server):
    from src.services.membership_contracts import MembershipToolFailure
    server.http_client.execute.return_value = page([])
    with pytest.raises(MembershipToolFailure) as caught:
        await server._resolve_resource_id(None, 'Absent', 'caller', 7)
    assert caught.value.code == 'RESOURCE_NOT_FOUND'
    assert caught.value.failure == {'kind': 'validation', 'dispatched': False}
    assert server.http_client.execute.await_count == 1
