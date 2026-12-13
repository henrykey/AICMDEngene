"""Role state evidence must refer to the same fresh authenticated execution."""
from copy import deepcopy
from types import SimpleNamespace
import hashlib,json
import pytest
from src.services.membership_outcomes import link_readback_evidence

ROW={'id':51,'org_id':7,'name':'AI_ROLE_TEST','description':'test','active':True,'is_position':False}
def fixture():
    source=SimpleNamespace(step_number=1,command='POST /v2/roles',request_data={'body':{k:v for k,v in ROW.items() if k!='id'}},response_data={'id':51},status='success',execution_id='run-A')
    read=SimpleNamespace(step_number=2,command='GET /v2/roles/{id}',request_data={'path':{'id':51}},response_data=deepcopy(ROW),status='success',execution_id='run-A')
    check={'step':1,'kind':'role','status':'verified','role_id':51,'role_state_hash':hashlib.sha256(json.dumps(ROW,sort_keys=True).encode()).hexdigest(),'tenant_id':7,'execution_id':'run-A'}
    return source,read,check

@pytest.mark.parametrize('directory',[False,True])
def test_role_detail_and_complete_directory_link_to_verified_create(directory):
    source,read,check=fixture()
    if directory:read.command='GET /v2/roles';read.request_data={};read.response_data={'data':[deepcopy(ROW)],'meta':{'total':1}}
    links=link_readback_evidence([source,read],[check],7);assert len(links)==1 and links[0]['evidence_steps']==[1]

@pytest.mark.parametrize('change',['tenant','execution','source_failed','future_source','wrong_role','wrong_name','prequery','header_scope'])
def test_role_readback_cannot_use_unrelated_or_old_evidence(change):
    source,read,check=fixture()
    if change=='tenant':check['tenant_id']=8
    if change=='execution':check['execution_id']='other'
    if change=='source_failed':source.status='failed'
    if change=='future_source':source.step_number=3;check['step']=3
    if change=='wrong_role':read.request_data['path']['id']=52
    if change=='wrong_name':read.response_data['name']='different'
    if change=='prequery':read.step_number=0
    if change=='header_scope':read.request_data['headers']={'X-Tenant-ID':8}
    assert not link_readback_evidence([source,read],[check],7)

@pytest.mark.parametrize('change',['incomplete','filtered','duplicate'])
def test_role_directory_must_be_complete_and_unfiltered(change):
    source,read,check=fixture();read.command='GET /v2/roles';read.request_data={};read.response_data={'data':[deepcopy(ROW)],'meta':{'total':1}}
    if change=='incomplete':read.response_data['meta']['total']=2
    if change=='filtered':read.request_data={'query':{'active':True}}
    if change=='duplicate':read.response_data['data'].append(deepcopy(ROW));read.response_data['meta']['total']=2
    assert not link_readback_evidence([source,read],[check],7)
