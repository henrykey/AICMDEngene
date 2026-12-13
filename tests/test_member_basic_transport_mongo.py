"""Real execution transport and isolated remote task storage; synthetic member only."""
import asyncio,base64,json,os,time
from unittest.mock import AsyncMock
import httpx,pytest
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from tests.test_execution_recovery_mongo import isolated
pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='UUID task storage opt-in')

@pytest.mark.parametrize('operation',['update','activate'])
@pytest.mark.parametrize('mode',['success','mismatch','committed_timeout'])
def test_member_basic_write_and_readback_are_durable_and_never_replayed(monkeypatch,operation,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        state={'id':41,'nickname':'Old','status':'inactive'};writes=[]
        async def transport(request):
            assert request.headers['X-Tenant-ID']=='7'
            if request.url.path.endswith('/orgs'):
                return httpx.Response(200,json={'data':[{'tenant_id':7,'member_id':41,'org_id':1007,'relation_type':'primary','active':True}]})
            if request.method!='GET':
                writes.append(request.method)
                if mode!='mismatch':state.update(nickname='New') if operation=='update' else state.update(status='active')
                if mode=='committed_timeout':raise httpx.ReadTimeout('Lost synthetic response',request=request)
            return httpx.Response(200,json=dict(state))
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
            c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        command='PATCH /v2/members/{id}' if operation=='update' else 'POST /v2/members/{id}/activate'
        params={'path':{'id':41}}
        if operation=='update':params['body']={'nickname':'New'}
        plan=TaskPlanResponse(type='plan_ready',confidence=1,plan=[
            {'step':1,'command':command,'description':'Change simulated member','params':params},
            {'step':2,'command':'GET /v2/members/{id}','description':'Verify profile','params':{'path':{'id':41}}}],
            goalReview={'covered':True,'requirements':[{'requirement':'修改或激活成员','steps':[1],'verification_kind':'state'},
                {'requirement':'核验成员资料','steps':[2],'verification_kind':'state'}]})
        service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='模拟成员基本操作'),actor,AsyncMock(return_value=plan))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='awaiting_verification' if mode=='mismatch' else 'completed'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        assert saved['status']==target, saved.get('verification')
        assert len(writes)==1
        if target=='completed':
            assert saved['verification']['goal']['status']=='verified'
            replay=await TaskLifecycle(db).execute(task.task_id,task.task_revision,actor,ExecutionEngine(db))
            assert replay.execution_id==started.execution_id and len(writes)==1
    asyncio.run(isolated(scenario))
