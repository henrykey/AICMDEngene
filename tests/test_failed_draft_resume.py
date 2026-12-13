"""Reuse only the owning revision's rejected draft,then require a new full coverage review."""
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest,TaskPlanResponse,PlanStep,GoalCoverageReview
from src.services.task_lifecycle import TaskLifecycle
from src.services.planning_engine import PlanningEngine
from tests.test_task_lifecycle import Tasks,ACTOR
from tests.test_failed_draft_persistence import DRAFT

NEGATIVE=GoalCoverageReview(covered=False,requirements=[{'requirement':'Create department and verify','steps':[1]}],missing_requirements=['Readback missing'])
FAILED=TaskPlanResponse(type='planning_failed',confidence=0,goalReview=NEGATIVE)


@pytest.mark.asyncio
@pytest.mark.parametrize('stale',[False,True])
async def test_only_owner_current_failed_revision_is_forwarded_as_private_correction_input(stale):
    tasks=Tasks();service=TaskLifecycle({'assistant_tasks':tasks})
    async def reject(request):request._unapproved_draft=DRAFT;return FAILED
    first=await service.plan(TaskRequest(goal='Create department'),ACTOR,reject)
    if stale:tasks.rows[first.task_id]['unapproved_draft']['revision']=0
    async def continue_plan(request):
        prior=getattr(request,'_prior_draft',None)
        if stale:assert prior is None
        else:assert prior=={'steps':DRAFT,'review':NEGATIVE.model_dump()}
        assert '_prior_draft' not in request.model_dump()
        saved=await service.get(first.task_id,ACTOR)
        assert saved['unapproved_draft'] is None and saved['status']=='planning'
        return TaskPlanResponse(type='clarification_needed',confidence=0,question='Business question')
    result=await TaskLifecycle({'assistant_tasks':tasks}).plan(TaskRequest(goal='Continue with corrections',taskId=first.task_id,taskRevision=1),ACTOR,continue_plan)
    assert result.type=='clarification_needed'
    assert result.task_revision==2 and result.task_goal=='Create department'
    assert not result.plan and not result.execution_id


@pytest.mark.asyncio
async def test_planner_reuses_full_draft_correction_with_fresh_contracts_and_rechecks_coverage():
    engine=PlanningEngine(None);contracts=[{'command':'POST /v2/orgs'}]
    engine.get_available_commands=AsyncMock(return_value=contracts)
    engine._get_existing_orgs=AsyncMock(return_value=[])
    engine._get_system_state=AsyncMock(return_value='')
    engine._generate_plan_response=AsyncMock(side_effect=AssertionError('Fresh generation discarded saved work'))
    engine._repair_draft_plan=AsyncMock(return_value={'plan':DRAFT,'question':None})
    engine._review_goal_coverage=AsyncMock(return_value=GoalCoverageReview(covered=True,requirements=[{'requirement':'Create department','steps':[1]}]))
    request=TaskRequest(goal='Create department',conversationHistory=[{'role':'user','content':'Latest correction'}])
    request._prior_draft={'steps':DRAFT,'review':NEGATIVE.model_dump()}
    result=await engine.plan_task(request,7,'19','session')
    assert result.type=='plan_ready' and result.goal_review.covered
    args=engine._repair_draft_plan.await_args.args
    assert args[0] is request and args[1]==[PlanStep(**DRAFT[0])] and args[2]==NEGATIVE and args[5]==contracts
    engine._review_goal_coverage.assert_awaited_once()
    engine._generate_plan_response.assert_not_awaited()


def test_client_cannot_supply_prior_draft_or_expose_it_in_public_schema():
    request=TaskRequest.model_validate({'goal':'Create department','_prior_draft':{'steps':DRAFT,'review':NEGATIVE.model_dump()}})
    assert getattr(request,'_prior_draft',None) is None
    assert '_prior_draft' not in request.model_dump() and '_prior_draft' not in TaskRequest.model_json_schema()['properties']
