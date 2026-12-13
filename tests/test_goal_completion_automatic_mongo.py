"""Automatic continuation of a verified omission never auto-confirms writes."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated, ACTOR, wait_for_task
from tests.test_goal_completion_mongo import initial, proposal

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


def test_omission_automatically_plans_but_waits_for_write_confirmation(monkeypatch):
    async def scenario(db):
        service, engine, saved, source, writes = await initial(db, monkeypatch)
        assert service.can_continue(saved)
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=proposal()))
        result = await service.continue_task(saved['_id'], saved['revision'], ACTOR, planner, engine)
        assert result['status'] == 'awaiting_confirmation' and len(writes) == 1
        assert await db.executions.count_documents({}) == 1
        assert planner.repair_task.await_args.args[1]['missing_requirements'] == ['建立经理岗位']
        current = await service.get(saved['_id'], ACTOR)
        assert current['automatic_goal_source_execution_id'] == source
        assert not service.can_continue(current)
        planner.repair_task.assert_awaited_once()
    asyncio.run(isolated(scenario))


def test_automatic_omission_question_is_persisted_in_original_task(monkeypatch):
    async def scenario(db):
        service, engine, saved, _, writes = await initial(db, monkeypatch)
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=TaskPlanResponse(type='clarification_needed',
            confidence=1, question='经理岗位需要多少编制？')))
        result = await service.continue_task(saved['_id'], saved['revision'], ACTOR, planner, engine)
        assert result['status'] == 'waiting_user' and len(writes) == 1
        restored = await TaskLifecycle(db).get(saved['_id'], ACTOR)
        assert restored['response']['question'] == '经理岗位需要多少编制？'
        assert restored['goal_completion_requirements'] == ['建立经理岗位']
    asyncio.run(isolated(scenario))


def test_automatic_completion_readonly_suffix_runs_without_repeating_write(monkeypatch):
    async def scenario(db):
        service, engine, saved, source, writes = await initial(db, monkeypatch,
            goal='建立工程师岗位并查询部门', missing='查询部门')
        response = TaskPlanResponse(type='plan_ready', confidence=1,
            plan=[{'step': 1, 'command': 'GET /v2/orgs', 'description': '核对部门', 'params': {}}],
            goalReview={'covered': True, 'requirements': [{'requirement': '建立已有岗位', 'steps': [1]},
                {'requirement': '查询部门', 'steps': [2], 'verification_kind': 'query'}]})
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=response))
        await service.continue_task(saved['_id'], saved['revision'], ACTOR, planner, engine)
        done = await wait_for_task(service, saved['_id'], 'completed')
        assert len(writes) == 1 and done['execution_id'] != source
        assert done['verification']['goal']['status'] == 'verified'
    asyncio.run(isolated(scenario))


def test_concurrent_automatic_claim_and_cancel_discard_late_plan(monkeypatch):
    async def scenario(db):
        service, engine, saved, _, writes = await initial(db, monkeypatch)
        blocked, release = asyncio.Event(), asyncio.Event()
        async def repair(*args, **kwargs):
            blocked.set()
            await release.wait()
            return proposal()
        planner = SimpleNamespace(repair_task=repair)
        running = asyncio.create_task(service.continue_task(saved['_id'], saved['revision'], ACTOR, planner, engine))
        await asyncio.wait_for(blocked.wait(), 3)
        with pytest.raises(HTTPException):
            await service.continue_task(saved['_id'], saved['revision'], ACTOR, planner, engine)
        current = await service.get(saved['_id'], ACTOR)
        await service.cancel(saved['_id'], current['revision'], ACTOR)
        release.set()
        await running
        assert (await service.get(saved['_id'], ACTOR))['status'] == 'cancelled' and len(writes) == 1
    asyncio.run(isolated(scenario))


def test_automatic_completion_claim_survives_interruption_before_planning(monkeypatch):
    async def scenario(db):
        from datetime import datetime, timedelta
        service, engine, saved, _, writes = await initial(db, monkeypatch)
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=proposal()))
        service.automatic_repair = AsyncMock(side_effect=RuntimeError('simulated worker stop'))
        with pytest.raises(RuntimeError):
            await service.continue_task(saved['_id'], saved['revision'], ACTOR, planner, engine)
        current = await service.get(saved['_id'], ACTOR)
        assert current['status'] == 'recovering' and not service.can_continue(current)
        planner.repair_task.assert_not_awaited()
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': {
            'recovery_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        service = TaskLifecycle(db)
        await service.continue_task(saved['_id'], current['revision'], ACTOR, planner, engine)
        current = await service.get(saved['_id'], ACTOR)
        assert current['status'] == 'awaiting_confirmation' and len(writes) == 1
        planner.repair_task.assert_awaited_once()
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('guard', ['budget', 'same_source', 'unrequested', 'no_review', 'cancel'])
def test_automatic_goal_completion_does_not_loop_or_broaden_scope(monkeypatch, guard):
    async def scenario(db):
        service, engine, saved, source, writes = await initial(db, monkeypatch)
        changes = {}
        if guard == 'budget': changes['repair_count'] = 2
        if guard == 'same_source': changes['automatic_goal_source_execution_id'] = source
        if guard == 'unrequested': changes['response.goalReview.unrequested_steps'] = [1]
        if guard == 'no_review': changes['response.goalReview'] = None
        if guard == 'cancel': changes['cancel_requested'] = True
        await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': changes})
        current = await service.get(saved['_id'], ACTOR)
        assert not service.can_continue(current)
        planner = SimpleNamespace(repair_task=AsyncMock())
        with pytest.raises(HTTPException) as error:
            await service.continue_task(saved['_id'], current['revision'], ACTOR, planner, engine)
        assert error.value.status_code == 409
        planner.repair_task.assert_not_awaited()
        assert len(writes) == 1
    asyncio.run(isolated(scenario))
