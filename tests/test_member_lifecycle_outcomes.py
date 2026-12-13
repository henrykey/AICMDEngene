"""Member stop/restore retain User assignments; deletion is distinct and never inferred from denial."""
from unittest.mock import AsyncMock
import pytest,httpx
from src.services.membership_outcomes import describe_effect,MembershipOutcomeVerifier

def test_deactivation_has_explicit_inactive_effect():
    effect=describe_effect('POST /v2/members/{id}/deactivate',{'path':{'id':41}})
    assert effect=={'kind':'member_status','member_id':41,'expected':{'status':'inactive'}}

@pytest.mark.asyncio
async def test_lifecycle_before_captures_role_preservation_hash():
    client=AsyncMock();client.execute.side_effect=[{'id':41,'status':'active'},{'data':[{'tenant_id':7,'member_id':41,'org_id':1000006,'active':True}]},[{'role':{'id':2,'active':True}}]]
    before=await MembershipOutcomeVerifier(client,7,'fixture').before({'kind':'member_status','member_id':41,'expected':{'status':'inactive'}})
    assert before.get('activation_roles_hash')

def test_delete_effect_is_distinct_from_deactivation():
    effect=describe_effect('DELETE /v2/members/{id}',{'path':{'id':41}})
    assert effect=={'kind':'member_delete','member_id':41,'expected':{}}

@pytest.mark.asyncio
@pytest.mark.parametrize('status',[401,403,503])
async def test_delete_cannot_be_verified_from_auth_or_service_error(status):
    req=httpx.Request('GET','http://fixture/v2/members/41')
    client=AsyncMock();client.execute.side_effect=httpx.HTTPStatusError('fixture',request=req,response=httpx.Response(status,request=req))
    with pytest.raises(httpx.HTTPStatusError):await MembershipOutcomeVerifier(client,7,'fixture').observe({'kind':'member_delete','member_id':41,'expected':{},'deletion_before_present':True,'deletion_role_ids':[]})

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['deleted','present','org_left','role_left','incomplete_roles'])
async def test_deletion_requires_actual_absence_and_association_cleanup(mode):
    req=httpx.Request('GET','http://fixture/v2/members/41')
    async def execute(command,params,**kwargs):
        if command=='GET /v2/members/{id}':
            if mode=='present':return {'id':41,'username':'fixture'}
            raise httpx.HTTPStatusError('fixture',request=req,response=httpx.Response(404,request=req))
        if command=='GET /v2/members/{id}/orgs':
            return {'data':[{'tenant_id':7,'member_id':41,'org_id':1000006}]} if mode=='org_left' else {'data':[]}
        assert command=='GET /v2/roles/2/members'
        return {'data':[{'id':41}] if mode=='role_left' else [],'meta':{'total':1 if mode in ('role_left','incomplete_roles') else 0}}
    client=AsyncMock();client.execute.side_effect=execute
    effect={'kind':'member_delete','member_id':41,'expected':{},'deletion_before_present':True,'deletion_role_ids':[2],'deletion_identity_hashes':['fixture']}
    try:result=await MembershipOutcomeVerifier(client,7,'fixture').observe(effect)
    except ValueError:result={'status':'unavailable'}
    except Exception:
        assert mode=='incomplete_roles';result={'status':'unavailable'}
    assert (result['status']=='verified') is (mode=='deleted')

@pytest.mark.asyncio
async def test_delete_before_requires_own_tenant_membership():
    client=AsyncMock();client.execute.side_effect=[{'id':41,'username':'fixture','email':'fixture@example.invalid'},{'data':[]}]
    with pytest.raises(ValueError):await MembershipOutcomeVerifier(client,7,'fixture').before({'kind':'member_delete','member_id':41,'expected':{}})
