import json
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import PlanStep, TaskRequest
from src.services.planning_engine import PlanningEngine, llm_client

STEP = PlanStep(step=1, command='GET /v2/members/{id}', description='Read member', params={'path': {'id': 41}})
VALID = {'covered': True, 'requirements': [{'requirement': 'Read member', 'steps': [1]}]}
INVALID = dict(VALID, missing_requirements=['PRIVATE-MODEL-OMISSION'])


@pytest.mark.asyncio
async def test_review_retries_contradiction_once_with_original_evidence_without_forcing_success(monkeypatch, caplog):
    negative = dict(VALID, covered=False, missing_requirements=['Need authoritative permission check'])
    model = AsyncMock(side_effect=[json.dumps(INVALID), json.dumps(negative)])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    request = TaskRequest(goal='Read member', conversationHistory=[{'role': 'user', 'content': 'Use the existing member'}])
    result = await PlanningEngine(None)._review_goal_coverage(request, [STEP])
    assert result.covered is False and result.missing_requirements == negative['missing_requirements']
    assert model.await_count == 2
    first, retry = [call.kwargs['messages'] for call in model.await_args_list]
    assert retry[:-1] == first
    assert 'PRIVATE-MODEL-OMISSION' not in str(retry) and 'PRIVATE-MODEL-OMISSION' not in caplog.text


@pytest.mark.asyncio
async def test_review_valid_recovery_keeps_all_plan_positions(monkeypatch):
    model = AsyncMock(side_effect=[json.dumps(INVALID), json.dumps(VALID)])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Read member'), [STEP])
    assert result.covered and result.requirements[0].steps == [1]
    assert model.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', [INVALID, dict(VALID, requirements=[{'requirement': 'Read member', 'steps': [2]}]),
    dict(VALID, requirements=[]), {'covered': 'true'}, 'not-json'])
async def test_repeated_invalid_review_stops_after_two_calls(monkeypatch, invalid):
    text = invalid if isinstance(invalid, str) else json.dumps(invalid)
    model = AsyncMock(return_value=text)
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(ValueError):
        await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Read member'), [STEP])
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_valid_incomplete_review_is_not_retried(monkeypatch):
    negative = dict(VALID, covered=False, missing_requirements=['Read authorization'])
    model = AsyncMock(return_value=json.dumps(negative))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Read member'), [STEP])
    assert not result.covered
    model.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [401, 403, 413, 503])
async def test_review_does_not_retry_auth_budget_or_transport_errors(monkeypatch, status):
    model = AsyncMock(side_effect=HTTPException(status, 'denied'))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(HTTPException):
        await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Read member'), [STEP])
    model.assert_awaited_once()


@pytest.mark.asyncio
async def test_negative_review_must_account_for_existing_write_steps(monkeypatch):
    steps = [PlanStep(step=i, command='POST /v2/roles', description='Create position',
        params={'body': {'name': name, 'org_id': 71, 'is_position': True}})
        for i, name in enumerate(['Consultant', 'Tester', 'Engineer'], 1)]
    incomplete = {'covered': False, 'requirements': [{'requirement': 'Create positions', 'steps': [1]}],
        'missing_requirements': ['Create Tester and Engineer'], 'unrequested_steps': []}
    corrected = {'covered': True, 'requirements': [{'requirement': 'Create positions', 'steps': [1, 2, 3]}]}
    model = AsyncMock(side_effect=[json.dumps(incomplete), json.dumps(corrected)])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Create three positions'), steps)
    assert result.covered and model.await_count == 2
    assert model.await_args_list[1].kwargs['messages'][:-1] == model.await_args_list[0].kwargs['messages']


@pytest.mark.asyncio
async def test_negative_review_can_account_for_unrequested_steps_without_approving(monkeypatch):
    second = STEP.model_copy(update={'step': 2})
    negative = {'covered': False, 'requirements': [{'requirement': 'Read member', 'steps': [1]}],
        'missing_requirements': [], 'unrequested_steps': [2]}
    model = AsyncMock(return_value=json.dumps(negative))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='Read member once'), [STEP, second])
    assert not result.covered and result.unrequested_steps == [2]
    model.assert_awaited_once()
