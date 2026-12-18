"""Safe repair policy and model contract; no external calls."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from src.models.execution import ExecutionRecord, StepExecution
from src.services.execution_replanning import repair_snapshot, repaired_plan
from src.services.planning_engine import PlanningEngine


CREATE = {'step': 1, 'command': 'POST /v2/members', 'description': '创建成员',
          'params': {'body': {'username': 'alice', 'email': 'a@example.invalid'}}}
READ = {'step': 2, 'command': 'GET /v2/members/{id}', 'description': '读取',
        'params': {'path': {'id': '$.steps[0].response.id'}}}


def fixture():
    execution = ExecutionRecord(_id='a'*24, tenant_id=7, plan_id='plan', created_by='19',
        task_id='b'*32, task_revision=1, total_steps=2, global_timeout=60,
        status='partial_failed', original_goal='创建并核对成员', original_plan=[CREATE, READ])
    steps = [StepExecution(_id='c'*24, execution_id=execution.id, step_number=1,
        command=CREATE['command'], description='create', status='success', response_data={'id': 41}),
        StepExecution(_id='d'*24, execution_id=execution.id, step_number=2,
        command=READ['command'], description='read', status='failed', failure={'status': 404})]
    return execution, steps


def test_success_prefix_is_frozen_and_new_steps_use_original_indices():
    execution, steps = fixture()
    snapshot = repair_snapshot(execution, steps)
    result = repaired_plan(snapshot, [dict(READ, step=1)])
    assert result == [CREATE, READ]
    assert snapshot['completed_steps'][0]['response_data']['id'] == 41


@pytest.mark.parametrize('change', ['unknown', 'running', 'permission', 'unfinished_write', 'non_prefix', 'missing'])
def test_unsafe_source_is_never_replanned(change):
    execution, steps = fixture()
    if change == 'unknown': steps[1].status = 'unknown'
    if change == 'running': execution.status = 'running'
    if change == 'permission': steps[1].failure = {'status': 403}
    if change == 'unfinished_write':
        steps[1].command = 'POST /v2/members/{id}/roles'
        steps[1].dispatched = True
    if change == 'non_prefix': steps.reverse(); steps[0].step_number, steps[1].step_number = 1, 2
    if change == 'missing': steps.pop()
    with pytest.raises(HTTPException): repair_snapshot(execution, steps)


def test_repeated_successful_write_is_rejected_even_if_model_changes_step_description():
    execution, steps = fixture()
    with pytest.raises(ValueError): repaired_plan(repair_snapshot(execution, steps), [dict(CREATE, description='重试')])


def test_repair_model_question_is_preserved_and_no_permission_inference(monkeypatch):
    engine = PlanningEngine.__new__(PlanningEngine)
    engine.skill_client = None
    engine._retrieve_commands_for_goal = AsyncMock(return_value=([], {}))
    model = AsyncMock(return_value='{"confidence":0.8,"question":"请选择研发部的具体组织", "plan":[]}')
    monkeypatch.setattr('src.services.planning_engine.llm_client.generate_response', model)
    result = asyncio.run(engine.repair_plan('建立成员', 7, [], '目标不唯一', user_id='19', auth_token='caller'))
    assert result['question'] == '请选择研发部的具体组织'
    prompt = model.await_args.kwargs['messages'][0]['content']
    assert 'JSONPath' not in result['question']
    assert 'their effective permissions come from their assigned roles' not in prompt


def test_unrequested_write_cannot_be_added_to_remaining_work():
    execution, steps = fixture()
    snapshot = repair_snapshot(execution, steps)
    with pytest.raises(ValueError, match='范围'):
        repaired_plan(snapshot, [{'command': 'DELETE /v2/members/{id}', 'params': {'path': {'id': 41}}}])


def test_two_members_with_distinct_identity_can_be_created_without_replaying_first():
    from copy import deepcopy
    execution, steps = fixture()
    next_member = deepcopy(CREATE)
    next_member['params']['body'] = {'username': 'bob', 'email': 'b@example.invalid'}
    execution.original_plan[1] = dict(next_member, step=2)
    steps[1].command, steps[1].dispatched = CREATE['command'], False
    snapshot = repair_snapshot(execution, steps)
    assert len(repaired_plan(snapshot, [next_member])) == 2
    next_member['params']['body']['email'] = 'a@example.invalid'
    with pytest.raises(ValueError): repaired_plan(snapshot, [next_member])


def test_shared_repair_adapter_keeps_original_context_and_business_question():
    from src.models.models import TaskRequest
    engine = PlanningEngine.__new__(PlanningEngine)
    engine.skill_client = None
    engine.repair_plan = AsyncMock(return_value={'confidence': 1, 'question': '请选择部门所在地', 'plan': [],
        'plan_description': '请补充部门资料'})
    request = TaskRequest(goal='建立成员', context={'commandSetNames': ['membership'], 'planningMode': 'mcp'},
        conversationHistory=[{'role': 'user', 'content': '深圳研发部'}])
    result = asyncio.run(engine.repair_task(request, {'completed_steps': [], 'remaining': [], 'failures': []}, 7, '19', 'caller'))
    assert result.type == 'clarification_needed' and result.question == '请选择部门所在地'
    assert engine.repair_plan.await_args.kwargs['context'] == request.context
    assert engine.repair_plan.await_args.kwargs['goal'] == '建立成员'
    assert engine.repair_plan.await_args.kwargs['conversation_history'] == [{'role': 'user', 'content': '深圳研发部'}]


def test_repair_prompt_evidence_does_not_include_completed_request_credentials():
    execution, steps = fixture()
    steps[0].request_data = {'body': {'password': 'private-request-password'}, 'auth_token': 'private-request-token'}
    snapshot = repair_snapshot(execution, steps)
    assert 'private-request-password' not in str(snapshot['completed_steps'])
    assert 'private-request-token' not in str(snapshot['completed_steps'])
    assert snapshot['completed_steps'][0]['response_data'] == {'id': 41}


@pytest.mark.parametrize('verdict', [None, {'covered': False, 'requirements': [{'requirement': '目标', 'steps': [1, 2, 3]}]},
    {'covered': True, 'requirements': [{'requirement': '目标', 'steps': [1, 2]}]}])
def test_completed_source_requires_full_goal_coverage_before_adding_work(verdict):
    execution, steps = fixture()
    execution.status = 'completed'
    steps[1].status = 'success'
    with pytest.raises(HTTPException): repair_snapshot(execution, steps)
    snapshot = repair_snapshot(execution, steps, allow_goal_completion=True)
    assert snapshot['goal_completion'] and len(snapshot['prefix']) == 2
    with pytest.raises(ValueError): repaired_plan(snapshot, [dict(READ, step=1)], goal_review=verdict)


def test_verified_goal_cannot_be_reopened_as_completion_work():
    execution, steps = fixture()
    execution.status = 'completed'
    execution.verification = {'goal': {'status': 'verified'}}
    steps[1].status = 'success'
    with pytest.raises(HTTPException): repair_snapshot(execution, steps, allow_goal_completion=True)


def test_completion_repair_adapter_passes_omissions_to_existing_planner_and_reviews_full_goal():
    from src.models.models import GoalCoverageReview, TaskRequest, PlanStep
    engine = PlanningEngine.__new__(PlanningEngine)
    engine.skill_client = None
    engine.repair_plan = AsyncMock(return_value={'confidence': 1, 'plan': [READ]})
    review = GoalCoverageReview(covered=True, requirements=[{'requirement': '完整原目标', 'steps': [1, 2]}])
    engine._ensure_goal_coverage = AsyncMock(return_value=([PlanStep(**READ)], review, None))
    request = TaskRequest(goal='建立成员并查询', conversationHistory=[{'role': 'user', 'content': '继续补齐查询'}])
    recovery = {'prefix': [CREATE], 'completed_steps': [dict(CREATE, status='success')],
                'remaining': [], 'failures': [], 'missing_requirements': ['查询资料'], 'goal_completion': True}
    result = asyncio.run(engine.repair_task(request, recovery, 7, '19', 'caller'))
    assert result.type == 'plan_ready' and result.goal_review == review
    assert '查询资料' in engine.repair_plan.await_args.kwargs['failure_summary']
    assert engine.repair_plan.await_args.kwargs['goal'] == request.goal
    assert engine._ensure_goal_coverage.await_args.kwargs['recovery'] == recovery


@pytest.mark.parametrize('tenant_id', [7, 8])
def test_repair_prompt_supplies_authenticated_tenant_instead_of_asking_user(tenant_id):
    messages = PlanningEngine(None)._build_repair_prompt(
        'List the first five members of this tenant.', [], tenant_id, [], 'Read failed404')
    assert f"Current Authenticated Tenant ID: {tenant_id}" in messages[0]['content']
    assert 'Do not ask the user to supply or change this tenant' in messages[0]['content']


@pytest.mark.parametrize("change", ["", "tenant", "code", "login", "rollback", "unknown"])
def test_g64_only_recover_exact_read(change):
    execution, steps = fixture()
    steps[0].command = "POST /v2/resources"
    steps[1].command = "GET /api/v1/resources/{systemCode}"
    steps[0].response_data = dict(id=31, tenant_id=7, system_code="book.open")
    steps[1].failure = {"status": 403}
    headers = {"X-Tenant-ID": 7}
    execution.original_plan = [
        dict(CREATE, command=steps[0].command, params=dict(headers=headers, body=dict(system_code="book.open"))),
        dict(READ, command=steps[1].command, params=dict(path=dict(systemCode="book.open")))]
    if change == "tenant": steps[0].response_data["tenant_id"] = 8
    if change == "code": steps[0].response_data["system_code"] = "other"
    if change == "login": steps[1].failure["status"] = 401
    if change == "rollback": steps[0].rollback_status = "success"
    if change == "unknown": execution.unknown_steps = 1
    if change:
        with pytest.raises(HTTPException):
            repair_snapshot(execution, steps)
        return
    snapshot = repair_snapshot(execution, steps)
    read = dict(READ, command="GET /v2/resources", params=dict(headers=headers, query=dict(system_code="book.open")))
    assert repaired_plan(snapshot, [read]) == [execution.original_plan[0], read]
    for suffix in ([CREATE], [read, read], [READ], [dict(read, params=dict(query=dict(system_code="other")))]):
        with pytest.raises(ValueError):
            repaired_plan(snapshot, suffix)
