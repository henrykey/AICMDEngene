"""UUID task Mongo/private rejected drafts;no model or Membership business calls."""
import asyncio
import os
from unittest.mock import AsyncMock
import httpx
import pytest
from fastapi import FastAPI,HTTPException
from src.core.execution_auth import require_execution_actor
from src.models.models import TaskRequest,TaskPlanResponse
from src.routers import tasks as routes
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated,ACTOR
from tests.test_failed_draft_persistence import DRAFT,FAILED,reject

pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='Explicit UUID remote task Mongo opt-in required')


def test_rejected_draft_is_durable_but_hidden_from_http_and_cannot_execute():
    async def scenario(db):
        service=TaskLifecycle(db);result=await service.plan(TaskRequest(goal='Create department'),ACTOR,reject)
        saved=await TaskLifecycle(db).get(result.task_id,ACTOR)
        assert saved['unapproved_draft']=={'revision':1,'steps':DRAFT}
        app=FastAPI();app.include_router(routes.router,prefix='/v1/tasks')
        app.dependency_overrides[routes.get_task_lifecycle]=lambda:TaskLifecycle(db)
        app.dependency_overrides[require_execution_actor]=lambda:ACTOR
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            response=await client.get('/v1/tasks/'+result.task_id)
            assert response.status_code==200 and 'private-candidate-marker' not in response.text
            assert 'unapproved_draft' not in response.json() and not response.json()['planResponse'].get('plan')
            response=await client.post('/v1/tasks/search',json={'query':'private-candidate-marker'})
            assert response.status_code==200 and not response.json()['items']
            app.dependency_overrides[require_execution_actor]=lambda:dict(ACTOR,tenant_id=8)
            assert (await client.get('/v1/tasks/'+result.task_id)).status_code==404
        with pytest.raises(HTTPException) as denied:
            await service.execute(result.task_id,1,ACTOR,AsyncMock())
        assert denied.value.status_code==409 and await db.executions.count_documents({})==0
        continued=await TaskLifecycle(db).plan(TaskRequest(goal='Use confirmed facts',taskId=result.task_id,taskRevision=1),ACTOR,
            AsyncMock(return_value=TaskPlanResponse(type='clarification_needed',confidence=1,question='Required business detail')))
        saved=await service.get(continued.task_id,ACTOR)
        assert saved['revision']==2 and saved.get('unapproved_draft') is None
    asyncio.run(isolated(scenario))


def test_cancellation_does_not_accept_late_draft_into_new_version():
    async def scenario(db):
        service=TaskLifecycle(db);entered=asyncio.Event();release=asyncio.Event()
        async def plan(request):
            request._unapproved_draft=DRAFT;entered.set();await release.wait();return FAILED
        running=asyncio.create_task(service.plan(TaskRequest(goal='Create department'),ACTOR,plan))
        await entered.wait();saved=await db.assistant_tasks.find_one({'tenant_id':ACTOR['tenant_id'],'member_id':ACTOR['member_id']})
        await service.cancel(saved['_id'],saved['revision'],ACTOR);release.set()
        with pytest.raises(HTTPException) as denied:await running
        assert denied.value.status_code==409
        saved=await service.get(saved['_id'],ACTOR)
        assert saved['revision']==2 and saved['status']=='cancelled' and saved.get('unapproved_draft') is None
        assert await db.executions.count_documents({})==0
    asyncio.run(isolated(scenario))
