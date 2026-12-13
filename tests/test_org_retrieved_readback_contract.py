"""Ground a draft's org detail read in the actually retrieved catalog, without expanding it."""
import json
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest, GoalCoverageReview
from src.services.planning_engine import PlanningEngine, llm_client

READ='GET /v2/orgs/{id}'
PLAN=[{'step':1,'description':'Create test department','command':'POST /v2/orgs','params':{'body':{'name':'AI_ORG_UNIT','parentId':1}}},
      {'step':2,'description':'Read created department','command':READ,'params':{'path':{'id':'$.steps[0].response.id'}}}]

@pytest.mark.asyncio
@pytest.mark.parametrize('retrieved,expected',[(True,'plan_ready'),(False,'planning_failed')])
async def test_draft_readback_uses_retrieved_contract_but_never_fabricates_one(monkeypatch,retrieved,expected):
    engine=PlanningEngine(None)
    create={'command':'POST /v2/orgs','description':'create organization'}
    detail={'command':READ,'description':'Authoritative organization detail','response_schema':{'type':'object','properties':{'id':{'type':'integer'},'parentId':{'type':'integer'}}}}
    wrong={'command':'PATCH /v2/orgs/{id}','description':'Modify organization'}
    raw=[create,wrong]+([detail] if retrieved else [])
    engine.command_retriever=AsyncMock();engine.command_retriever.retrieve.return_value={'raw_candidates':raw,'prompt_candidates':raw,'diagnostics':{}}
    engine._command_search_queries=AsyncMock(return_value=['create organization','read organization detail'])
    engine._select_retrieved_commands=AsyncMock(return_value=[create,wrong])
    engine._get_existing_orgs=AsyncMock(return_value=[])
    engine._repair_draft_plan=AsyncMock(return_value={'plan':PLAN})
    async def review(request,steps,completed_count=0,commands=None):
        details=[row for row in commands or [] if row['command']==READ]
        if details:assert details==[detail]
        return GoalCoverageReview(covered=bool(details),requirements=[{'requirement':'Create and read organization','steps':[1,2]}],missing_requirements=[] if details else ['Missing org detail contract'])
    engine._review_goal_coverage=AsyncMock(side_effect=review)
    monkeypatch.setattr(llm_client,'generate_response',AsyncMock(return_value=json.dumps({'plan':PLAN,'confidence':1})))
    result=await engine.plan_task(TaskRequest(goal='Create and read isolated department',context={'includeSystemState':False,'candidateLimit':12}),1,'2','caller')
    assert result.type==expected
    assert engine._select_retrieved_commands.await_count==1

@pytest.mark.asyncio
@pytest.mark.parametrize('retrieved',[True,False])
async def test_completed_review_reuses_retrieved_readback_contracts_after_reranking(monkeypatch,retrieved):
    from src.models.models import PlanStep
    engine=PlanningEngine(None)
    create={'command':'POST /v2/orgs','description':'create organization'}
    detail={'command':READ,'description':'authoritative organization detail'}
    wrong={'command':'PATCH /v2/orgs/{id}','description':'update organization'}
    raw=[create,wrong]+([detail] if retrieved else [])
    engine.command_retriever=AsyncMock();engine.command_retriever.retrieve.return_value={'raw_candidates':raw,'prompt_candidates':raw,'diagnostics':{}}
    engine._command_search_queries=AsyncMock(return_value=['create organization','read organization detail'])
    engine._select_retrieved_commands=AsyncMock(return_value=[create,wrong])
    engine._review_goal_coverage=AsyncMock(return_value=GoalCoverageReview(covered=True,requirements=[{'requirement':'Create and read organization','steps':[1,2]}]))
    request=TaskRequest(goal='Create and read isolated department',context={'planningMode':'cmdengine','preferredSources':['command'],'candidateLimit':12})
    if not retrieved:
        with pytest.raises(ValueError,match='contract is unavailable'):
            await engine.review_completed_task(request,[PlanStep(**step) for step in PLAN],1,'2','caller')
        engine._review_goal_coverage.assert_not_awaited()
    else:
        await engine.review_completed_task(request,[PlanStep(**step) for step in PLAN],1,'2','caller')
        assert detail in engine._review_goal_coverage.await_args.kwargs['commands']
        assert engine._review_goal_coverage.await_args.kwargs['completed_count']==2

@pytest.mark.asyncio
async def test_completed_review_searches_original_commands_explicitly_within_eight_query_budget():
    from src.models.models import PlanStep
    engine=PlanningEngine(None);create={'command':'POST /v2/orgs'};detail={'command':READ}
    engine.command_retriever=AsyncMock();engine.command_retriever.retrieve.return_value={'raw_candidates':[create,detail],'prompt_candidates':[create,detail],'diagnostics':{}}
    engine._command_search_queries=AsyncMock(return_value=['semantic '+str(i) for i in range(8)])
    engine._select_retrieved_commands=AsyncMock(return_value=[create,detail])
    engine._review_goal_coverage=AsyncMock(return_value=GoalCoverageReview(covered=True,requirements=[{'requirement':'Create and read organization','steps':[1,2]}]))
    await engine.review_completed_task(TaskRequest(goal='Create and read isolated department',context={'planningMode':'cmdengine'}),[PlanStep(**step) for step in PLAN],1,'2','caller')
    queries=engine.command_retriever.retrieve.await_args.kwargs['search_queries']
    assert queries[:2]==['POST /v2/orgs',READ] and len(queries)==8
