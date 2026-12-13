"""Opt-in isolated Mongo task tests; planner and external APIs are stubbed."""
import asyncio
import os
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorClient
from src.core.config import settings
from src.models.models import TaskRequest, TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle


@pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Explicit opt-in required for isolated remote MongoDB writes')
def test_durable_clarification_and_concurrent_replies():
    async def scenario():
        client = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=15000)
        name = 'codex_assistant_tasks_test_' + uuid4().hex
        actor = {'tenant_id': 7, 'member_id': '19', 'token': 'not-a-real-token'}
        try:
            service = TaskLifecycle(client[name])
            question = TaskPlanResponse(type='clarification_needed', confidence=.8, question='邮箱是什么？')
            planner = AsyncMock(return_value=question)
            request = TaskRequest(goal='在研发部建立成员', requestId=uuid4().hex)
            attempts = await asyncio.gather(*(service.plan(request, actor, planner) for _ in range(4)), return_exceptions=True)
            planner.assert_awaited_once()
            first = next(result for result in attempts if isinstance(result, TaskPlanResponse))
            assert all(isinstance(result, TaskPlanResponse) or (isinstance(result, HTTPException) and result.status_code == 409)
                       for result in attempts)
            restored = TaskLifecycle(client[name])
            stored = await restored.get(first.task_id, actor)
            assert stored['goal'] == request.goal and stored['status'] == 'waiting_user'
            plan = TaskPlanResponse(type='plan_ready', confidence=.9, plan=[{
                'step': 1, 'description': '建立成员', 'command': 'POST /v2/members', 'params': {}}])
            next_planner = AsyncMock(return_value=plan)
            replies = await asyncio.gather(*(restored.plan(TaskRequest(goal='test@example.invalid',
                taskId=first.task_id, taskRevision=1, requestId=uuid4().hex), actor, next_planner)
                for _ in range(2)), return_exceptions=True)
            assert sum(isinstance(result, TaskPlanResponse) for result in replies) == 1
            assert sum(isinstance(result, HTTPException) and result.status_code == 409 for result in replies) == 1
            next_planner.assert_awaited_once()
            assert next_planner.await_args.args[0].goal == request.goal
            saved = await restored.get(first.task_id, actor)
            assert saved['revision'] == 2 and saved['status'] == 'awaiting_confirmation'
            assert 'not-a-real-token' not in str(saved)
            with pytest.raises(HTTPException) as error:
                await restored.get(first.task_id, dict(actor, tenant_id=8))
            assert error.value.status_code == 404
            await restored.cancel(first.task_id, 2, actor)
            assert (await restored.get(first.task_id, actor))['status'] == 'cancelled'
        finally:
            await client.drop_database(name)
            assert name not in await client.list_database_names()
            client.close()
    asyncio.run(scenario())


@pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Explicit opt-in required for isolated remote MongoDB writes')
def test_confirmed_task_concurrency_and_engine_restart_do_not_repeat_execution():
    async def scenario():
        from src.services.execution_engine import ExecutionEngine
        from src.models.execution import StepStatus, ExecutionStatus
        client = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=15000)
        name = 'codex_assistant_tasks_test_' + uuid4().hex
        actor = {'tenant_id': 7, 'member_id': '19', 'token': 'not-a-real-token'}
        try:
            db = client[name]
            service = TaskLifecycle(db)
            plan = TaskPlanResponse(type='plan_ready', confidence=.9, plan=[{
                'step': 1, 'description': '建立成员', 'command': 'POST /v2/members', 'params': {}}])
            task = await service.plan(TaskRequest(goal='建立成员'), actor, AsyncMock(return_value=plan))
            engine = ExecutionEngine(db)
            started, release = asyncio.Event(), asyncio.Event()
            calls = []
            async def execute_steps(**kwargs):
                calls.append(kwargs['execution_id'])
                started.set()
                await release.wait()
                for step in kwargs['step_results']:
                    step.status = StepStatus.SUCCESS
                    await engine.repository.update_step(step.id, status=StepStatus.SUCCESS, response_data={'id': 41})
            engine._execute_all_steps = execute_steps
            responses = await asyncio.gather(*(service.execute(task.task_id, 1, actor, engine) for _ in range(4)))
            assert len({response.execution_id for response in responses}) == 1
            await asyncio.wait_for(started.wait(), timeout=5)
            assert len(calls) == 1
            assert await db.executions.count_documents({}) == 1
            release.set()
            for _ in range(100):
                saved = await service.get(task.task_id, actor)
                if saved['status'] == 'awaiting_verification': break
                await asyncio.sleep(.01)
            assert saved['status'] == 'awaiting_verification'
            assert saved['execution_summary']['succeeded'] == 1
            restored_engine = ExecutionEngine(db)
            restored_engine._execute_plan_async = AsyncMock()
            replay = await service.execute(task.task_id, 1, actor, restored_engine)
            assert replay.execution_id == responses[0].execution_id
            assert replay.status == ExecutionStatus.COMPLETED
            restored_engine._execute_plan_async.assert_not_awaited()
            assert await db.step_executions.count_documents({}) == 1
            assert await restored_engine.repository.get_execution(replay.execution_id, tenant_id=7, user_id='20') is None
            assert 'not-a-real-token' not in str(await db.executions.find_one({}))
        finally:
            await client.drop_database(name)
            assert name not in await client.list_database_names()
            client.close()
    asyncio.run(scenario())


@pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')
@pytest.mark.parametrize('state,expected', [
    ('completed', 'awaiting_verification'), ('partial_failed', 'partial'), ('failed', 'failed')])
def test_persisted_task_execution_binding_rejects_cross_task_identity_and_version(state, expected):
    from src.models.execution import ExecutionRecord
    from types import SimpleNamespace
    from tests.test_execution_recovery_mongo import isolated

    async def scenario(db):
        actor = {'tenant_id': 7, 'member_id': '19', 'token': 'not-a-real-token'}
        service = TaskLifecycle(db)
        plan = TaskPlanResponse(type='plan_ready', confidence=1, plan=[{
            'step': 1, 'command': 'GET /v2/members', 'description': 'Read members', 'params': {}}])
        tasks = [await service.plan(TaskRequest(goal=goal), actor, AsyncMock(return_value=plan))
                 for goal in ('Read first task', 'Read second task')]
        engine = SimpleNamespace(execute_plan=AsyncMock(return_value=None))
        for task in tasks:
            await service.execute(task.task_id, task.task_revision, actor, engine)
        service = TaskLifecycle(db)
        records = [await service.get(task.task_id, actor) for task in tasks]
        assert records[0]['execution_id'] != records[1]['execution_id']
        assert [row['goal'] for row in records] == ['Read first task', 'Read second task']
        assert all(row['response']['plan'] == plan.model_dump(by_alias=True)['plan'] for row in records)
        first = records[0]
        run = ExecutionRecord(_id=first['execution_id'], tenant_id=7, created_by='19',
            task_id=first['_id'], task_revision=first['confirmed_revision'], run_id='run-one',
            run_generation=1, plan_id='fixture', total_steps=1, global_timeout=60)
        for change in ({'task_id': records[1]['_id']}, {'tenant_id': 8},
                       {'created_by': '20'}, {'task_revision': first['confirmed_revision'] + 1}):
            invalid = run.model_copy(update=change)
            with pytest.raises(ValueError):
                await service.start_run(invalid, invalid.run_id)
            await service.finish_execution(invalid.model_copy(update={'status': 'completed'}))
            assert [await service.get(task.task_id, actor) for task in tasks] == records
        await service.start_run(run, run.run_id)
        assert (await TaskLifecycle(db).get(first['_id'], actor))['status'] == 'running'
        run.status = state
        await service.finish_execution(run)
        restored = await TaskLifecycle(db).get(first['_id'], actor)
        assert restored['status'] == expected
        assert restored['execution_id'] == run.id and restored['confirmed_revision'] == run.task_revision
        assert await service.get(tasks[1].task_id, actor) == records[1]
        assert actor['token'] not in str(await db.assistant_tasks.find({}).to_list(length=10))
    asyncio.run(isolated(scenario))
