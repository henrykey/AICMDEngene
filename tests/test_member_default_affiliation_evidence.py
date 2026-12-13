"""A new member's default affiliation is evidence of the same verified creation."""
from types import SimpleNamespace
import pytest
from src.services.membership_outcomes import link_readback_evidence

@pytest.mark.parametrize('change',[None,'active_false','wrong_tenant','wrong_member','wrong_org','secondary','inactive','extra_org','foreign_run','future_write','unverified','failed_write','filtered'])
def test_default_affiliation_readback_is_bound_to_exact_member_creation(change):
    source=SimpleNamespace(step_number=1,command='POST /v2/members',request_data={'body':{'username':'fixture','email':'fixture@example.invalid'}},response_data={'id':41},status='success',execution_id='run')
    row={'tenant_id':7,'member_id':41,'org_id':1000006,'relation_type':'primary','active':True}
    read=SimpleNamespace(step_number=2,command='GET /v2/members/{id}/orgs',request_data={'path':{'id':41}},response_data={'data':[row]},status='success',execution_id='run')
    check={'step':1,'kind':'member','status':'verified','member_id':41,'tenant_id':7,'execution_id':'run'}
    if change=='active_false':read.request_data['query']={'active':False}
    if change=='wrong_tenant':row['tenant_id']=8
    if change=='wrong_member':row['member_id']=42
    if change=='wrong_org':row['org_id']=12
    if change=='secondary':row['relation_type']='secondary'
    if change=='inactive':row['active']=False
    if change=='extra_org':read.response_data['data'].append(dict(row,org_id=12))
    if change=='foreign_run':check['execution_id']='other'
    if change=='future_write':source.step_number=3;check['step']=3
    if change=='unverified':check['status']='pending'
    if change=='failed_write':source.status='failed'
    if change=='filtered':read.request_data['query']={'active':True}
    links=link_readback_evidence([source,read],[check],7)
    assert bool(links) is (change in (None,'active_false'))
    if links:assert links[0]['evidence_steps']==[1]
