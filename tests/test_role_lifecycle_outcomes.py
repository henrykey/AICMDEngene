"""Role lifecycle readback keeps definitions and unrelated memberships intact."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import re
import httpx
import pytest
from src.services.membership_outcomes import describe_effect, MembershipOutcomeVerifier


def fixture():
    state={'roles':[{'id':5,'org_id':7,'name':'existing','description':'original','active':True,'is_position':False},
                    {'id':51,'org_id':7,'name':'AI_ROLE_TEST','description':'test','active':True,'is_position':False}],
           'members':{41:{'id':41,'username':'synthetic','status':'inactive'}},
           'orgs':{41:[{'member_id':41,'tenant_id':7,'org_id':900,'relation_type':'secondary','active':True}]},
           'assignments':{41:[{'role_id':5,'granted_by':19},{'role_id':51,'granted_by':19}]},'permissions':[],'org_tenant':7}
    for role in state['roles']:
        role.update(originalName=role['name'],originalDescription=role['description'],createdAt='2026-01-01T00:00:00Z',updatedAt='2026-01-01T00:00:00Z',supportedLanguages=['zh'])
    async def execute(command,params=None,**kwargs):
        assert kwargs['tenant_id']==7 and kwargs['auth_token']=='fixture';params=params or {};identifier=(params.get('path')or{}).get('id')
        match=re.fullmatch(r'GET /v2/roles/([0-9]+)/members',command)
        if match:identifier=int(match[1]);command='GET /v2/roles/{id}/members'
        if command=='GET /v2/roles':return {'data':deepcopy(state['roles']),'meta':{'total':len(state['roles'])}}
        if command=='GET /v2/roles/{id}':
            row=next((x for x in state['roles'] if x['id']==identifier),None)
            if row:return deepcopy(row)
            raise httpx.HTTPStatusError('missing',request=httpx.Request('GET','http://fixture'),response=httpx.Response(404))
        if command=='GET /v2/orgs/{id}':return {'id':identifier,'tenantId':state['org_tenant']}
        if command=='GET /v2/roles/{id}/permissions':return deepcopy(state['permissions'])
        if command=='GET /v2/roles/{id}/members':
            rows=[{'id':mid} for mid,assignments in state['assignments'].items() if any(x['role_id']==identifier for x in assignments)]
            return {'data':rows,'meta':{'total':len(rows)}}
        if command=='GET /v2/members/{id}':return deepcopy(state['members'][identifier])
        if command=='GET /v2/members/{id}/orgs':return {'data':deepcopy(state['orgs'][identifier])}
        if command=='GET /v2/members/{id}/roles':return [dict({k:v for k,v in row.items() if k!='role_id'},role=deepcopy(next(r for r in state['roles'] if r['id']==row['role_id']))) for row in state['assignments'][identifier]]
        raise AssertionError(command)
    client=SimpleNamespace(execute=AsyncMock(side_effect=execute));return state,MembershipOutcomeVerifier(client,7,'fixture')


@pytest.mark.parametrize('command,params,kind',[
 ('PATCH /v2/roles/{id}',{'path':{'id':51},'body':{'name':'renamed'}},'role_update'),
 ('DELETE /v2/roles/51',{},'role_delete'),
 ('DELETE /v2/roles/{id}/members/{memberId}',{'path':{'id':51,'memberId':41}},'role_revoke'),
 ('POST /v2/roles/{id}/members',{'path':{'id':51},'body':{'memberId':41}},'roles')])
def test_supported_role_operations_have_one_effect(command,params,kind):
    result=describe_effect(command,params);assert result is not None and result['kind']==kind


@pytest.mark.parametrize('command,params',[
 ('PATCH /v2/roles/51',{'path':{'id':52},'body':{'name':'wrong'}}),
 ('PATCH /v2/roles/{id}',{'path':{'id':51},'body':{'org_id':8}}),
 ('DELETE /v2/roles/51',{'body':{'force':True}}),
 ('DELETE /v2/roles/51/members/41',{'path':{'memberId':42}})])
def test_wrong_scope_or_unsupported_role_fields_are_not_partially_verified(command,params):
    assert describe_effect(command,params) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['none','other_role','permissions','member_profile','member_status','member_org','other_assignment','missing_member'])
async def test_role_update_only_changes_requested_definition_fields(change):
    state,v=fixture();e=describe_effect('PATCH /v2/roles/{id}',{'path':{'id':51},'body':{'name':'AI_ROLE_RENAMED','description':'updated'}});assert e
    e.update(await v.before(e));state['roles'][1].update(name='AI_ROLE_RENAMED',description='updated',originalName='AI_ROLE_RENAMED',originalDescription='updated',updatedAt='2026-12-13T00:00:00Z')
    if change=='other_role':state['roles'][0]['name']='changed'
    if change=='permissions':state['permissions']=[{'id':9}]
    if change=='member_profile':state['members'][41]['username']='changed'
    if change=='member_status':state['members'][41]['status']='active'
    if change=='member_org':state['orgs'][41]=[]
    if change=='other_assignment':state['assignments'][41][0]['granted_by']=99
    if change=='missing_member':state['assignments'][41].pop()
    assert ((await v.observe(e))['status']=='verified') is (change=='none')


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['none','other_assignment','member_profile','member_status','member_org','role_definition','permissions','target_retained'])
async def test_revoke_preserves_member_and_every_other_assignment(change):
    state,v=fixture();e=describe_effect('DELETE /v2/roles/51/members/41',{});assert e;e.update(await v.before(e))
    state['assignments'][41]=[state['assignments'][41][0]]
    if change=='other_assignment':state['assignments'][41][0]['granted_by']=99
    if change=='member_profile':state['members'][41]['username']='changed'
    if change=='member_status':state['members'][41]['status']='active'
    if change=='member_org':state['orgs'][41]=[]
    if change=='role_definition':state['roles'][1]['description']='changed'
    if change=='permissions':state['permissions']=[{'id':9}]
    if change=='target_retained':state['assignments'][41].append({'role_id':51,'granted_by':19})
    assert ((await v.observe(e))['status']=='verified') is (change=='none')


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['none','retained','other_role'])
async def test_unassigned_role_delete_verifies_absence_and_keeps_other_definitions(change):
    state,v=fixture();state['assignments'][41]=[state['assignments'][41][0]];e=describe_effect('DELETE /v2/roles/51',{});assert e;e.update(await v.before(e))
    if change!='retained':state['roles'].pop()
    if change=='other_role':state['roles'][0]['name']='changed'
    assert ((await v.observe(e))['status']=='verified') is (change=='none')


@pytest.mark.asyncio
async def test_role_delete_cannot_claim_preservation_if_assigned_member_was_cascaded():
    state,v=fixture();e=describe_effect('DELETE /v2/roles/51',{});assert e;e.update(await v.before(e));state['roles'].pop();state['assignments'][41].pop()
    assert (await v.observe(e))['status']!='verified'


@pytest.mark.asyncio
async def test_wrong_tenant_is_rejected_before_role_mutation():
    state,v=fixture();state['org_tenant']=8;e=describe_effect('DELETE /v2/roles/51',{});assert e
    with pytest.raises(ValueError):await v.before(e)


@pytest.mark.asyncio
async def test_missing_role_baseline_cannot_verify_a_delete():
    _,v=fixture();e=describe_effect('DELETE /v2/roles/51',{});assert e
    assert (await v.observe(e))['status']=='missing_role_baseline'
