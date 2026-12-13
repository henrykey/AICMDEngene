from types import SimpleNamespace
from unittest.mock import AsyncMock
from copy import deepcopy
import pytest
from src.models.execution import StepExecution
from src.services.execution_engine import ExecutionEngine


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None,'foreign_affiliation','missing_role','wrong_read_identity'])
async def test_readonly_reverification_uses_fresh_scoped_effects_and_never_replays_writes(monkeypatch,failure):
    member={'id':41,'username':'alice','email':'alice@example.invalid','isVirtual':False}
    affiliation={'tenant_id':7,'member_id':41,'org_id':12,'active':True,'relation_type':'secondary'}
    roles=[{'role':{'id':5,'org_id':12}}]
    definitions=[
      ('POST /v2/members',{'body':{'username':'alice','email':'alice@example.invalid'}},member),
      ('POST /v2/members/{id}/orgs',{'path':{'id':41},'body':{'org_id':12}},{}),
      ('POST /v2/members/{id}/roles',{'path':{'id':41},'body':{'role_id':5}},{}),
      ('GET /v2/members/{id}/permissions',{'path':{'id':41}},{'member_id':42 if failure=='wrong_read_identity' else 41}),
      ('GET /v2/members/{id}/orgs',{'path':{'id':41}}, {'data':[affiliation]}),
      ('GET /v2/members/{id}/roles',{'path':{'id':41}},roles),
      ('POST /v2/authz/check',{'body':{'on_behalf_of':41,'resource':'member','action':'read'}},{'allowed':True})]
    steps=[StepExecution(_id=str(i),execution_id='execution',step_number=i,command=c,description='test',
        status='success',request_data=deepcopy(p),response_data=deepcopy(r)) for i,(c,p,r) in enumerate(definitions,1)]
    before=[s.model_dump() for s in steps]
    review={'covered':True,'requirements':[{'requirement':str(n),'steps':[n],
        'verification_kind':'query' if n==7 else 'state'} for n in range(1,8)]}
    client=SimpleNamespace(execute=AsyncMock(),close=AsyncMock())
    async def read(command,params,tenant_id,auth_token):
        assert command.startswith('GET ') and tenant_id==7 and auth_token=='caller'
        if command=='GET /v2/members':return {'data':[member],'meta':{'total':1}}
        if command.endswith('/orgs'):return {'data':[dict(affiliation,tenant_id=8) if failure=='foreign_affiliation' else affiliation]}
        if command.endswith('/roles'):return [] if failure=='missing_role' else roles
        raise AssertionError(command)
    client.execute.side_effect=read
    monkeypatch.setattr('src.services.execution_engine.HTTPClient',lambda **kwargs:client)
    engine=ExecutionEngine.__new__(ExecutionEngine)
    engine.mcp_registry=None
    engine.repository=SimpleNamespace(assert_run_owner=AsyncMock())
    engine.db={'assistant_tasks':SimpleNamespace(find_one=AsyncMock(return_value={'response':{'goalReview':review},'goal_verification_active':True}))}
    result=await engine._verify_effects(steps,7,'caller','run','19')
    assert result['status']==('verified' if failure is None else 'pending')
    assert result['goal']['status']==('verified' if failure is None else 'pending')
    if failure is None:
        assert {c['step']:c['evidence_steps'] for c in result['checks'] if c.get('evidence_steps')}=={4:[1],5:[2],6:[3]}
    assert [s.model_dump() for s in steps]==before
    assert all(call.kwargs['command'].startswith('GET ') for call in client.execute.await_args_list)
    client.close.assert_awaited_once()
