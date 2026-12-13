"""Final task status is based on each reviewed goal requirement, not step count."""
import asyncio
import os
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated, ACTOR, wait_for_task
from tests.test_org_creation_contracts import ROOT, DEPT
from tests.test_role_creation_contracts import ROLE

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('mode', ['state', 'query', 'state_read_only', 'legacy', 'partial_evidence'])
def test_task_completion_requires_reviewed_goal_evidence(monkeypatch, mode):
    async def scenario(db):
        rows, writes = [], []
        async def execute(command, params, **kwargs):
            assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
            if command == 'GET /v2/orgs': return {'data': [ROOT, DEPT], 'meta': {'total': 2}}
            if command == 'GET /v2/roles': return {'data': deepcopy(rows), 'meta': {'total': len(rows)}}
            writes.append(command)
            if command == 'POST /v2/roles':
                rows.append(deepcopy(ROLE))
                return deepcopy(ROLE)
            assert command == 'POST /v2/permissions/grant'
            return {}
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        query = mode in {'query', 'state_read_only'}
        definitions = [{'step': 1, 'description': '读取岗位' if query else '创建岗位',
            'command': 'GET /v2/roles' if query else 'POST /v2/roles',
            'params': {} if query else {'body': {key: value for key, value in ROLE.items() if key != 'id'}}}]
        requirements = [{'requirement': '查询岗位' if mode == 'query' else '建立工程师岗位',
                         'steps': [1], 'verification_kind': 'query' if mode == 'query' else 'state'}]
        if mode == 'partial_evidence':
            definitions.append({'step': 2, 'description': '授权', 'command': 'POST /v2/permissions/grant', 'params': {}})
            requirements.append({'requirement': '授予访问权限', 'steps': [2]})
        proposal = None if mode == 'legacy' else {'covered': True, 'requirements': requirements}
        response = TaskPlanResponse(type='plan_ready', confidence=1, plan=definitions, goalReview=proposal)
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        task = await service.plan(TaskRequest(goal='查询岗位' if mode == 'query' else '建立工程师岗位并核对结果'), ACTOR, AsyncMock(return_value=response))
        started = await service.execute(task.task_id, task.task_revision, ACTOR, engine)
        expected = 'completed' if mode in {'query', 'state'} else 'awaiting_verification'
        saved = await wait_for_task(service, task.task_id, expected)
        goal = saved['verification']['goal']
        if mode == 'legacy':
            assert goal['status'] == 'unreviewed'
            assert saved['verification']['operation_status'] == 'verified'
        elif mode == 'partial_evidence':
            assert [item['status'] for item in goal['requirements']] == ['verified', 'pending']
        elif mode == 'state_read_only':
            assert goal['status'] == 'pending' and not writes
        else:
            assert goal['status'] == 'verified'
            assert goal['requirements'][0]['status'] == ('query_completed' if mode == 'query' else 'verified')
        detail = await engine.get_execution(started.execution_id, tenant_id=7, user_id='19')
        assert detail.verification['goal'] == goal
        assert len(writes) == (0 if query else 2 if mode == 'partial_evidence' else 1)
    asyncio.run(isolated(scenario))
