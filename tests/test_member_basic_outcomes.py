"""Basic member changes require exact, current, tenant-bound profile readbacks."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.membership_outcomes import describe_effect, describe_mcp_effect, MembershipOutcomeVerifier, link_readback_evidence

@pytest.mark.parametrize('method',["PATCH", "PUT"])
@pytest.mark.parametrize('route',["{id}", "{member_id}", "41"])
def test_profile_update_descriptor(method,route):
    assert describe_effect(f'{method} /v2/members/{route}',{'path':{'id':41},'body':{'nickname':'New','phone':None}})=={
        'kind':'member_update','member_id':41,'expected':{'nickname':'New','phone':None}}

@pytest.mark.parametrize('body',[{}, {'username':'other'}, {'email':42}, {'status':'unknown'}, {'password':'secret'}])
def test_unsupported_profile_inputs_remain_unverifiable(body):
    assert describe_effect('PATCH /v2/members/{id}',{'path':{'id':41},'body':body}) is None

def test_mcp_profile_update_uses_same_predicate():
    assert describe_mcp_effect('MCP.membership.update_member',{'member_id':'41','full_name':'New'})=={
        'kind':'member_update','member_id':41,'expected':{'fullName':'New'}}

def test_activation_descriptor():
    assert describe_effect('POST /v2/members/{id}/activate',{'path':{'id':41}})=={
        'kind':'member_status','member_id':41,'expected':{'status':'active'}}

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['ok','wrong_value','wrong_id','no_membership','foreign_membership'])
async def test_current_profile_and_tenant_membership_are_both_required(mode):
    profile={'id':41,'nickname':'New','status':'active'}
    if mode=='wrong_value':profile['nickname']='Old'
    if mode=='wrong_id':profile['id']=42
    orgs=[] if mode=='no_membership' else [{'tenant_id':8 if mode=='foreign_membership' else 7,'member_id':41,'org_id':1007,'active':True,'relation_type':'primary'}]
    client=AsyncMock();client.execute.side_effect=[profile,{'data':orgs}]
    effect={'kind':'member_update','member_id':41,'expected':{'nickname':'New'}}
    try: result=await MembershipOutcomeVerifier(client,7,'fixture').observe(effect)
    except ValueError:result={'status':'unavailable'}
    assert (result['status']=='verified') is (mode=='ok')
    assert client.execute.await_args_list[0].kwargs['command']=='GET /v2/members/{id}'

@pytest.mark.parametrize('change',[None,'foreign_tenant','foreign_run','future_write','wrong_profile','failed_source'])
def test_profile_readback_links_only_to_matching_current_write(change):
    params={'path':{'id':41},'body':{'nickname':'New'}}
    source=SimpleNamespace(step_number=1,command='PATCH /v2/members/{id}',request_data=params,status='success',execution_id='run')
    read=SimpleNamespace(step_number=2,command='GET /v2/members/{id}',request_data={'path':{'id':41}},response_data={'id':41,'nickname':'New'},status='success',execution_id='run')
    check={'step':1,'kind':'member_update','status':'verified','member_id':41,'tenant_id':7,'execution_id':'run'}
    if change=='foreign_tenant':check['tenant_id']=8
    if change=='foreign_run':check['execution_id']='other'
    if change=='future_write':source.step_number=3;check['step']=3
    if change=='wrong_profile':read.response_data['nickname']='Old'
    if change=='failed_source':source.status='failed'
    links=link_readback_evidence([source,read],[check],7)
    assert bool(links) is (change is None)

@pytest.mark.parametrize('command,path',[
    ('PATCH /v2/members/41',{'id':42}),
    ('PATCH /v2/members/{id}',{'id':41,'member_id':42}),
    ('POST /v2/members/41/activate',{'id':42}),
])
def test_conflicting_route_identity_is_not_supported(command,path):
    params={'path':path}
    if command.startswith('PATCH'):params['body']={'nickname':'New'}
    assert describe_effect(command,params) is None
