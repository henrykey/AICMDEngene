"""Organization changes must preserve member identities and prove deletion scope."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.services.membership_outcomes import describe_effect, MembershipOutcomeVerifier


def fixture():
    orgs=[{'id':7,'tenantId':7,'name':'tenant','parentId':None,'active':True,'type':'company'},
          {'id':70,'tenantId':7,'name':'AI_ORG_PARENT','parentId':7,'active':True,'type':'dept'},
          {'id':71,'tenantId':7,'name':'AI_ORG_CHILD','parentId':70,'active':True,'type':'dept'},
          {'id':80,'tenantId':7,'name':'AI_ORG_OTHER','parentId':7,'active':True,'type':'dept'},
          {'id':900,'tenantId':7,'name':'holding','parentId':7,'active':True,'type':'system_inactive'}]
    profiles={i:{'id':i,'username':'test_'+str(i),'status':'active'} for i in (41,42)}
    def association(mid,oid,kind='primary'):return {'member_id':mid,'tenant_id':7,'org_id':oid,'relation_type':kind,'active':True}
    state={'orgs':orgs,'members':profiles,'affiliations':{41:[association(41,71)],42:[association(42,80),association(42,71,'secondary')]},'roles':{41:[],42:[]}}
    async def execute(command,params=None,**kwargs):
        assert kwargs['tenant_id']==7 and kwargs['auth_token']=='fixture';params=params or {};path=params.get('path',{});mid=path.get('id')
        if command=='GET /v2/orgs':return {'data':deepcopy(state['orgs']),'meta':{'total':len(state['orgs'])}}
        if command=='GET /v2/orgs/{id}':
            found=next((o for o in state['orgs'] if o['id']==mid),None)
            if found:return deepcopy(found)
            raise httpx.HTTPStatusError('missing',request=httpx.Request('GET','http://fixture'),response=httpx.Response(404))
        if command=='GET /v2/orgs/{id}/hierarchy':
            found=next(o for o in state['orgs'] if o['id']==mid)
            return {'org_id':mid,'direction':'both','max_depth':1,'ancestors':state.get('parents_override',[found['parentId']] if found['parentId'] else []),'descendants':[]}
        if command=='GET /v2/members':return {'data':deepcopy(list(state['members'].values())),'meta':{'total':len(state['members'])}}
        if command=='GET /v2/members/{id}':
            if mid in state['members']:return deepcopy(state['members'][mid])
            raise httpx.HTTPStatusError('missing',request=httpx.Request('GET','http://fixture'),response=httpx.Response(404))
        if command=='GET /v2/members/{id}/orgs':return {'data':deepcopy(state['affiliations'][mid])}
        if command=='GET /v2/members/{id}/roles':return deepcopy(state['roles'][mid])
        raise AssertionError(command)
    client=SimpleNamespace(execute=AsyncMock(side_effect=execute));return state,MembershipOutcomeVerifier(client,7,'fixture')


@pytest.mark.parametrize('command,body,kind,expected',[
    ('PATCH /v2/orgs/{id}',{'name':'AI_ORG_RENAMED'},'organization_update',{'name':'AI_ORG_RENAMED'}),
    ('PATCH /v2/orgs/{id}',{'parentId':80},'organization_update',{'parentId':80}),
    ('POST /v2/orgs/{id}/deactivate',{},'organization_status',{'active':False}),
    ('POST /v2/orgs/{id}/activate',{},'organization_status',{'active':True}),
    ('DELETE /v2/orgs/{id}',{},'organization_delete',{})])
def test_organization_operations_have_precise_effects(command,body,kind,expected):
    assert describe_effect(command,{'path':{'id':71},'body':body})=={'kind':kind,'org_id':71,'expected':expected}


@pytest.mark.parametrize('command,params',[
    ('DELETE /v2/orgs/71',{'path':{'id':80}}),
    ('DELETE /v2/orgs/{id}',{'path':{'id':True}}),
    ('DELETE /v2/orgs/{id}',{'path':{'id':71},'query':{'force':True}}),
    ('POST /v2/orgs/{id}/deactivate',{'path':{'id':71},'body':{'cascade':True}}),
    ('PATCH /v2/orgs/{id}',{'path':{'id':71},'body':{'parentId':True}})])
def test_ambiguous_inputs_never_claim_organization_support(command,params):
    assert describe_effect(command,params) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['none','member_profile','member_status','member_org','member_role','other_org','wrong_tenant'])
async def test_deactivation_requires_member_and_other_org_preservation(change):
    state,service=fixture();effect=describe_effect('POST /v2/orgs/{id}/deactivate',{'path':{'id':71}});assert effect is not None
    effect.update(await service.before(effect));next(o for o in state['orgs'] if o['id']==71)['active']=False
    if change=='member_profile':state['members'][41]['username']='changed'
    if change=='member_status':state['members'][41]['status']='inactive'
    if change=='member_org':state['affiliations'][41]=[]
    if change=='member_role':state['roles'][41]=[{'role':{'id':9}}]
    if change=='other_org':state['orgs']=[o for o in state['orgs'] if o['id']!=80]
    if change=='wrong_tenant':next(o for o in state['orgs'] if o['id']==71)['tenantId']=8
    try:observed=await service.observe(effect)
    except ValueError:observed={'status':'unavailable'}
    assert (observed['status']=='verified') is (change=='none')


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['none','member_deleted','member_stranded','old_relation_retained','other_relation_changed','descendant_retained'])
async def test_subtree_delete_preserves_members_and_unaffected_affiliations(change):
    state,service=fixture();effect=describe_effect('DELETE /v2/orgs/{id}',{'path':{'id':70}});assert effect is not None
    effect.update(await service.before(effect));state['orgs']=[o for o in state['orgs'] if o['id'] not in {70,71}]
    state['affiliations'][41]=[{'member_id':41,'tenant_id':7,'org_id':900,'relation_type':'primary','active':True}]
    state['affiliations'][42]=[state['affiliations'][42][0],{'member_id':42,'tenant_id':7,'org_id':900,'relation_type':'secondary','active':True}]
    if change=='member_deleted':state['members'].pop(41)
    if change=='member_stranded':state['affiliations'][41]=[]
    if change=='old_relation_retained':state['affiliations'][41][0]['org_id']=71
    if change=='other_relation_changed':state['affiliations'][42][0]['relation_type']='secondary'
    if change=='descendant_retained':state['orgs'].append({'id':71,'tenantId':7,'name':'AI_ORG_CHILD','parentId':70,'active':True,'type':'dept'})
    try:observed=await service.observe(effect)
    except (ValueError,httpx.HTTPStatusError):observed={'status':'unavailable'}
    assert (observed['status']=='verified') is (change=='none')


@pytest.mark.asyncio
async def test_delete_cannot_verify_without_authorized_before_snapshot():
    _,service=fixture();effect=describe_effect('DELETE /v2/orgs/{id}',{'path':{'id':70}});assert effect is not None
    assert (await service.observe(effect))['status']=='missing_organization_baseline'

@pytest.mark.asyncio
async def test_parent_status_checks_preservation_of_descendant_members_too():
    state,service=fixture();state['orgs'].append({'id':72,'tenantId':7,'name':'AI_ORG_TEAM','parentId':71,'active':True,'type':'team'})
    state['affiliations'][42][1]['org_id']=72
    effect=describe_effect('POST /v2/orgs/{id}/deactivate',{'path':{'id':71}});effect.update(await service.before(effect))
    next(o for o in state['orgs'] if o['id']==71)['active']=False
    state['members'][42]['username']='unexpected descendant member change'
    assert (await service.observe(effect))['status']!='verified'


@pytest.mark.asyncio
async def test_parent_field_alone_cannot_hide_a_remaining_old_parent_edge():
    state,service=fixture();effect=describe_effect('PATCH /v2/orgs/{id}',{'path':{'id':71},'body':{'parentId':80}})
    effect.update(await service.before(effect));next(o for o in state['orgs'] if o['id']==71)['parentId']=80
    state['parents_override']=[80,70]
    assert (await service.observe(effect))['status']!='verified'

@pytest.mark.asyncio
@pytest.mark.parametrize('status',['inactive','suspended'])
@pytest.mark.parametrize('change',['none','promoted','member_status','valid_until'])
async def test_delete_preserves_existing_inactive_affiliation_and_member_status(status, change):
    state,service=fixture();state['affiliations'][42]=[state['affiliations'][42][0]]
    state['members'][41]['status']=status
    holding={'member_id':41,'tenant_id':7,'org_id':900,'relation_type':'secondary','active':False,'created_by':19,'valid_until':'2001-01-01T00:00:00Z'}
    state['affiliations'][41].append(dict(holding))
    effect=describe_effect('DELETE /v2/orgs/{id}',{'path':{'id':70}});effect.update(await service.before(effect))
    state['orgs']=[o for o in state['orgs'] if o['id'] not in {70,71}]
    state['affiliations'][41]=[dict(holding)]
    if change=='promoted':state['affiliations'][41][0]['relation_type']='primary'
    if change=='member_status':state['members'][41]['status']='active'
    if change=='valid_until':state['affiliations'][41][0].pop('valid_until')
    assert ((await service.observe(effect))['status']=='verified') is (change=='none')
