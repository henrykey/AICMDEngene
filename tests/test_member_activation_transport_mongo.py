"""Replay the actual seven-step AI plan against mock business HTTP and UUID task storage."""
import asyncio,base64,json,os,time
from pathlib import Path
from unittest.mock import AsyncMock
import httpx,pytest
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from tests.test_execution_recovery_mongo import isolated
pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='UUID task storage opt-in')

@pytest.mark.parametrize('mode',['success','lost_response','wrong_status','changed_profile','changed_org'])
def test_real_ai_activation_plan_verifies_all_results_without_replay(monkeypatch,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        profile={'id':41,'username':'ai_member_20261213_a','email':'fixture@example.invalid','status':'inactive','isVirtual':False}
        org={'tenant_id':7,'member_id':41,'org_id':1000006,'active':True,'relation_type':'primary'}
        role={'id':2,'name':'USER','active':True,'org_id':7};assigned=[];writes=[]
        async def transport(request):
            assert request.headers['X-Tenant-ID']=='7';path=request.url.path
            if request.method=='POST':
                writes.append(path)
                if path=='/v2/roles/grant':
                    assert json.loads(request.content)=={'member_id':41,'role_id':2};assigned.append({'role':dict(role),'org_id':7});return httpx.Response(204)
                assert path=='/v2/members/41/activate'
                if mode!='wrong_status':profile['status']='active'
                if mode=='changed_profile':profile['email']='unexpected@example.invalid'
                if mode=='changed_org':org['org_id']=12
                if mode=='lost_response':raise httpx.ReadTimeout('Synthetic lost activation response',request=request)
                return httpx.Response(204)
            assert request.method=='GET'
            if path=='/v2/members':return httpx.Response(200,json={'data':[dict(profile)],'meta':{'total':1}})
            if path=='/v2/members/41':return httpx.Response(200,json=dict(profile))
            if path=='/v2/roles':return httpx.Response(200,json={'data':[dict(role)],'meta':{'total':1}})
            if path=='/v2/members/41/roles':return httpx.Response(200,json=assigned)
            assert path=='/v2/members/41/orgs';return httpx.Response(200,json={'data':[dict(org)]})
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
            c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        data=json.loads(Path('tests/fixtures/member_basic_activation_http_plan.json').read_text())
        for step in data['plan']:step['params']['headers']['X-Tenant-ID']=7
        plan=TaskPlanResponse(type='plan_ready',confidence=1,**data)
        service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='激活模拟成员并授予已有USER，保留资料和归属'),actor,AsyncMock(return_value=plan))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='completed' if mode in ('success','lost_response') else 'awaiting_verification'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        assert saved['status']==target,saved.get('verification')
        assert writes==['/v2/roles/grant','/v2/members/41/activate']
        if target=='completed':
            assert saved['verification']['goal']['status']=='verified'
            replay=await service.execute(task.task_id,task.task_revision,actor,engine)
            assert replay.execution_id==started.execution_id and len(writes)==2
    asyncio.run(isolated(scenario))
