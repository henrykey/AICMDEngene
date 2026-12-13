"""Actual AI deletion plan; scoped business state is synthetic and task storage is UUID isolated."""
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

@pytest.mark.parametrize('mode',['success','lost_response','remaining_org','remaining_role','forbidden_read'])
def test_actual_delete_plan_requires_global_absence_and_no_association_replay(monkeypatch,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        profile={'id':21,'username':'ai_member_20261213_a','email':'fixture@example.invalid','status':'active'}
        role={'role':{'id':2,'name':'USER','active':True}}
        org={'tenant_id':7,'member_id':21,'org_id':1000006,'active':True,'relation_type':'primary'}
        deleted=False;writes=[]
        async def transport(request):
            nonlocal deleted
            assert request.headers['X-Tenant-ID']=='7';path=request.url.path
            if request.method=='DELETE':
                assert path=='/v2/members/21';writes.append(path);deleted=True
                if mode=='lost_response':raise httpx.ReadTimeout('Synthetic lost deletion response',request=request)
                return httpx.Response(204)
            assert request.method=='GET'
            if path=='/v2/members/21':
                return httpx.Response(403 if mode=='forbidden_read' else 404) if deleted else httpx.Response(200,json=dict(profile))
            if path=='/v2/members':return httpx.Response(200,json={'data':[] if deleted else [profile],'meta':{'total':0 if deleted else 1}})
            if path=='/v2/members/21/orgs':return httpx.Response(200,json={'data':[] if deleted and mode!='remaining_org' else [org]})
            if path=='/v2/members/21/roles':return httpx.Response(200,json=[role])
            assert path=='/v2/roles/2/members';rows=[profile] if mode=='remaining_role' else []
            return httpx.Response(200,json={'data':rows,'meta':{'total':len(rows)}})
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
            c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        data=json.loads(Path('tests/fixtures/member_delete_http_plan.json').read_text())
        for step in data['plan']:step['params']['headers']['X-Tenant-ID']=7
        plan=TaskPlanResponse(type='plan_ready',confidence=1,**data);service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='删除模拟成员21，保留组织角色定义并核验不存在'),actor,AsyncMock(return_value=plan))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='completed' if mode in ('success','lost_response') else 'awaiting_verification'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        assert saved['status']==target,saved.get('verification')
        assert writes==['/v2/members/21']
        if target=='completed':
            assert any(check.get('kind')=='member_delete' and check.get('evidence_steps')==[2] for check in saved['verification']['checks'])
            replay=await service.execute(task.task_id,task.task_revision,actor,engine)
            assert replay.execution_id==started.execution_id and len(writes)==1
    asyncio.run(isolated(scenario))
