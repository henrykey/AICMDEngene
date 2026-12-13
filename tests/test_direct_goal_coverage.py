"""A relevant tool with valid parameters is not proof of full user intent coverage."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.direct_mcp_executor import DirectMCPExecutor


def environment(extraction):
    retriever = SimpleNamespace(retrieve=AsyncMock(return_value={'prompt_candidates': [
        {'command': 'MCP.membership.list_members', 'riskLevel': 'normal', 'description': 'List members'}]}))
    registry = SimpleNamespace(get_tool_info=lambda *args: {'tags': ['list'], 'input_schema': {
        'properties': {'query': {'type': 'string'}}, 'required': []}},
        execute_command=AsyncMock(return_value=SimpleNamespace(is_error=False, content='名单查询完成', data={'members': []})))
    executor = DirectMCPExecutor(retriever, registry)
    executor._extract_params = AsyncMock(return_value=extraction)
    return executor, registry


@pytest.mark.parametrize('coverage', [False, None, 'true', 1, {}, []])
@pytest.mark.parametrize('goal', ['创建 Alice，加入研发部并授予工程师角色', 'List members, then create Alice and assign the Engineer role'])
async def test_partial_or_uncertain_tool_coverage_falls_back_to_persistent_planning(coverage, goal):
    executor, registry = environment({'confidence': 1, 'covers_goal': coverage, 'params': {}, 'question': None})
    assert await executor.try_execute(goal, 7, 'caller', '19') is None
    registry.execute_command.assert_not_awaited()


async def test_missing_coverage_is_not_treated_as_permission_for_direct_execution():
    executor, registry = environment({'confidence': 1, 'params': {}})
    assert await executor.try_execute('建立成员', 7, 'caller', '19') is None
    registry.execute_command.assert_not_awaited()


async def test_full_read_only_goal_prepares_safe_plan_without_dispatch():
    executor, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}})
    result = await executor.try_execute('列出成员', 7, 'caller', '19')
    assert result.type == 'read_plan'
    assert result.plan[0].command == 'MCP.membership.list_members'
    assert result.goal_review.covered
    assert 'auth_token' not in result.plan[0].params
    registry.execute_command.assert_not_awaited()


async def test_extraction_prompt_distinguishes_complete_goal_from_parameter_completeness(monkeypatch):
    executor, _ = environment({})
    del executor._extract_params
    llm = AsyncMock(return_value='{"confidence":1,"covers_goal":false,"params":{},"question":null}')
    monkeypatch.setattr('src.services.direct_mcp_executor.llm_client.generate_response', llm)
    result = await executor._extract_params('创建 Alice 并查名单', 'membership', 'list_members', {})
    prompt = llm.await_args.kwargs['messages'][0]['content']
    assert 'entire user goal' in prompt
    assert 'covers_goal' in prompt and result['covers_goal'] is False
    assert 'parameter' in prompt.lower()


@pytest.mark.parametrize('extraction', [[], None, 'invalid', {'covers_goal': True, 'confidence': '1'},
    {'covers_goal': True, 'confidence': True}, {'covers_goal': True, 'confidence': float('nan')},
    {'covers_goal': True, 'confidence': float('inf')}, {'covers_goal': True, 'confidence': 2},
    {'covers_goal': True, 'confidence': .5}])
async def test_malformed_or_unreliable_coverage_never_dispatches_a_tool(extraction):
    executor, registry = environment(extraction)
    assert await executor.try_execute('查询成员', 7, 'caller', '19') is None
    registry.execute_command.assert_not_awaited()


async def test_business_question_survives_optional_schema_parameters():
    executor, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}, 'question': '请选择深圳还是上海的 Alice？'})
    result = await executor.try_execute('查询 Alice', 7, 'caller', '19')
    assert result.type == 'clarification_needed'
    assert result.question == '请选择深圳还是上海的 Alice？'
    registry.execute_command.assert_not_awaited()


async def test_missing_schema_parameters_fall_back_without_exposing_internal_field_names():
    executor, registry = environment({'confidence': 1, 'covers_goal': True, 'params': {}})
    registry.get_tool_info = lambda *args: {'tags': ['read'], 'input_schema': {
        'properties': {'internal_resource_id': {'type': 'string'}}, 'required': ['internal_resource_id']}}
    assert await executor.try_execute('查询成员', 7, 'caller', '19') is None
    registry.execute_command.assert_not_awaited()


@pytest.mark.parametrize('params', [None, [], 'invalid'])
async def test_malformed_parameters_cannot_be_reinterpreted_as_an_empty_query(params):
    executor, registry = environment({'confidence': 1, 'covers_goal': True, 'params': params})
    assert await executor.try_execute('查询成员', 7, 'caller', '19') is None
    registry.execute_command.assert_not_awaited()
