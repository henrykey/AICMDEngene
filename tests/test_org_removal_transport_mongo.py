"""Real HTTPClient plus isolated task Mongo;business state entirely in memory."""
import asyncio,base64,json,os,time
from unittest.mock import AsyncMock
import httpx
import pytest
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from tests.test_execution_recovery_mongo import isolated

pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='Explicit UUID remote task Mongo required')


@pytest.mark.parametrize('mode',['success','still_present','wrong_tenant','no_primary','committed_timeout'])
def test_deleted_affiliation_is_verified_and_lost_response_is_not_replayed(monkeypatch,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        writes=[];state={'placeholder':True}
        def rows():
            result=[{'tenant_id':8 if mode=='wrong_tenant' else 7,'member_id':41,'org_id':71,'relation_type':'secondary' if mode=='no_primary' else 'primary','active':True}]
            if state['placeholder']:result.append({'tenant_id':7,'member_id':41,'org_id':900,'relation_type':'primary','active':False})
            return result
        async def transport(request):
            assert request.url.host=='membership.test'
            assert request.headers['X-Tenant-ID']=='7' and request.headers['Authorization']=='Bearer '+actor['token']
            if request.method=='DELETE':
                assert request.url.path=='/v2/members/41/orgs/900'
                writes.append('DELETE');state['placeholder']=mode=='still_present'
                if mode=='committed_timeout':raise httpx.ReadTimeout('Synthetic lost response',request=request)
                return httpx.Response(204)
            assert request.method=='GET' and request.url.path=='/v2/members/41/orgs'
            return httpx.Response(200,json={'data':rows()})
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
            c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        proposal=TaskPlanResponse(type='plan_ready',confidence=1,plan=[
            {'step':1,'command':'DELETE /v2/members/{id}/orgs/{org_id}','description':'Remove placeholder affiliation','params':{'path':{'id':41,'org_id':900}}},
            {'step':2,'command':'GET /v2/members/{id}/orgs','description':'Read all remaining affiliations','params':{'path':{'id':41}}}],
            goalReview={'covered':True,'requirements':[{'requirement':'Remove placeholder while retaining active primary','steps':[1],'verification_kind':'state'},
                {'requirement':'Confirm current absence through readback','steps':[2],'verification_kind':'state'}]})
        service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='Remove and verify placeholder'),actor,AsyncMock(return_value=proposal))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='completed' if mode in {'success','committed_timeout'} else 'awaiting_verification'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        else:raise AssertionError('Expected '+target+', got '+saved['status'])
        assert writes==['DELETE']
        if target=='completed':
            assert [r['status'] for r in saved['verification']['goal']['requirements']]==['verified','verified']
            replay=await TaskLifecycle(db).execute(task.task_id,task.task_revision,actor,ExecutionEngine(db))
            assert replay.execution_id==started.execution_id and writes==['DELETE']
        else:assert saved['verification']['goal']['requirements'][0]['status']=='pending'
    asyncio.run(isolated(scenario))
