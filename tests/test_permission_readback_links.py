from types import SimpleNamespace
import pytest
from src.services.membership_outcomes import link_readback_evidence

def steps(subject='member'):
    body={'subject_type':subject,'subject_id':41,'resource_id':88,'grant_type':'allow','rwx_mask':1}
    write=SimpleNamespace(step_number=1,status='success',execution_id='exec',command='POST /v2/permissions',request_data={'body':body},response_data={'id':501},effect={'before':'absent'})
    read=SimpleNamespace(step_number=2,status='success',execution_id='exec',command='GET /v2/permissions',request_data={'query':{'subject_type':subject,'subject_id':41,'resource_id':88}},response_data={'data':[dict(body,id=501,tenant_id=7)],'meta':{'total':1}})
    check={'step':1,'kind':'permission_grant' if subject=='member' else 'role_permission_grant','status':'verified','tenant_id':7,'execution_id':'exec','target_id':88}
    return write,read,check

@pytest.mark.parametrize('subject',['member','role'])
def test_exact_grant_query_is_linked_to_verified_write(subject):
    w,r,c=steps(subject);links=link_readback_evidence([w,r],[c],7)
    assert any(x['step']==2 and x['status']=='verified' and x['evidence_steps']==[1] for x in links)

@pytest.mark.parametrize('change',['foreign_tenant','wrong_id','incomplete','other_execution','unverified'])
def test_grant_query_cannot_borrow_unrelated_evidence(change):
    w,r,c=steps()
    if change=='foreign_tenant':r.response_data['data'][0]['tenant_id']=8
    elif change=='wrong_id':r.response_data['data'][0]['id']=502
    elif change=='incomplete':r.response_data['meta']['total']=2
    elif change=='other_execution':w.execution_id='other'
    else:c['status']='pending'
    assert not any(x['step']==2 and x['status']=='verified' for x in link_readback_evidence([w,r],[c],7))

def test_exact_empty_revoke_query_uses_admitted_target():
    _,r,_=steps();r.response_data={'data':[],'meta':{'total':0}}
    w=SimpleNamespace(step_number=1,status='success',execution_id='exec',command='DELETE /v2/permissions/{id}',request_data={'path':{'id':501}},response_data={},effect={'permission_before':{'record_id':501,'version':1,'tenant_id':7,'effect':{'kind':'permission_revoke','permission_id':501},'target':{'subject_type':'member','subject_id':41,'resource_id':88}}})
    c={'step':1,'kind':'permission_revoke','status':'verified','tenant_id':7,'execution_id':'exec','permission_target':w.effect['permission_before']['target']}
    assert any(x['step']==2 and x['status']=='verified' for x in link_readback_evidence([w,r],[c],7))
