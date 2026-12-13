from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.models.execution import StepExecution
from src.models.models import GoalCoverageReview
from src.services.task_lifecycle import TaskLifecycle


async def verify_existing(*, pending=True, read=True, corrected_kind='query', execution_timeout=60, claims=None, pending_reason='no_state_evidence', model_timeout=None):
    command = 'GET /v2/members/{id}' if read else 'POST /v2/members'
    plan = [{'step': 1, 'command': command, 'description': 'Existing operation', 'params': {}}]
    tid = 'a' * 32
    old_review = {'covered': True, 'requirements': [{'requirement': 'Read-only constraint',
        'verification_kind': 'state' if pending else 'query', 'steps': [1]}]}
    row = {'_id': tid, 'tenant_id': 1, 'member_id': '1', 'revision': 2, 'status': 'awaiting_verification',
        'goal': 'Read member20, do not modify business data', 'history': [], 'context': {}, 'execution_id': 'execution',
        'confirmed_revision': 1, 'response': {'plan': deepcopy(plan), 'goalReview': old_review},
        'verification': {'goal': {'status': 'pending', 'requirements': [{'status': 'pending', 'reason': pending_reason}]}}}
    execution = SimpleNamespace(id='execution', task_id=tid, original_goal=row['goal'], task_revision=1,
        original_plan=deepcopy(plan), status='completed', repair_sealed=False, cancel_requested=False,
        run_id='run', verification={}, global_timeout=execution_timeout)
    step = StepExecution(execution_id='execution', step_number=1, command=command, description='Existing operation', status='success')
    service = TaskLifecycle.__new__(TaskLifecycle)
    service.mcp_registry = None
    service.planning_timeout_resolver = AsyncMock(return_value=model_timeout) if model_timeout else None
    service.get = AsyncMock(side_effect=lambda *args: row)
    async def update(query, changes):
        if claims is not None:
            claims.append(deepcopy(changes.get('$set', {})))
        row.update(changes.get('$set', {}));return SimpleNamespace(matched_count=1)
    service.tasks = SimpleNamespace(update_one=AsyncMock(side_effect=update))
    service.repository = SimpleNamespace(get_execution=AsyncMock(return_value=execution), get_steps=AsyncMock(return_value=[step]),
        write_audit_log=AsyncMock(), update_execution=AsyncMock())
    corrected = GoalCoverageReview(covered=True, requirements=[{'requirement': 'Read-only constraint',
        'verification_kind': corrected_kind, 'steps': [1]}])
    planner = SimpleNamespace(review_completed_task=AsyncMock(return_value=corrected))
    engine = SimpleNamespace(verify_completed_execution=AsyncMock(), execute_plan=AsyncMock(), resume_execution=AsyncMock())
    await service.reverify(tid, 2, {'tenant_id': 1, 'member_id': '1', 'token': 'test-token'}, planner, engine)
    assert execution.original_plan == plan and row['response']['plan'] == plan
    assert row['confirmed_revision'] == 1
    engine.execute_plan.assert_not_awaited();engine.resume_execution.assert_not_awaited()
    return row, planner, engine


@pytest.mark.asyncio
async def test_pending_state_label_on_successful_read_plan_gets_existing_independent_review():
    row, planner, engine = await verify_existing()
    planner.review_completed_task.assert_awaited_once()
    assert row['response']['goalReview']['requirements'][0]['verification_kind'] == 'query'
    engine.verify_completed_execution.assert_awaited_once_with('execution', 1, '1', 'test-token')


@pytest.mark.asyncio
async def test_already_classified_query_keeps_its_confirmed_review():
    row, planner, _ = await verify_existing(pending=False)
    planner.review_completed_task.assert_not_awaited()
    assert row['response']['goalReview']['requirements'][0]['verification_kind'] == 'query'


@pytest.mark.asyncio
async def test_write_plan_does_not_reinterpret_state_requirements_as_queries():
    row, planner, _ = await verify_existing(read=False)
    planner.review_completed_task.assert_not_awaited()
    assert row['response']['goalReview']['requirements'][0]['verification_kind'] == 'state'


@pytest.mark.asyncio
async def test_independent_review_that_retains_state_is_never_forced_to_query():
    row, planner, _ = await verify_existing(corrected_kind='state')
    planner.review_completed_task.assert_awaited_once()
    assert row['response']['goalReview']['requirements'][0]['verification_kind'] == 'state'


@pytest.mark.asyncio
async def test_review_budget_and_initial_lease_cover_configured_model_latency(monkeypatch):
    import src.services.task_lifecycle as module
    timeouts = []
    async def bounded(awaitable, timeout):
        timeouts.append(timeout)
        return await awaitable
    monkeypatch.setattr(module.asyncio, 'wait_for', bounded)
    claims = []
    await verify_existing(execution_timeout=180, claims=claims)
    assert timeouts == [120]
    initial = claims[0]
    lease_seconds = (initial['goal_verification_lease_until'] - initial['updated_at']).total_seconds()
    assert 149 <= lease_seconds <= 151


@pytest.mark.asyncio
async def test_old_effect_pending_label_does_not_block_readonly_goal_reclassification():
    row, planner, _ = await verify_existing(pending_reason='effect_pending')
    planner.review_completed_task.assert_awaited_once()
    assert row['response']['goalReview']['requirements'][0]['verification_kind'] == 'query'


@pytest.mark.asyncio
async def test_readonly_review_reuses_configured_model_budget_not_business_http_timeout(monkeypatch):
    import src.services.task_lifecycle as module
    timeouts=[];claims=[]
    async def bounded(awaitable, timeout):
        timeouts.append(timeout);return await awaitable
    monkeypatch.setattr(module.asyncio,'wait_for',bounded)
    await verify_existing(execution_timeout=30,model_timeout=480,claims=claims)
    assert timeouts==[480]
    initial=claims[0]
    assert 509 <= (initial['goal_verification_lease_until']-initial['updated_at']).total_seconds() <= 511
