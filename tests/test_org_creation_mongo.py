"""Durable organization creation boundaries with isolated Mongo and stub HTTP."""
import asyncio
import os
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.mcp.registry import MCPRegistry
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated, ACTOR, http_error, wait_for_task
from tests.test_org_creation_contracts import ROOT, DEPT

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('mode', ['created', 'preflight_retry', 'unknown_write'])
def test_durable_chinese_department_creation_never_replays_unknown_write(monkeypatch, mode):
    async def scenario(db):
        calls = []
        orgs = [deepcopy(ROOT), deepcopy(DEPT)]
        async def execute(command, params, auth_token, tenant_id, **kwargs):
            assert tenant_id == 7 and auth_token == ACTOR['token']
            calls.append(command)
            if command == 'GET /v2/orgs':
                if mode == 'preflight_retry' and calls.count(command) == 2:
                    raise http_error(503)
                return {'data': deepcopy(orgs), 'meta': {'total': len(orgs)}}
            assert command == 'POST /v2/orgs'
            org = dict(params['body'], id=13, tenantId=7)
            orgs.append(org)
            if mode == 'unknown_write':
                raise TimeoutError('simulated lost response after successful write')
            return deepcopy(org)
        monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        registry = MCPRegistry()
        registry.register_mcp(MembershipMCPServer())
        service, engine = TaskLifecycle(db, registry), ExecutionEngine(db, registry)
        plan = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '在总部下创建研发部', 'steps': [1]}]}, plan=[{
            'step': 1, 'command': 'MCP.membership.create_org', 'description': '创建研发部',
            'params': {'name': '研发部', 'parent_id': 7}}])
        task = await service.plan(TaskRequest(goal='在总部下创建研发部'), ACTOR, AsyncMock(return_value=plan))
        start = await service.execute(task.task_id, 1, ACTOR, engine)
        expected = 'completed'
        saved = await wait_for_task(service, task.task_id, expected)
        assert calls.count('POST /v2/orgs') == 1
        assert orgs[-1]['name'] == '研发部' and orgs[-1]['parentId'] == 7
        execution = await engine.repository.get_execution(start.execution_id, tenant_id=7, user_id='19')
        assert execution.attempts == (2 if mode == 'preflight_retry' else 1)
        assert saved['verification']['status'] == 'verified'
        steps = await engine.repository.get_steps(start.execution_id)
        assert steps[0].status == 'success'
        if mode == 'unknown_write':
            assert steps[0].reconciliation['status'] == 'verified'
        assert saved['verification']['checks'][0]['status'] == 'verified'
    asyncio.run(isolated(scenario))
