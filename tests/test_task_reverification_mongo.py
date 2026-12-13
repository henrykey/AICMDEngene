"""Old completed work can be reviewed and rechecked without repeating writes."""
import asyncio
import os
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import GoalCoverageReview, TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated, ACTOR, wait_for_task
from tests.test_org_creation_contracts import ROOT, DEPT
from tests.test_role_creation_contracts import ROLE

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')
REVIEW = GoalCoverageReview(covered=True, requirements=[{'requirement': '建立工程师岗位', 'steps': [1]}])


async def environment(db, monkeypatch):
    calls, roles = [], []
    async def execute(command, params, **kwargs):
        assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
        calls.append(command)
        if command == 'GET /v2/orgs': return {'data': [ROOT, DEPT], 'meta': {'total': 2}}
        if command == 'GET /v2/roles': return {'data': deepcopy(roles), 'meta': {'total': len(roles)}}
        assert command == 'POST /v2/roles'
        roles.append(deepcopy(ROLE))
        return deepcopy(ROLE)
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
    service, engine = TaskLifecycle(db), ExecutionEngine(db)
    response = TaskPlanResponse(type='plan_ready', confidence=1, plan=[{'step': 1, 'command': 'POST /v2/roles',
        'description': '建立工程师岗位', 'params': {'body': {key: value for key, value in ROLE.items() if key != 'id'}}}])
    task = await service.plan(TaskRequest(goal='建立工程师岗位'), ACTOR, AsyncMock(return_value=response))
    start = await service.execute(task.task_id, task.task_revision, ACTOR, engine)
    saved = await wait_for_task(service, task.task_id, 'awaiting_verification')
    planner = SimpleNamespace(review_completed_task=AsyncMock(return_value=REVIEW))
    return service, engine, planner, saved, start.execution_id, calls


def test_legacy_task_reverification_reuses_execution_and_never_replays_writes(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, execution_id, calls = await environment(db, monkeypatch)
        await service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine)
        current = await wait_for_task(service, saved['_id'], 'completed')
        assert current['execution_id'] == execution_id and current['response']['goalReview']['covered'] is True
        assert calls.count('POST /v2/roles') == 1
        execution = await engine.repository.get_execution(execution_id, tenant_id=7, user_id='19')
        assert execution.attempts == 1 and execution.run_generation == 2
        assert await db.executions.count_documents({}) == 1
        planner.review_completed_task.assert_awaited_once()
        # Subsequent user-requested readback reuses the already reviewed checklist.
        await service.reverify(current['_id'], current['revision'], ACTOR, planner, engine)
        await wait_for_task(service, saved['_id'], 'completed')
        planner.review_completed_task.assert_awaited_once()
        assert calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))


def test_uncovered_goal_never_runs_a_repair_or_replays_old_operations(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, execution_id, calls = await environment(db, monkeypatch)
        planner.review_completed_task.return_value = GoalCoverageReview(covered=False,
            requirements=[{'requirement': '建立岗位并授权', 'steps': [1]}], missing_requirements=['授予访问权'])
        before = list(calls)
        result = await service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine)
        assert result['status'] == 'awaiting_verification' and result['response']['goalReview']['covered'] is False
        assert calls == before
        assert (await engine.repository.get_execution(execution_id)).run_generation == 1
    asyncio.run(isolated(scenario))


def test_reverification_is_owner_scoped_and_versioned(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, _, calls = await environment(db, monkeypatch)
        for actor, revision, status in [(dict(ACTOR, tenant_id=8), saved['revision'], 404),
            (dict(ACTOR, member_id='20'), saved['revision'], 404), (ACTOR, saved['revision']-1, 409)]:
            with pytest.raises(HTTPException) as error:
                await service.reverify(saved['_id'], revision, actor, planner, engine)
            assert error.value.status_code == status
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': {'confirmed_revision': 999}})
        with pytest.raises(HTTPException) as error:
            await service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine)
        assert error.value.status_code == 409
        planner.review_completed_task.assert_not_awaited()
        assert calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))


def test_cancelled_or_concurrently_claimed_review_cannot_publish_a_late_answer(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, _, calls = await environment(db, monkeypatch)
        blocked, release = asyncio.Event(), asyncio.Event()
        async def review(*args, **kwargs):
            blocked.set()
            await release.wait()
            return REVIEW
        planner.review_completed_task.side_effect = review
        running = asyncio.create_task(service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine))
        await asyncio.wait_for(blocked.wait(), 2)
        with pytest.raises(HTTPException) as error:
            await service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine)
        assert error.value.status_code == 409
        current = await service.get(saved['_id'], ACTOR)
        await service.cancel(saved['_id'], current['revision'], ACTOR)
        release.set()
        with pytest.raises(HTTPException): await running
        assert (await service.get(saved['_id'], ACTOR))['status'] == 'cancelled'
        assert calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))


def test_expired_review_phase_is_recoverable_under_current_identity(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, _, calls = await environment(db, monkeypatch)
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': {
            'status': 'verifying', 'goal_verification_active': True,
            'goal_verification_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        expired = await service.get(saved['_id'], ACTOR)
        assert service.can_continue(expired)
        await service.continue_task(expired['_id'], expired['revision'], ACTOR, planner, engine)
        await wait_for_task(service, saved['_id'], 'completed')
        assert calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))


def test_saved_review_recovers_without_another_model_call_after_start_handoff_failure(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, _, calls = await environment(db, monkeypatch)
        stopped = SimpleNamespace(verify_completed_execution=AsyncMock(side_effect=RuntimeError('simulated handoff interruption')))
        with pytest.raises(RuntimeError):
            await service.reverify(saved['_id'], saved['revision'], ACTOR, planner, stopped)
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': {'goal_verification_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        current = await service.get(saved['_id'], ACTOR)
        await service.continue_task(current['_id'], current['revision'], ACTOR, planner, engine)
        await wait_for_task(service, saved['_id'], 'completed')
        planner.review_completed_task.assert_awaited_once()
        assert calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))


def test_inspection_worker_restart_fences_old_readback_and_never_increments_attempts(monkeypatch):
    async def scenario(db):
        from bson import ObjectId
        service, engine, planner, saved, execution_id, calls = await environment(db, monkeypatch)
        original = engine._verify_effects
        blocked, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def held(*args, **kwargs):
            blocked.set()
            try:
                await release.wait()
                return await original(*args, **kwargs)
            finally:
                finished.set()
        engine._verify_effects = held
        await service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine)
        await asyncio.wait_for(blocked.wait(), 2)
        expired = datetime.utcnow()-timedelta(seconds=1)
        await db.executions.update_one({'_id': ObjectId(execution_id)}, {'$set': {'lease_until': expired}})
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': {'goal_verification_lease_until': expired}})
        current = await service.get(saved['_id'], ACTOR)
        await service.continue_task(current['_id'], current['revision'], ACTOR, planner, ExecutionEngine(db))
        current = await wait_for_task(service, saved['_id'], 'completed')
        release.set()
        await asyncio.wait_for(finished.wait(), 2)
        execution = await engine.repository.get_execution(execution_id, tenant_id=7, user_id='19')
        assert execution.run_generation == 3 and execution.attempts == 1
        assert current['execution_generation'] == 3 and calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))


def test_expired_review_answer_cannot_publish_without_a_new_claim(monkeypatch):
    async def scenario(db):
        service, engine, planner, saved, _, calls = await environment(db, monkeypatch)
        blocked, release = asyncio.Event(), asyncio.Event()
        async def review(*args, **kwargs):
            blocked.set()
            await release.wait()
            return REVIEW
        planner.review_completed_task.side_effect = review
        running = asyncio.create_task(service.reverify(saved['_id'], saved['revision'], ACTOR, planner, engine))
        await asyncio.wait_for(blocked.wait(), 2)
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': {'goal_verification_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        release.set()
        with pytest.raises(HTTPException) as error:
            await running
        assert error.value.status_code == 409
        assert service.can_continue(await service.get(saved['_id'], ACTOR))
        assert calls.count('POST /v2/roles') == 1
    asyncio.run(isolated(scenario))
