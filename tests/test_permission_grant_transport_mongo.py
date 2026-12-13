"""Real HTTPClient and UUID task Mongo; all permission/member state is in memory."""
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
from tests.test_permission_grant_outcomes import BODY, ROW, DEFINITION

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='UUID remote task Mongo requires explicit opt-in')


@pytest.mark.parametrize('mode', ['allow', 'deny', 'allow_denied', 'deny_allowed', 'authority_403',
    'wrong_mask', 'wrong_subject', 'template_alias', 'committed_timeout', 'not_committed_timeout', 'existing_timeout',
    'state_readback', 'state_readback_changed', 'local_model_plan'])
def test_grant_state_authorization_and_lost_response_never_replay_business_post(monkeypatch, mode):
    async def scenario(db):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': int(time.time())+3600}).encode()).decode().rstrip('=')
        actor = {'tenant_id': 7, 'member_id': '19', 'token': 'fixture.'+payload+'.not-a-signature'}
        body = dict(BODY, grant_type='deny' if mode in {'deny', 'deny_allowed'} else 'allow')
        row = dict(ROW, grant_type=body['grant_type'])
        rows = [deepcopy(row)] if mode == 'existing_timeout' else []
        writes, checks = [], []
        async def transport(request):
            assert request.url.host == 'membership.test'
            assert request.headers['X-Tenant-ID'] == '7' and request.headers['Authorization'] == 'Bearer '+actor['token']
            path = request.url.path
            if request.method == 'POST':
                data = json.loads(request.content)
                if path in {'/v2/authz/check', '/v2/permissions/check'}:
                    subject = 'on_behalf_of' if path == '/v2/authz/check' else 'member_id'
                    assert data == {'resource': 'member', 'action': 'read', subject: 41}
                    checks.append(data)
                    if mode == 'authority_403': return httpx.Response(403, json={'message': 'Synthetic delegation denied'})
                    allowed = mode not in {'deny', 'allow_denied'} and not (mode == 'state_readback_changed' and len(checks) == 1)
                    return httpx.Response(200, json={'allowed': allowed})
                assert path == '/v2/permissions' and data == body
                writes.append(path)
                if mode not in {'not_committed_timeout', 'existing_timeout'}:
                    rows.append(deepcopy(row))
                    if mode == 'wrong_mask': rows[0]['rwx_mask'] = 7
                    if mode == 'wrong_subject': rows[0]['subject_id'] = 99
                    if mode == 'template_alias': rows[0]['resource_id'] = 89
                if mode.endswith('_timeout'): raise httpx.ReadTimeout('Synthetic lost grant response', request=request)
                return httpx.Response(201, json=deepcopy(row))
            assert request.method == 'GET'
            if path == '/v2/resources':
                assert mode == 'local_model_plan' and request.url.params['system_code'] == 'member.read'
                return httpx.Response(200, json={'data': [{'id': 88, 'tenant_id': 7,
                    'system_code': 'member.read', 'name': '成员资料读取'}], 'meta': {'total': 1}})
            if path == '/v2/permissions':
                assert request.url.params['subject_type'] == 'member' and request.url.params['subject_id'] == '41'
                assert request.url.params['resource_id'] == '88'
                return httpx.Response(200, json={'data': deepcopy(rows), 'meta': {'total': len(rows)}})
            if path == '/v2/members/41/orgs':
                return httpx.Response(200, json={'data': [{'tenant_id': 7, 'member_id': 41, 'org_id': 12, 'active': True}]})
            assert path == '/v2/permissions/88'
            return httpx.Response(200, json=DEFINITION)
        def client(**kwargs):
            value = HTTPClient.__new__(HTTPClient)
            value.base_url = value.membership_url = 'http://membership.test'
            value.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
            return value
        monkeypatch.setattr('src.services.execution_engine.HTTPClient', client)
        service, engine = TaskLifecycle(db), ExecutionEngine(db)
        response = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True,
            'requirements': [{'requirement': '设置指定成员的member.read权限并核验实际结果', 'steps': [1], 'verification_kind': 'state'}]},
            plan=[{'step': 1, 'command': 'POST /v2/permissions', 'description': '设置成员具体资源权限', 'params': {'body': body}}])
        if mode.startswith('state_readback'):
            proposal = response.model_dump(by_alias=True)
            proposal['plan'].append({'step': 2, 'command': 'POST /v2/authz/check', 'description': '核验授予后的实际权限',
                'params': {'body': {'resource': 'member', 'action': 'read', 'on_behalf_of': 41}}})
            # Keep both requirements as state assertions, like the real local-model proposal.
            response = TaskPlanResponse(**dict(proposal, goalReview={'covered': True,
                'requirements': [{'requirement': '授予member.read', 'steps': [1]},
                    {'requirement': '核验已授予的member.read', 'steps': [2]}]}))
        if mode == 'local_model_plan':
            # Actual local-model proposal;normalize only tenant/member IDs into synthetic state.
            response = TaskPlanResponse(**json.loads((Path(__file__).parent/
                'fixtures/membership_member_grant_local_http_plan.json').read_text()))
        task = await service.plan(TaskRequest(goal='设置成员member.read权限并核验'), actor, AsyncMock(return_value=response))
        starts = await asyncio.gather(*(service.execute(task.task_id, 1, actor, engine) for _ in range(4)))
        assert len({item.execution_id for item in starts}) == 1
        execution_id = starts[0].execution_id
        target = 'needs_review' if mode in {'not_committed_timeout', 'existing_timeout'} else 'completed' if mode in {'allow', 'deny', 'committed_timeout', 'state_readback', 'local_model_plan'} else 'awaiting_verification'
        async def settled(expected):
            for _ in range(400):
                saved = await service.get(task.task_id, actor)
                if saved['status'] == expected: return saved
                await asyncio.sleep(.01)
            raise AssertionError(f'Expected {expected}, got {saved["status"]}')
        saved = await settled(target)
        assert len(writes) == 1
        if mode == 'not_committed_timeout':
            await engine.reconcile_execution(execution_id, 7, '19', actor['token'])
            for _ in range(400):
                current = await engine.repository.get_execution(execution_id, tenant_id=7, user_id='19')
                saved = await service.get(task.task_id, actor)
                if (current.attempts == 2 and current.status == 'needs_review' and saved['status'] == 'needs_review'
                        and saved.get('execution_run_id') == current.run_id): break
                await asyncio.sleep(.01)
            else: raise AssertionError('Read-only reconciliation did not settle')
            saved = await service.get(task.task_id, actor)
            assert saved['status'] == 'needs_review' and len(writes) == 1
        steps = await engine.repository.get_steps(execution_id)
        if saved['status'] == 'completed':
            assert saved['verification']['goal']['status'] == 'verified'
            decision = next(check for check in saved['verification']['checks']
                if check.get('kind') == 'permission_grant')['authorization']
            assert decision == {'evaluated': True, 'member_id': 41, 'resource': 'member', 'action': 'read', 'allowed': mode != 'deny'}
            assert checks
            replay = await TaskLifecycle(db).execute(task.task_id, 1, actor, ExecutionEngine(db))
            assert replay.execution_id == execution_id and len(writes) == 1
            if mode == 'committed_timeout': assert steps[0].reconciliation['status'] == 'verified'
        elif saved['status'] == 'awaiting_verification':
            assert saved['verification']['status'] == 'pending'
            requirement = 1 if mode == 'state_readback_changed' else 0
            assert saved['verification']['goal']['requirements'][requirement]['status'] == 'pending'
            assert steps[0].status == 'success'
            if mode in {'allow_denied', 'deny_allowed'}:
                decision = saved['verification']['checks'][0]['authorization']
                assert decision['allowed'] is (mode == 'deny_allowed')
        else:
            assert steps[0].status == 'unknown'
            if mode == 'existing_timeout':
                detail = await engine.get_execution(execution_id, tenant_id=7, user_id='19')
                assert not detail.can_reconcile
        assert actor['token'] not in str(await db.assistant_tasks.find_one({'_id': task.task_id}))
    asyncio.run(isolated(scenario))
