"""Later verified affiliation writes supersede activation's unchanged-org expectation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.execution_engine import ExecutionEngine
from src.services.membership_outcomes import MembershipOutcomeVerifier,activation_profile_hash,affiliation_hash,link_readback_evidence

@pytest.mark.asyncio
@pytest.mark.parametrize('later_state',['success','failed','other_member','other_execution','unverified'])
async def test_only_same_run_successful_verified_org_write_relaxes_activation_org_preservation(monkeypatch,later_state):
    from tests.test_organization_lifecycle_outcomes import fixture
    state,verifier=fixture();engine=object.__new__(ExecutionEngine)
    effect={'kind':'member_status','member_id':41,'expected':{'status':'active'},'activation_profile_hash':activation_profile_hash(state['members'][41]),'activation_orgs_hash':'old-orgs'}
    first=SimpleNamespace(step_number=1,status='success',command='POST /v2/members/{id}/activate',request_data={'path':{'id':41}},response_data={},effect=effect,execution_id='exec')
    later=SimpleNamespace(step_number=2,status='failed' if later_state=='failed' else 'success',command='POST /v2/members/{id}/orgs',request_data={'path':{'id':42 if later_state=='other_member' else 41},'body':{'org_id':71,'relation_type':'primary'}},response_data={},effect={},execution_id='other' if later_state=='other_execution' else 'exec')
    if later_state=='unverified':
        state['affiliations'][41][0]['org_id']=80
    effect.update(await engine._activation_org_changes(first,[first,later],verifier))
    observed=await verifier.observe(effect)
    assert (observed['status']=='verified') is (later_state=='success')
    if later_state=='success':assert 'preserved_orgs_hash' not in observed


def test_filtered_active_affiliation_read_links_to_verified_removal_without_hiding_retained_rows():
    source=SimpleNamespace(step_number=1,status='success',command='DELETE /v2/members/{id}/orgs/{org_id}',request_data={'path':{'id':41,'org_id':900}},response_data=None,execution_id='exec')
    row={'tenant_id':7,'member_id':41,'org_id':71,'relation_type':'primary','active':True}
    read=SimpleNamespace(step_number=2,status='success',command='GET /v2/members/{id}/orgs',request_data={'path':{'id':41},'query':{'active':True}},response_data={'data':[row]},execution_id='exec')
    check={'step':1,'kind':'org_removal','status':'verified','member_id':41,'target_id':900,'tenant_id':7,'execution_id':'exec','remaining_orgs_hash':affiliation_hash([row])}
    assert link_readback_evidence([source,read],[check],7)
    read.response_data['data'].append(dict(row,org_id=900));assert not link_readback_evidence([source,read],[check],7)
    read.response_data['data']=[row];check['status']='mismatch';assert not link_readback_evidence([source,read],[check],7)


def test_active_filter_cannot_hide_other_inactive_affiliations():
    source=SimpleNamespace(step_number=1,status='success',command='DELETE /v2/members/{id}/orgs/{org_id}',request_data={'path':{'id':41,'org_id':900}},response_data=None,execution_id='exec')
    row={'tenant_id':7,'member_id':41,'org_id':71,'relation_type':'primary','active':True}
    hidden=dict(row,org_id=80,active=False)
    read=SimpleNamespace(step_number=2,status='success',command='GET /v2/members/{id}/orgs',request_data={'path':{'id':41},'query':{'active':True}},response_data={'data':[row]},execution_id='exec')
    check={'step':1,'kind':'org_removal','status':'verified','member_id':41,'target_id':900,'tenant_id':7,'execution_id':'exec','remaining_orgs_hash':affiliation_hash([row,hidden])}
    assert not link_readback_evidence([source,read],[check],7)

@pytest.mark.asyncio
@pytest.mark.parametrize('status,identity', [('suspended',41), ('active',42), (None,41), ('active',41)])
async def test_activation_requires_same_active_identity_in_tenant_directory(status, identity):
    from tests.test_organization_lifecycle_outcomes import fixture
    state, verifier = fixture()
    original = verifier.client.execute.side_effect

    async def read(command, params, **context):
        if command == 'GET /v2/members':
            assert context['tenant_id'] == 7 and params['query']['keyword'] == 'test_41'
            return {'data':[dict(state['members'][41], id=identity, status=status)], 'meta':{'total':1}}
        return await original(command, params, **context)

    verifier.client.execute.side_effect = read
    effect = {'kind':'member_status','member_id':41,'expected':{'status':'active'},
              'activation_org_change_steps':[2]}
    result = await verifier.observe(effect)
    assert (result['status']=='verified') is (status=='active' and identity==41)
