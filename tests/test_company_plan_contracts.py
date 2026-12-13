"""Synthetic regression for latest scope precedence and executable HTTP proposals."""
import json
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest, PlanStep, GoalCoverageReview
from src.services.planning_engine import PlanningEngine, llm_client


@pytest.mark.asyncio
async def test_latest_user_correction_has_priority_over_original_goal(monkeypatch):
    engine=PlanningEngine(None)
    engine.get_available_commands=AsyncMock(return_value=[{'command':'POST /v2/members/{id}/orgs'}])
    engine._get_existing_orgs=AsyncMock(return_value=[])
    engine._get_system_state=AsyncMock(return_value='')
    engine._review_goal_coverage=AsyncMock(return_value=GoalCoverageReview(covered=True,requirements=[{'requirement':'Keep company primary','steps':[1]}]))
    async def generate(messages,**kwargs):
        latest=[m['content'] for m in messages if m['role']=='user'][-1]
        org=1 if 'company as primary' in latest else 71
        return json.dumps({'confidence':1,'plan':[{'step':1,'command':'POST /v2/members/{id}/orgs','description':'Set affiliation','params':{'path':{'id':41},'body':{'org_id':org,'relation_type':'primary'}}}]})
    monkeypatch.setattr(llm_client,'generate_response',generate)
    request=TaskRequest(goal='Move to department as primary',conversationHistory=[{'role':'user','content':'Correction: keep company as primary;department secondary'}])
    result=await engine.plan_task(request,1,'1','session')
    assert result.type=='plan_ready' and result.plan[0].params['body']['org_id']==1
    assert request.goal=='Move to department as primary'


@pytest.mark.asyncio
async def test_literal_http_route_still_supplies_full_matching_contract(monkeypatch):
    capture={}
    async def generate(messages,**kwargs):
        capture.update(json.loads(messages[1]['content']))
        return json.dumps({'covered':True,'requirements':[{'requirement':'Assign primary','steps':[1]}]})
    monkeypatch.setattr(llm_client,'generate_response',generate)
    contract={'command':'POST /v2/members/{id}/orgs','description':'Upsert exact member affiliation;does not demote others','request_body':{'required':True}}
    step=PlanStep(step=1,command='POST /v2/members/41/orgs',description='Set affiliation',params={'body':{'org_id':71}})
    await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Assign primary'),[step],commands=[contract])
    assert len(capture['contracts'])==1
    assert capture['contracts'][0]['description']==contract['description']
    assert capture['contracts'][0]['request_body']==contract['request_body']


@pytest.mark.asyncio
@pytest.mark.parametrize('fixed',[True,False])
async def test_embedded_result_reference_in_command_requires_real_draft_correction(fixed):
    engine=PlanningEngine(None)
    created=PlanStep(step=1,command='POST /v2/members',description='Create member',params={'body':{'username':'alice','email':'alice@example.invalid'}})
    bad=PlanStep(step=2,command='POST /v2/members/$.steps[0].response.id/orgs',description='Assign member',params={'body':{'org_id':71}})
    good=PlanStep(step=2,command='POST /v2/members/{id}/orgs',description='Assign member',params={'path':{'id':'$.steps[0].response.id'},'body':{'org_id':71}})
    positive=GoalCoverageReview(covered=True,requirements=[{'requirement':'Assign member','steps':[1,2]}])
    engine._review_goal_coverage=AsyncMock(return_value=positive)
    engine._repair_draft_plan=AsyncMock(return_value={'plan':[created.model_dump(),(good if fixed else bad).model_dump()]})
    steps,review,question=await engine._ensure_goal_coverage(TaskRequest(goal='Create and assign member'),[created,bad],1,'1','session',commands=[{'command':good.command}])
    engine._repair_draft_plan.assert_awaited_once()
    assert question is None
    if fixed:assert review.covered and steps==[created,good]
    else:assert not review.covered and steps==[] and review.missing_requirements
