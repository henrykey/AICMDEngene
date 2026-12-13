import json
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest
from src.services.planning_engine import PlanningEngine, llm_client

CREATE = {'step': 0, 'command': 'POST /v2/members', 'description': 'Create', 'params': {'body': {'username': 'test', 'email': 'test@example.invalid'}}}
READ = {'step': 4, 'command': 'GET /v2/members/{id}', 'description': 'Read', 'params': {'path': {'id': '$.steps[0].response.id'}}}
REVIEW = {'covered': True, 'requirements': [{'requirement': 'Create and read member', 'steps': [1,2]}]}


@pytest.mark.asyncio
async def test_plan_canonicalizes_display_numbers_without_changing_result_positions(monkeypatch):
    engine = PlanningEngine(None)
    engine.get_available_commands = AsyncMock(return_value=[{'command': CREATE['command']}, {'command': READ['command']}])
    engine._get_existing_orgs = AsyncMock(return_value=[])
    model = AsyncMock(side_effect=[json.dumps({'plan': [CREATE, READ], 'confidence': 1}), json.dumps(REVIEW)])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await engine.plan_task(TaskRequest(goal='Create and read member', context={'includeSystemState':False}), 1, '2', 'caller')
    assert result.type == 'plan_ready'
    assert [step.step for step in result.plan] == [1,2]
    assert result.plan[1].params['path']['id'] == '$.steps[0].response.id'


@pytest.mark.asyncio
async def test_draft_correction_uses_same_canonical_numbering(monkeypatch):
    from src.models.models import GoalCoverageReview
    engine = PlanningEngine(None)
    engine._get_existing_orgs = AsyncMock(return_value=[])
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value=json.dumps({'plan':[CREATE,READ]})))
    result = await engine._repair_draft_plan(TaskRequest(goal='Create and read member'), [],
        GoalCoverageReview(covered=False,requirements=[{'requirement':'Create and read member','steps':[]}],missing_requirements=['Read member']),
        1, 'caller', [{'command':CREATE['command']},{'command':READ['command']}])
    assert [step['step'] for step in result['plan']] == [1,2]
    assert result['plan'][1]['params']['path']['id'] == '$.steps[0].response.id'
