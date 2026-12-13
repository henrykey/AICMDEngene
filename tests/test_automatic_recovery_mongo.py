"""Bounded automatic planning, real isolated Mongo and simulated business/model."""
import asyncio
from datetime import datetime, timedelta
from fastapi import HTTPException
from types import SimpleNamespace
from unittest.mock import AsyncMock
import os

import pytest
from src.models.models import GoalCoverageReview, TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle, MEMBERSHIP_CHAT_TIMEOUT_SECONDS
from tests.test_execution_recovery_mongo import isolated, ACTOR, PLAN, http_error

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')
READ = {'step': 1, 'command': 'GET /v2/members', 'description': '重新定位成员',
        'params': {'query': {'keyword': 'test-member', 'page_size': 20}}}


async def settled(service, task_id, state):
    for _ in range(300):
        task = await service.get(task_id, ACTOR)
        if task['status'] == state: return task
        await asyncio.sleep(.01)
    raise AssertionError(f'Expected {state}, got {task["status"]}')


async def environment(db, monkeypatch, repair, code=404, plan=PLAN, write_timeout=False):
    calls = []
    async def execute(command, **kwargs):
        calls.append(command)
        if command == 'POST /v2/members':
            if write_timeout: raise TimeoutError('simulated unknown write')
            return {'id': 41}
        if command == 'GET /v2/members/{id}': raise http_error(code)
        if command == 'GET /v2/members': return {'data': [{'id': 41, 'username': 'test-member'}], 'meta': {'total': 1}}
        if command.startswith('GET '): raise http_error(code)
        raise AssertionError(command)
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
    engine, service = ExecutionEngine(db, planning_engine=repair), TaskLifecycle(db)
    task = await service.plan(TaskRequest(goal='建立成员并读取资料'), ACTOR, AsyncMock(return_value=plan))
    start = await service.execute(task.task_id, 1, ACTOR, engine)
    return service, engine, task.task_id, start.execution_id, calls


def test_read_only_alternative_automatically_continues_without_recreating_member(monkeypatch):
    async def scenario(db):
        from src.services.planning_engine import PlanningEngine
        planner = PlanningEngine.__new__(PlanningEngine)
        planner.repair_plan = AsyncMock(return_value={'confidence': 1, 'question': None, 'plan': [READ], 'plan_description': '重新读取成员资料'})
        planner._review_goal_coverage = AsyncMock(return_value=GoalCoverageReview(covered=True, requirements=[{'requirement': '保留创建并核对资料', 'steps': [1, 2]}]))
        planner.repair_task = AsyncMock(wraps=planner.repair_task)
        service, engine, task_id, source, calls = await environment(db, monkeypatch, planner)
        task = await settled(service, task_id, 'awaiting_verification')
        assert calls.count('POST /v2/members') == 1
        assert calls.count('GET /v2/members/{id}') == 1 and calls.count('GET /v2/members') == 1
        assert task['execution_id'] != source and task['repair_count'] == 1
        assert task['recovery']['action'] == 'continuing_reads'
        assert task['response']['userPlan']['steps'] == ['重新定位成员']
        assert '自动' in task['response']['userPlan']['nextAction']
        assert task['automatic_source_execution_id'] == source
        planner.repair_task.assert_awaited_once()
        detail = await engine.get_execution(source, tenant_id=7, user_id='19')
        assert detail.successor_execution_id == task['execution_id']
        assert detail.current_task_revision == task['revision']
        assert ACTOR['token'] not in str(await db.assistant_tasks.find_one({'_id': task_id}))
    asyncio.run(isolated(scenario))


def test_automatic_clarification_preserves_task_and_does_not_execute_draft(monkeypatch):
    async def scenario(db):
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=TaskPlanResponse(type='clarification_needed',
            confidence=.9, question='请选择研发部的具体办公地点', plan=[READ])))
        service, engine, task_id, source, calls = await environment(db, monkeypatch, planner)
        task = await settled(service, task_id, 'waiting_user')
        assert task['execution_id'] == source and task['response']['plan'] is None
        assert task['goal'] == '建立成员并读取资料'
        assert task['recovery']['action'] == 'waiting_user'
        assert calls == ['POST /v2/members', 'GET /v2/members/{id}']
        detail = await engine.get_execution(source, tenant_id=7, user_id='19')
        assert detail.task_response['question'] == '请选择研发部的具体办公地点'
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('code', [401, 403, 503])
def test_permission_or_exhausted_retries_never_invoke_repair_model(monkeypatch, code):
    async def scenario(db):
        planner = SimpleNamespace(repair_task=AsyncMock())
        service, _, task_id, _, calls = await environment(db, monkeypatch, planner, code)
        task = await settled(service, task_id, 'partial')
        # A partial result can precede the final automatic decision.
        for _ in range(200):
            task = await service.get(task_id, ACTOR)
            if task.get('recovery', {}).get('action') == 'stopped': break
            await asyncio.sleep(.01)
        assert task['recovery']['action'] == 'stopped'
        planner.repair_task.assert_not_awaited()
        assert calls.count('POST /v2/members') == 1
        assert calls.count('GET /v2/members/{id}') == (1 if code in {401, 403} else 3)
    asyncio.run(isolated(scenario))


def test_same_failure_after_automatic_read_repair_stops_instead_of_looping(monkeypatch):
    async def scenario(db):
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1,
            plan=[PLAN.plan[1]])))
        service, _, task_id, _, calls = await environment(db, monkeypatch, planner)
        for _ in range(300):
            task = await service.get(task_id, ACTOR)
            if task.get('recovery', {}).get('reason') == 'repeated_failure': break
            await asyncio.sleep(.01)
        assert task['recovery']['reason'] == 'repeated_failure'
        assert task['status'] == 'partial'
        planner.repair_task.assert_awaited_once()
        assert calls.count('POST /v2/members') == 1 and calls.count('GET /v2/members/{id}') == 2
    asyncio.run(isolated(scenario))


def test_repaired_write_waits_for_confirmation(monkeypatch):
    async def scenario(db):
        original = PLAN.model_copy(deep=True)
        role = {'step': 3, 'command': 'POST /v2/members/{id}/roles', 'description': 'role',
                'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}}
        original.plan.append(type(original.plan[0])(**role))
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1,
            plan=[READ, role])))
        service, _, task_id, source, calls = await environment(db, monkeypatch, planner, plan=original)
        task = await settled(service, task_id, 'awaiting_confirmation')
        assert task['execution_id'] == source and len(task['response']['plan']) == 3
        assert task['recovery']['action'] == 'awaiting_confirmation'
        assert await db.executions.count_documents({}) == 1
        assert calls == ['POST /v2/members', 'GET /v2/members/{id}']
    asyncio.run(isolated(scenario))


def test_unknown_write_never_calls_automatic_planner(monkeypatch):
    async def scenario(db):
        planner = SimpleNamespace(repair_task=AsyncMock())
        service, _, task_id, _, calls = await environment(db, monkeypatch, planner, write_timeout=True)
        await settled(service, task_id, 'needs_review')
        planner.repair_task.assert_not_awaited()
        assert calls == ['POST /v2/members']
    asyncio.run(isolated(scenario))


def test_cancel_during_automatic_planning_discards_late_answer_and_stops(monkeypatch):
    async def scenario(db):
        entered, release = asyncio.Event(), asyncio.Event()
        async def repair(*args):
            entered.set(); await release.wait()
            return TaskPlanResponse(type='plan_ready', confidence=1, plan=[READ])
        planner = SimpleNamespace(repair_task=AsyncMock(side_effect=repair))
        service, _, task_id, _, calls = await environment(db, monkeypatch, planner)
        await entered.wait()
        task = await service.get(task_id, ACTOR)
        await service.cancel(task_id, task['revision'], ACTOR)
        release.set()
        for _ in range(200):
            pending = [t for t in asyncio.all_tasks() if t.get_coro().__qualname__ == 'ExecutionEngine._execute_plan_async']
            if not pending: break
            await asyncio.sleep(.01)
        saved = await service.get(task_id, ACTOR)
        assert saved['status'] == 'cancelled' and saved['response'] is None
        assert calls == ['POST /v2/members', 'GET /v2/members/{id}']
        planner.repair_task.assert_awaited_once()
    asyncio.run(isolated(scenario))


def test_two_distinct_automatic_adjustments_exhaust_plan_budget(monkeypatch):
    async def scenario(db):
        planner = SimpleNamespace(repair_task=AsyncMock(side_effect=[TaskPlanResponse(type='plan_ready', confidence=1,
            plan=[{'step': 1, 'command': command, 'description': 'lookup', 'params': {}}])
            for command in ['GET /v2/roles', 'GET /v2/orgs']]))
        service, _, task_id, _, calls = await environment(db, monkeypatch, planner)
        for _ in range(400):
            task = await service.get(task_id, ACTOR)
            if task.get('recovery', {}).get('reason') == 'budget': break
            await asyncio.sleep(.01)
        assert task['recovery']['reason'] == 'budget' and task['repair_count'] == 2
        assert planner.repair_task.await_count == 2
        assert calls.count('POST /v2/members') == 1
        assert await db.executions.count_documents({}) == 3
    asyncio.run(isolated(scenario))


def test_expired_recovery_is_claimed_with_current_identity_after_recreation(monkeypatch):
    async def scenario(db):
        service, engine, task_id, source, calls = await environment(db, monkeypatch, None)
        task = await settled(service, task_id, 'partial')
        await db.assistant_tasks.update_one({'_id': task_id}, {'$set': {'status': 'recovering',
            'recovery_lease_until': datetime.utcnow() + timedelta(seconds=60)}})
        planner = SimpleNamespace(repair_task=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1, plan=[READ])))
        recreated = TaskLifecycle(db)
        with pytest.raises(HTTPException):
            await recreated.continue_task(task_id, task['revision'], ACTOR, planner, engine)
        with pytest.raises(HTTPException) as foreign:
            await recreated.continue_task(task_id, task['revision'], dict(ACTOR, tenant_id=8), planner, engine)
        assert foreign.value.status_code == 404
        await db.assistant_tasks.update_one({'_id': task_id}, {'$set': {'recovery_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        detail = await engine.get_execution(source, tenant_id=7, user_id='19')
        assert detail.can_continue_task
        await recreated.continue_task(task_id, task['revision'], ACTOR, planner, engine)
        await settled(recreated, task_id, 'awaiting_verification')
        assert calls.count('POST /v2/members') == 1
        planner.repair_task.assert_awaited_once()
    asyncio.run(isolated(scenario))


def test_expired_planner_is_fenced_and_user_can_continue_original_goal(monkeypatch):
    async def scenario(db):
        service = TaskLifecycle(db)
        entered, release = asyncio.Event(), asyncio.Event()
        async def plan(request):
            entered.set(); await release.wait(); return PLAN
        original = asyncio.create_task(service.plan(TaskRequest(goal='建立成员'), ACTOR, plan))
        await entered.wait()
        task = await db.assistant_tasks.find_one({})
        await db.assistant_tasks.update_one({'_id': task['_id']}, {'$set': {'planning_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        recovered = await TaskLifecycle(db).continue_task(task['_id'], task['revision'], ACTOR, None, None)
        assert recovered['status'] == 'failed' and recovered['revision'] == task['revision']+1
        release.set()
        with pytest.raises(HTTPException) as stale: await original
        assert stale.value.status_code == 409
        planner = AsyncMock(return_value=PLAN)
        reply = await service.plan(TaskRequest(goal='请继续', taskId=task['_id'], taskRevision=recovered['revision']), ACTOR, planner)
        assert reply.task_goal == '建立成员' and reply.task_state == 'awaiting_confirmation'
        assert planner.await_args.args[0].goal == '建立成员'
    asyncio.run(isolated(scenario))


def test_automatic_model_timeout_returns_saved_failure_without_writes(monkeypatch):
    async def scenario(db):
        real_wait = asyncio.wait_for
        async def test_wait(awaitable, timeout):
            return await real_wait(awaitable, .05 if timeout == MEMBERSHIP_CHAT_TIMEOUT_SECONDS else timeout)
        monkeypatch.setattr('src.services.task_lifecycle.asyncio.wait_for', test_wait)
        finished = asyncio.Event()
        async def repair(*args):
            try: await asyncio.Event().wait()
            finally: finished.set()
        planner = SimpleNamespace(repair_task=AsyncMock(side_effect=repair))
        service, _, task_id, _, calls = await environment(db, monkeypatch, planner)
        task = await settled(service, task_id, 'failed')
        assert task['response']['type'] == 'planning_failed' and finished.is_set()
        assert calls == ['POST /v2/members', 'GET /v2/members/{id}']
    asyncio.run(isolated(scenario))


def test_saved_automatic_read_plan_can_start_after_interruption(monkeypatch):
    async def scenario(db):
        service, engine, task_id, source, calls = await environment(db, monkeypatch, None)
        task = await settled(service, task_id, 'partial')
        fixed = await service.plan(TaskRequest(goal='自动核对剩余资料', taskId=task_id, taskRevision=task['revision']),
            ACTOR, None, automatic=True, failure_fingerprint='test',
            repair_planner=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1, plan=[READ])))
        assert fixed.auto_continue and fixed.execution_id == source
        detail = await engine.get_execution(source, tenant_id=7, user_id='19')
        assert detail.task_response['autoContinue'] and not detail.can_continue_task
        await db.assistant_tasks.update_one({'_id': task_id}, {'$set': {'automatic_execution_lease_until': datetime.utcnow()-timedelta(seconds=1)}})
        await TaskLifecycle(db).continue_task(task_id, fixed.task_revision, ACTOR, None, engine)
        saved = await settled(service, task_id, 'awaiting_verification')
        assert saved['execution_id'] != source
        assert calls.count('POST /v2/members') == 1 and calls.count('GET /v2/members') == 1
    asyncio.run(isolated(scenario))


@pytest.mark.parametrize('cancelled', [False, True])
def test_reserved_execution_without_row_is_readable_and_recovered_exactly_once(monkeypatch, cancelled):
    async def scenario(db):
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        client = SimpleNamespace(execute=AsyncMock(return_value={'id': 41}), close=AsyncMock())
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: client)
        task = await service.plan(TaskRequest(goal='创建成员并读取'), ACTOR, AsyncMock(return_value=PLAN))
        with pytest.raises(RuntimeError):
            await service.execute(task.task_id, 1, ACTOR,
                SimpleNamespace(execute_plan=AsyncMock(side_effect=RuntimeError('simulated interruption'))))
        record = await service.get(task.task_id, ACTOR)
        reserved = record['execution_id']
        detail = await engine.get_execution(reserved, tenant_id=7, user_id='19')
        assert detail.status == 'queued' and not detail.can_resume and not detail.can_continue_task
        assert await db.executions.count_documents({}) == 0
        assert await engine.get_execution(reserved, tenant_id=8, user_id='19') is None
        if cancelled:
            await service.cancel(task.task_id, record['revision'], ACTOR)
            record = await service.get(task.task_id, ACTOR)
        await db.assistant_tasks.update_one({'_id': task.task_id}, {'$set': {'execution_reservation_until': datetime.utcnow()-timedelta(seconds=1)}})
        results = await asyncio.gather(*(TaskLifecycle(db).continue_task(task.task_id, record['revision'], ACTOR, None, engine)
            for _ in range(3)), return_exceptions=True)
        assert any(not isinstance(result, Exception) for result in results)
        await settled(service, task.task_id, 'cancelled' if cancelled else 'awaiting_verification')
        assert await db.executions.count_documents({}) == 1
        assert (await service.get(task.task_id, ACTOR))['execution_id'] == reserved
        assert client.execute.await_count == (0 if cancelled else 2)
    asyncio.run(isolated(scenario))


def test_automatic_repair_deadline_reuses_model_budget_and_claim_has_margin(monkeypatch):
    async def scenario(db):
        observed = {}
        real_wait = asyncio.wait_for
        async def repair(*args, **kwargs):
            record = await db.assistant_tasks.find_one({'status': 'planning'})
            observed['lease_seconds'] = (record['planning_lease_until'] - datetime.utcnow()).total_seconds()
            return TaskPlanResponse(type='clarification_needed', confidence=1, question='请选择部门')
        async def watch(awaitable, timeout):
            if getattr(getattr(awaitable, 'cr_code', None), 'co_name', None) == 'repair':
                observed['timeout'] = timeout
            return await real_wait(awaitable, timeout)
        monkeypatch.setattr('src.services.task_lifecycle.asyncio.wait_for', watch)
        planner = SimpleNamespace(repair_task=repair)
        service, _, task_id, _, _ = await environment(db, monkeypatch, planner)
        await settled(service, task_id, 'waiting_user')
        expected = MEMBERSHIP_CHAT_TIMEOUT_SECONDS
        assert observed['timeout'] == expected
        assert observed['lease_seconds'] >= expected + 29
    asyncio.run(isolated(scenario))


def test_automatic_repair_refreshes_configured_budget_without_replaying_write(monkeypatch):
    async def scenario(db):
        observed = {}
        async def repair(*args):
            row = await db.assistant_tasks.find_one({'status': 'planning'})
            observed['budget'] = row['planning_timeout_seconds']
            observed['lease'] = (row['planning_lease_until'] - datetime.utcnow()).total_seconds()
            return TaskPlanResponse(type='clarification_needed', confidence=1, question='请选择部门')
        resolver = AsyncMock(return_value=1230)
        planner = SimpleNamespace(repair_task=repair, planning_timeout_resolver=resolver)
        service, engine, task_id, source, calls = await environment(db, monkeypatch, planner)
        task = await settled(service, task_id, 'waiting_user')
        assert observed['budget'] == 1230 and observed['lease'] >= 1259
        resolver.assert_awaited_once_with(ACTOR['tenant_id'], ACTOR['member_id'], ACTOR['token'])
        assert task['execution_id'] == source and task['repair_count'] == 1
        assert calls.count('POST /v2/members') == 1
        detail = await engine.get_execution(source, tenant_id=ACTOR['tenant_id'], user_id=ACTOR['member_id'])
        assert detail.repair_timeout_seconds == 1230
    asyncio.run(isolated(scenario))
