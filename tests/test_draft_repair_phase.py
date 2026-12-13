from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest, PlanStep, GoalCoverageReview
from src.services.planning_engine import PlanningEngine


@pytest.mark.asyncio
async def test_unexecuted_draft_correction_does_not_use_remaining_execution_repair():
    engine = PlanningEngine(None)
    request = TaskRequest(goal='create and assign')
    step = PlanStep(step=1, command='POST /members', description='create', params={})
    incomplete = GoalCoverageReview(covered=False, requirements=[{'requirement':'create and assign','steps':[1]}],
                                   missing_requirements=['assign role'])
    complete = GoalCoverageReview(covered=True, requirements=[{'requirement':'create and assign','steps':[1]}])
    engine._review_goal_coverage = AsyncMock(side_effect=[incomplete, complete])
    engine._repair_draft_plan = AsyncMock(return_value={'plan':[step.model_dump()], 'review_commands':[]})
    engine.repair_plan = AsyncMock(side_effect=AssertionError('execution recovery used before execution'))
    _, review, _ = await engine._ensure_goal_coverage(request, [step], 1, '2', 'session')
    assert review.covered
    engine._repair_draft_plan.assert_awaited_once()
    engine.repair_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_draft_correction_reuses_contracts_history_skill_and_rechecks_coverage(monkeypatch):
    import json
    from src.services.planning_engine import llm_client
    from tests.test_plan_goal_review import CREATE, ASSIGN, GOAL
    engine = PlanningEngine(None)
    request = TaskRequest(goal=GOAL, conversationHistory=[{'role': 'user', 'content': '角色ID为5'}])
    original = PlanStep(**CREATE)
    replacement = [PlanStep(**CREATE), PlanStep(**ASSIGN)]
    contracts = [{'command': CREATE['command']}, {'command': ASSIGN['command']}]
    skill = {'text': 'Use the assigned existing role.', 'reference': {'name': 'membership-management'}}
    incomplete = GoalCoverageReview(covered=False, requirements=[{'requirement': GOAL, 'steps': [1]}],
                                   missing_requirements=['assign role'])
    complete = GoalCoverageReview(covered=True, requirements=[{'requirement': GOAL, 'steps': [1, 2]}])
    engine._review_goal_coverage = AsyncMock(side_effect=[incomplete, complete])
    engine._get_existing_orgs = AsyncMock(return_value=[])
    engine.repair_plan = AsyncMock(side_effect=AssertionError('execution recovery used before execution'))
    model = AsyncMock(return_value=json.dumps({'plan': [CREATE, ASSIGN], 'confidence': 1}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    steps, review, question = await engine._ensure_goal_coverage(request, [original], 7, '19', 'caller',
        commands=contracts, skill=skill)
    assert steps == replacement and review.covered and question is None
    messages = model.await_args.kwargs['messages']
    assert 'FULL replacement plan' in messages[-2]['content']
    assert json.loads(messages[-1]['content'])['unexecuted_draft'] == [CREATE]
    assert json.loads(messages[-1]['content'])['coverage_feedback']['missing_requirements'] == ['assign role']
    assert any(message['content'] == '角色ID为5' for message in messages)
    assert skill['text'] in messages[1]['content']
    assert all(contract['command'] in messages[0]['content'] for contract in contracts)
    assert engine._review_goal_coverage.await_args.args[1] == replacement
    engine._get_existing_orgs.assert_awaited_once_with(7, 'caller')
    engine.repair_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_execution_coverage_repair_keeps_successful_prefix_and_remaining_only():
    from tests.test_plan_goal_review import CREATE, ASSIGN, GOAL
    engine = PlanningEngine(None)
    completed = {'step_number': 1, 'command': CREATE['command'], 'status': 'success', 'response_data': {'id': 41}}
    recovery = {'prefix': [CREATE], 'completed_steps': [completed]}
    remaining = PlanStep(**ASSIGN)
    incomplete = GoalCoverageReview(covered=False, requirements=[{'requirement': GOAL, 'steps': [1]}],
                                   missing_requirements=['assign role'])
    complete = GoalCoverageReview(covered=True, requirements=[{'requirement': GOAL, 'steps': [1, 2]}])
    engine._review_goal_coverage = AsyncMock(side_effect=[incomplete, complete])
    engine.repair_plan = AsyncMock(return_value={'plan': [ASSIGN]})
    engine._repair_draft_plan = AsyncMock(side_effect=AssertionError('full draft used during execution recovery'))
    steps, review, _ = await engine._ensure_goal_coverage(TaskRequest(goal=GOAL), [remaining], 7, '19', 'caller',
        recovery=recovery)
    assert steps == [remaining] and review.covered
    failed = engine.repair_plan.await_args.kwargs['failed_plan']
    assert failed[0] == completed and failed[1]['status'] == 'not_completed'
    assert all(call.args[1][0] == PlanStep(**CREATE) for call in engine._review_goal_coverage.await_args_list)
    assert all(call.args[2] == 1 for call in engine._review_goal_coverage.await_args_list)
    engine._repair_draft_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_corrected_draft_still_applies_existing_org_safeguard():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value='{"plan":[]}')
    engine._get_existing_orgs = AsyncMock(return_value=[{'id': 5}])
    engine._apply_org_creation_safeguard = lambda data, orgs: '请确认复用现有组织'
    result = await engine._repair_draft_plan(TaskRequest(goal='建立组织'), [],
        GoalCoverageReview(covered=False, requirements=[{'requirement': '建立组织', 'steps': []}], missing_requirements=['建立组织']), 7, 'caller',
        [{'command': 'MCP.membership.create_org'}])
    assert result['plan'] == [] and result['question'] == '请确认复用现有组织'
