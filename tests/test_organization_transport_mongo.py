"""Organization lifecycle transport uses synthetic business state and UUID task storage."""
import asyncio,base64,json,os,time
from unittest.mock import AsyncMock
import httpx,pytest
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from tests.test_execution_recovery_mongo import isolated
from tests.test_organization_lifecycle_outcomes import fixture
pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='UUID task storage opt-in')

@pytest.mark.parametrize('operation',['deactivate','delete'])
@pytest.mark.parametrize('mode',['success','lost_response','member_changed'])
def test_org_write_preserves_members_and_recovers_without_replay(monkeypatch,operation,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        state,verifier=fixture();writes=[]
        async def transport(request):
            assert request.headers['X-Tenant-ID']=='7';path=request.url.path
            if request.method!='GET':
                assert path==('/v2/orgs/71/deactivate' if operation=='deactivate' else '/v2/orgs/70')
                writes.append(path)
                if operation=='deactivate':next(o for o in state['orgs'] if o['id']==71)['active']=False
                else:
                    state['orgs']=[o for o in state['orgs'] if o['id'] not in {70,71}]
                    for mid in state['affiliations']:
                        state['affiliations'][mid]=[dict(a,org_id=900) if a['org_id']==71 else a for a in state['affiliations'][mid]]
                if mode=='member_changed':state['members'][41]['status']='inactive'
                if mode=='lost_response':raise httpx.ReadTimeout('Synthetic committed response lost',request=request)
                return httpx.Response(204)
            parts=path.strip('/').split('/');params={};command='GET '+path
            if len(parts)>=3:
                params={'path':{'id':int(parts[2])}};parts[2]='{id}';command='GET /'+'/'.join(parts)
            data=await verifier.client.execute(command,params,tenant_id=7,auth_token='fixture')
            return httpx.Response(200,json=data)
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
            c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        command='POST /v2/orgs/{id}/deactivate' if operation=='deactivate' else 'DELETE /v2/orgs/{id}'
        read='GET /v2/orgs/{id}' if operation=='deactivate' else 'GET /v2/orgs'
        plan=TaskPlanResponse(type='plan_ready',confidence=1,plan=[
            {'step':1,'command':command,'description':'Change synthetic organization','params':{'path':{'id':71 if operation=='deactivate' else 70}}},
            {'step':2,'command':read,'description':'Read organization outcome','params':{'path':{'id':71}} if operation=='deactivate' else {}}],
            goalReview={'covered':True,'requirements':[{'requirement':'执行组织生命周期变更并保留成员','steps':[1],'verification_kind':'state'},
                {'requirement':'核验组织状态','steps':[2],'verification_kind':'state'}]})
        service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='隔离组织生命周期测试'),actor,AsyncMock(return_value=plan))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='awaiting_verification' if mode=='member_changed' else 'completed'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        assert saved['status']==target,saved.get('verification');assert len(writes)==1
        if target=='completed':
            replay=await TaskLifecycle(db).execute(task.task_id,task.task_revision,actor,ExecutionEngine(db))
            assert replay.execution_id==started.execution_id and len(writes)==1
    asyncio.run(isolated(scenario))
