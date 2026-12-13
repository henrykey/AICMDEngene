"""Isolated Mongo successor execution tests, no real model or business API."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest, TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from src.services.execution_engine import ExecutionEngine
from tests.test_execution_recovery_mongo import isolated, wait_for_task, ACTOR, PLAN, http_error

pytestmark = pytest.mark.skipif(__import__('os').getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='Explicit opt-in required for isolated remote MongoDB writes')


async def initial(monkeypatch, db, status=404):
    service, engine = TaskLifecycle(db), ExecutionEngine(db)
    counts = {'writes': 0, 'reads': 0, 'failure': status}
    async def execute(command, **kwargs):
        if command.startswith('POST'):
            counts['writes'] += 1
            return {'id': 41}
        counts['reads'] += 1
        assert kwargs['params']['path']['id'] == 41
        if counts['failure']: raise http_error(counts['failure'])
        return {'id': 41, 'username': 'test-member'}
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
        SimpleNamespace(execute=execute, close=AsyncMock()))
    planned = await service.plan(TaskRequest(goal='创建成员并读取资料'), ACTOR, AsyncMock(return_value=PLAN))
    started = await service.execute(planned.task_id, planned.task_revision, ACTOR, engine)
    record = await wait_for_task(service, planned.task_id, 'partial', 1)
    return service, engine, counts, planned.task_id, started.execution_id, record


def test_business_question_survives_restart_then_successor_never_recreates_member(monkeypatch):
    async def scenario(db):
        service, engine, counts, task_id, source_id, record = await initial(monkeypatch, db)
        question = TaskPlanResponse(type='clarification_needed', confidence=.8, question='读取资料时使用哪个账号？')
        repair = AsyncMock(return_value=question)
        request = TaskRequest(goal='继续完成', taskId=task_id, taskRevision=record['revision'], requestId='a'*32)
        reply = await service.plan(request, ACTOR, AsyncMock(), repair_planner=repair)
        assert reply.task_state == 'waiting_user'
        assert (await engine.repository.get_execution(source_id)).repair_sealed
        with pytest.raises(HTTPException): await engine.resume_execution(source_id, 7, '19', ACTOR['token'])
        # Replaying this business reply never asks the model again.
        assert (await service.plan(request, ACTOR, AsyncMock(), repair_planner=repair)).task_revision == reply.task_revision
        repair.assert_awaited_once()
        service = TaskLifecycle(db)
        counts['failure'] = 0
        suffix = TaskPlanResponse(type='plan_ready', confidence=.9, plan=[PLAN.plan[1]])
        planner = AsyncMock(return_value=suffix)
        fixed = await service.plan(TaskRequest(goal='还是原来的成员', taskId=task_id,
            taskRevision=reply.task_revision), ACTOR, AsyncMock(), repair_planner=planner)
        assert len(fixed.plan) == 2 and fixed.task_state == 'awaiting_confirmation'
        assert planner.await_args.args[0].goal == '创建成员并读取资料'
        assert planner.await_args.args[1]['completed_steps'][0]['response_data']['id'] == 41
        assert (await service.get(task_id, ACTOR))['repair_count'] == 1
        # Crash after reserving a successor but before its execution row is inserted.
        with pytest.raises(RuntimeError):
            await service.execute(task_id, fixed.task_revision, ACTOR,
                SimpleNamespace(execute_plan=AsyncMock(side_effect=RuntimeError('simulated process interruption'))))
        reserved = (await service.get(task_id, ACTOR))['execution_id']
        starts = await asyncio.gather(*(service.execute(task_id, fixed.task_revision, ACTOR, engine) for _ in range(4)))
        assert starts[0].execution_id == reserved
        assert len({start.execution_id for start in starts}) == 1
        successor_id = starts[0].execution_id
        assert successor_id != source_id
        await wait_for_task(service, task_id, 'awaiting_verification', 1)
        assert counts['writes'] == 1 and counts['reads'] == 2
        steps = sorted(await engine.repository.get_steps(successor_id), key=lambda step: step.step_number)
        assert steps[0].source_step_id and steps[0].response_data == {'id': 41}
        assert steps[1].request_data['path']['id'] == 41
        assert await db.executions.count_documents({}) == 2
        assert ACTOR['token'] not in str(await db.assistant_tasks.find_one({'_id': task_id}))
        with pytest.raises(HTTPException): await service.execute(task_id, 1, ACTOR, engine)
    asyncio.run(isolated(scenario))


def test_repair_budget_is_bounded_and_stale_or_foreign_replies_cannot_plan(monkeypatch):
    async def scenario(db):
        service, engine, counts, task_id, _, record = await initial(monkeypatch, db)
        planner = AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=.9, plan=[PLAN.plan[1]]))
        for change in ({'tenant_id': 8}, {'member_id': '20'}):
            with pytest.raises(HTTPException) as error:
                await service.plan(TaskRequest(goal='继续', taskId=task_id, taskRevision=record['revision']),
                    dict(ACTOR, **change), AsyncMock(), repair_planner=planner)
            assert error.value.status_code == 404
        planner.assert_not_awaited()
        for attempt in (1, 2):
            fixed = await service.plan(TaskRequest(goal='重新读取', taskId=task_id, taskRevision=record['revision']),
                ACTOR, AsyncMock(), repair_planner=planner)
            with pytest.raises(HTTPException):
                await service.plan(TaskRequest(goal='陈旧答复', taskId=task_id, taskRevision=record['revision']),
                    ACTOR, AsyncMock(), repair_planner=planner)
            await service.execute(task_id, fixed.task_revision, ACTOR, engine)
            record = await wait_for_task(service, task_id, 'partial', 1)
            assert record['repair_count'] == attempt
        with pytest.raises(HTTPException) as error:
            await service.plan(TaskRequest(goal='再试一次', taskId=task_id, taskRevision=record['revision']),
                ACTOR, AsyncMock(), repair_planner=planner)
        assert '上限' in error.value.detail
        assert planner.await_count == 2 and counts['writes'] == 1
    asyncio.run(isolated(scenario))


def test_permission_denial_never_triggers_replanning(monkeypatch):
    async def scenario(db):
        service, engine, counts, task_id, _, record = await initial(monkeypatch, db, status=403)
        planner = AsyncMock()
        with pytest.raises(HTTPException) as error:
            await service.plan(TaskRequest(goal='想办法继续', taskId=task_id, taskRevision=record['revision']),
                ACTOR, AsyncMock(), repair_planner=planner)
        assert '权限' in error.value.detail
        planner.assert_not_awaited()
        assert counts['writes'] == 1
    asyncio.run(isolated(scenario))


def test_sealing_and_old_run_claim_are_mutually_exclusive(monkeypatch):
    async def scenario(db):
        service, engine, _, _, source_id, _ = await initial(monkeypatch, db)
        source = await engine.repository.get_execution(source_id)
        results = await asyncio.gather(engine.repository.seal_for_repair(source),
            engine.repository.claim_execution(source, 'competing-worker'), return_exceptions=True)
        current = await engine.repository.get_execution(source_id)
        assert current.repair_sealed != (current.status == 'running')
        assert not (results[0] is None and results[1] is True)
    asyncio.run(isolated(scenario))
