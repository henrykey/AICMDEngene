"""Persist reviewed goals and reject late review answers in isolated Mongo."""
import asyncio
import json
import os
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated, ACTOR
from tests.test_plan_goal_review import GOAL, CREATE, ASSIGN, review, engine

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


def test_reviewed_missing_work_is_added_before_persistent_confirmation(monkeypatch):
    async def scenario(db):
        planner, _ = engine(monkeypatch, [review(False, [1]), review()], plan=[CREATE])
        planner._repair_draft_plan = AsyncMock(return_value={'plan': [CREATE, ASSIGN], 'confidence': 1, 'question': None})
        service = TaskLifecycle(db)
        async def plan(request):
            return await planner.plan_task(request, 7, '19', ACTOR['token'])
        result = await service.plan(TaskRequest(goal=GOAL), ACTOR, plan)
        saved = await service.get(result.task_id, ACTOR)
        assert saved['status'] == 'awaiting_confirmation' and saved['goal'] == GOAL
        assert len(saved['response']['plan']) == 2 and saved['response']['goalReview']['covered'] is True
        planner._repair_draft_plan.assert_awaited_once()
        assert service.view(saved)['planResponse']['goalReview']['requirements'][0]['steps'] == [1, 2]
        assert await db.executions.count_documents({}) == 0
    asyncio.run(isolated(scenario))


def test_review_question_reply_preserves_original_goal_and_review_context(monkeypatch):
    async def scenario(db):
        planner, llm = engine(monkeypatch, [review(False, [1], '请选择深圳还是上海的工程师角色？'),
            {'kind': 'business_information', 'already_answered': False, 'answer_turn': None, 'evidence': None}])
        service = TaskLifecycle(db)
        async def plan(request):
            return await planner.plan_task(request, 7, '19', ACTOR['token'])
        initial = await service.plan(TaskRequest(goal=GOAL), ACTOR, plan)
        assert initial.task_state == 'waiting_user' and not initial.plan
        llm.side_effect = [json.dumps({'plan': [CREATE, ASSIGN], 'confidence': 1}), json.dumps(review())]
        continued = await service.plan(TaskRequest(goal='深圳', taskId=initial.task_id, taskRevision=initial.task_revision), ACTOR, plan)
        assert continued.task_id == initial.task_id and continued.task_state == 'awaiting_confirmation'
        payload = json.loads(llm.await_args.kwargs['messages'][1]['content'])
        assert payload['goal'] == GOAL and '深圳' in payload['user_clarifications']
        assert await db.executions.count_documents({}) == 0
    asyncio.run(isolated(scenario))


def test_cancellation_during_review_discards_late_confirmable_proposal(monkeypatch):
    async def scenario(db):
        planner, llm = engine(monkeypatch, [])
        blocked, release = asyncio.Event(), asyncio.Event()
        async def generate(**kwargs):
            if 'Review coverage' in kwargs['messages'][0]['content']:
                blocked.set()
                await release.wait()
                return json.dumps(review())
            return json.dumps({'plan': [CREATE, ASSIGN], 'confidence': 1})
        llm.side_effect = generate
        service = TaskLifecycle(db)
        async def plan(request):
            return await planner.plan_task(request, 7, '19', ACTOR['token'])
        running = asyncio.create_task(service.plan(TaskRequest(goal=GOAL, requestId='d'*32), ACTOR, plan))
        await asyncio.wait_for(blocked.wait(), 2)
        saved = await db.assistant_tasks.find_one({'goal': GOAL})
        await service.cancel(saved['_id'], saved['revision'], ACTOR)
        release.set()
        with pytest.raises(HTTPException) as failure:
            await running
        assert failure.value.status_code == 409
        saved = await service.get(saved['_id'], ACTOR)
        assert saved['status'] == 'cancelled' and saved['response'] is None
        assert await db.executions.count_documents({}) == 0
    asyncio.run(isolated(scenario))


def test_negative_review_cannot_be_confirmed_even_with_inconsistent_saved_state(monkeypatch):
    async def scenario(db):
        planner, _ = engine(monkeypatch, [review()])
        service = TaskLifecycle(db)
        async def plan(request):
            return await planner.plan_task(request, 7, '19', ACTOR['token'])
        result = await service.plan(TaskRequest(goal=GOAL), ACTOR, plan)
        await db.assistant_tasks.update_one({'_id': result.task_id}, {'$set': {'response.goalReview': review(False, [1])}})
        executor = AsyncMock()
        with pytest.raises(HTTPException) as failure:
            await service.execute(result.task_id, result.task_revision, ACTOR, executor)
        assert failure.value.status_code == 409
        assert await db.executions.count_documents({}) == 0
        executor.execute.assert_not_awaited()
    asyncio.run(isolated(scenario))
