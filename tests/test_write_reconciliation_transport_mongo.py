"""Real HTTP/MCP transport chain and UUID Mongo;all business effects stay in memory."""
import asyncio
import base64
from copy import deepcopy
import json
import os
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.mcp.registry import MCPRegistry
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='Isolated remote Mongo opt-in required')


@pytest.mark.parametrize('mode', ['http', 'mcp'])
@pytest.mark.parametrize('outcome', ['committed_timeout', 'not_committed_timeout', 'existing_timeout',
    'delayed_commit', 'foreign_affiliation', 'ambiguous_commit', 'unavailable_readback', 'partial_read'])
def test_lost_write_response_reconciles_without_transport_replay(monkeypatch, mode, outcome):
    async def scenario(db):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': int(time.time()) + 3600}).encode()).decode().rstrip('=')
        actor = {'tenant_id': 7, 'member_id': '19', 'token': 'fixture.' + payload + '.not-a-real-signature'}
        body = {'username': 'g44_transport_fixture', 'email': 'g44_transport_fixture@example.invalid'}
        members, writes = [], []

        def commit():
            members.append(dict(body, id=41, isVirtual=False))
        if outcome == 'existing_timeout': commit()

        async def transport(request):
            assert request.url.host == 'membership.test'
            assert request.headers['X-Tenant-ID'] == '7'
            assert request.headers['Authorization'] == 'Bearer ' + actor['token']
            path = request.url.path
            if request.method == 'POST':
                assert path == '/v2/members'
                submitted = json.loads(request.content)
                assert all(submitted[key] == value for key, value in body.items())
                writes.append(path)
                if outcome not in {'not_committed_timeout', 'existing_timeout', 'delayed_commit'}:
                    commit()
                    if outcome == 'ambiguous_commit': members.append(dict(members[0], id=42))
                if outcome != 'partial_read':
                    raise httpx.ReadTimeout('Simulated lost write response', request=request)
                return httpx.Response(200, json=members[0])
            assert request.method == 'GET', 'No other business operation is permitted'
            if path == '/v2/members':
                if outcome == 'unavailable_readback' and writes:
                    return httpx.Response(503, json={'message': 'Synthetic readback unavailable'})
                return httpx.Response(200, json={'data': deepcopy(members), 'meta': {'total': len(members)}})
            if path == '/v2/members/41/orgs':
                return httpx.Response(200, json={'data': [{'member_id': 41, 'tenant_id': 8 if outcome == 'foreign_affiliation' else 7,
                    'org_id': 1007, 'active': True, 'relation_type': 'secondary'}]})
            if path == '/v2/members/41' and outcome == 'partial_read':
                return httpx.Response(403, json={'message': 'Synthetic permission denial'})
            raise AssertionError('Unexpected fixture route')

        def client(**kwargs):
            instance = HTTPClient.__new__(HTTPClient)
            instance.base_url = instance.membership_url = 'http://membership.test'
            instance.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
            return instance

        monkeypatch.setattr('src.services.execution_engine.HTTPClient', client)
        monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', client)
        server = MembershipMCPServer() if mode == 'mcp' else None
        registry = MCPRegistry() if server else None
        if registry: registry.register_mcp(server)
        try:
            service, engine = TaskLifecycle(db, registry), ExecutionEngine(db, registry)
            plan = [{'step': 1, 'description': 'Create fixture member',
                'command': 'MCP.membership.create_member' if registry else 'POST /v2/members',
                'params': dict(body) if registry else {'body': dict(body)}}]
            if outcome == 'partial_read':
                plan.append({'step': 2, 'description': 'Read created member',
                    'command': 'MCP.membership.get_member' if registry else 'GET /v2/members/{id}',
                    'params': {'member_id': '$.steps[0].response.id'} if registry else {'path': {'id': '$.steps[0].response.id'}}})
            requirements = [{'requirement': 'Create fixture member', 'steps': [1]}]
            if outcome == 'partial_read': requirements.append({'requirement': 'Read fixture member', 'steps': [2], 'verification_kind': 'query'})
            prepared = TaskPlanResponse(type='plan_ready', confidence=1, plan=plan,
                goalReview={'covered': True, 'requirements': requirements})
            task = await service.plan(TaskRequest(goal='Create and read fixture member' if outcome == 'partial_read' else 'Create fixture member'), actor, AsyncMock(return_value=prepared))
            starts = await asyncio.gather(*(service.execute(task.task_id, 1, actor, engine) for _ in range(4)))
            execution_id = starts[0].execution_id
            assert len({item.execution_id for item in starts}) == 1
            target = 'completed' if outcome == 'committed_timeout' else 'partial' if outcome == 'partial_read' else 'needs_review'
            async def settled(expected):
                for _ in range(300):
                    saved = await TaskLifecycle(db, registry).get(task.task_id, actor)
                    if saved['status'] == expected: return saved
                    await asyncio.sleep(.01)
                raise AssertionError('Fixture task did not reach expected state')
            saved = await settled(target)
            assert len(writes) == 1
            steps = await engine.repository.get_steps(execution_id)
            assert steps[0].status == ('success' if target in {'completed', 'partial'} else 'unknown')
            if outcome == 'committed_timeout':
                assert steps[0].reconciliation['status'] == 'verified'
                assert saved['verification']['goal']['status'] == 'verified'
            if outcome == 'partial_read': assert steps[1].status == 'failed'
            restored = ExecutionEngine(db, registry)
            replay = await TaskLifecycle(db, registry).execute(task.task_id, 1, actor, restored)
            assert replay.execution_id == execution_id and len(writes) == 1
            if outcome == 'delayed_commit':
                commit()
                attempts = await asyncio.gather(*(restored.reconcile_execution(execution_id, 7, '19', actor['token'])
                    for _ in range(3)), return_exceptions=True)
                assert any(not isinstance(result, Exception) for result in attempts)
                assert all(not isinstance(result, Exception) or isinstance(result, HTTPException) and result.status_code == 409
                    for result in attempts)
                saved = await settled('completed')
                assert saved['verification']['goal']['status'] == 'verified'
            elif target == 'needs_review':
                with pytest.raises(HTTPException) as error:
                    await restored.resume_execution(execution_id, 7, '19', actor['token'])
                assert error.value.status_code == 409
            assert len(writes) == 1 and await db.executions.count_documents({}) == 1
            assert actor['token'] not in str(await db.executions.find_one({}))
            assert actor['token'] not in str(await db.assistant_tasks.find_one({}))
        finally:
            if server: await server.http_client.close()
    asyncio.run(isolated(scenario))
