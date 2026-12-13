"""Durable position creation with current payload, isolated Mongo and stub HTTP."""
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
from tests.test_role_creation_contracts import ROLE

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('mode', ['created', 'preflight_retry', 'unknown_write', 'reused'])
def test_durable_position_creation_keeps_fields_and_never_replays_unknown_write(monkeypatch, mode):
    async def scenario(db):
        calls, roles = [], [deepcopy(ROLE)] if mode == 'reused' else []
        async def execute(command, params, auth_token, tenant_id, **kwargs):
            assert tenant_id == 7 and auth_token == ACTOR['token']
            calls.append(command)
            if command == 'GET /v2/orgs':
                return {'data': deepcopy([ROOT, DEPT]), 'meta': {'total': 2}}
            if command == 'GET /v2/roles':
                if mode == 'preflight_retry' and calls.count(command) == 2:
                    raise http_error(503)
                return {'data': deepcopy(roles), 'meta': {'total': len(roles)}}
            assert command == 'POST /v2/roles'
            assert params['body'] == {key: value for key, value in ROLE.items() if key != 'id'}
            role = dict(params['body'], id=5)
            roles.append(role)
            if mode == 'unknown_write':
                raise TimeoutError('simulated lost response after successful write')
            return deepcopy(role)
        monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        registry = MCPRegistry()
        registry.register_mcp(MembershipMCPServer())
        service, engine = TaskLifecycle(db, registry), ExecutionEngine(db, registry)
        args = {key: value for key, value in ROLE.items() if key != 'id'}
        plan = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '研发部建立指定编制和职责的工程师岗位', 'steps': [1]}]}, plan=[{
            'step': 1, 'command': 'MCP.membership.create_role', 'description': '建立研发工程师岗位', 'params': args}])
        task = await service.plan(TaskRequest(goal='研发部建立研发工程师岗位，编制三人，负责研发'), ACTOR, AsyncMock(return_value=plan))
        start = await service.execute(task.task_id, 1, ACTOR, engine)
        expected = 'completed'
        saved = await wait_for_task(service, task.task_id, expected)
        assert calls.count('POST /v2/roles') == (0 if mode == 'reused' else 1)
        assert roles == [ROLE]
        execution = await engine.repository.get_execution(start.execution_id, tenant_id=7, user_id='19')
        assert execution.attempts == (2 if mode == 'preflight_retry' else 1)
        assert saved['verification']['status'] == 'verified'
        steps = await engine.repository.get_steps(start.execution_id)
        assert steps[0].status == 'success'
        if mode == 'unknown_write':
            assert steps[0].reconciliation['status'] == 'verified'
        assert saved['verification']['checks'][0]['status'] == 'verified'
    asyncio.run(isolated(scenario))
