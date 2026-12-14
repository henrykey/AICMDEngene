from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.execution_engine import ExecutionEngine
from tests.test_permission_grant_evidence import fixture

@pytest.mark.asyncio
@pytest.mark.parametrize('reverification,mode',[(False,'success'),(True,'success'),(True,'failure')])
async def test_only_explicit_reverification_refreshes_stale_readonly_decision_without_mutating_history(monkeypatch,reverification,mode):
    steps,checks=fixture();steps[1].response_data={'allowed': mode=='failure'}
    client=SimpleNamespace(execute=AsyncMock(return_value={'allowed':True}),close=AsyncMock())
    if mode=='failure':client.execute.side_effect=RuntimeError('Synthetic read unavailable')
    monkeypatch.setattr('src.services.execution_engine.HTTPClient',lambda **kwargs:client)
    verifier=SimpleNamespace(observe=AsyncMock(return_value={'status':'verified','response':{'id':501},'authorization':checks[0]['authorization']}))
    monkeypatch.setattr('src.services.execution_engine.MembershipOutcomeVerifier',lambda *args:verifier)
    engine=ExecutionEngine.__new__(ExecutionEngine);engine.mcp_registry=None
    engine.repository=SimpleNamespace(assert_run_owner=AsyncMock())
    review={'covered':True,'requirements':[{'requirement':'Grant','steps':[1],'verification_kind':'state'},{'requirement':'Allowed decision','steps':[2],'verification_kind':'state'}]}
    engine.db={'assistant_tasks':SimpleNamespace(find_one=AsyncMock(return_value={'response':{'goalReview':review},'goal_verification_active':reverification}))}
    result=await engine._verify_effects(steps,7,'caller','run','41')
    assert result['status']==('verified' if reverification and mode=='success' else 'pending')
    assert steps[1].response_data=={'allowed':mode=='failure'}
    assert client.execute.await_count==int(reverification)
    if reverification:
        kwargs=client.execute.await_args.kwargs
        assert kwargs=={'command':'POST /v2/authz/check','params':steps[1].request_data,'auth_token':'caller','tenant_id':7}
        assert result['refreshed_authorization_checks'][0]['status']==('refreshed' if mode=='success' else 'unavailable')
