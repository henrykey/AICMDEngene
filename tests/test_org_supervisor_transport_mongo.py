"""Supervisor assignment through real HTTPClient and UUID task Mongo;business state in memory."""
import asyncio
import base64
import json
import os
import time
from unittest.mock import AsyncMock
import httpx
import pytest
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from tests.test_execution_recovery_mongo import isolated

pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='Explicit isolated remote task Mongo opt-in required')


@pytest.mark.parametrize('mode',['success','wrong_role','wrong_org','missing_option','committed_timeout'])
def test_supervisor_effect_and_readback_complete_only_on_matching_current_state(monkeypatch,mode):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        writes=[];state={'role':4}
        def view():
            return {'org_id':13 if mode=='wrong_org' else 12,'supervisor_role_id':state['role'],
                    'options':[] if mode=='missing_option' else [{'role_id':5,'name':'Manager','is_position':True}]}
        async def transport(request):
            assert request.url.host=='membership.test' and request.url.path=='/v2/orgs/12/supervisor-role'
            assert request.headers['X-Tenant-ID']=='7' and request.headers['Authorization']=='Bearer '+actor['token']
            if request.method=='PUT':
                assert json.loads(request.content)=={'supervisor_role_id':5}
                writes.append(request.method);state['role']=6 if mode=='wrong_role' else 5
                if mode=='committed_timeout':raise httpx.ReadTimeout('Synthetic lost response',request=request)
            else:assert request.method=='GET'
            return httpx.Response(200,json=view())
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test'
            c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        proposal=TaskPlanResponse(type='plan_ready',confidence=1,plan=[
            {'step':1,'command':'PUT /v2/orgs/{id}/supervisor-role','description':'设置主管岗位','params':{'path':{'id':12},'body':{'supervisor_role_id':5}}},
            {'step':2,'command':'GET /v2/orgs/{id}/supervisor-role','description':'读回核验主管岗位','params':{'path':{'id':12}}}],
            goalReview={'covered':True,'requirements':[{'requirement':'设置部门主管','steps':[1],'verification_kind':'state'},
                {'requirement':'确认该部门当前主管岗位','steps':[2],'verification_kind':'state'}]})
        service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='设置并核验部门主管'),actor,AsyncMock(return_value=proposal))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        target='completed' if mode in {'success','committed_timeout'} else 'awaiting_verification'
        for _ in range(500):
            saved=await service.get(task.task_id,actor)
            if saved['status']==target:break
            await asyncio.sleep(.01)
        else:
            statuses=[(r.get('status'),r.get('reason')) for r in (saved.get('verification',{}).get('goal')or{}).get('requirements',[])]
            raise AssertionError(f'Supervisor task expected {target}, got {saved["status"]};statuses={statuses}')
        assert writes==['PUT']
        statuses=[r['status'] for r in saved['verification']['goal']['requirements']]
        if target=='completed':
            assert statuses==['verified','verified']
            replay=await TaskLifecycle(db).execute(task.task_id,task.task_revision,actor,ExecutionEngine(db))
            assert replay.execution_id==started.execution_id and writes==['PUT']
        else:assert statuses[0]=='pending'
    asyncio.run(isolated(scenario))
