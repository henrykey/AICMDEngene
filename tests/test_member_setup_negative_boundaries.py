"""Member setup must not widen an empty scope or dispatch ambiguous/denied writes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer


@pytest.fixture
async def server():
    server=MembershipMCPServer()
    await server.http_client.close()
    server.http_client=SimpleNamespace(execute=AsyncMock())
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,field,code',[('lookup_org','orgs','ORG'),('lookup_role','roles','ROLE')])
@pytest.mark.parametrize('format',['text','json'])
async def test_explicit_empty_candidates_never_broaden_to_tenant_directory(server,tool,field,code,format):
    server.http_client.execute.return_value={'data':[{'id':41,'name':'Target'}],'meta':{'total':1}}
    result=await server.execute_tool(tool,query='Target',response_format=format,auth_token='caller',tenant_id=7,**{field:[]})
    assert result.is_error and result.error_code==code+'_NOT_FOUND'
    server.http_client.execute.assert_not_awaited()
    assert not result.data.get('id') and not result.data.get('org_id') and not result.data.get('role_id')


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,code',[('lookup_org','ORG'),('lookup_role','ROLE')])
@pytest.mark.parametrize('format',['text','json'])
async def test_omitted_candidates_still_read_authoritative_directory(server,tool,code,format):
    server.http_client.execute.return_value={'data':[{'id':41,'name':'Target'}],'meta':{'total':1}}
    result=await server.execute_tool(tool,query='Target',response_format=format,auth_token='caller',tenant_id=7)
    assert not result.is_error
    server.http_client.execute.assert_awaited_once()
    request=server.http_client.execute.await_args.kwargs
    assert request['auth_token']=='caller' and request['tenant_id']==7 and request['command'].startswith('GET ')


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,query_key,directory',[('assign_role','role_query','GET /v2/roles'),('assign_member_to_org','org_query','GET /v2/orgs')])
@pytest.mark.parametrize('case',['ambiguous','absent','forbidden','missing'])
async def test_unresolved_assignment_target_never_dispatches_business_write(server,tool,query_key,directory,case):
    if case=='forbidden':
        request=httpx.Request('GET','http://membership.invalid/v2/directory')
        server.http_client.execute.side_effect=httpx.HTTPStatusError('private failure',request=request,response=httpx.Response(403,request=request))
    else:
        rows=[{'id':31,'name':'Target'},{'id':32,'name':'Target'}] if case=='ambiguous' else []
        server.http_client.execute.return_value={'data':rows,'meta':{'total':len(rows)}}
    params={} if case=='missing' else {query_key:'Target'}
    result=await server.execute_tool(tool,member_id='41',auth_token='caller',tenant_id=7,**params)
    assert result.is_error and result.data['failure']['dispatched'] is False
    requests=server.http_client.execute.await_args_list
    assert all(c.kwargs['command']==directory for c in requests)
    if case=='missing':server.http_client.execute.assert_not_awaited()
    if case=='forbidden':assert result.data['failure']['status']==403


@pytest.mark.asyncio
@pytest.mark.parametrize('tool,params',[('assign_role',{'role_id':'5'}),('assign_member_to_org',{'org_id':'12'})])
async def test_authoritative_assignment_denial_remains_denied_and_is_not_retried(server,tool,params):
    request=httpx.Request('POST','http://membership.invalid/v2/members/41/relation')
    server.http_client.execute.side_effect=httpx.HTTPStatusError('private failure',request=request,response=httpx.Response(403,request=request))
    result=await server.execute_tool(tool,member_id='41',auth_token='caller',tenant_id=7,**params)
    assert result.is_error and result.data['failure']['status']==403 and result.data['failure']['dispatched'] is True
    server.http_client.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('second_page',['duplicate','repeated'])
async def test_org_assignment_requires_complete_pagination_before_declaring_unique(server,second_page):
    first=[{'id':1,'name':'Target'}]
    second=[{'id':2,'name':'Target'}] if second_page=='duplicate' else first
    server.http_client.execute.side_effect=[{'data':first,'meta':{'total':2}},{'data':second,'meta':{'total':2}}]
    result=await server.execute_tool('assign_member_to_org',member_id='41',org_query='Target',auth_token='caller',tenant_id=7)
    assert result.is_error and result.data['failure']['dispatched'] is False
    calls=server.http_client.execute.await_args_list
    assert [c.kwargs['command'] for c in calls]==['GET /v2/orgs','GET /v2/orgs']
    assert [c.kwargs['params']['query']['page'] for c in calls]==[1,2]
