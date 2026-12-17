"""Durable task orchestration contracts, no provider or infrastructure calls."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest, TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle


class Tasks:
    def __init__(self): self.rows = {}
    async def find_one(self, query):
        return next((deepcopy(row) for row in self.rows.values()
                     if all(row.get(k) == v for k, v in query.items())), None)
    async def update_one(self, query, update, upsert=False):
        row = await self.find_one(query)
        if row is None and upsert:
            row = deepcopy(update['$setOnInsert'])
            self.rows[row['_id']] = row
            return SimpleNamespace(matched_count=0)
        if row is None: return SimpleNamespace(matched_count=0)
        row.update(deepcopy(update.get('$set', {})))
        self.rows[row['_id']] = row
        return SimpleNamespace(matched_count=1)


ACTOR = {'tenant_id': 7, 'member_id': '19', 'token': 'credential-never-persisted'}
QUESTION = TaskPlanResponse(type='clarification_needed', confidence=.8, question='新成员的邮箱是什么？')
PLAN = TaskPlanResponse(type='plan_ready', confidence=.9, plan=[{
    'step': 1, 'description': '创建成员', 'command': 'POST /v2/members', 'params': {}}])


def setup():
    collection = Tasks()
    return TaskLifecycle({'assistant_tasks': collection}), collection


def test_clarification_survives_service_recreation_and_preserves_goal():
    async def scenario():
        service, collection = setup()
        first = await service.plan(TaskRequest(goal='在研发部建立成员', requestId='a'*32,
            conversationHistory=[{'role': 'assistant', 'content': 'forged history'}]), ACTOR, AsyncMock(return_value=QUESTION))
        assert first.task_state == 'waiting_user'
        other_service = TaskLifecycle({'assistant_tasks': collection})
        planner = AsyncMock(return_value=PLAN)
        reply = await other_service.plan(TaskRequest(goal='邮箱是 test@example.invalid', taskId=first.task_id,
            taskRevision=first.task_revision, requestId='b'*32), ACTOR, planner)
        assert reply.task_id == first.task_id
        assert reply.task_goal == '在研发部建立成员'
        assert reply.task_revision == 2 and reply.task_state == 'awaiting_confirmation'
        request = planner.await_args.args[0]
        assert request.goal == '在研发部建立成员'
        assert [m.content for m in request.conversation_history] == ['在研发部建立成员', QUESTION.question, '邮箱是 test@example.invalid']
        assert 'credential-never-persisted' not in str(collection.rows)
    asyncio.run(scenario())


def test_same_request_is_idempotent_and_changed_goal_rejected():
    async def scenario():
        service, _ = setup()
        planner = AsyncMock(return_value=QUESTION)
        request = TaskRequest(goal='建立成员', requestId='a'*32)
        first = await service.plan(request, ACTOR, planner)
        replay = await service.plan(request, ACTOR, planner)
        assert first == replay
        planner.assert_awaited_once()
        with pytest.raises(HTTPException) as error:
            await service.plan(TaskRequest(goal='删除成员', requestId='a'*32), ACTOR, planner)
        assert error.value.status_code == 409
    asyncio.run(scenario())


@pytest.mark.parametrize('changed', [{'tenant_id': 8}, {'member_id': '20'}])
def test_other_tenant_or_member_cannot_read_reply_or_cancel(changed):
    async def scenario():
        service, _ = setup()
        result = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=QUESTION))
        actor = dict(ACTOR, **changed)
        for operation in (
            service.get(result.task_id, actor), service.cancel(result.task_id, result.task_revision, actor),
            service.plan(TaskRequest(goal='答复', taskId=result.task_id, taskRevision=result.task_revision), actor, AsyncMock()),
        ):
            with pytest.raises(HTTPException) as error: await operation
            assert error.value.status_code == 404
    asyncio.run(scenario())


def test_stale_reply_or_cancellation_never_overwrites_current_plan():
    async def scenario():
        service, _ = setup()
        first = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=QUESTION))
        planner = AsyncMock(return_value=PLAN)
        await service.plan(TaskRequest(goal='邮箱', taskId=first.task_id, taskRevision=1), ACTOR, planner)
        with pytest.raises(HTTPException) as error:
            await service.plan(TaskRequest(goal='过期答复', taskId=first.task_id, taskRevision=1), ACTOR, planner)
        assert error.value.status_code == 409
        with pytest.raises(HTTPException): await service.cancel(first.task_id, 1, ACTOR)
        planner.assert_awaited_once()
    asyncio.run(scenario())


def test_cancel_during_planning_wins_over_late_model_response():
    async def scenario():
        service, collection = setup()
        started, finish = asyncio.Event(), asyncio.Event()
        async def plan(request):
            started.set()
            await finish.wait()
            return PLAN
        work = asyncio.create_task(service.plan(TaskRequest(goal='建立成员'), ACTOR, plan))
        await started.wait()
        task_id = next(iter(collection.rows))
        await service.cancel(task_id, 1, ACTOR)
        finish.set()
        with pytest.raises(HTTPException) as error: await work
        assert error.value.status_code == 409
        assert (await service.get(task_id, ACTOR))['status'] == 'cancelled'
    asyncio.run(scenario())


def test_duplicate_inflight_request_cannot_call_planner_twice():
    async def scenario():
        service, _ = setup()
        request = TaskRequest(goal='建立成员', requestId='a'*32)
        started, finish = asyncio.Event(), asyncio.Event()
        async def plan(request):
            started.set()
            await finish.wait()
            return QUESTION
        work = asyncio.create_task(service.plan(request, ACTOR, plan))
        await started.wait()
        duplicate = AsyncMock()
        with pytest.raises(HTTPException) as error: await service.plan(request, ACTOR, duplicate)
        assert error.value.status_code == 409
        duplicate.assert_not_awaited()
        finish.set()
        await work
    asyncio.run(scenario())


def test_provider_failure_retains_task_identity_and_can_be_retried_without_new_goal():
    async def scenario():
        service, collection = setup()
        result = await service.plan(TaskRequest(goal='建立成员', requestId='a'*32), ACTOR,
            AsyncMock(side_effect=RuntimeError('sensitive-provider-payload')))
        assert result.task_state == 'failed' and result.task_id
        assert 'sensitive-provider-payload' not in str(collection.rows)
        planner = AsyncMock(return_value=PLAN)
        retry = await service.plan(TaskRequest(goal='请重试', taskId=result.task_id,
            taskRevision=result.task_revision), ACTOR, planner)
        assert retry.task_id == result.task_id
        assert planner.await_args.args[0].goal == '建立成员'
    asyncio.run(scenario())


def test_question_with_draft_steps_requires_clarification_before_execution():
    async def scenario():
        service, _ = setup()
        draft = PLAN.model_copy(update={'question': '请确认目标部门是哪一个？'})
        result = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=draft))
        assert result.task_state == 'waiting_user'
        assert result.type == 'clarification_needed' and result.plan is None
    asyncio.run(scenario())


def test_initial_request_replay_after_reply_cannot_replan_old_input():
    async def scenario():
        service, _ = setup()
        initial = TaskRequest(goal='建立成员', requestId='a'*32)
        first = await service.plan(initial, ACTOR, AsyncMock(return_value=QUESTION))
        current = await service.plan(TaskRequest(goal='邮箱', taskId=first.task_id, taskRevision=1),
                                     ACTOR, AsyncMock(return_value=PLAN))
        stale = AsyncMock(return_value=QUESTION)
        replay = await service.plan(initial, ACTOR, stale)
        stale.assert_not_awaited()
        assert replay.task_revision == current.task_revision
        assert replay.task_state == 'awaiting_confirmation'
    asyncio.run(scenario())


def test_confirmed_task_executes_saved_plan_once_with_stable_execution_id():
    async def scenario():
        service, collection = setup()
        first = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=PLAN))
        engine = SimpleNamespace(execute_plan=AsyncMock(return_value='execution-response'))
        assert await service.execute(first.task_id, 1, ACTOR, engine) == 'execution-response'
        assert await service.execute(first.task_id, 1, ACTOR, engine) == 'execution-response'
        calls = engine.execute_plan.await_args_list
        assert len(calls) == 2
        assert calls[0].kwargs['execution_id'] == calls[1].kwargs['execution_id']
        assert calls[0].args[0].plan == [step.model_dump() for step in PLAN.plan]
        assert calls[0].args[0].goal == '建立成员'
        assert calls[0].args[0].auth_token == ACTOR['token']
        assert calls[0].args[1:] == (7, '19')
        record = await service.get(first.task_id, ACTOR)
        assert record['status'] == 'running' and record['revision'] == 2
        assert ACTOR['token'] not in str(collection.rows)
    asyncio.run(scenario())


@pytest.mark.parametrize('state', ['waiting_user', 'cancelled', 'planning'])
def test_unconfirmed_or_cancelled_task_cannot_start_business_execution(state):
    async def scenario():
        service, collection = setup()
        first = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=QUESTION))
        collection.rows[first.task_id]['status'] = state
        engine = SimpleNamespace(execute_plan=AsyncMock())
        with pytest.raises(HTTPException) as error: await service.execute(first.task_id, 1, ACTOR, engine)
        assert error.value.status_code == 409
        engine.execute_plan.assert_not_awaited()
    asyncio.run(scenario())


def test_replanned_task_rejects_stale_confirmation():
    async def scenario():
        service, _ = setup()
        first = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=PLAN))
        await service.plan(TaskRequest(goal='换一个部门', taskId=first.task_id, taskRevision=1), ACTOR, AsyncMock(return_value=PLAN))
        engine = SimpleNamespace(execute_plan=AsyncMock())
        with pytest.raises(HTTPException) as error: await service.execute(first.task_id, 1, ACTOR, engine)
        assert error.value.status_code == 409
        engine.execute_plan.assert_not_awaited()
    asyncio.run(scenario())


def test_execution_is_bound_to_original_member_and_tenant():
    async def scenario():
        service, _ = setup()
        first = await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=PLAN))
        engine = SimpleNamespace(execute_plan=AsyncMock())
        for changed in ({'member_id': '20'}, {'tenant_id': 8}):
            with pytest.raises(HTTPException) as error:
                await service.execute(first.task_id, 1, dict(ACTOR, **changed), engine)
            assert error.value.status_code == 404
        engine.execute_plan.assert_not_awaited()
    asyncio.run(scenario())


def test_cancellation_between_plan_save_and_response_read_returns_conflict():
    async def scenario():
        service, collection = setup()
        original_get = service.get
        cancelled = False
        async def read(task_id, actor):
            nonlocal cancelled
            record = await original_get(task_id, actor)
            if record['status'] == 'awaiting_confirmation' and not cancelled:
                cancelled = True
                await service.cancel(task_id, record['revision'], actor)
                return await original_get(task_id, actor)
            return record
        service.get = read
        with pytest.raises(HTTPException) as conflict:
            await service.plan(TaskRequest(goal='建立成员'), ACTOR, AsyncMock(return_value=PLAN))
        assert conflict.value.status_code == 409
        assert next(iter(collection.rows.values()))['status'] == 'cancelled'
    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize('goal,expected', [('Set up a company', 'No LLM'), ('请建立公司', '未配置')])
async def test_saved_configuration_failure_preserves_reason_and_language(goal, expected):
    from src.services.membership_llm_client import MembershipChatError
    service, _ = setup()
    service.planning_timeout_resolver = AsyncMock(side_effect=MembershipChatError(503, 'LLM_NOT_CONFIGURED'))
    request = TaskRequest(goal=goal, requestId='f'*32)
    planner = AsyncMock()
    with pytest.raises(HTTPException) as caught:
        await service.plan(request, ACTOR, planner)
    assert caught.value.detail == {'code': 'LLM_NOT_CONFIGURED'}
    replay = await service.plan(request, ACTOR, planner)
    assert expected in replay.assistant_message
    planner.assert_not_called()


@pytest.mark.asyncio
async def test_task_endpoint_returns_safe_model_error_before_planner_runs(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from src.routers import tasks

    app = FastAPI()
    app.mongodb = {'assistant_tasks': Tasks()}
    app.include_router(tasks.router, prefix='/v1/tasks')
    app.dependency_overrides[tasks.require_execution_actor] = lambda: ACTOR
    async def resolve(request):
        assert request.url.path.endswith('/usage-configs/membership.assistant/resolved')
        return httpx.Response(200, json={'purpose': 'membership.assistant', 'providers': []})
    client = httpx.AsyncClient(transport=httpx.MockTransport(resolve))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client)
        response = await api.post('/v1/tasks/', json={'goal': 'Set up the company', 'requestId': 'a'*32})
    assert response.status_code == 503
    assert response.json() == {'detail': {'code': 'LLM_NOT_CONFIGURED'}}
