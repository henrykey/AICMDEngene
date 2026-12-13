"""Rebind a malformed checklist through the existing reviewer, without replaying business work."""
import asyncio,base64,json,os,time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx,pytest
from src.models.models import TaskRequest,TaskPlanResponse,GoalCoverageReview
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from tests.test_execution_recovery_mongo import isolated,wait_for_task
pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='UUID task storage opt-in')

@pytest.mark.parametrize('covered,has_post_evidence',[(True,True),(False,True),(True,False)])
def test_missing_poststate_links_request_independent_review_but_never_force_completion(monkeypatch,covered,has_post_evidence):
    async def scenario(db):
        exp=base64.urlsafe_b64encode(json.dumps({'exp':int(time.time())+3600}).encode()).decode().rstrip('=')
        actor={'tenant_id':7,'member_id':'19','token':'fixture.'+exp+'.unsigned'}
        profile={'id':41,'username':'ai_org_20261213_m2','status':'inactive'}
        rows=[{'member_id':41,'tenant_id':7,'org_id':i,'active':True,'relation_type':kind} for i,kind in [(11,'primary'),(14,'secondary')]];writes=[]
        async def transport(request):
            assert request.headers['X-Tenant-ID']=='7';path=request.url.path
            if request.method=='POST':
                assert path=='/v2/members/41/orgs';writes.append(path);rows.append({'member_id':41,'tenant_id':7,'org_id':13,'active':True,'relation_type':'secondary'});return httpx.Response(204)
            assert request.method=='GET'
            if path=='/v2/members':data={'data':[profile],'meta':{'total':1}}
            elif path=='/v2/members/41':data=profile
            else:
                assert path=='/v2/members/41/orgs';data={'data':rows}
            return httpx.Response(200,json=data)
        def client(**kwargs):
            c=HTTPClient.__new__(HTTPClient);c.base_url=c.membership_url='http://membership.test';c.client=httpx.AsyncClient(transport=httpx.MockTransport(transport));return c
        monkeypatch.setattr('src.services.execution_engine.HTTPClient',client)
        data=json.loads(Path('tests/fixtures/member_org_preservation_http_plan.json').read_text())
        for step in data['plan']:step['params']['headers']['X-Tenant-ID']=7
        plan=TaskPlanResponse(type='plan_ready',confidence=1,**data);service=TaskLifecycle(db);engine=ExecutionEngine(db)
        task=await service.plan(TaskRequest(goal='新增指定副归属，保留成员资料、状态、角色和其他归属'),actor,AsyncMock(return_value=plan))
        started=await service.execute(task.task_id,task.task_revision,actor,engine)
        saved=await wait_for_task(service,task.task_id,'awaiting_verification');original=await engine.repository.get_steps(started.execution_id)
        review=deepcopy(data['goalReview'])
        if covered:
            for item in review['requirements']:
                if item['verification_kind']=='state' and 4 not in item['steps']:item['steps'].append(4)
        else:review.update(covered=False,missing_requirements=['缺少必要保留证据'])
        if not has_post_evidence:
            verification=deepcopy(saved['verification']);verification['checks']=[x for x in verification['checks'] if x['step']!=5]
            await db.assistant_tasks.update_one({'_id':task.task_id},{'$set':{'verification':verification}})
        planner=SimpleNamespace(review_completed_task=AsyncMock(return_value=GoalCoverageReview.model_validate(review)))
        await service.reverify(task.task_id,saved['revision'],actor,planner,engine)
        current=await wait_for_task(service,task.task_id,'completed' if covered and has_post_evidence else 'awaiting_verification')
        if has_post_evidence:planner.review_completed_task.assert_awaited_once()
        else:planner.review_completed_task.assert_not_awaited()
        assert current['goal']==saved['goal'] and writes==['/v2/members/41/orgs']
        after=await engine.repository.get_steps(started.execution_id)
        assert [s.model_dump() for s in after]==[s.model_dump() for s in original]
        execution=await engine.repository.get_execution(started.execution_id);assert execution.attempts==1 and execution.original_plan==data['plan']
    asyncio.run(isolated(scenario))
