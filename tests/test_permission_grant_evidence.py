"""A read-only authorization POST proves state only through a fresh verified grant."""
from copy import deepcopy
from types import SimpleNamespace
import pytest
from src.services.membership_outcomes import link_readback_evidence, evaluate_goal_requirements
from src.services.execution_replanning import read_only_command
from tests.test_permission_grant_outcomes import BODY


def fixture(command='POST /v2/authz/check'):
    grant = SimpleNamespace(step_number=1, command='POST /v2/permissions', status='success',
        request_data={'body':deepcopy(BODY)}, response_data={'id':501}, execution_id='exec')
    body={'resource':'member','action':'read', 'on_behalf_of' if command.endswith('authz/check') else 'member_id':41}
    read = SimpleNamespace(step_number=2, command=command, status='success', request_data={'body':body},
        response_data={'allowed':True}, execution_id='exec')
    check={'step':1,'kind':'permission_grant','status':'verified','member_id':41,'target_id':88,
        'tenant_id':7,'execution_id':'exec','authorization':{'evaluated':True,'member_id':41,
        'resource':'member','action':'read','allowed':True}}
    return [grant,read],[check]


@pytest.mark.parametrize('command',['POST /v2/authz/check','POST /v2/permissions/check'])
def test_authorization_readback_links_to_same_execution_member_resource_action_and_decision(command):
    steps,checks=fixture(command)
    links=link_readback_evidence(steps,checks,7)
    assert len(links)==1 and links[0]['step']==2 and links[0]['evidence_steps']==[1]
    proposal={'covered':True,'requirements':[{'requirement':'授予member.read','steps':[1]},
        {'requirement':'核对已授予的member.read实际权限','steps':[2]}]}
    assert evaluate_goal_requirements(proposal,steps,checks+links,read_only_command)['status']=='verified'


@pytest.mark.parametrize('change',['wrong_member','wrong_resource','wrong_action','opposite_decision', 'nonboolean_decision',
    'not_evaluated','wrong_tenant','wrong_execution','unverified_write','missing_write','future_write',
    'scope_header','scope_query','org_scope','ambiguous_write','failed_read','wrong_source_resource'])
def test_unbound_stale_ambiguous_or_unevaluated_authorization_is_not_state_evidence(change):
    steps,checks=fixture();body=steps[1].request_data['body'];check=checks[0]
    if change=='wrong_member':body['on_behalf_of']=42
    elif change=='wrong_resource':body['resource']='role'
    elif change=='wrong_action':body['action']='update'
    elif change=='opposite_decision':steps[1].response_data['allowed']=False
    elif change=='nonboolean_decision':steps[1].response_data['allowed']=1
    elif change=='not_evaluated':check['authorization']['evaluated']=False
    elif change=='wrong_tenant':check['tenant_id']=8
    elif change=='wrong_execution':check['execution_id']='foreign'
    elif change=='unverified_write':check['status']='missing'
    elif change=='missing_write':checks=[]
    elif change=='future_write':steps[0].step_number=3;check['step']=3
    elif change=='scope_header':steps[1].request_data['headers']={'X-Tenant-ID':8}
    elif change=='scope_query':steps[1].request_data['query']={'tenant_id':8}
    elif change=='org_scope':body['org_id']=12
    elif change=='ambiguous_write':
        other=deepcopy(steps[0]);other.step_number=2;steps[1].step_number=3;steps.insert(1,other)
        checks.append(dict(deepcopy(check),step=2))
    elif change=='failed_read':steps[1].status='failed'
    elif change=='wrong_source_resource':steps[0].request_data['body']['resource_id']=99
    assert link_readback_evidence(steps,checks,7)==[]
