"""Restoring a stopped member proves pre-existing roles through the same lifecycle snapshot."""
from types import SimpleNamespace
import pytest
from src.services.membership_outcomes import member_roles_hash,link_readback_evidence

@pytest.mark.parametrize('change',[None,'member','tenant','run','future','missing_before','changed_role','filtered','unverified'])
def test_role_list_links_only_to_verified_same_member_lifecycle(change):
    roles=[{'role':{'id':2,'name':'USER','active':True}}];sha=member_roles_hash(roles)
    source=SimpleNamespace(step_number=2,command='POST /v2/members/{id}/activate',request_data={'path':{'id':41}},effect={'activation_roles_hash':sha},status='success',execution_id='run')
    read=SimpleNamespace(step_number=4,command='GET /v2/members/{id}/roles',request_data={'path':{'id':41}},response_data=roles,status='success',execution_id='run')
    check={'step':2,'kind':'member_status','status':'verified','tenant_id':7,'member_id':41,'execution_id':'run','preserved_roles_hash':sha}
    if change=='member':read.request_data['path']['id']=42
    if change=='tenant':check['tenant_id']=8
    if change=='run':check['execution_id']='other'
    if change=='future':source.step_number=5;check['step']=5
    if change=='missing_before':source.effect={}
    if change=='changed_role':read.response_data=[{'role':{'id':3,'name':'ADMIN','active':True}}]
    if change=='filtered':read.request_data['query']={'org_id':12}
    if change=='unverified':check['status']='pending'
    links=link_readback_evidence([source,read],[check],7)
    assert bool(links) is (change is None)
