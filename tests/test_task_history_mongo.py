"""Owner-scoped task discovery and read-only restoration, isolated real Mongo."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
import os

import pytest
from fastapi import HTTPException
from src.services.task_lifecycle import TaskLifecycle, TASK_LIST_INDEX
from src.models.models import TaskRequest, TaskPlanResponse
from tests.test_execution_recovery_mongo import isolated, ACTOR

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


def test_owner_search_pagination_projection_and_restoration():
    async def scenario(db):
        service = TaskLifecycle(db)
        for _ in range(2):
            await db.assistant_tasks.create_index(TASK_LIST_INDEX, name='assistant_tasks_owner_updated')
        question = TaskPlanResponse(type='clarification_needed', confidence=1, question='成员邮箱是什么？')
        tasks = []
        for number, goal in enumerate(['研发成员', '市场成员', '研发董事', 'literal .* text', '研发岗位']):
            task = await service.plan(TaskRequest(goal=goal), ACTOR, AsyncMock(return_value=question))
            tasks.append(task)
            await db.assistant_tasks.update_one({'_id': task.task_id}, {'$set': {
                'updated_at': datetime(2026, 12, 10, 12, 0) + timedelta(seconds=number//2)}})
        for change in ({'tenant_id': 8}, {'member_id': '20'}):
            await service.plan(TaskRequest(goal='研发私有资料'), dict(ACTOR, **change), AsyncMock(return_value=question))
        explain = await db.command('explain', {'find': 'assistant_tasks', 'filter': {'tenant_id': 7, 'member_id': '19'},
            'sort': {'updated_at': -1, '_id': -1}, 'hint': 'assistant_tasks_owner_updated'})
        assert 'assistant_tasks_owner_updated' in str(explain['queryPlanner']['winningPlan'])
        first = await service.list_tasks(ACTOR, limit=2)
        second = await service.list_tasks(ACTOR, limit=2, cursor=first['nextCursor'])
        third = await service.list_tasks(ACTOR, limit=2, cursor=second['nextCursor'])
        rows = first['items'] + second['items'] + third['items']
        assert len(rows) == 5 and len({row['taskId'] for row in rows}) == 5
        assert third['nextCursor'] is None
        assert all('history' not in row and 'response' not in row and 'token' not in row for row in rows)
        assert all(row['goal'] != '研发私有资料' for row in rows)
        assert len((await service.list_tasks(ACTOR, query='研发'))['items']) == 3
        assert [row['goal'] for row in (await service.list_tasks(ACTOR, query='.*'))['items']] == ['literal .* text']
        for cursor in ('not-base64', 'e30', 'WzEsMl0'):
            with pytest.raises(HTTPException) as error: await service.list_tasks(ACTOR, cursor=cursor)
            assert error.value.status_code == 400
        saved = await service.get(tasks[0].task_id, ACTOR)
        view = service.view(saved)
        assert view['planResponse']['taskId'] == tasks[0].task_id
        assert view['planResponse']['question'] == question.question
        assert view['planResponse']['taskState'] == 'waiting_user'
        assert not view['canContinue']
        assert await db.executions.count_documents({}) == 0
        for change in ({'tenant_id': 8}, {'member_id': '20'}):
            with pytest.raises(HTTPException) as error: await service.get(tasks[0].task_id, dict(ACTOR, **change))
            assert error.value.status_code == 404
    asyncio.run(isolated(scenario))


def test_pending_planning_and_cancelled_task_have_non_executable_view():
    async def scenario(db):
        service = TaskLifecycle(db)
        started, release = asyncio.Event(), asyncio.Event()
        async def planner(request):
            started.set(); await release.wait()
            return TaskPlanResponse(type='plan_ready', confidence=1, plan=[])
        work = asyncio.create_task(service.plan(TaskRequest(goal='创建成员'), ACTOR, planner))
        await started.wait()
        record = await db.assistant_tasks.find_one({})
        view = service.view(record)
        assert view['planResponse']['type'] == 'task_state' and view['planResponse']['plan'] is None
        assert view['planResponse']['taskState'] == 'planning'
        await service.cancel(record['_id'], record['revision'], ACTOR)
        cancelled = service.view(await service.get(record['_id'], ACTOR))
        assert cancelled['planResponse']['taskState'] == 'cancelled' and cancelled['planResponse']['plan'] is None
        release.set()
        with pytest.raises(HTTPException): await work
        assert await db.executions.count_documents({}) == 0
    asyncio.run(isolated(scenario))


def test_unclaimed_created_task_can_continue_original_goal_after_expiry():
    async def scenario(db):
        service = TaskLifecycle(db)
        task_id = 'c'*32
        record = {'_id': task_id, 'tenant_id': 7, 'member_id': '19', 'goal': '建立原始成员',
            'status': 'created', 'revision': 0, 'history': [], 'response': None,
            'created_at': datetime.utcnow(), 'updated_at': datetime.utcnow()}
        await db.assistant_tasks.insert_one(record)
        assert not service.view(record)['canContinue']
        await db.assistant_tasks.update_one({'_id': task_id}, {'$set': {'created_at': datetime.utcnow()-timedelta(seconds=121)}})
        assert service.view(await service.get(task_id, ACTOR))['canContinue']
        original_get = service.get
        ready, reads = asyncio.Event(), 0
        async def read_together(task_id, actor):
            nonlocal reads
            value = await original_get(task_id, actor)
            if value['status'] == 'created':
                reads += 1
                if reads == 2: ready.set()
                await ready.wait()
            return value
        service.get = read_together
        results = await asyncio.gather(*(service.continue_task(task_id, 0, ACTOR, None, None) for _ in range(2)), return_exceptions=True)
        assert sum(isinstance(result, HTTPException) and result.status_code == 409 for result in results) == 1
        recovered = next(result for result in results if isinstance(result, dict))
        assert recovered['status'] == 'failed' and recovered['revision'] == 1
        planner = AsyncMock(return_value=TaskPlanResponse(type='clarification_needed', confidence=1, question='成员邮箱是什么？'))
        reply = await service.plan(TaskRequest(goal='请继续', taskId=task_id, taskRevision=1), ACTOR, planner)
        assert reply.task_goal == '建立原始成员' and reply.task_state == 'waiting_user'
        assert planner.await_args.args[0].goal == '建立原始成员'
        assert await db.executions.count_documents({}) == 0
    asyncio.run(isolated(scenario))
