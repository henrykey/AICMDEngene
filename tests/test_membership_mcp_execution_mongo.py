"""Native MCP registry + durable executor + stubbed HTTP, isolated remote Mongo."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from motor.motor_asyncio import AsyncIOMotorClient
from src.core.config import settings
from src.mcp.registry import MCPRegistry
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')
ACTOR = {'tenant_id': 7, 'member_id': '19', 'token': 'test-current-caller'}


@pytest.mark.parametrize('scenario', ['regular', 'virtual', 'create_timeout', 'read_503', 'read_403', 'lookup_503', 'read_404_replan', 'read_404_auto'])
def test_native_mcp_member_environment_and_recovery(monkeypatch, scenario):
    async def run():
        client = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=15000)
        name = 'codex_mcp_execution_test_' + uuid4().hex
        prior = set(asyncio.all_tasks())
        member, affiliations, assignments, calls = {}, [], [], []
        lookup_failed = False
        try:
            async def execute(command, params, auth_token, tenant_id, **kwargs):
                nonlocal lookup_failed
                assert tenant_id == 7 and auth_token == ACTOR['token']
                calls.append(command)
                if command == 'GET /v2/members':
                    if scenario == 'lookup_503' and member and not lookup_failed:
                        lookup_failed = True
                        request = httpx.Request('GET', 'http://membership.test/v2/members')
                        raise httpx.HTTPStatusError('unavailable', request=request, response=httpx.Response(503, request=request))
                    return {'data': [dict(member)] if member else [], 'meta': {'total': 1 if member else 0}}
                if command == 'POST /v2/members':
                    assert 'is_virtual' not in params['body']
                    member.update(id=41, **params['body'])
                    affiliations.append({'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True})
                    if scenario == 'create_timeout': raise TimeoutError('simulated response loss')
                    return dict(member)
                if command == 'POST /v2/members/{member_id}/orgs':
                    row = {'tenant_id': 7, 'member_id': 41, 'org_id': 12, 'relation_type': 'secondary', 'active': True}
                    affiliations.append(row)
                    return dict(row)
                if command == 'GET /v2/roles':
                    return {'data': [{'id': 5, 'name': 'Engineer', 'orgId': 12}], 'meta': {'total': 1}}
                if command == 'POST /v2/members/{member_id}/roles':
                    assert int(params['body']['role_id']) == 5
                    assignments.append({'role': {'id': 5}, 'org_id': 12})
                    return {}
                if command in {'GET /v2/members/{member_id}', 'GET /v2/members/{id}'}:
                    if scenario in {'read_503', 'read_403', 'read_404_replan', 'read_404_auto'} and calls.count(command) == 1:
                        request = httpx.Request('GET', 'http://membership.test/v2/members/41')
                        raise httpx.HTTPStatusError('unavailable', request=request, response=httpx.Response(403 if scenario == 'read_403' else 404 if scenario in {'read_404_replan', 'read_404_auto'} else 503, request=request))
                    return dict(member)
                if command.endswith('/orgs'): return {'data': list(affiliations)}
                if command.endswith('/roles'): return list(assignments)
                raise AssertionError(command)
            monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
            monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: SimpleNamespace(execute=execute, close=AsyncMock()))
            registry = MCPRegistry()
            registry.register_mcp(MembershipMCPServer())
            service, engine = TaskLifecycle(client[name], registry), ExecutionEngine(client[name], registry)
            args = {'username': 'alice', 'email': 'a@example.invalid'}
            if scenario == 'virtual': args.update(is_virtual=True, agent_type='membership_assistant', owner_member_id=19)
            plan = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '创建成员、加入部门、分配角色并读取资料', 'steps': [1, 2, 3, 4]}]}, plan=[
                {'step': 1, 'command': 'MCP.membership.create_member', 'description': 'create', 'params': args},
                {'step': 2, 'command': 'MCP.membership.assign_member_to_org', 'description': 'department',
                 'params': {'member_id': '$.steps[0].response.id', 'org_id': 12}},
                {'step': 3, 'command': 'MCP.membership.assign_role', 'description': 'role',
                 'params': {'member_id': '$.steps[0].response.id', 'role_id': 5}},
                {'step': 4, 'command': 'MCP.membership.get_member', 'description': 'readback',
                 'params': {'member_id': '$.steps[0].response.id'}},
            ])
            if scenario == 'lookup_503':
                plan.plan[2].params = {'member_query': 'alice', 'role_query': 'Engineer'}
            if scenario == 'read_404_auto':
                planner = SimpleNamespace(repair_task=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '创建成员、加入部门、分配角色并读取资料', 'steps': [1, 2, 3, 4]}]}, plan=[plan.plan[3]])))
                engine = ExecutionEngine(client[name], registry, planning_engine=planner)
            task = await service.plan(TaskRequest(goal='建立成员、部门和角色并核对'), ACTOR, AsyncMock(return_value=plan))
            response = await service.execute(task.task_id, 1, ACTOR, engine)
            for _ in range(200):
                saved = await service.get(task.task_id, ACTOR)
                if saved['status'] == ('partial' if scenario in {'read_403', 'read_404_replan'} else 'completed'): break
                await asyncio.sleep(.01)
            assert saved['status'] == ('partial' if scenario in {'read_403', 'read_404_replan'} else 'completed')
            if scenario == 'read_404_replan':
                fixed = await service.plan(TaskRequest(goal='保留已创建成员与分配，只修正读取',
                    taskId=task.task_id, taskRevision=saved['revision']), ACTOR, AsyncMock(),
                    repair_planner=AsyncMock(return_value=TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '创建成员、加入部门、分配角色并读取资料', 'steps': [1, 2, 3, 4]}]}, plan=[plan.plan[3]])))
                successor = await service.execute(task.task_id, fixed.task_revision, ACTOR, engine)
                assert successor.execution_id != response.execution_id
                for _ in range(200):
                    saved = await service.get(task.task_id, ACTOR)
                    if saved['status'] == 'completed': break
                    await asyncio.sleep(.01)
                assert saved['status'] == 'completed'
                inherited = await engine.repository.get_steps(successor.execution_id)
                assert sum(bool(step.source_step_id) for step in inherited) == 3
                assert all(step.status == 'success' for step in inherited)
            if scenario == 'read_404_auto':
                assert saved['execution_id'] != response.execution_id and saved['repair_count'] == 1
                inherited = await engine.repository.get_steps(saved['execution_id'])
                assert sum(bool(step.source_step_id) for step in inherited) == 3
                assert all(step.status == 'success' for step in inherited)
                planner.repair_task.assert_awaited_once()
            if scenario != 'read_403': assert saved['verification']['status'] == 'verified'
            assert calls.count('POST /v2/members') == 1
            assert len(assignments) == 1 and len(affiliations) == 2
            steps = await engine.repository.get_steps(response.execution_id)
            if scenario in {'read_403', 'read_404_replan', 'read_404_auto'}:
                assert steps[-1].status == 'failed' and steps[-1].failure['status'] == (403 if scenario == 'read_403' else 404)
                assert (await engine.repository.get_execution(response.execution_id)).attempts == 1
            else:
                assert all(step.status == 'success' for step in steps)
            if scenario == 'create_timeout': assert steps[0].reconciliation['status'] == 'verified'
            if scenario == 'read_503': assert calls.count('GET /v2/members/{member_id}') == 2
            if scenario == 'virtual':
                assert member['isVirtual'] is True and member['ownerMemberId'] == 19
            if scenario == 'lookup_503':
                event = await client[name].events.find_one({'action': 'step_failed'})
                assert event['payload_masked']['dispatched'] is False
                assert event['payload_masked']['retryable'] is True
            assert ACTOR['token'] not in str(await client[name].executions.find_one({}))
        finally:
            pending = [t for t in asyncio.all_tasks() if t not in prior and not t.done()]
            for task in pending: task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await client.drop_database(name)
            assert name not in await client.list_database_names()
            client.close()
    asyncio.run(run())
