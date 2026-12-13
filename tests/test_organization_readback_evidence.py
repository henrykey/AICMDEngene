"""Organization readbacks bind to fresh, same-run verified effects only."""
from copy import deepcopy
from types import SimpleNamespace
import pytest
from src.services.membership_outcomes import link_readback_evidence

ROW={'id':71,'tenantId':7,'name':'AI_ORG_UNIT','parentId':70,'type':'dept','isTemporary':False,'active':True}

def fixture():
    source=SimpleNamespace(step_number=1,command='POST /v2/orgs',request_data={'body':{'name':'AI_ORG_UNIT','parentId':70,'type':'dept'}},response_data={'id':71},status='success',execution_id='run-A')
    read=SimpleNamespace(step_number=2,command='GET /v2/orgs',request_data={'query':{'page':1,'page_size':100}},response_data={'data':[deepcopy(ROW)],'meta':{'total':1}},status='success',execution_id='run-A')
    check={'step':1,'kind':'organization','status':'verified','org_id':71,'tenant_id':7,'execution_id':'run-A'}
    return source,read,check


def test_complete_directory_read_can_prove_created_organization():
    source,read,check=fixture();links=link_readback_evidence([source,read],[check],7)
    assert len(links)==1 and links[0]['step']==2 and links[0]['evidence_steps']==[1]


def test_detail_read_can_prove_created_organization():
    source,read,check=fixture();read.command='GET /v2/orgs/{id}';read.request_data={'path':{'id':71}};read.response_data=deepcopy(ROW)
    assert len(link_readback_evidence([source,read],[check],7))==1


@pytest.mark.parametrize('change',['tenant','execution','failed_source','future_source','unverified','wrong_org','wrong_name','wrong_parent','incomplete_directory','filtered_directory','duplicate_org'])
def test_unrelated_or_incomplete_evidence_cannot_finish_creation(change):
    source,read,check=fixture()
    if change=='tenant':check['tenant_id']=8
    if change=='execution':check['execution_id']='run-B'
    if change=='failed_source':source.status='failed'
    if change=='future_source':source.step_number=3;check['step']=3
    if change=='unverified':check['status']='pending'
    if change=='wrong_org':read.response_data['data'][0]['id']=72
    if change=='wrong_name':read.response_data['data'][0]['name']='wrong'
    if change=='wrong_parent':read.response_data['data'][0]['parentId']=80
    if change=='incomplete_directory':read.response_data['meta']['total']=2
    if change=='filtered_directory':read.request_data['query']['active']=True
    if change=='duplicate_org':read.response_data['data'].append(dict(ROW,id=72));read.response_data['meta']['total']=2
    assert not link_readback_evidence([source,read],[check],7)


def test_descendant_detail_read_links_to_verified_preservation_in_parent_move():
    import hashlib,json
    source,read,check=fixture();source.command='PATCH /v2/orgs/{id}'
    source.request_data={'path':{'id':71},'body':{'parentId':80}}
    source.effect={'kind':'organization_update','org_id':71,'expected':{'parentId':80},'organization_before':{'version':2,'org_id':71,'tenant_id':7,'related_org_ids':[71,72]}}
    child=dict(ROW,id=72,name='AI_ORG_TEAM',parentId=71,type='team')
    read.command='GET /v2/orgs/{id}';read.request_data={'path':{'id':72}};read.response_data=child
    check.update(kind='organization_update',related_org_views={'72':hashlib.sha256(json.dumps(child,sort_keys=True).encode()).hexdigest()})
    links=link_readback_evidence([source,read],[check],7)
    assert len(links)==1 and links[0]['evidence_steps']==[1]
