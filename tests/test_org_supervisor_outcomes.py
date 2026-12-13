"""Existing supervisor API outcome contract;no live HTTP,models or business writes."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.membership_outcomes import describe_effect,MembershipOutcomeVerifier,link_readback_evidence

PARAMS={'path':{'id':12},'body':{'supervisor_role_id':5}}
VIEW={'org_id':12,'supervisor_role_id':5,'options':[{'role_id':5,'name':'Department manager','is_position':True}]}


def test_supervisor_assignment_is_observable_through_existing_contract():
    effect=describe_effect('PUT /v2/orgs/{id}/supervisor-role',PARAMS)
    assert effect=={'kind':'org_supervisor','org_id':12,'target_id':5,'expected':{'supervisor_role_id':5}}
    client=AsyncMock();client.execute.return_value=VIEW
    verifier=MembershipOutcomeVerifier(client,7,'fixture-token')
    assert asyncio.run(verifier.before(effect))=={'before':'not_required'}
    assert asyncio.run(verifier.observe(effect))['status']=='verified'
    client.execute.assert_awaited_once_with(command='GET /v2/orgs/{id}/supervisor-role',params={'path':{'id':12}},tenant_id=7,auth_token='fixture-token')


@pytest.mark.parametrize('params',[
 {'path':{'id':True},'body':{'supervisor_role_id':5}},
 {'path':{'id':12},'body':{'supervisor_role_id':True}},
 {'path':{'id':12},'body':{'supervisor_role_id':0}},
 {'path':{'id':12},'body':{'supervisor_role_id':5,'unexpected':True}},
])
def test_unsupported_supervisor_inputs_cannot_be_claimed_verified(params):
    assert describe_effect('PUT /v2/orgs/{id}/supervisor-role',params) is None


@pytest.mark.parametrize('view',[
 dict(VIEW,org_id=13),dict(VIEW,supervisor_role_id=6),dict(VIEW,options=[]),
 dict(VIEW,options=[{'role_id':6}]),dict(VIEW,options=None),
])
def test_wrong_org_role_or_missing_eligible_role_is_not_verified(view):
    client=AsyncMock();client.execute.return_value=view
    effect=describe_effect('PUT /v2/orgs/{id}/supervisor-role',PARAMS)
    assert effect is not None
    assert asyncio.run(MembershipOutcomeVerifier(client,7,'fixture-token').observe(effect))['status']!='verified'


def source():
    return SimpleNamespace(step_number=1,command='PUT /v2/orgs/{id}/supervisor-role',request_data=PARAMS,status='success',execution_id='run-A')


def readback():
    return SimpleNamespace(step_number=2,command='GET /v2/orgs/{id}/supervisor-role',request_data={'path':{'id':12}},response_data=VIEW,status='success',execution_id='run-A')


def check():
    return {'step':1,'kind':'org_supervisor','status':'verified','target_id':5,'tenant_id':7,'execution_id':'run-A'}


def test_readback_binds_to_the_same_verified_supervisor_write():
    links=link_readback_evidence([source(),readback()],[check()],7)
    assert len(links)==1 and links[0]['step']==2 and links[0]['evidence_steps']==[1]
    assert links[0]['kind']=='org_supervisor' and links[0]['status']=='verified'


@pytest.mark.parametrize('change',['tenant','execution','role','source_org','source_failed','no_write','reordered'])
def test_unrelated_or_unverified_supervisor_readback_cannot_prove_state(change):
    s,r,c=source(),readback(),check()
    if change=='tenant':c['tenant_id']=8
    elif change=='execution':c['execution_id']='other'
    elif change=='role':r.response_data=dict(VIEW,supervisor_role_id=6)
    elif change=='source_org':s.request_data={'path':{'id':13},'body':{'supervisor_role_id':5}}
    elif change=='source_failed':s.status='failed'
    elif change=='no_write':c['status']='unsupported'
    elif change=='reordered':s.step_number=3;c['step']=3
    assert link_readback_evidence([s,r],[c],7)==[]
