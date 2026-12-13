"""Business requirements need execution evidence beyond proposal coverage."""
from types import SimpleNamespace
import pytest
from src.services import membership_outcomes as outcomes


def step(number=1, command='POST /v2/members', status='success'):
    return SimpleNamespace(step_number=number, command=command, status=status)


def review(kind='state', refs=None):
    return {'covered': True, 'requirements': [{'requirement': '创建或查询成员', 'steps': refs or [1], 'verification_kind': kind}]}


def evaluate(proposal, steps, checks):
    return outcomes.evaluate_goal_requirements(proposal, steps, checks, lambda command, params=None: command.startswith('GET '))


def test_verified_effect_can_close_a_reviewed_state_requirement():
    result = evaluate(review(), [step()], [{'step': 1, 'kind': 'member', 'status': 'verified'}])
    assert result['status'] == 'verified'
    assert result['requirements'][0]['status'] == 'verified'


@pytest.mark.parametrize('status', ['unsupported', 'missing', 'mismatch', 'unavailable'])
def test_successful_request_without_matching_effect_does_not_close_state_requirement(status):
    result = evaluate(review(), [step()], [{'step': 1, 'status': status}])
    assert result['status'] == 'pending'


def test_successful_read_cannot_prove_a_requested_state_change():
    result = evaluate(review(), [step(command='GET /v2/members')], [])
    assert result['status'] == 'pending'
    assert result['requirements'][0]['reason'] == 'no_state_evidence'


def test_explicit_query_is_reported_as_query_completed_not_state_verified():
    result = evaluate(review('query'), [step(command='GET /v2/members')], [])
    assert result['status'] == 'verified'
    assert result['requirements'][0]['status'] == 'query_completed'


def test_query_label_does_not_authorize_a_write_as_query_evidence():
    assert evaluate(review('query'), [step()], [{'step': 1, 'status': 'verified'}])['status'] == 'pending'


@pytest.mark.parametrize('proposal', [None, {}, {'covered': False, 'requirements': []}, review(refs=[999])])
def test_missing_or_invalid_review_remains_unreviewed_or_pending(proposal):
    assert evaluate(proposal, [step()], [{'step': 1, 'status': 'verified'}])['status'] != 'verified'


def test_each_requirement_is_evaluated_and_unfinished_steps_cannot_be_covered_by_other_success():
    proposal = {'covered': True, 'requirements': [
        {'requirement': '创建成员', 'steps': [1]}, {'requirement': '分配角色', 'steps': [2]}]}
    result = evaluate(proposal, [step(), step(2, 'POST /v2/members/{id}/roles', 'failed')], [{'step': 1, 'status': 'verified'}])
    assert result['status'] == 'pending'
    assert [item['status'] for item in result['requirements']] == ['verified', 'pending']


def test_unaccounted_plan_steps_make_the_goal_review_stale():
    result = evaluate(review(), [step(), step(2, 'POST /v2/roles')], [{'step': 1, 'status': 'verified'}, {'step': 2, 'status': 'verified'}])
    assert result['status'] != 'verified'


@pytest.mark.parametrize('goal,headline', [(None, '步骤已执行，目标待核验'),
    ({'status': 'verified', 'requirements': [{'status': 'query_completed'}]}, '查询已完成')])
def test_summary_does_not_treat_legacy_step_verification_as_goal_proof(goal, headline):
    from src.models.execution import ExecutionRecord
    from src.services.execution_engine import ExecutionEngine
    verification = {'status': 'verified'}
    if goal is not None: verification['goal'] = goal
    execution = ExecutionRecord(_id='a'*24, tenant_id=7, plan_id='p', total_steps=1, global_timeout=60,
        task_id='b'*32, task_revision=1, created_by='19', status='completed', original_goal='查询成员', verification=verification)
    assert ExecutionEngine.__new__(ExecutionEngine)._build_execution_user_summary(execution, []).headline == headline
