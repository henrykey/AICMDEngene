from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.membership_outcomes import MembershipOutcomeVerifier, describe_effect

ROLE_BODY={'subject_type':'role','subject_id':19,'resource_id':88,'grant_type':'allow','rwx_mask':1}
ROW=dict(ROLE_BODY,id=501,tenant_id=7)

def test_role_permission_grant_is_a_separate_record_effect():
    assert describe_effect('POST /v2/permissions',{'body':ROLE_BODY}) == {'kind':'role_permission_grant','expected':ROLE_BODY}

@pytest.mark.parametrize('command,params',[
 ('DELETE /v2/permissions/{id}',{'path':{'id':501}}),
 ('POST /v2/permissions/revoke',{'body':{'member_id':41,'permission_id':88}}),
 ('DELETE /v2/roles/{id}/permissions/{permission_id}',{'path':{'id':19,'permission_id':88}}),
])
def test_permission_revocation_has_an_explicit_effect(command,params):
    e=describe_effect(command,params);assert e and e['kind']=='permission_revoke'

@pytest.mark.asyncio
async def test_revocation_requires_trusted_baseline_and_preserves_every_other_grant():
    rows=[deepcopy(ROW),dict(ROW,id=502,subject_id=20)]
    async def execute(command,params,**kwargs):
        assert kwargs=={'tenant_id':7,'auth_token':'caller'}
        if command=='GET /v2/permissions':return {'data':deepcopy(rows),'meta':{'total':len(rows)}}
        if command=='GET /v2/roles/{id}':return {'id':19,'org_id':12,'active':True}
        if command=='GET /v2/orgs':return {'data':[{'id':12,'tenantId':7,'parentId':None}],'meta':{'total':1}}
        raise AssertionError(command)
    v=MembershipOutcomeVerifier(SimpleNamespace(execute=AsyncMock(side_effect=execute)),7,'caller')
    effect=describe_effect('DELETE /v2/permissions/{id}',{'path':{'id':501}});assert effect
    before=await v.before(effect);assert before.get('permission_before')
    assert (await v.observe(effect))['status']!='verified'
    effect.update(before);rows.pop(0)
    assert (await v.observe(effect))['status']=='verified'
    rows[0]['rwx_mask']=7
    assert (await v.observe(effect))['status']!='verified'

@pytest.mark.asyncio
async def test_role_grant_verifies_role_ownership_and_exact_record_without_impersonating_role_as_member():
    orgs=[{'id':12,'tenantId':7,'parentId':None}]
    async def execute(command,params,**kwargs):
        assert kwargs=={'tenant_id':7,'auth_token':'caller'}
        if command=='GET /v2/permissions':return {'data':[deepcopy(ROW)],'meta':{'total':1}}
        if command=='GET /v2/roles/{id}':return {'id':19,'org_id':12,'active':True}
        if command=='GET /v2/orgs':return {'data':deepcopy(orgs),'meta':{'total':len(orgs)}}
        raise AssertionError(command)
    v=MembershipOutcomeVerifier(SimpleNamespace(execute=AsyncMock(side_effect=execute)),7,'caller')
    e=describe_effect('POST /v2/permissions',{'body':ROLE_BODY});assert e
    assert (await v.observe(e,response_id=501))['status']=='verified'
    orgs.clear()
    with pytest.raises(ValueError):await v.observe(e,response_id=501)

@pytest.mark.parametrize('params',[{'path':{'id':True}},{'path':{'id':501},'body':{'resource_id':88}},{'path':{'id':501},'query':{'tenant':8}}])
def test_invalid_revoke_target_is_not_supported(params):
    assert describe_effect('DELETE /v2/permissions/{id}',params) is None

@pytest.mark.asyncio
async def test_native_role_permission_revoke_resolves_grant_from_role_and_resource():
    rows=[deepcopy(ROW)]
    async def execute(command,params,**kwargs):
        if command=='GET /v2/permissions':return {'data':deepcopy(rows),'meta':{'total':len(rows)}}
        if command=='GET /v2/roles/{id}':return {'id':19,'org_id':12}
        if command=='GET /v2/orgs':return {'data':[{'id':12,'tenantId':7,'parentId':None}],'meta':{'total':1}}
        raise AssertionError(command)
    v=MembershipOutcomeVerifier(SimpleNamespace(execute=AsyncMock(side_effect=execute)),7,'caller')
    e=describe_effect('DELETE /v2/roles/{id}/permissions/{permission_id}',{'path':{'id':19,'permission_id':88}})
    assert e
    before=await v.before(e);assert before['permission_before']['record_id']==501
    rows.clear();e.update(before)
    assert (await v.observe(e))['status']=='verified'
