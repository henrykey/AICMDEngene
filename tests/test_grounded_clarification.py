import json
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest, PlanStep, GoalCoverageReview
from src.services.planning_engine import PlanningEngine, llm_client


def request():
    return TaskRequest(goal='创建并核验成员权限', conversationHistory=[{'role': 'user', 'content': '部门5是权限读取的组织范围'}])


@pytest.mark.asyncio
async def test_repeated_question_requires_exact_user_evidence(monkeypatch):
    model = AsyncMock(return_value=json.dumps({'kind': 'business_information', 'already_answered': True, 'answer_turn': 2,
                                              'evidence': '部门5是权限读取的组织范围'}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    assert await PlanningEngine(None)._clarification_needs_user(request(), '确认权限读取的部门？') is False


@pytest.mark.asyncio
async def test_genuinely_missing_business_fact_keeps_question(monkeypatch):
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value=json.dumps({'kind': 'business_information', 'already_answered': False, 'answer_turn': None, 'evidence': None})))
    assert await PlanningEngine(None)._clarification_needs_user(request(), '员工邮箱是什么？') is True


@pytest.mark.asyncio
@pytest.mark.parametrize('data', [{}, {'kind': 'business_information', 'already_answered': 'true'},
    {'kind': 'unknown', 'already_answered': False},
    {'kind': 'plan_repair', 'already_answered': True, 'answer_turn': 1, 'evidence': '创建'},
    {'kind': 'plan_repair', 'already_answered': False, 'answer_turn': 1},
    {'kind': 'plan_repair', 'already_answered': False, 'evidence': '创建'},
    {'kind': 'business_information', 'already_answered': True, 'answer_turn': 0, 'evidence': '部门5'},
    {'kind': 'business_information', 'already_answered': True, 'answer_turn': True, 'evidence': '创建'},
    {'kind': 'business_information', 'already_answered': True, 'answer_turn': 2, 'evidence': '用户从未提供的答案'}])
async def test_ungrounded_claim_cannot_discard_clarification(monkeypatch, data):
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value=json.dumps(data)))
    with pytest.raises(ValueError, match='Invalid clarification evidence'):
        await PlanningEngine(None)._clarification_needs_user(request(), '确认范围？')


@pytest.mark.asyncio
async def test_already_answered_review_question_repairs_plan_without_weakening_coverage():
    engine = PlanningEngine(None)
    step = PlanStep(step=1, command='GET /v2/members', description='核验', params={})
    incomplete = GoalCoverageReview(covered=False, requirements=[{'requirement':'权限核验','steps':[1]}],
                                   missing_requirements=['补齐权限读取'], question='再次确认部门？')
    complete = GoalCoverageReview(covered=True, requirements=[{'requirement':'权限核验','steps':[1]}])
    engine._review_goal_coverage = AsyncMock(side_effect=[incomplete, complete])
    engine._clarification_needs_user = AsyncMock(return_value=False)
    engine._repair_draft_plan = AsyncMock(return_value={'plan':[step.model_dump()], 'review_commands':[]})
    steps, review, question = await engine._ensure_goal_coverage(request(), [step], 1, '2', 'session')
    assert review.covered and question is None and steps == [step]
    engine._repair_draft_plan.assert_awaited_once()
    assert '补齐权限读取' in engine._repair_draft_plan.await_args.args[2].missing_requirements


@pytest.mark.asyncio
async def test_internal_reference_question_is_a_plan_repair_not_missing_business_data(monkeypatch):
    model = AsyncMock(return_value=json.dumps({'kind': 'plan_repair',
        'already_answered': False, 'answer_turn': None, 'evidence': None}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    question = '步骤7中 resource_id 的引用路径是否应修正为步骤6的查询结果？'
    assert await PlanningEngine(None)._clarification_needs_user(request(), question) is False


@pytest.mark.asyncio
async def test_technical_review_question_repairs_entire_unexecuted_draft(monkeypatch):
    from tests.test_plan_goal_review import CREATE, ASSIGN
    engine = PlanningEngine(None)
    steps = [PlanStep(**CREATE), PlanStep(**ASSIGN)]
    incomplete = GoalCoverageReview(covered=False,
        requirements=[{'requirement': '创建并分配角色', 'steps': [1, 2]}],
        missing_requirements=['第2步成员引用应取第1步创建结果'],
        question='是否将第2步引用改为第1步创建结果？')
    complete = GoalCoverageReview(covered=True,
        requirements=[{'requirement': '创建并分配角色', 'steps': [1, 2]}])
    engine._review_goal_coverage = AsyncMock(side_effect=[incomplete, complete])
    engine._repair_draft_plan = AsyncMock(return_value={'plan': [CREATE, ASSIGN]})
    engine.repair_plan = AsyncMock(side_effect=AssertionError('Wrong execution-repair phase'))
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value=json.dumps({
        'kind': 'plan_repair', 'already_answered': False, 'answer_turn': None, 'evidence': None})))
    result, coverage, question = await engine._ensure_goal_coverage(request(), steps, 1, '2', 'session')
    assert question is None and coverage.covered and result == steps
    engine._repair_draft_plan.assert_awaited_once()
    engine.repair_plan.assert_not_awaited()
    assert engine._repair_draft_plan.await_args.args[0].goal == request().goal
    assert engine._repair_draft_plan.await_args.args[2].missing_requirements == incomplete.missing_requirements
