import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from src.services.membership_llm_client import MembershipChatError
from src.services.planning_engine import PlanningEngine, llm_client


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['LLM_OUTPUT_NOT_JSON', 'LLM_SCHEMA_VALIDATION_FAILED'])
async def test_retries_output_rejection_once_with_complete_context(monkeypatch, code):
    engine = PlanningEngine(None)
    messages = [{'role': 'system', 'content': 'contracts and fixed Skill'},
                {'role': 'user', 'content': 'Keep all 30 required actions and dependencies'}]
    original = deepcopy(messages)
    model = AsyncMock(side_effect=[MembershipChatError(422, code), '{"question":"choose department"}'])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await engine._generate_plan_response(messages, response_format={'type': 'json_object'})
    assert json.loads(result)['question']
    assert model.await_count == 2
    retry = model.await_args_list[1].kwargs
    assert retry['messages'][:-1] == original
    assert 'Maximum 20 steps' not in retry['messages'][-1]['content']
    assert retry['max_tokens'] == 4000
    assert messages == original


@pytest.mark.asyncio
async def test_repeated_output_rejection_stops_after_second_call(monkeypatch):
    engine = PlanningEngine(None)
    model = AsyncMock(side_effect=MembershipChatError(422, 'LLM_OUTPUT_NOT_JSON'))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(MembershipChatError):
        await engine._generate_plan_response([], response_format={'type': 'json_object'})
    assert model.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('status,code', [(401, None), (403, None), (413, 'STRUCTURED_LLM_INPUT_TOO_LARGE'),
                                      (422, None), (503, 'LLM_OUTPUT_NOT_JSON')])
async def test_other_errors_are_not_retried(monkeypatch, status, code):
    engine = PlanningEngine(None)
    model = AsyncMock(side_effect=MembershipChatError(status, code))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(MembershipChatError):
        await engine._generate_plan_response([], response_format={'type': 'json_object'})
    assert model.await_count == 1


def test_unknown_error_code_is_not_exposed():
    error = MembershipChatError(422, 'PRIVATE-MODEL-RESPONSE')
    assert error.code is None
    assert 'PRIVATE' not in str(error)


@pytest.mark.asyncio
async def test_repair_entry_reuses_recovery_under_same_authenticated_actor(monkeypatch):
    engine = PlanningEngine(None)
    engine._retrieve_commands_for_goal = AsyncMock(return_value=([], {}))
    actors = []
    async def model(**kwargs):
        actors.append(llm_client._actor.get())
        if len(actors) == 1:
            raise MembershipChatError(422, 'LLM_OUTPUT_NOT_JSON')
        return '{"confidence":0.8,"question":"choose department","plan":[]}'
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await engine.repair_plan('create member', 1, [], 'format failed', user_id='2', auth_token='session')
    assert result['question'] == 'choose department'
    assert actors == [(1, '2', 'session'), (1, '2', 'session')]
    assert llm_client._actor.get() is None
