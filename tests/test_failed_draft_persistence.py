"""Keep rejected drafts private and version-bound;never turn them into executable plans."""
import asyncio
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest,TaskPlanResponse,PlanStep,GoalCoverageReview
from src.services.task_lifecycle import TaskLifecycle
from src.services.planning_engine import PlanningEngine
from tests.test_task_lifecycle import Tasks,ACTOR

DRAFT=[{'step':1,'command':'POST /v2/orgs','description':'private-candidate-marker','params':{'body':{'name':'Synthetic Department'}}}]
FAILED=TaskPlanResponse(type='planning_failed',confidence=0,assistantMessage='Coverage incomplete')


async def reject(request):
    request._unapproved_draft=DRAFT
    return FAILED


@pytest.mark.asyncio
async def test_failed_candidate_is_private_version_bound_and_not_executable():
    tasks=Tasks();service=TaskLifecycle({'assistant_tasks':tasks})
    result=await service.plan(TaskRequest(goal='Create the department'),ACTOR,reject)
    saved=await service.get(result.task_id,ACTOR)
    assert saved.get('unapproved_draft')=={'revision':1,'steps':DRAFT}
    assert saved['status']=='failed' and not result.plan and not result.execution_id
    assert 'unapproved_draft' not in service.view(saved)
    assert 'private-candidate-marker' not in str(service.view(saved))
    engine=AsyncMock()
    with pytest.raises(HTTPException) as denied:await service.execute(result.task_id,1,ACTOR,engine)
    assert denied.value.status_code==409
    with pytest.raises(HTTPException) as denied:await service.get(result.task_id,dict(ACTOR,tenant_id=8))
    assert denied.value.status_code==404 and ACTOR['token'] not in str(saved)


@pytest.mark.asyncio
async def test_timeout_keeps_latest_candidate_without_execution():
    tasks=Tasks();service=TaskLifecycle({'assistant_tasks':tasks},planning_timeout_resolver=AsyncMock(return_value=.01))
    async def blocked(request):
        request._unapproved_draft=DRAFT
        await asyncio.sleep(.1)
        return FAILED
    result=await service.plan(TaskRequest(goal='Create the department'),ACTOR,blocked)
    saved=await service.get(result.task_id,ACTOR)
    assert saved.get('unapproved_draft')=={'revision':1,'steps':DRAFT}
    assert result.type=='planning_failed' and not result.plan and not result.execution_id


@pytest.mark.asyncio
async def test_new_answer_clears_old_rejected_candidate():
    tasks=Tasks();service=TaskLifecycle({'assistant_tasks':tasks})
    initial=await service.plan(TaskRequest(goal='Create the department'),ACTOR,reject)
    result=await service.plan(TaskRequest(goal='Use the confirmed facts',taskId=initial.task_id,taskRevision=1),ACTOR,
        AsyncMock(return_value=TaskPlanResponse(type='clarification_needed',confidence=1,question='Missing required business detail')))
    saved=await service.get(result.task_id,ACTOR)
    assert saved['revision']==2 and saved.get('unapproved_draft') is None
    assert not result.plan and not result.execution_id


@pytest.mark.asyncio
async def test_cancellation_discards_late_rejected_candidate():
    tasks=Tasks();service=TaskLifecycle({'assistant_tasks':tasks});entered=asyncio.Event();release=asyncio.Event()
    async def blocked(request):
        request._unapproved_draft=DRAFT;entered.set();await release.wait();return FAILED
    running=asyncio.create_task(service.plan(TaskRequest(goal='Create the department'),ACTOR,blocked))
    await entered.wait();saved=next(iter(tasks.rows.values()))
    await service.cancel(saved['_id'],saved['revision'],ACTOR);release.set()
    with pytest.raises(HTTPException) as denied:await running
    assert denied.value.status_code==409
    saved=await service.get(saved['_id'],ACTOR)
    assert saved['status']=='cancelled' and saved.get('unapproved_draft') is None


@pytest.mark.asyncio
async def test_planner_retains_latest_validated_unexecuted_candidate_for_review():
    request=TaskRequest(goal='Create the department');engine=PlanningEngine(None)
    review=GoalCoverageReview(covered=False,requirements=[{'requirement':'Create department','steps':[1]}],missing_requirements=['Readback missing'])
    async def check(*args,**kwargs):
        assert getattr(request,'_unapproved_draft',None)==DRAFT
        return review
    engine._review_goal_coverage=AsyncMock(side_effect=check)
    engine._repair_draft_plan=AsyncMock(return_value={'plan':DRAFT})
    steps,result,question=await engine._ensure_goal_coverage(request,[PlanStep(**DRAFT[0])],7,'19','fixture')
    assert not result.covered and not steps and question is None
    assert request._unapproved_draft==DRAFT
    assert '_unapproved_draft' not in request.model_dump() and '_unapproved_draft' not in TaskRequest.model_json_schema()['properties']


def test_client_cannot_inject_internal_draft_through_request_json():
    request=TaskRequest.model_validate({'goal':'Create department','_unapproved_draft':DRAFT})
    assert request._unapproved_draft is None
    assert '_unapproved_draft' not in request.model_dump()
