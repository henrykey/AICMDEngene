"""Partial execution reports independently observed completed requirements."""
import asyncio
import os
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle
from src.services.membership_contracts import membership_failure
from tests.test_execution_recovery_mongo import isolated, ACTOR, wait_for_task, http_error
from tests.test_org_creation_contracts import ROOT, DEPT
from tests.test_role_creation_contracts import ROLE
from tests.test_goal_completion_mongo import SECOND, definition

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('mode,first_status,task_status', [('failed', 'verified', 'partial'),
    ('unknown', 'verified', 'needs_review'), ('mismatch', 'pending', 'partial'), ('unavailable', 'pending', 'partial')])
def test_partial_task_verifies_successful_requirement_without_claiming_failed_write(monkeypatch, mode, first_status, task_status):
    async def scenario(db):
        rows, writes = [], []
        stopped = False
        async def execute(command, params, **kwargs):
            nonlocal stopped
            assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
            if command == 'GET /v2/orgs': return {'data': [ROOT, DEPT], 'meta': {'total': 2}}
            if command == 'GET /v2/roles':
                if stopped and mode == 'unavailable': raise http_error(403)
                return {'data': deepcopy(rows), 'meta': {'total': len(rows)}}
            assert command == 'POST /v2/roles'
            writes.append(params['body']['name'])
            if len(writes) == 1:
                rows.append(deepcopy(ROLE))
                return deepcopy(ROLE)
            assert params['body']['name'] == SECOND['name']
            stopped = True
            assert mode == 'unknown'
            raise httpx.ReadTimeout('simulated unknown write outcome')
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
            SimpleNamespace(execute=execute, close=AsyncMock()))
        async def reject(**kwargs):
            nonlocal stopped
            assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
            stopped = True
            if mode == 'mismatch': rows[0]['headcount'] = 99
            return membership_failure(http_error(403), 'ROLE_CREATE_FAILED', dispatched=False)
        registry = SimpleNamespace(execute_command=reject, get_tool_info=lambda *args: {'input_schema': {}, 'tags': ['create']})
        service, engine = TaskLifecycle(db, registry), ExecutionEngine(db, registry)
        second = dict(definition(SECOND), step=2)
        if mode != 'unknown': second['command'] = 'MCP.membership.create_role'
        response = TaskPlanResponse(type='plan_ready', confidence=1, plan=[definition(ROLE), second],
            goalReview={'covered': True, 'requirements': [{'requirement': '建立工程师岗位', 'steps': [1]},
                {'requirement': '建立经理岗位', 'steps': [2]}]})
        task = await service.plan(TaskRequest(goal='建立工程师和经理岗位'), ACTOR, AsyncMock(return_value=response))
        start = await service.execute(task.task_id, task.task_revision, ACTOR, engine)
        saved = await wait_for_task(service, task.task_id, task_status)
        goal = saved['verification']['goal']
        assert goal['status'] == 'pending'
        assert [item['status'] for item in goal['requirements']] == [first_status, 'pending']
        assert goal['requirements'][1]['reason'] == 'step_not_successful'
        assert saved['verification']['operation_status'] == 'pending'
        checks = saved['verification']['checks']
        assert checks[1] == {'step': 2, 'status': 'not_completed'}
        assert writes == ([ROLE['name'], SECOND['name']] if mode == 'unknown' else [ROLE['name']])
        execution = await engine.repository.get_execution(start.execution_id)
        assert execution.attempts == 1 and execution.status != 'completed'
        assert await db.executions.count_documents({}) == 1
    asyncio.run(isolated(scenario))
