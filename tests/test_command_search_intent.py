import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest
from src.services.planning_engine import PlanningEngine, llm_client


@pytest.mark.asyncio
async def test_search_focus_keeps_original_goal_skill_history_and_actor(monkeypatch):
    original = '创建员工，加入现有部门并分配角色，核验实际权限；先生成方案供确认。'
    reference = {'name': 'membership-management', 'version': '1.0.0', 'hash': 'a' * 64}
    skill = {'reference': reference, 'text': 'Keep all business outcomes and authority boundaries'}
    retriever = SimpleNamespace(retrieve=AsyncMock(return_value={'prompt_candidates': [
        {'command': 'POST /v2/members', 'summary': 'Create', 'parameters': []}]}))
    engine = PlanningEngine(None, command_retriever=retriever,
                            skill_client=SimpleNamespace(load_membership_skill=AsyncMock(return_value=skill)))
    engine._get_existing_orgs = AsyncMock(return_value=[])
    engine._decompose_business_intents = AsyncMock(return_value=[{'id': 'membership', 'module': 'member', 'description': original, 'depends_on': []}])
    engine._review_intent_inventory = AsyncMock()
    calls = []
    async def model(**kwargs):
        calls.append((kwargs, llm_client._actor.get()))
        if len(calls) == 1:
            return json.dumps({'queries': ['创建成员', '分配角色', '查询成员角色']})
        return '{"confidence":0.8,"question":"姓名是什么？","plan":[]}'
    monkeypatch.setattr(llm_client, 'generate_response', model)
    request = TaskRequest(goal=original, conversationHistory=[{'role': 'user', 'content': '使用现有角色6'}],
                          context={'planningMode': 'cmdengine', 'preferredSources': ['command'],
                                   'includeSystemState': False, 'candidateLimit': 20})
    response = await engine.plan_task(request, 1, '2', 'session')
    retrieval = retriever.retrieve.await_args.kwargs
    assert retrieval['goal'] == original and retrieval['search_queries'] == ['创建成员', '分配角色', '查询成员角色'] and retrieval['tenant_id'] == 1 and retrieval['user_id'] == '2'
    assert retrieval['auth_token'] == 'session' and retrieval['source_types'] == ['command']
    assert retrieval['candidate_limit'] == 20
    assert any(original in m['content'] for m in calls[0][0]['messages']) and request.goal == original
    assert engine._decompose_business_intents.await_args.args[0].conversation_history[0].content == '使用现有角色6'
    assert all(any(skill['text'] in m['content'] for m in call['messages']) for call, actor in calls)
    assert [actor for call, actor in calls] == [(1, '2', 'session')] * 2
    assert response.skill_use.model_dump() == reference
    assert llm_client._actor.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('query', [[], [' '], None, 7, ['x' * 4001], ['q'] * 9])
async def test_invalid_focus_stops_before_retrieval_without_silent_fallback(monkeypatch, query):
    retriever = SimpleNamespace(retrieve=AsyncMock())
    engine = PlanningEngine(None, command_retriever=retriever)
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value=json.dumps({'queries': query})))
    with pytest.raises(HTTPException) as error:
        await engine.plan_task(TaskRequest(goal='create and verify'), 1, '2', 'session')
    assert error.value.status_code == 502
    retriever.retrieve.assert_not_awaited()


def test_candidate_limit_rejects_out_of_range_values():
    from pydantic import ValidationError
    for limit in [0, 101]:
        with pytest.raises(ValidationError):
            TaskRequest(goal='create', context={'candidateLimit': limit})
