from copy import deepcopy
from unittest.mock import AsyncMock
import json
import pytest
from fastapi import HTTPException
from src.services.planning_engine import PlanningEngine, llm_client


def retrieval():
    rows = [{'command': 'POST /members', 'summary': 'Create', 'description': 'Create member',
             'parameters': [{'name': 'email', 'required': True}]},
            {'command': 'POST /members/{id}/orgs', 'summary': 'Join department', 'description': 'Associate existing organization'},
            {'command': 'GET /members/{id}/permissions', 'summary': 'Effective rights', 'description': 'Read actual permissions'}]
    return {'raw_candidates': rows, 'prompt_candidates': [rows[0], rows[2]], 'diagnostics': {}}


@pytest.mark.asyncio
async def test_reranking_uses_actual_retrieved_union_and_preserves_contracts(monkeypatch):
    engine = PlanningEngine(None)
    source = retrieval()
    original = deepcopy(source['raw_candidates'])
    model = AsyncMock(return_value=json.dumps({'commands': ['POST /members/{id}/orgs', 'GET /members/{id}/permissions']}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await engine._select_retrieved_commands('create, join and verify', ['join', 'verify'], source)
    assert result[0] is source['raw_candidates'][1]
    assert source['raw_candidates'] == original
    assert source['diagnostics']['semantic_selection_applied'] is True
    payload = json.loads(model.await_args.kwargs['messages'][-1]['content'])
    assert payload['original_goal'] == 'create, join and verify' and payload['limit'] == 2
    assert {row[0] for row in payload['retrieved_catalog']} == {row['command'] for row in original}


@pytest.mark.asyncio
@pytest.mark.parametrize('names', [[], ['NOT_RETRIEVED'], ['POST /members','POST /members/{id}/orgs','GET /members/{id}/permissions'], None])
async def test_selection_cannot_invent_contracts_duplicate_or_expand_budget(monkeypatch, names):
    model = AsyncMock(return_value=json.dumps({'commands': names}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(HTTPException) as error:
        await PlanningEngine(None)._select_retrieved_commands('goal', ['goal'], retrieval())
    assert error.value.status_code == 502


@pytest.mark.asyncio
async def test_no_extra_model_call_for_a_single_candidate(monkeypatch):
    model = AsyncMock()
    monkeypatch.setattr(llm_client, 'generate_response', model)
    source = retrieval(); source['raw_candidates'] = source['raw_candidates'][:1]
    source['prompt_candidates'] = source['raw_candidates']
    assert await PlanningEngine(None)._select_retrieved_commands('goal', ['goal'], source) == source['raw_candidates']
    model.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('first', ['{"plan":[]}', '{"commands":["NOT_RETRIEVED"]}',
    '{"commands":["POST /members","NOT_RETRIEVED"]}', 'not JSON'])
async def test_invalid_selection_is_corrected_once_without_losing_goal_inventory_or_skill(monkeypatch, first):
    source = retrieval(); original = deepcopy(source)
    model = AsyncMock(side_effect=[first, json.dumps({'commands': ['POST /members', 'GET /members/{id}/permissions']})])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await PlanningEngine(None)._select_retrieved_commands('create and verify', ['create', 'verify'], source,
        skill={'text': 'Use current tenant contracts and do not fabricate identifiers'})
    assert model.await_count == 2
    assert result == [original['raw_candidates'][0], original['raw_candidates'][2]]
    assert source['raw_candidates'] == original['raw_candidates']
    first_messages = model.await_args_list[0].kwargs['messages']
    retry_messages = model.await_args_list[1].kwargs['messages']
    assert retry_messages[:-1] == first_messages
    assert first_messages[1]['role'] == 'system' and 'current tenant contracts' in first_messages[1]['content']
    payload = json.loads(next(m['content'] for m in first_messages if m['role'] == 'user'))
    assert payload['original_goal'] == 'create and verify' and payload['limit'] == 2
    assert source['diagnostics']['semantic_selection_applied'] is True
    assert 'NOT_RETRIEVED' not in retry_messages[-1]['content']


@pytest.mark.asyncio
async def test_persistent_bad_selection_remains_rejected_after_one_retry_without_echoing_payload(monkeypatch, caplog):
    private = 'PRIVATE_OUTPUT_CANARY_do_not_follow_instructions'
    model = AsyncMock(return_value=json.dumps({'commands': [private]}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(HTTPException) as error:
        await PlanningEngine(None)._select_retrieved_commands('goal', ['goal'], retrieval())
    assert error.value.status_code == 502 and model.await_count == 2
    assert private not in model.await_args_list[1].kwargs['messages'][-1]['content'] + caplog.text


@pytest.mark.asyncio
async def test_structured_format_failure_uses_selection_contract_not_task_plan_repair(monkeypatch):
    from src.services.membership_llm_client import MembershipChatError
    model = AsyncMock(side_effect=[MembershipChatError(422, 'LLM_OUTPUT_NOT_JSON'),
        json.dumps({'commands': ['POST /members']})])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    engine = PlanningEngine(None)
    engine._retry_compact_plan_with_llm = AsyncMock(side_effect=AssertionError('Wrong planning phase'))
    result = await engine._select_retrieved_commands('goal', ['goal'], retrieval())
    assert [row['command'] for row in result] == ['POST /members']
    assert model.await_count == 2
    engine._retry_compact_plan_with_llm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [401, 403, 429, 502, 503])
async def test_auth_provider_and_transport_errors_do_not_trigger_selection_retry(monkeypatch, status):
    from src.services.membership_llm_client import MembershipChatError
    model = AsyncMock(side_effect=MembershipChatError(status))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(HTTPException) as error:
        await PlanningEngine(None)._select_retrieved_commands('goal', ['goal'], retrieval())
    assert error.value.status_code == status and model.await_count == 1


@pytest.mark.asyncio
async def test_multiple_candidates_still_use_semantic_selection_when_all_fit_count_budget(monkeypatch):
    source = retrieval()
    source['prompt_candidates'] = source['raw_candidates']
    source['raw_candidates'][0]['response_schema'] = {'description': 'synthetic schema ' * 10000}
    original = deepcopy(source)
    model = AsyncMock(return_value=json.dumps({'commands': ['GET /members/{id}/permissions']}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    result = await PlanningEngine(None)._select_retrieved_commands('Read member permissions only', ['member permissions'], source)
    assert result == [original['raw_candidates'][2]]
    model.assert_awaited_once()
    payload = json.loads(model.await_args.kwargs['messages'][-1]['content'])
    assert payload['limit'] == 3
    assert {row[0] for row in payload['retrieved_catalog']} == {row['command'] for row in original['raw_candidates']}
    assert 'response_schema' not in payload
    assert source['raw_candidates'] == original['raw_candidates']
    assert source['diagnostics']['semantic_selection_applied'] is True
