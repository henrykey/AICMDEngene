"""Both transports verify actual organization/position state with isolated persistence."""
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
from tests.test_execution_recovery_mongo import isolated, ACTOR, wait_for_task
from tests.test_org_creation_contracts import ROOT, DEPT
from tests.test_structure_outcomes import ORG_BODY, ROLE_BODY

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('kind', ['org', 'role'])
@pytest.mark.parametrize('transport,mode', [(transport, mode) for transport in ['http', 'mcp']
    for mode in ['success', 'lost', 'mismatch', 'lost_mismatch']] + [('http', 'present_lost'), ('http', 'before_unavailable')])
def test_creation_observed_state_and_unknown_gate(monkeypatch, kind, transport, mode):
    async def scenario(db):
        resource = 'orgs' if kind == 'org' else 'roles'
        body = deepcopy(ORG_BODY if kind == 'org' else ROLE_BODY)
        identifier = 12 if kind == 'org' else 5
        entity = dict(body, id=identifier)
        if kind == 'org': entity['tenantId'] = 7
        rows = [deepcopy(entity)] if mode == 'present_lost' else []
        calls = []
        async def execute(command, params, auth_token, tenant_id, **kwargs):
            assert tenant_id == 7 and auth_token == ACTOR['token']
            calls.append(command)
            if command.startswith('GET '):
                if mode == 'before_unavailable' and calls.count('POST /v2/'+resource) == 0:
                    raise TimeoutError('simulated unavailable before evidence')
                if command == 'GET /v2/orgs':
                    items = [ROOT] + (rows if kind == 'org' else [DEPT])
                else:
                    assert command == 'GET /v2/roles'
                    items = rows
                return {'data': deepcopy(items), 'meta': {'total': len(items)}}
            assert command == 'POST /v2/'+resource
            rows[:] = [deepcopy(entity)]
            if 'mismatch' in mode:
                rows[0]['parentId' if kind == 'org' else 'headcount'] = None if kind == 'org' else 99
            if mode in {'lost', 'lost_mismatch', 'present_lost', 'before_unavailable'}:
                raise TimeoutError('simulated lost create response')
            return deepcopy(entity)
        monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
        registry = MCPRegistry()
        registry.register_mcp(MembershipMCPServer())
        service, engine = TaskLifecycle(db, registry), ExecutionEngine(db, registry)
        if transport == 'http':
            command, params = 'POST /v2/'+resource, {'body': body}
        else:
            command = 'MCP.membership.create_'+kind
            params = {'name': body['name'], 'parent_id': 7} if kind == 'org' else body
        plan = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '创建指定组织或岗位并核对资料', 'steps': [1]}]}, plan=[{
            'step': 1, 'command': command, 'description': '创建并核验组织或岗位', 'params': params}])
        task = await service.plan(TaskRequest(goal='创建指定组织或岗位并核对资料'), ACTOR, AsyncMock(return_value=plan))
        start = await service.execute(task.task_id, 1, ACTOR, engine)
        expected = 'completed' if mode in {'success', 'lost'} else 'awaiting_verification' if mode == 'mismatch' else 'needs_review'
        saved = await wait_for_task(service, task.task_id, expected)
        assert calls.count('POST /v2/'+resource) == 1
        steps = await engine.repository.get_steps(start.execution_id)
        if expected == 'completed':
            assert saved['verification']['status'] == 'verified'
            assert steps[0].response_data['id'] == identifier
            if mode == 'lost': assert steps[0].reconciliation['status'] == 'verified'
        elif expected == 'awaiting_verification':
            assert saved['verification']['status'] == 'pending'
        else:
            assert steps[0].status == 'unknown'
            if mode in {'present_lost', 'before_unavailable'}:
                assert steps[0].effect['before'] != 'absent'
                detail = await engine.get_execution(start.execution_id, tenant_id=7, user_id='19')
                assert not detail.can_reconcile
            else:
                assert steps[0].reconciliation['status'] != 'verified'
    asyncio.run(isolated(scenario))
