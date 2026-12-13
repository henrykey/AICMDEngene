"""Full core setup through HTTPClient; UUID task Mongo, all business state in memory.
The six-step fixture is the local model's corrected pending-confirmation plan. Goal assertions are independent;
org_id in authz/check is audit context, never an organization permission boundary.
"""
import asyncio
import base64
from copy import deepcopy
import json
import os
from pathlib import Path
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='Explicit UUID remote task Mongo opt-in required')
PLAN = json.loads((Path(__file__).parent/'fixtures/membership_core_setup_http_plan.json').read_text())


@pytest.mark.parametrize('mode', ['allowed', 'denied', 'wrong_parent', 'wrong_headcount', 'missing_affiliation', 'missing_role', 'full_local_model_plan'])
def test_core_setup_checks_actual_state_and_preserves_authorization_result(monkeypatch, mode):
    async def scenario(db):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': int(time.time())+3600}).encode()).decode().rstrip('=')
        actor = {'tenant_id': 1, 'member_id': '19', 'token': 'fixture.'+payload+'.not-a-signature'}
        root = {'id': 2, 'tenantId': 1, 'type': 'company', 'name': 'Fixture company', 'parentId': None}
        orgs, roles, members, affiliations, assignments, writes, grants = [root], [], [], [], [], [], []
        full = mode == 'full_local_model_plan'
        department_name = 'G6验收部门_9819d883' if full else 'G52规划验证部门'
        employee_username = 'g6_emp_9819d883' if full else 'g52_planning_only_20261212'
        def page(rows): return httpx.Response(200, json={'data': deepcopy(rows), 'meta': {'total': len(rows)}})
        async def transport(request):
            assert request.url.host == 'membership.test'
            assert request.headers['X-Tenant-ID'] == '1' and request.headers['Authorization'] == 'Bearer '+actor['token']
            path = request.url.path
            if request.method == 'GET':
                if path == '/v2/resources':
                    assert full and request.url.params['system_code'] == 'member.read'
                    return page([{'id': 2, 'tenant_id': 1, 'system_code': 'member.read', 'name': 'Synthetic member read'}])
                if path == '/v2/permissions':
                    assert full and request.url.params['subject_type'] == 'member'
                    assert request.url.params['subject_id'] == '2001' and request.url.params['resource_id'] == '2'
                    return page(grants)
                if path == '/v2/permissions/2':
                    assert full
                    return httpx.Response(200, json={'id': 2, 'tenant_id': 1, 'resource': 'member', 'action': 'read', 'code': 'member.read', 'active': True})
                if path == '/v2/orgs/1201': return httpx.Response(200, json=deepcopy(orgs[-1]))
                if path == '/v2/orgs': return page(orgs)
                if path == '/v2/roles': return page(roles)
                if path == '/v2/members': return page(members)
                if path == '/v2/members/2001': return httpx.Response(200, json=deepcopy(members[0]))
                if path == '/v2/members/2001/orgs': return page(affiliations)
                if path == '/v2/members/2001/roles': return httpx.Response(200, json=deepcopy(assignments))
                raise AssertionError('Unexpected fixture read route')
            assert request.method == 'POST'
            body = json.loads(request.content)
            if path == '/v2/authz/check':
                expected = {'resource': 'member', 'action': 'read', 'on_behalf_of': 2001}
                if not full: expected['org_id'] = 1201
                assert body == expected
                return httpx.Response(200, json={'allowed': mode != 'denied', 'reason': 'Synthetic permission result'})
            writes.append(path)
            if path == '/v2/permissions':
                assert full and body == {'subject_type': 'member', 'subject_id': 2001, 'resource_id': 2, 'grant_type': 'allow', 'rwx_mask': 1}
                grants.append(dict(body, id=7001, tenant_id=1))
                return httpx.Response(201, json=deepcopy(grants[-1]))
            if path == '/v2/orgs':
                assert body['parentId'] == 2 and body['name'] == department_name
                orgs.append(dict({'isTemporary': False}, **body, id=1201, tenantId=1))
                if mode == 'wrong_parent': orgs[-1]['parentId'] = None
                return httpx.Response(201, json=dict({'isTemporary': False}, **body, id=1201, tenantId=1))
            if path == '/v2/roles':
                assert body['org_id'] == 1201 and body['is_position'] is True and body['headcount'] == 1 and body['active'] is True
                roles.append(dict(body, id=601))
                if mode == 'wrong_headcount': roles[-1]['headcount'] = 99
                return httpx.Response(201, json=dict(body, id=601))
            if path == '/v2/members':
                assert body['username'] == employee_username and body['isVirtual'] is False
                members.append(dict(body, id=2001))
                affiliations.append({'tenant_id': 1, 'member_id': 2001, 'org_id': 2, 'active': True, 'relation_type': 'secondary'})
                return httpx.Response(201, json=deepcopy(members[0]))
            if path == '/v2/members/2001/orgs':
                assert body['org_id'] == 1201 and body['relation_type'] == 'primary'
                if mode != 'missing_affiliation': affiliations.append(dict(body, member_id=2001, tenant_id=1, active=True))
                return httpx.Response(200, json={})
            assert path == '/v2/members/2001/roles'
            assert body == {'role_id': 601, 'org_id': 1201}
            if mode != 'missing_role': assignments.append({'role': deepcopy(roles[0]), 'org_id': 1201})
            return httpx.Response(200, json={})
        def client(**kwargs):
            instance = HTTPClient.__new__(HTTPClient)
            instance.base_url = instance.membership_url = 'http://membership.test'
            instance.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
            return instance
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', client)
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        requirements = [{'requirement': text, 'steps': [index], 'verification_kind': 'query' if index == 6 else 'state'}
            for index, text in enumerate(['建立指定父组织下的部门', '建立指定编制和状态的岗位角色', '建立指定普通成员',
                '新成员归属新部门', '新成员分配新岗位角色', '查询新成员member.read实际鉴权；组织仅作审计上下文'], 1)]
        prepared = TaskPlanResponse(type='plan_ready', confidence=1, plan=PLAN,
            goalReview={'covered': True, 'requirements': requirements})
        if full:
            prepared = TaskPlanResponse(**json.loads((Path(__file__).parent/
                'fixtures/membership_full_setup_local_http_plan.json').read_text()))
        task = await service.plan(TaskRequest(goal='建立部门、岗位和成员环境并查询member.read实际权限'), actor,
            AsyncMock(return_value=prepared))
        start = await service.execute(task.task_id, task.task_revision, actor, engine)
        target = 'completed' if mode in {'allowed', 'denied', 'full_local_model_plan'} else 'awaiting_verification'
        for _ in range(500):
            saved = await service.get(task.task_id, actor)
            if saved['status'] == target: break
            await asyncio.sleep(.01)
        else:
            summary = {'requirements': [(index + 1, row.get('status')) for index, row in
                       enumerate((saved.get('verification', {}).get('goal') or {}).get('requirements', []))],
                       'checks': [(row.get('kind'), row.get('status'), row.get('reason')) for row in
                       saved.get('verification', {}).get('checks', [])]}
            raise AssertionError(f'Expected {target}, got {saved["status"]}; verification={summary}')
        expected_writes = 6 if full else 5
        assert len(writes) == expected_writes and len(set(writes)) == expected_writes
        steps = await engine.repository.get_steps(start.execution_id)
        assert len(steps) == (13 if full else 6) and all(step.status == 'success' for step in steps)
        assert steps[-1].response_data['allowed'] is (mode != 'denied')
        goal = saved['verification']['goal']
        if not full:
            assert goal['requirements'][-1]['status'] == 'query_completed'
        if target == 'completed':
            assert goal['status'] == 'verified'
            assert orgs[-1]['parentId'] == 2 and roles[0]['org_id'] == 1201 and roles[0]['headcount'] == 1
            assert any(row['org_id'] == 1201 for row in affiliations)
            assert assignments[0]['role']['id'] == 601 and assignments[0]['org_id'] == 1201
            replay = await TaskLifecycle(db).execute(task.task_id, task.task_revision, actor, ExecutionEngine(db))
            assert replay.execution_id == start.execution_id and len(writes) == expected_writes
            if full:
                assert len(grants) == 1 and grants[0]['subject_id'] == 2001 and grants[0]['resource_id'] == 2
                assert all(item['status'] in {'verified', 'query_completed'} for item in goal['requirements'])
        else:
            assert goal['status'] == 'pending'
            missing_step = {'wrong_parent': 1, 'wrong_headcount': 2, 'missing_affiliation': 4, 'missing_role': 5}[mode]
            assert goal['requirements'][missing_step-1]['status'] == 'pending'
    asyncio.run(isolated(scenario))
