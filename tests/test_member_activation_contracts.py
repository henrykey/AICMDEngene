"""Observed User activation plan: exact grant alias, full filters and preservation evidence."""
from unittest.mock import AsyncMock
import pytest
from src.services.execution_engine import ExecutionEngine
from src.services.membership_outcomes import describe_effect,MembershipOutcomeVerifier

def test_existing_role_grant_entry_reuses_canonical_member_role_effect():
    assert describe_effect('POST /v2/roles/grant',{'body':{'member_id':41,'role_id':2}})==describe_effect(
        'POST /v2/members/{id}/roles',{'path':{'id':41},'body':{'role_id':2}})
    assert describe_effect('POST /v2/roles/grant',{'body':{'member_id':41,'role_id':2}}) is not None

@pytest.mark.parametrize('rows,expected',[
    ([{'id':2,'name':'USER','active':True}],2),
    ([{'id':2,'name':'USER','active':False}],None),
    ([{'id':2,'name':'USER','active':False},{'id':3,'name':'USER','active':True}],3),
    ([{'id':2,'name':'USER','active':True},{'id':3,'name':'USER','active':True}],None),
])
def test_filter_checks_boolean_conjunction_and_rejects_ambiguity(rows,expected):
    engine=object.__new__(ExecutionEngine)
    value=engine._apply_jsonpath_filter(rows,"@.name == 'USER' && @.active == true")
    assert (value or {}).get('id')==expected

def test_filter_does_not_ignore_unsupported_trailing_expression():
    engine=object.__new__(ExecutionEngine)
    assert engine._apply_jsonpath_filter([{'id':2,'name':'USER'}],"@.name == 'USER' || true") is None
    assert engine._apply_jsonpath_filter([{'id':2,'name':'R&&D'}],"@.name == 'R&&D'")['id']==2

@pytest.mark.asyncio
@pytest.mark.parametrize('change',[None,'profile','org'])
async def test_activation_preserves_profile_and_all_affiliations(change):
    profile={'id':41,'username':'fixture','email':'fixture@example.invalid','status':'inactive'}
    row={'tenant_id':7,'member_id':41,'org_id':1000006,'relation_type':'primary','active':True}
    client=AsyncMock();client.execute.side_effect=[profile,{'data':[row]}]
    verifier=MembershipOutcomeVerifier(client,7,'fixture')
    effect={'kind':'member_status','member_id':41,'expected':{'status':'active'}}
    before=await verifier.before(effect)
    assert 'activation_profile_hash' in before and 'activation_orgs_hash' in before
    current=dict(profile,status='active');org=dict(row)
    if change=='profile':current['email']='changed@example.invalid'
    if change=='org':org['org_id']=12
    client.execute.side_effect=[current,{'data':[org]},{'data':[org]}, {'data':[current],'meta':{'total':1}}]
    result=await verifier.observe(dict(effect,**before))
    assert (result['status']=='verified') is (change is None)
    if change is None:assert result['preserved_orgs_hash']==before['activation_orgs_hash']
