from types import SimpleNamespace
import pytest
from src.services import membership_outcomes as outcomes
from src.services.execution_replanning import read_only_command


def fixture():
    def step(n, command, params, response):
        return SimpleNamespace(step_number=n, command=command, request_data=params, response_data=response,
                               execution_id='execution', status='success')
    steps=[step(1,'POST /v2/members',{}, {'id':41}),
           step(2,'POST /v2/members/{id}/orgs',{'path':{'id':41},'body':{'org_id':12}},{}),
           step(3,'POST /v2/members/{id}/roles',{'path':{'id':41},'body':{'role_id':5}},{}),
           step(4,'GET /v2/members/{id}/permissions',{'path':{'id':41}}, {'member_id':41}),
           step(5,'GET /v2/members/{id}/orgs',{'path':{'id':41},'query':{'active':True}},
                {'data':[{'tenant_id':7,'member_id':41,'org_id':12,'active':True}]}),
           step(6,'GET /v2/members/{id}/roles',{'path':{'id':41}},[{'role':{'id':5,'org_id':12}}]),
           step(7,'POST /v2/authz/check',{'body':{'on_behalf_of':41,'resource':'member','action':'read'}},{'allowed':True})]
    checks=[{'step':n,'kind':kind,'status':'verified','member_id':41,'target_id':target,'tenant_id':7,'execution_id':'execution'}
            for n,kind,target in [(1,'member',None),(2,'orgs',12),(3,'roles',5)]]
    return steps,checks


def test_current_verified_effects_link_only_matching_readbacks():
    steps,checks=fixture()
    links=outcomes.link_readback_evidence(steps,checks,7)
    assert {c['step']:c['evidence_steps'] for c in links}=={4:[1],5:[2],6:[3]}
    proposal={'covered':True,'requirements':[{'requirement':str(n),'verification_kind':'query' if n==7 else 'state','steps':[n]} for n in range(1,8)]}
    result=outcomes.evaluate_goal_requirements(proposal,steps,checks+links,read_only_command)
    assert result['status']=='verified'
    assert [r['status'] for r in result['requirements']]==['verified']*6+['query_completed']


@pytest.mark.parametrize('change', ['wrong_member','foreign_tenant','foreign_execution','unverified_write','wrong_response_identity','wrong_org_target','wrong_role_target','filtered_inactive'])
def test_unrelated_or_unverified_state_cannot_close_readback(change):
    steps,checks=fixture()
    if change=='wrong_member':
        for s in steps[3:6]:s.request_data['path']['id']=42
    elif change=='foreign_tenant':
        for c in checks:c['tenant_id']=8
    elif change=='foreign_execution':
        for s in steps[:3]:s.execution_id='foreign'
    elif change=='unverified_write':
        for c in checks:c['status']='mismatch'
    elif change=='wrong_response_identity':
        steps[3].response_data['member_id']=42
        steps[4].response_data['data'][0]['member_id']=42
        steps[5].response_data=[]
    elif change=='wrong_org_target':
        steps[4].response_data['data'][0]['org_id']=99
    elif change=='wrong_role_target':
        steps[5].response_data[0]['role']['id']=99
    else:steps[4].request_data['query']['active']=False
    links=outcomes.link_readback_evidence(steps,checks,7)
    blocked={4,5,6} if change in ['wrong_member','foreign_tenant','foreign_execution','unverified_write','wrong_response_identity'] else ({6} if change=='wrong_role_target' else {5})
    assert not blocked.intersection(c['step'] for c in links)


def test_read_alone_still_cannot_prove_state_change():
    steps,_=fixture()
    assert outcomes.link_readback_evidence(steps,[],7)==[]
    proposal={'covered':True,'requirements':[{'requirement':'Create member','steps':[4]}]}
    result=outcomes.evaluate_goal_requirements(proposal,[steps[3]],[],read_only_command)
    assert result['status']=='pending' and result['requirements'][0]['reason']=='no_state_evidence'


def test_link_cannot_replace_missing_verified_write_evidence():
    steps,checks=fixture()
    links=[{'step':4,'kind':'member','status':'verified','evidence_steps':[1]}]
    proposal={'covered':True,'requirements':[{'requirement':'Create member','steps':[1]},{'requirement':'Verify existence','steps':[4]}]}
    result=outcomes.evaluate_goal_requirements(proposal,[steps[0],steps[3]],links,read_only_command)
    assert result['status']=='pending' and result['requirements'][1]['status']=='pending'


@pytest.mark.parametrize('command', ['POST /v2/authz/check','POST /v2/permissions/check'])
def test_only_known_authorization_posts_are_read_only(command):
    assert read_only_command(command)


@pytest.mark.parametrize('command', ['POST /v2/permissions/grant','POST /v2/roles/grant','POST /v2/members',
 'POST /v2/authz/check/execute','POST https://foreign.example/v2/authz/check'])
def test_other_posts_remain_writes(command):
    assert not read_only_command(command)
