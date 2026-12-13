"""Deletion readbacks must prove full absence within the same tenant/member/execution."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.membership_outcomes import describe_effect,MembershipOutcomeVerifier,link_readback_evidence

CMD='DELETE /v2/members/{id}/orgs/{org_id}'
PARAMS={'path':{'id':41,'org_id':900}}
REMAINING={'tenant_id':7,'member_id':41,'org_id':71,'relation_type':'primary','active':True}
EFFECT={'kind':'org_removal','member_id':41,'target_id':900,'expected':{}}


def test_affiliation_delete_descriptor_covers_template_and_literal_routes():
    assert describe_effect(CMD,PARAMS)==EFFECT
    assert describe_effect('DELETE /v2/members/41/orgs/900',{})==EFFECT


@pytest.mark.parametrize('params',[{'path':{'id':True,'org_id':900}},{'path':{'id':41,'org_id':0}},dict(PARAMS,body={'active':False}),dict(PARAMS,query={'active':True})])
def test_ambiguous_or_extra_delete_inputs_are_not_claimed_supported(params):
    assert describe_effect(CMD,params) is None


@pytest.mark.parametrize('mode',['success','still_active','still_inactive','wrong_tenant','wrong_member','no_primary','expired_primary'])
def test_removal_observes_full_absence_and_remaining_valid_primary(mode):
    remaining=dict(REMAINING)
    if mode=='wrong_tenant':remaining['tenant_id']=8
    if mode=='wrong_member':remaining['member_id']=42
    if mode=='no_primary':remaining['relation_type']='secondary'
    if mode=='expired_primary':remaining['valid_until']='2001-01-01T00:00:00Z'
    rows=[remaining]
    if mode.startswith('still_'):rows.append(dict(REMAINING,org_id=900,active=mode=='still_active'))
    client=AsyncMock();client.execute.return_value={'data':rows}
    async def check():
        try:return await MembershipOutcomeVerifier(client,7,'fixture').observe(EFFECT)
        except ValueError:return {'status':'unavailable'}
    result=asyncio.run(check())
    assert (result['status']=='verified') is (mode=='success')
    first=client.execute.await_args_list[0].kwargs
    assert first['command']=='GET /v2/members/{id}/orgs' and first['params']=={'path':{'id':41}}
    assert first['tenant_id']==7 and first['auth_token']=='fixture'


def fixtures():
    source=SimpleNamespace(step_number=1,command=CMD,request_data=PARAMS,status='success',execution_id='run-A')
    read=SimpleNamespace(step_number=2,command='GET /v2/members/{id}/orgs',request_data={'path':{'id':41}},response_data={'data':[dict(REMAINING)]},status='success',execution_id='run-A')
    check={'step':1,'kind':'org_removal','status':'verified','member_id':41,'target_id':900,'tenant_id':7,'execution_id':'run-A'}
    return source,read,check


def test_unfiltered_readback_links_to_same_verified_removal():
    source,read,check=fixtures();links=link_readback_evidence([source,read],[check],7)
    assert len(links)==1 and links[0]['evidence_steps']==[1] and links[0]['kind']=='orgs'


@pytest.mark.parametrize('change',['tenant','execution','source_failed','reordered','present_inactive','filtered'])
def test_unrelated_stale_or_filtered_readback_cannot_prove_removal(change):
    source,read,check=fixtures()
    if change=='tenant':check['tenant_id']=8
    if change=='execution':check['execution_id']='other'
    if change=='source_failed':source.status='failed'
    if change=='reordered':source.step_number=3;check['step']=3
    if change=='present_inactive':read.response_data['data'].append(dict(REMAINING,org_id=900,active=False))
    if change=='filtered':read.request_data['query']={'active':True}
    assert link_readback_evidence([source,read],[check],7)==[]
