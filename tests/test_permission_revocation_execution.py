from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.models.execution import StepExecution, StepStatus
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['success','lost_response','baseline_missing','unrelated_changed'])
async def test_revocation_persists_exact_baseline_and_never_replays(monkeypatch,mode):
    rows=[{'id':501,'tenant_id':7,'subject_type':'role','subject_id':19,'resource_id':88,'grant_type':'allow','rwx_mask':1},
          {'id':502,'tenant_id':7,'subject_type':'role','subject_id':20,'resource_id':89,'grant_type':'allow','rwx_mask':1}]
    writes=[]
    async def transport(request):
        assert request.headers['Authorization']=='Bearer fixture' and request.headers['X-Tenant-ID']=='7'
        if request.method=='GET':
            if request.url.path=='/v2/permissions':
                data=[] if mode=='baseline_missing' else deepcopy(rows)
                return httpx.Response(200,json={'data':data,'meta':{'total':len(data)}})
            if request.url.path=='/v2/roles/19':return httpx.Response(200,json={'id':19,'org_id':12})
            if request.url.path=='/v2/orgs':return httpx.Response(200,json={'data':[{'id':12,'tenantId':7,'parentId':None}],'meta':{'total':1}})
            raise AssertionError(str(request.url))
        assert request.method=='DELETE' and request.url.path=='/v2/permissions/501'
        writes.append(request.url.path);rows.pop(0)
        if mode=='unrelated_changed':rows[0]['rwx_mask']=7
        if mode=='lost_response':raise httpx.ReadTimeout('Synthetic committed response lost',request=request)
        return httpx.Response(204)
    def client(**kwargs):
        c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
        c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
    monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
    monkeypatch.setattr(HTTPClient,'_is_token_expired',lambda *args:False)
    engine=ExecutionEngine.__new__(ExecutionEngine)
    engine.repository=SimpleNamespace(update_step=AsyncMock(),assert_run_owner=AsyncMock(),admit_step=AsyncMock(),write_audit_log=AsyncMock())
    engine.mcp_registry=None
    step=StepExecution(_id='write',execution_id='execution',step_number=1,command='DELETE /v2/permissions/{id}',description='Revoke synthetic grant')
    plan=[{'params':{'path':{'id':501}}}]
    if mode=='baseline_missing':
        with pytest.raises(ValueError):await engine._execute_step(step,plan,[],7,'fixture','41',run_id='run')
        assert writes==[]
        return
    if mode=='lost_response':
        with pytest.raises(httpx.ReadTimeout):await engine._execute_step(step,plan,[],7,'fixture','41',run_id='run')
    else:
        await engine._execute_step(step,plan,[],7,'fixture','41',run_id='run')
    assert step.effect['permission_before']['version']==1
    step=StepExecution.model_validate(step.model_dump())
    if mode=='lost_response':
        assert step.status==StepStatus.UNKNOWN
        await engine._reconcile_unknowns([step],7,'fixture','run','41')
        assert step.status==StepStatus.SUCCESS and step.reconciliation['status']=='verified'
    engine.db={'assistant_tasks':SimpleNamespace(find_one=AsyncMock(return_value={'response':{'goalReview':{'covered':True,'requirements':[{'requirement':'Revoke exact record','steps':[1],'verification_kind':'state'}]}}}))}
    observed=await engine._verify_effects([step],7,'fixture','run','41')
    assert observed['status']==('pending' if mode=='unrelated_changed' else 'verified')
    assert len(writes)==1
