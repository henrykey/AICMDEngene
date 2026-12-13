"""Configured model budgets and durable task deadlines; no provider/business calls."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest, TaskPlanResponse
from src.services.membership_llm_client import MembershipLLMClient
from src.services.task_lifecycle import TaskLifecycle
from tests.test_task_lifecycle import Tasks


@pytest.mark.asyncio
async def test_adapter_waits_for_configured_fallback_chain_with_same_actor(monkeypatch):
    requests = []
    async def send(request):
        requests.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json={'purpose': 'membership.assistant', 'providers': [
                {'timeout': 600}, {'timeout': 300}, {'timeout': 300}]})
        return httpx.Response(200, json={'schemaValid': True, 'output': {'ok': True}})
    original = httpx.AsyncClient
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient',
        lambda **kwargs: original(transport=httpx.MockTransport(send), **kwargs))
    client = MembershipLLMClient()
    with client.request_scope(1, '19', 'private-token'):
        await client.generate_response([], response_format={'type': 'json_object'})
    assert [(r.method, r.url.path) for r in requests] == [
        ('GET', '/v2/llm/usage-configs/membership.assistant/resolved'),
        ('POST', '/v2/documents/llm/structured-complete')]
    assert requests[1].extensions['timeout']['read'] == 1230
    for request in requests:
        assert request.headers['X-Tenant-ID'] == '1'
        assert request.headers['X-User-ID'] == '19'
        assert request.headers['Authorization'] == 'Bearer private-token'


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body', [(403, {'secret': 'private'}), (200, {'purpose': 'chat', 'providers': [{'timeout': 600}]}),
    (200, {'purpose': 'docintel.chat', 'providers': [{'timeout': 600}]}),
    (200, {'purpose': 'membership.assistant', 'providers': []}),
    (200, {'purpose': 'membership.assistant', 'providers': [{'timeout': -1}]}),
    (200, {'purpose': 'membership.assistant', 'providers': [{'timeout': True}]})])
async def test_unavailable_or_invalid_budget_never_dispatches_model(monkeypatch, status, body):
    requests = []
    def send(request):
        requests.append(request)
        return httpx.Response(status, json=body)
    original = httpx.AsyncClient
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient',
        lambda **kwargs: original(transport=httpx.MockTransport(send), **kwargs))
    client = MembershipLLMClient()
    with client.request_scope(1, '19', 'private-token'), pytest.raises(HTTPException) as error:
        await client.generate_response([], response_format={'type': 'json_object'})
    assert [r.method for r in requests] == ['GET']
    assert error.value.status_code == (403 if status == 403 else 503)
    assert 'private' not in str(error.value)


@pytest.mark.asyncio
async def test_planning_deadline_and_lease_use_resolved_budget_without_executing(monkeypatch):
    tasks = Tasks()
    resolver = AsyncMock(return_value=1230)
    service = TaskLifecycle({'assistant_tasks': tasks}, planning_timeout_resolver=resolver)
    actor = {'tenant_id': 1, 'member_id': '19', 'token': 'private-token'}
    observed = {}
    real_wait = asyncio.wait_for
    async def wait(awaitable, timeout):
        observed['deadline'] = timeout
        return await real_wait(awaitable, timeout)
    monkeypatch.setattr('src.services.task_lifecycle.asyncio.wait_for', wait)
    async def plan(request):
        row = next(iter(tasks.rows.values()))
        observed['lease'] = (row['planning_lease_until'] - datetime.utcnow()).total_seconds()
        return TaskPlanResponse(type='clarification_needed', confidence=1, question='请输入邮箱')
    result = await service.plan(TaskRequest(goal='建立成员'), actor, plan)
    assert result.task_state == 'waiting_user' and not result.execution_id
    assert observed['deadline'] == 1230 and observed['lease'] >= 1259
    resolver.assert_awaited_once_with(1, '19', 'private-token')
    row = next(iter(tasks.rows.values()))
    assert row['planning_timeout_seconds'] == 1230
    assert 'private-token' not in str(row)


@pytest.mark.asyncio
async def test_planning_deadline_stops_and_preserves_task_without_execution():
    tasks = Tasks()
    service = TaskLifecycle({'assistant_tasks': tasks}, planning_timeout_resolver=AsyncMock(return_value=.01))
    async def plan(request):
        await asyncio.sleep(1)
        raise AssertionError('deadline failed')
    result = await service.plan(TaskRequest(goal='建立成员'),
        {'tenant_id': 1, 'member_id': '19', 'token': 'private-token'}, plan)
    assert result.task_state == 'failed' and result.type == 'planning_failed' and not result.execution_id


@pytest.mark.asyncio
async def test_config_lookup_failure_is_saved_as_failed_task_without_planning():
    tasks = Tasks()
    resolver = AsyncMock(side_effect=HTTPException(503, 'Membership Chat configuration unavailable'))
    service = TaskLifecycle({'assistant_tasks': tasks}, planning_timeout_resolver=resolver)
    planner = AsyncMock()
    with pytest.raises(HTTPException) as error:
        await service.plan(TaskRequest(goal='建立成员'),
            {'tenant_id': 1, 'member_id': '19', 'token': 'private-token'}, planner)
    assert error.value.status_code == 503
    planner.assert_not_awaited()
    row = next(iter(tasks.rows.values()))
    assert row['status'] == 'failed' and row['response']['type'] == 'planning_failed'
    assert not row.get('execution_id') and 'private-token' not in str(row)


@pytest.mark.asyncio
async def test_cancellation_during_budget_lookup_cannot_restart_planning():
    tasks = Tasks()
    actor = {'tenant_id': 1, 'member_id': '19', 'token': 'private-token'}
    async def resolve(*args):
        row = next(iter(tasks.rows.values()))
        await service.cancel(row['_id'], row['revision'], actor)
        return 1230
    service = TaskLifecycle({'assistant_tasks': tasks}, planning_timeout_resolver=resolve)
    planner = AsyncMock()
    with pytest.raises(HTTPException) as error:
        await service.plan(TaskRequest(goal='建立成员'), actor, planner)
    assert error.value.status_code == 409
    planner.assert_not_awaited()
    row = next(iter(tasks.rows.values()))
    assert row['status'] == 'cancelled' and not row.get('execution_id')


@pytest.mark.asyncio
async def test_whole_planning_budget_covers_both_bounded_review_rounds(monkeypatch):
    from src.services.planning_engine import PlanningEngine,llm_client
    resolver=AsyncMock(return_value=1230)
    monkeypatch.setattr(llm_client,'timeout_seconds',resolver)
    engine=PlanningEngine(None)
    assert await engine.planning_timeout_resolver(1,'19','private-token') == 2460
    resolver.assert_awaited_once_with(1,'19','private-token')


@pytest.mark.asyncio
async def test_http_task_lifecycle_uses_whole_plan_budget_not_one_call(monkeypatch):
    from types import SimpleNamespace
    from src.routers.tasks import get_task_lifecycle
    from src.services.planning_engine import llm_client
    monkeypatch.setattr(llm_client,'timeout_seconds',AsyncMock(return_value=1230))
    request=SimpleNamespace(app=SimpleNamespace(mongodb={'assistant_tasks':Tasks()}))
    lifecycle=get_task_lifecycle(request)
    assert await lifecycle.planning_timeout_resolver(1,'19','private-token') == 2460


@pytest.mark.asyncio
async def test_correction_can_finish_after_one_call_budget_without_execution(monkeypatch):
    from src.services.planning_engine import PlanningEngine,llm_client
    monkeypatch.setattr(llm_client,'timeout_seconds',AsyncMock(return_value=.05))
    tasks=Tasks();engine=PlanningEngine(None)
    service=TaskLifecycle({'assistant_tasks':tasks},planning_timeout_resolver=engine.planning_timeout_resolver)
    async def plan(request):
        await asyncio.sleep(.075)
        return TaskPlanResponse(type='clarification_needed',confidence=1,question='Required business information')
    result=await service.plan(TaskRequest(goal='Complete full business goal with one correction'),
        {'tenant_id':1,'member_id':'19','token':'private-token'},plan)
    assert result.task_state=='waiting_user' and not result.execution_id
    row=next(iter(tasks.rows.values()))
    assert row['planning_timeout_seconds']==.1 and 'private-token' not in str(row)
