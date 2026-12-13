import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest, TaskPlanResponse
from src.services.planning_engine import PlanningEngine
from tests.test_task_lifecycle import setup, ACTOR

REF = {'name': 'membership-management', 'version': '1.0.0', 'hash': 'a' * 64}
GUIDE = {'reference': REF, 'text': 'Never confuse assignment with role creation.'}


def test_skill_is_loaded_with_verified_identity_and_reference_only_is_returned():
    async def run():
        skill = SimpleNamespace(load_membership_skill=AsyncMock(return_value=GUIDE))
        engine = PlanningEngine(None, skill_client=skill)
        engine._plan_task = AsyncMock(return_value=TaskPlanResponse(type='clarification_needed', confidence=.8, question='邮箱？'))
        request = TaskRequest(goal='创建员工')
        response = await engine.plan_task(request, 7, '19', 'session')
        skill.load_membership_skill.assert_awaited_once_with(7, user_id='19', auth_token='session', reference=None)
        assert engine._plan_task.await_args.kwargs['skill'] == GUIDE
        assert response.skill_use.model_dump() == REF
        assert GUIDE['text'] not in response.model_dump_json()
    asyncio.run(run())


def test_denied_skill_stops_planning_before_model_or_command_calls():
    async def run():
        skill = SimpleNamespace(load_membership_skill=AsyncMock(side_effect=HTTPException(403, 'denied')))
        engine = PlanningEngine(None, skill_client=skill)
        engine._plan_task = AsyncMock()
        with pytest.raises(HTTPException) as error:
            await engine.plan_task(TaskRequest(goal='创建员工'), 7, '19', 'session')
        assert error.value.status_code == 403
        engine._plan_task.assert_not_awaited()
    asyncio.run(run())


def test_client_cannot_supply_a_trusted_skill_reference():
    request = TaskRequest(goal='创建员工', skillReference=REF, _skill_reference=REF)
    assert request._skill_reference is None
    assert '_skill_reference' not in request.model_dump()


def test_skill_reference_survives_clarification_without_storing_text_or_credentials():
    async def run():
        service, collection = setup()
        first = await service.plan(TaskRequest(goal='创建员工', requestId='a'*32), ACTOR,
            AsyncMock(return_value=TaskPlanResponse(type='clarification_needed', confidence=.8, question='邮箱？', skillUse=REF)))
        planner = AsyncMock(return_value=TaskPlanResponse(type='clarification_needed', confidence=.8, question='部门？', skillUse=REF))
        await service.plan(TaskRequest(goal='employee@example.invalid', taskId=first.task_id,
            taskRevision=first.task_revision, requestId='b'*32, skillReference=dict(REF, hash='b'*64)), ACTOR, planner)
        assert planner.await_args.args[0]._skill_reference == REF
        row = next(iter(collection.rows.values()))
        assert row['skill_reference'] == REF
        assert GUIDE['text'] not in str(row)
        assert ACTOR['token'] not in str(row)
    asyncio.run(run())


def test_saved_skill_is_not_silently_dropped_when_reader_is_missing():
    async def run():
        engine = PlanningEngine(None)
        request = TaskRequest(goal='继续创建员工')
        request._skill_reference = REF
        with pytest.raises(HTTPException):
            await engine.plan_task(request, 7, '19', 'session')
    asyncio.run(run())


def test_guidance_reaches_real_planning_prompt_with_model_stub(monkeypatch):
    from src.services.planning_engine import llm_client
    from src.models.models import TaskRequestContext
    async def run():
        skill = SimpleNamespace(load_membership_skill=AsyncMock(return_value=GUIDE))
        engine = PlanningEngine(None, skill_client=skill)
        engine.get_available_commands = AsyncMock(return_value=[{
            'command': 'GET /v2/members', 'summary': 'List members', 'description': 'Read', 'parameters': []}])
        engine._get_existing_orgs = AsyncMock(return_value=[])
        model = AsyncMock(return_value='{"confidence":0.8,"question":"邮箱是什么？","plan":[]}')
        monkeypatch.setattr(llm_client, 'generate_response', model)
        result = await engine.plan_task(TaskRequest(goal='创建员工', context=TaskRequestContext(
            planningMode='cmdengine', includeSystemState=False)), 7, '19', 'session')
        messages = model.await_args.kwargs['messages']
        assert messages[0]['role'] == 'system'
        assert messages[1]['role'] == 'system' and GUIDE['text'] in messages[1]['content']
        assert result.skill_use.model_dump() == REF
        assert GUIDE['text'] not in result.model_dump_json()
    asyncio.run(run())


def test_repair_uses_pinned_skill_in_its_actual_prompt(monkeypatch):
    from src.services.planning_engine import llm_client
    async def run():
        skill = SimpleNamespace(load_membership_skill=AsyncMock(return_value=GUIDE))
        engine = PlanningEngine(None, skill_client=skill)
        engine._retrieve_commands_for_goal = AsyncMock(return_value=([], {}))
        model = AsyncMock(return_value='{"confidence":0.8,"question":"指定哪个角色？","plan":[]}')
        monkeypatch.setattr(llm_client, 'generate_response', model)
        result = await engine.repair_plan('分配角色', 7, [], '读取失败', user_id='19',
            auth_token='session', skill_reference=REF)
        skill.load_membership_skill.assert_awaited_once_with(7, user_id='19', auth_token='session', reference=REF)
        assert GUIDE['text'] in model.await_args.kwargs['messages'][1]['content']
        assert result['skill_use'] == REF
    asyncio.run(run())


def test_lifecycle_rejects_changing_skill_on_same_task():
    async def run():
        service, collection = setup()
        first = await service.plan(TaskRequest(goal='创建员工', requestId='a'*32), ACTOR,
            AsyncMock(return_value=TaskPlanResponse(type='clarification_needed', confidence=.8, question='邮箱？', skillUse=REF)))
        changed = dict(REF, version='2.0.0', hash='b'*64)
        with pytest.raises(HTTPException) as error:
            await service.plan(TaskRequest(goal='补充资料', taskId=first.task_id, taskRevision=first.task_revision,
                requestId='b'*32), ACTOR, AsyncMock(return_value=TaskPlanResponse(
                    type='clarification_needed', confidence=.8, question='部门？', skillUse=changed)))
        assert error.value.status_code == 409
        assert next(iter(collection.rows.values()))['skill_reference'] == REF
    asyncio.run(run())
