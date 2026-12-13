"""Replay the live nine-step AI plan using synthetic membership HTTP only."""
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

def test_actual_activation_and_transfer_plan_completes_without_business_replay(monkeypatch):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        profile={'id':41,'username':'ai_org_20261213_m1','status':'inactive'}
        rows=[{'member_id':41,'tenant_id':7,'org_id':900,'relation_type':'primary','active':True}];assigned=[];writes=[]
        role={'id':2,'name':'USER','active':True}
        async def transport(request):
            assert request.headers['X-Tenant-ID']=='7';path=request.url.path
            if request.method!='GET':
                writes.append((request.method,path))
                if path=='/v2/roles/grant':assigned.append({'role':role,'org_id':7})
                elif path=='/v2/members/41/activate':profile['status']='active'
                elif path=='/v2/members/41/orgs':rows.append({'member_id':41,'tenant_id':7,'org_id':71,'relation_type':'primary','active':True})
                else:
                    assert request.method=='DELETE' and path=='/v2/members/41/orgs/900';rows[:]=[r for r in rows if r['org_id']!=900]
                return httpx.Response(204)
            if path=='/v2/members':data={'data':[dict(profile)],'meta':{'total':1}}
            elif path=='/v2/members/41':data=dict(profile)
            elif path=='/v2/roles/2':data=role
            elif path=='/v2/members/41/roles':data=assigned
            else:
                assert path=='/v2/members/41/orgs';data={'data':rows}
            return httpx.Response(200,json=data)
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test';c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        data=json.loads(Path('tests/fixtures/member_activation_then_org_http_plan.json').read_text())
        for step in data['plan']:
            params=step['params'];params['headers']['X-Tenant-ID']=7
            if params.get('path',{}).get('org_id')==1000000:params['path']['org_id']=900
            if params.get('body',{}).get('org_id')==13:params['body']['org_id']=71
            if params.get('body',{}).get('org_id')==1:params['body']['org_id']=7
        plan=TaskPlanResponse(type='plan_ready',confidence=1,**data);service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='模拟成员激活后迁移归属'),actor,AsyncMock(return_value=plan))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']=='completed':break
            await asyncio.sleep(.01)
        assert saved['status']=='completed',saved.get('verification');assert len(writes)==4
        replay=await service.execute(task.task_id,task.task_revision,actor,engine)
        assert replay.execution_id==started.execution_id and len(writes)==4
    asyncio.run(isolated(scenario))
