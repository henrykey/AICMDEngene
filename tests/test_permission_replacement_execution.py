from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.models.execution import StepExecution
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from src.services.membership_outcomes import MembershipOutcomeVerifier, describe_effect

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['confirmed_replacement','other_target','unrelated_changed'])
async def test_revoke_then_regrant_in_one_confirmed_plan_preserves_unrelated_permissions(monkeypatch,mode):
    old={'id':501,'tenant_id':7,'subject_type':'role','subject_id':19,'resource_id':88,'grant_type':'deny','rwx_mask':1}
    other=dict(old,id=502,subject_id=20,resource_id=89)
    rows=[deepcopy(old),deepcopy(other)]
    async def transport(request):
        assert request.method=='GET','Verification must never replay either write'
        if request.url.path=='/v2/permissions':
            data=deepcopy(rows);q=dict(request.url.params)
            for k in ('subject_type','subject_id','resource_id'):
                if k in q:data=[r for r in data if str(r[k])==q[k]]
            return httpx.Response(200,json={'data':data,'meta':{'total':len(data)}})
        if request.url.path.startswith('/v2/roles/'):
            return httpx.Response(200,json={'id':int(request.url.path.rsplit('/',1)[1]),'org_id':12})
        if request.url.path=='/v2/orgs':return httpx.Response(200,json={'data':[{'id':12,'tenantId':7,'parentId':None}],'meta':{'total':1}})
        raise AssertionError(str(request.url))
    def client(**kwargs):
        c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test';c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
    monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
    monkeypatch.setattr(HTTPClient,'_is_token_expired',lambda *args:False)
    revoke=describe_effect('DELETE /v2/permissions/{id}',{'path':{'id':501}})
    c=client();baseline=await MembershipOutcomeVerifier(c,7,'caller').before(revoke);await c.close()
    body={k:v for k,v in old.items() if k not in ('id','tenant_id')};body['grant_type']='allow'
    if mode=='other_target':body['subject_id']=20
    rows[:]=[deepcopy(other),dict(body,id=503,tenant_id=7)]
    if mode=='unrelated_changed':rows[0]['rwx_mask']=7
    steps=[StepExecution(_id='revoke',execution_id='execution',step_number=1,command='DELETE /v2/permissions/{id}',description='Revoke old grant',status='success',request_data={'path':{'id':501}},response_data={},effect=dict(revoke,**baseline)),
           StepExecution(_id='grant',execution_id='execution',step_number=2,command='POST /v2/permissions',description='Grant replacement',status='success',request_data={'body':body},response_data={'id':503},effect=dict(describe_effect('POST /v2/permissions',{'body':body}),before='absent'))]
    engine=ExecutionEngine.__new__(ExecutionEngine);engine.mcp_registry=None;engine.repository=SimpleNamespace(assert_run_owner=AsyncMock())
    review={'covered':True,'requirements':[{'requirement':'Replace only target grant','steps':[1,2],'verification_kind':'state'}]}
    engine.db={'assistant_tasks':SimpleNamespace(find_one=AsyncMock(return_value={'response':{'goalReview':review}}))}
    result=await engine._verify_effects(steps,7,'caller','run','41')
    assert result['status']==('verified' if mode=='confirmed_replacement' else 'pending')
