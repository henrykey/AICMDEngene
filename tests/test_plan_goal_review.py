"""Independent plan coverage review before exposing an executable proposal."""
import json
from copy import deepcopy
from unittest.mock import AsyncMock
import pytest
from src.models.models import GoalCoverageReview, TaskRequest, PlanStep
from src.services.planning_engine import PlanningEngine

GOAL = '创建 Alice 并分配工程师角色'
CREATE = {'step': 1, 'command': 'POST /v2/members', 'description': '创建 Alice',
          'params': {'body': {'username': 'alice', 'email': 'alice@example.invalid'}}}
ASSIGN = {'step': 2, 'command': 'POST /v2/members/{id}/roles', 'description': '分配角色',
          'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}}

def review(covered=True, steps=None, question=None):
    return {'covered': covered, 'requirements': [{'requirement': GOAL, 'steps': [1, 2] if steps is None else steps}],
            'missing_requirements': [] if covered else ['分配工程师角色'], 'unrequested_steps': [], 'question': question}


def engine(monkeypatch, outputs, plan=None):
    value = PlanningEngine(None)
    value.get_available_commands = AsyncMock(return_value=[{'command': CREATE['command'], 'summary': 'Create member', 'description': 'Create member'}])
    value._get_system_state = AsyncMock(return_value='')
    value._get_existing_orgs = AsyncMock(return_value=[])
    llm = AsyncMock(side_effect=[json.dumps({'plan': plan or [CREATE, ASSIGN], 'confidence': 1}), *[json.dumps(x) if isinstance(x, dict) else x for x in outputs]])
    monkeypatch.setattr('src.services.planning_engine.llm_client.generate_response', llm)
    return value, llm


async def test_valid_review_is_attached_to_the_confirmable_plan(monkeypatch):
    value, llm = engine(monkeypatch, [review()])
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'plan_ready' and result.goal_review.covered is True
    assert result.goal_review.requirements[0].steps == [1, 2]
    assert llm.await_count == 2


async def test_missing_known_work_is_replanned_once_without_asking_user_to_repeat_it(monkeypatch):
    value, llm = engine(monkeypatch, [review(False, [1]), review()], plan=[CREATE])
    value._repair_draft_plan = AsyncMock(return_value={'plan': [CREATE, ASSIGN], 'confidence': 1, 'question': None})
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'plan_ready' and len(result.plan) == 2
    assert value._repair_draft_plan.await_args.args[0].goal == GOAL
    value._repair_draft_plan.assert_awaited_once()
    assert llm.await_count == 3


async def test_actual_business_question_clears_the_draft(monkeypatch):
    value, _ = engine(monkeypatch, [review(False, [1], '请选择深圳还是上海的工程师角色？')])
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'clarification_needed' and not result.plan
    assert result.question == '请选择深圳还是上海的工程师角色？'


@pytest.mark.parametrize('bad', [dict(review(), covered='true'), dict(review(), requirements=[]),
    review(True, [999]), review(True, [1]), dict(review(), unrequested_steps=[2]),
    dict(review(), missing_requirements=['尚未分配角色'])])
async def test_invalid_or_contradictory_review_never_exposes_an_executable_plan(monkeypatch, bad):
    value, _ = engine(monkeypatch, [bad])
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'planning_failed' and not result.plan


async def test_repeated_incomplete_review_stops_with_no_executable_draft(monkeypatch):
    value, _ = engine(monkeypatch, [review(False, [1]), review(False, [1])], plan=[CREATE])
    value._repair_draft_plan = AsyncMock(return_value={'plan': [CREATE], 'confidence': 1, 'question': None})
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'planning_failed' and not result.plan
    value._repair_draft_plan.assert_awaited_once()


async def test_repair_review_counts_the_immutable_successful_prefix(monkeypatch):
    value = PlanningEngine(None)
    value.repair_plan = AsyncMock(return_value={'plan': [dict(ASSIGN, step=1)], 'confidence': 1, 'question': None})
    llm = AsyncMock(return_value=json.dumps(review()))
    monkeypatch.setattr('src.services.planning_engine.llm_client.generate_response', llm)
    snapshot = {'prefix': [CREATE], 'completed_steps': [{'step_number': 1, 'command': CREATE['command'], 'status': 'success'}],
                'remaining': [ASSIGN], 'failures': []}
    result = await value.repair_task(TaskRequest(goal=GOAL), snapshot, 7, '19', 'caller')
    assert result.type == 'plan_ready' and len(result.plan) == 1
    assert result.goal_review.requirements[0].steps == [1, 2]
    payload = json.loads(llm.await_args.kwargs['messages'][1]['content'])
    assert payload['completed_steps'] == [1] and len(payload['plan']) == 2


async def test_review_projection_redacts_request_credentials_and_excludes_system_history(monkeypatch):
    value = PlanningEngine(None)
    llm = AsyncMock(return_value=json.dumps(review(True, [1])))
    monkeypatch.setattr('src.services.planning_engine.llm_client.generate_response', llm)
    definition = deepcopy(CREATE)
    definition['params']['auth_token'] = 'private-token'
    definition['params']['body']['password'] = 'private-password'
    request = TaskRequest(goal='创建 Alice', conversationHistory=[{'role': 'system', 'content': 'private-system-history'}, {'role': 'user', 'content': '普通成员'}])
    await value._review_goal_coverage(request, [PlanStep(**definition)])
    prompt = str(llm.await_args.kwargs['messages'])
    assert 'private-token' not in prompt and 'private-password' not in prompt and 'private-system-history' not in prompt


async def test_review_failure_does_not_expose_provider_exception_or_return_a_draft(monkeypatch, caplog):
    value, llm = engine(monkeypatch, [])
    llm.side_effect = [json.dumps({'plan': [CREATE, ASSIGN], 'confidence': 1}), RuntimeError('private-provider-payload')]
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'planning_failed' and not result.plan
    assert 'private-provider-payload' not in caplog.text and 'private-provider-payload' not in (result.assistant_message or '')


async def test_coverage_retry_reuses_safe_completed_evidence_without_request_credentials():
    value = PlanningEngine(None)
    value._review_goal_coverage = AsyncMock(side_effect=[GoalCoverageReview(**review(False, [1])), GoalCoverageReview(**review())])
    value.repair_plan = AsyncMock(return_value={'plan': [ASSIGN], 'confidence': 1, 'question': None})
    definition = deepcopy(CREATE)
    definition['params']['body']['password'] = 'completed-private-password'
    definition['params']['auth_token'] = 'completed-private-token'
    evidence = {'step_number': 1, 'command': CREATE['command'], 'status': 'success', 'response_data': {'id': 41}}
    snapshot = {'prefix': [definition], 'completed_steps': [evidence]}
    await value._ensure_goal_coverage(TaskRequest(goal=GOAL), [PlanStep(**ASSIGN)], 7, '19', 'caller', recovery=snapshot)
    failed_plan = value.repair_plan.await_args.kwargs['failed_plan']
    assert failed_plan[0] == evidence
    assert 'completed-private-password' not in str(failed_plan) and 'completed-private-token' not in str(failed_plan)


async def test_completed_task_review_uses_current_authorized_command_contracts():
    value = PlanningEngine(None)
    contracts = [{'command': CREATE['command'], 'description': 'Current member creation contract'}]
    value._retrieve_commands_for_goal = AsyncMock(return_value=(contracts, {}))
    value._review_goal_coverage = AsyncMock(return_value=GoalCoverageReview(**review(True, [1])))
    request = TaskRequest(goal='创建 Alice')
    result = await value.review_completed_task(request, [PlanStep(**CREATE)], 7, '19', 'caller')
    assert result.covered
    assert value._retrieve_commands_for_goal.await_args.kwargs == {'user_id': '19', 'auth_token': 'caller', 'required_steps': [PlanStep(**CREATE)]}
    assert value._review_goal_coverage.await_args.kwargs == {'completed_count': 1, 'commands': contracts}
    value._retrieve_commands_for_goal.return_value = ([], {})
    value._review_goal_coverage.reset_mock()
    with pytest.raises(ValueError):
        await value.review_completed_task(request, [PlanStep(**CREATE)], 7, '19', 'caller')
    value._review_goal_coverage.assert_not_awaited()


async def test_valid_model_review_is_not_cut_off_by_legacy_eight_second_timer(monkeypatch):
    import asyncio
    value, llm = engine(monkeypatch, [])
    async def respond(**kwargs):
        if llm.await_count == 1:
            return json.dumps({'plan': [CREATE, ASSIGN], 'confidence': 1})
        # Within the model adapter's 120-second budget, beyond the obsolete review cutoff.
        await asyncio.sleep(8.1)
        return json.dumps(review())
    llm.side_effect = respond
    result = await value.plan_task(TaskRequest(goal=GOAL), 7, '19', 'caller')
    assert result.type == 'plan_ready' and result.goal_review.covered


async def test_review_reference_indices_match_executor_including_completed_prefix(monkeypatch):
    from types import SimpleNamespace
    from src.services.execution_engine import ExecutionEngine
    from src.services.planning_engine import llm_client
    steps = [PlanStep(step=i, command='GET /v2/members/{id}', description='读取', params={'path': {'id': i}})
             for i in range(1, 6)]
    steps += [PlanStep(step=6, command='GET /v2/resources', description='按编码定位资源',
                       params={'query': {'system_code': 'member.read'}}),
              PlanStep(step=7, command='POST /v2/permissions', description='授权',
                       params={'body': {'resource_id': '$.steps[5].response.data[0].id'}})]
    output = {'covered': True, 'requirements': [{'requirement': '按编码查询后授权', 'steps': list(range(1, 8))}]}
    model = AsyncMock(return_value=json.dumps(output))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    await PlanningEngine(None)._review_goal_coverage(TaskRequest(goal='按编码查询后授权'), steps, completed_count=5)
    messages = model.await_args.kwargs['messages']
    payload = json.loads(messages[1]['content'])
    assert payload['completed_steps'] == [1, 2, 3, 4, 5]
    assert [step['result_index'] for step in payload['plan']] == list(range(7))
    referenced = payload['plan'][5]
    assert referenced['step'] == 6 and referenced['command'] == 'GET /v2/resources'
    results = [SimpleNamespace(response_data={}, step_number=i, command=steps[i-1].command) for i in range(1, 6)]
    results.append(SimpleNamespace(response_data={'data': [{'id': 731993}]}, step_number=6, command=steps[5].command))
    resolved = ExecutionEngine.__new__(ExecutionEngine)._resolve_params(steps[6].params, results)
    assert resolved['body']['resource_id'] == 731993
    assert '$.steps[5]' in messages[0]['content'] and 'zero-based' in messages[0]['content']


async def test_review_contract_prefix_is_stable_across_draft_corrections(monkeypatch):
    import os
    from src.services.planning_engine import llm_client
    contract = {'command': 'POST /v2/orgs', 'description': 'Stable contract. ' * 200,
                'parameters': [{'name': 'name', 'required': True}],
                'response_schema': {'type': 'object', 'properties': {'id': {'type': 'integer'}}}}
    model = AsyncMock(return_value=json.dumps({'covered': True,
        'requirements': [{'requirement': 'Create organization', 'steps': [1]}]}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    engine = PlanningEngine(None)
    for name in ('Alpha', 'Bravo'):
        await engine._review_goal_coverage(TaskRequest(goal='Create '+name),
            [PlanStep(step=1,command=contract['command'],description='Create organization',params={'body':{'name':name}})],
            commands=[contract])
    payloads = [call.kwargs['messages'][1]['content'] for call in model.await_args_list]
    decoded = [json.loads(value) for value in payloads]
    assert decoded[0]['contracts'] == decoded[1]['contracts']
    assert decoded[0]['contracts'][0]['response_schema'] == contract['response_schema']
    assert [item['plan'][0]['params']['body']['name'] for item in decoded] == ['Alpha', 'Bravo']
    # Stable full contracts remain cacheable when the goal/draft changes.
    assert len(os.path.commonprefix(payloads)) >= len(json.dumps(decoded[0]['contracts'],ensure_ascii=False))
