"""Finish omissions in the original goal while preserving completed writes."""
import asyncio
import os
from copy import deepcopy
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
GOAL = '建立工程师和经理两个岗位'
SECOND = dict(ROLE, id=ROLE['id']+1, name='经理')

def definition(row):
    return {'step': 1, 'description': '建立岗位', 'command': 'POST /v2/roles',
            'params': {'body': {key: value for key, value in row.items() if key != 'id'}}}

async def initial(db, monkeypatch, goal=GOAL, missing='建立经理岗位'):
    rows, writes = [], []
    async def execute(command, params, **kwargs):
        assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
        if command == 'GET /v2/orgs': return {'data': [ROOT, DEPT], 'meta': {'total': 2}}
        if command == 'GET /v2/roles': return {'data': deepcopy(rows), 'meta': {'total': len(rows)}}
        assert command == 'POST /v2/roles'
        row = ROLE if params['body']['name'] == ROLE['name'] else SECOND
        writes.append(deepcopy(params))
        rows.append(deepcopy(row))
        return deepcopy(row)
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
        SimpleNamespace(execute=execute, close=AsyncMock()))
    service, engine = TaskLifecycle(db), ExecutionEngine(db)
    task = await service.plan(TaskRequest(goal=goal), ACTOR, AsyncMock(return_value=TaskPlanResponse(
        type='plan_ready', confidence=1, plan=[definition(ROLE)])))
    start = await service.execute(task.task_id, task.task_revision, ACTOR, engine)
    saved = await wait_for_task(service, task.task_id, 'awaiting_verification')
    review = GoalCoverageReview(covered=False, requirements=[{'requirement': '建立工程师', 'steps': [1]}],
                               missing_requirements=[missing])
    await service.reverify(saved['_id'], saved['revision'], ACTOR,
        SimpleNamespace(review_completed_task=AsyncMock(return_value=review)), engine)
    return service, engine, await service.get(saved['_id'], ACTOR), start.execution_id, writes


def proposal(review=True, repeated=False):
    return TaskPlanResponse(type='plan_ready', confidence=1, plan=[definition(ROLE if repeated else SECOND)],
        goalReview={'covered': True, 'requirements': [{'requirement': '建立工程师', 'steps': [1]},
            {'requirement': '建立经理', 'steps': [2]}]} if review else None)


def test_goal_omission_successor_requires_confirmation_and_never_repeats_completed_write(monkeypatch):
    async def scenario(db):
        service, engine, saved, source, writes = await initial(db, monkeypatch)
        repair = AsyncMock(return_value=proposal())
        request = TaskRequest(goal='继续完成经理岗位', taskId=saved['_id'], taskRevision=saved['revision'], requestId='b'*32)
        fixed = await service.plan(request, ACTOR, AsyncMock(), repair_planner=repair)
        assert fixed.task_state == 'awaiting_confirmation' and len(fixed.plan) == 2
        assert len(writes) == 1 and await db.executions.count_documents({}) == 1
        assert repair.await_args.args[0].goal == GOAL
        assert repair.await_args.args[1]['missing_requirements'] == ['建立经理岗位']
        assert repair.await_args.args[1]['remaining'] == []
        assert (await service.plan(request, ACTOR, AsyncMock(), repair_planner=repair)).task_revision == fixed.task_revision
        repair.assert_awaited_once()
        started = await service.execute(saved['_id'], fixed.task_revision, ACTOR, engine)
        done = await wait_for_task(service, saved['_id'], 'completed')
        assert started.execution_id != source and len(writes) == 2
        assert [row['body']['name'] for row in writes] == [ROLE['name'], SECOND['name']]
        assert done['goal'] == GOAL and done['verification']['goal']['status'] == 'verified'
        steps = await engine.repository.get_steps(started.execution_id)
        assert steps[0].source_step_id
        assert await db.executions.count_documents({}) == 2
    asyncio.run(isolated(scenario))


def test_goal_omission_can_ask_then_resume_same_task_after_restart(monkeypatch):
    async def scenario(db):
        service, engine, saved, _, writes = await initial(db, monkeypatch)
        question = TaskPlanResponse(type='clarification_needed', confidence=1, question='经理岗位编制是多少？')
        waiting = await service.plan(TaskRequest(goal='补齐遗漏', taskId=saved['_id'], taskRevision=saved['revision']),
            ACTOR, AsyncMock(), repair_planner=AsyncMock(return_value=question))
        assert waiting.task_state == 'waiting_user' and len(writes) == 1
        repair = AsyncMock(return_value=proposal())
        fixed = await TaskLifecycle(db).plan(TaskRequest(goal='按原文件编制', taskId=saved['_id'], taskRevision=waiting.task_revision),
            ACTOR, AsyncMock(), repair_planner=repair)
        assert fixed.task_state == 'awaiting_confirmation' and len(writes) == 1
        assert repair.await_args.args[1]['missing_requirements'] == ['建立经理岗位']
        assert repair.await_args.args[0].goal == GOAL
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('review,repeated', [(False, False), (True, True)])
def test_goal_completion_requires_review_and_rejects_duplicate_prefix(monkeypatch, review, repeated):
    async def scenario(db):
        service, engine, saved, _, writes = await initial(db, monkeypatch)
        fixed = await service.plan(TaskRequest(goal='补齐遗漏', taskId=saved['_id'], taskRevision=saved['revision']),
            ACTOR, AsyncMock(), repair_planner=AsyncMock(return_value=proposal(review, repeated)))
        assert fixed.task_state != 'awaiting_confirmation' and not fixed.plan
        assert len(writes) == 1
        with pytest.raises(HTTPException): await service.execute(saved['_id'], fixed.task_revision, ACTOR, engine)
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('guard', ['tenant', 'member', 'stale', 'no_review', 'extra', 'cancel', 'binding'])
def test_unreviewed_or_unauthorized_completion_cannot_plan(monkeypatch, guard):
    async def scenario(db):
        service, engine, saved, source, writes = await initial(db, monkeypatch)
        actor, revision = dict(ACTOR), saved['revision']
        if guard == 'tenant': actor['tenant_id'] = 8
        if guard == 'member': actor['member_id'] = '20'
        if guard == 'stale': revision -= 1
        changes = {}
        if guard == 'no_review': changes['response.goalReview'] = None
        if guard == 'extra': changes['response.goalReview.unrequested_steps'] = [1]
        if guard == 'cancel': changes['cancel_requested'] = True
        if guard == 'binding': changes['confirmed_revision'] = 999
        if changes: await db.assistant_tasks.update_one({'_id': saved['_id']}, {'$set': changes})
        planner = AsyncMock()
        with pytest.raises(HTTPException) as error:
            await service.plan(TaskRequest(goal='补齐遗漏', taskId=saved['_id'], taskRevision=revision),
                actor, AsyncMock(), repair_planner=planner)
        assert error.value.status_code == (404 if guard in {'tenant', 'member'} else 409)
        planner.assert_not_awaited()
        assert len(writes) == 1 and not (await engine.repository.get_execution(source)).repair_sealed
    asyncio.run(isolated(scenario))
