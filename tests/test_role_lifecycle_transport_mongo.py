"""Role changes use persisted baselines and reconcile lost writes without replay."""
import asyncio,base64,json,os,time
from unittest.mock import AsyncMock
import httpx
import pytest
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from src.services.task_lifecycle import TaskLifecycle
from tests.test_role_lifecycle_outcomes import fixture
from tests.test_member_delete_transport_mongo import isolated
pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='UUID task storage opt-in')

@pytest.mark.parametrize('operation',['update','revoke','delete'])
@pytest.mark.parametrize('mode',['success','lost_response','preservation_changed','scope_unverified'])
def test_role_lifecycle_http_and_persistence(monkeypatch,operation,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        state,v=fixture();writes=[]
        if operation=='delete':state['assignments'][41]=[state['assignments'][41][0]]
        if mode=='scope_unverified':state['org_tenant']=8
        async def transport(request):
            assert request.headers['X-Tenant-ID']=='7';path=request.url.path
            if request.method!='GET':
                writes.append(path)
                if operation=='update':state['roles'][1].update(name='AI_ROLE_UPDATED',originalName='AI_ROLE_UPDATED',updatedAt='2026-12-13T00:00:00Z')
                elif operation=='revoke':state['assignments'][41]=[state['assignments'][41][0]]
                else:state['roles'].pop()
                if mode=='preservation_changed':
                    if operation=='delete':state['roles'][0]['name']='wrong unrelated role'
                    else:state['members'][41]['status']='active'
                if mode=='lost_response':raise httpx.ReadTimeout('Synthetic committed response lost',request=request)
                return httpx.Response(204)
            parts=path.strip('/').split('/');params={};command='GET '+path
            if len(parts)>=3:
                params={'path':{'id':int(parts[2])}};parts[2]='{id}';command='GET /'+'/'.join(parts)
            try:data=await v.client.execute(command,params,tenant_id=7,auth_token='fixture')
            except httpx.HTTPStatusError as error:return httpx.Response(error.response.status_code,json={})
            return httpx.Response(200,json=data)
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test';c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        command,params,read,rp={
          'update':('PATCH /v2/roles/{id}',{'path':{'id':51},'body':{'name':'AI_ROLE_UPDATED'}},'GET /v2/roles/{id}',{'path':{'id':51}}),
          'revoke':('DELETE /v2/roles/{id}/members/{memberId}',{'path':{'id':51,'memberId':41}},'GET /v2/members/{id}/roles',{'path':{'id':41}}),
          'delete':('DELETE /v2/roles/{id}',{'path':{'id':51}},'GET /v2/roles',{})}[operation]
        plan=TaskPlanResponse(type='plan_ready',confidence=1,plan=[
          {'step':1,'command':command,'description':'Change synthetic role','params':params},
          {'step':2,'command':read,'description':'Read role outcome','params':rp}],
          goalReview={'covered':True,'requirements':[{'requirement':'执行角色变更','steps':[1],'verification_kind':'state'},
          {'requirement':'核验角色变更结果','steps':[2],'verification_kind':'state'}]})
        service=TaskLifecycle(db);engine=ExecutionEngine(db);task=await service.plan(TaskRequest(goal='隔离角色生命周期验收'),actor,AsyncMock(return_value=plan));started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='failed' if mode=='scope_unverified' else 'awaiting_verification' if mode=='preservation_changed' else 'completed'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        assert saved['status']==target,saved.get('verification');assert len(writes)==(0 if mode=='scope_unverified' else 1)
        if target=='completed':
            replay=await TaskLifecycle(db).execute(task.task_id,task.task_revision,actor,ExecutionEngine(db));assert replay.execution_id==started.execution_id and len(writes)==1
    asyncio.run(isolated(scenario))
