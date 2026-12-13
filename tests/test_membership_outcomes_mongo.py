"""Isolated persistence + simulated Membership API effects and unknown outcomes."""
import asyncio
import os
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from motor.motor_asyncio import AsyncIOMotorClient
from src.core.config import settings
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Isolated remote Mongo opt-in required')
ACTOR = {'tenant_id': 7, 'member_id': '19', 'token': 'never-persist-this-token'}
BODY = {'username': 'alice', 'email': 'alice@example.invalid', 'fullName': 'Alice'}


@pytest.mark.parametrize('outcome', ['written_timeout', 'existing_timeout', 'not_written_timeout', 'late_written_timeout', 'mismatched_timeout', 'success', 'unsupported_password'])
def test_create_member_outcome_is_reconciled_from_observed_state_only(monkeypatch, outcome):
    async def scenario():
        client = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=15000)
        name = 'codex_member_outcomes_test_' + uuid4().hex
        existing = set(asyncio.all_tasks())
        calls, member, orgs, roles = [], {}, [], []
        try:
            db = client[name]
            service, engine = TaskLifecycle(db), ExecutionEngine(db)
            async def execute(command, params, **kwargs):
                assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == ACTOR['token']
                calls.append(command)
                if command == 'GET /v2/members':
                    return {'data': [dict(member)] if member else [], 'meta': {'total': 1 if member else 0}}
                if command == 'POST /v2/members':
                    if outcome not in {'not_written_timeout', 'late_written_timeout'}:
                        member.update(id=41, isVirtual=False, **BODY)
                        if outcome == 'mismatched_timeout': member['email'] = 'different@example.invalid'
                        orgs.append({'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True, 'relation_type': 'secondary'})
                    if outcome.endswith('timeout'): raise TimeoutError('simulated response loss')
                    return dict(member)
                if command == 'POST /v2/members/{id}/orgs':
                    assert params['path']['id'] == 41
                    row = {'tenant_id': 7, 'member_id': 41, 'org_id': 12, 'active': True, 'relation_type': 'secondary'}
                    orgs.append(row)
                    return row
                if command == 'POST /v2/members/{id}/roles':
                    assert params['path']['id'] == 41
                    roles.append({'role': {'id': 5}, 'org_id': 12})
                    return {}
                if command == 'GET /v2/members/{id}/orgs': return {'data': deepcopy(orgs)}
                if command == 'GET /v2/members/{id}/roles': return deepcopy(roles)
                raise AssertionError(command)
            monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
                SimpleNamespace(execute=execute, close=AsyncMock()))
            body = dict(BODY)
            if outcome == 'unsupported_password': body['password'] = 'synthetic-password-not-verifiable'
            plan = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '创建 Alice，加入研发部并分配角色', 'steps': [1, 2, 3]}]}, plan=[
                {'step': 1, 'description': 'create', 'command': 'POST /v2/members', 'params': {'body': body}},
                {'step': 2, 'description': 'department', 'command': 'POST /v2/members/{id}/orgs',
                 'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'org_id': 12}}},
                {'step': 3, 'description': 'role', 'command': 'POST /v2/members/{id}/roles',
                 'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'role_id': 5}}},
            ])
            if outcome == 'existing_timeout':
                member.update(id=41, isVirtual=False, **BODY)
                orgs.append({'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True, 'relation_type': 'secondary'})
            task = await service.plan(TaskRequest(goal='创建 Alice，加入研发部并分配角色'), ACTOR, AsyncMock(return_value=plan))
            response = await service.execute(task.task_id, 1, ACTOR, engine)
            target = 'needs_review' if outcome in {'existing_timeout', 'not_written_timeout', 'late_written_timeout', 'mismatched_timeout'} else (
                'awaiting_verification' if outcome == 'unsupported_password' else 'completed')
            for _ in range(200):
                saved = await service.get(task.task_id, ACTOR)
                if saved['status'] == target: break
                await asyncio.sleep(.01)
            assert saved['status'] == target, {'verification': saved.get('verification'), 'steps': [(s.status, s.effect, s.reconciliation) for s in await engine.repository.get_steps(response.execution_id)], 'calls': calls}
            assert calls.count('POST /v2/members') == 1
            steps = await engine.repository.get_steps(response.execution_id)
            if target == 'completed':
                assert saved['verification']['status'] == 'verified'
                assert len(saved['verification']['checks']) == 3
                assert all(step.status == 'success' for step in steps)
                assert roles[0]['role']['id'] == 5 and orgs[-1]['org_id'] == 12
                if outcome == 'written_timeout': assert steps[0].reconciliation['status'] == 'verified'
            elif target == 'needs_review':
                assert steps[0].status == 'unknown'
                assert not any(command.endswith('/roles') for command in calls)
            else:
                assert saved['verification']['status'] == 'pending'
            if outcome == 'late_written_timeout':
                member.update(id=41, isVirtual=False, **BODY)
                orgs.append({'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True, 'relation_type': 'secondary'})
                detail = await engine.get_execution(response.execution_id, tenant_id=7, user_id='19')
                assert detail.can_reconcile
                await engine.reconcile_execution(response.execution_id, 7, '19', ACTOR['token'])
                for _ in range(200):
                    saved = await service.get(task.task_id, ACTOR)
                    if saved['status'] == 'completed': break
                    await asyncio.sleep(.01)
                assert saved['status'] == 'completed'
                assert calls.count('POST /v2/members') == 1
        finally:
            for pending in [t for t in asyncio.all_tasks() if t not in existing and not t.done()]:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await client.drop_database(name)
            assert name not in await client.list_database_names()
            client.close()
    asyncio.run(scenario())


def test_expired_preflight_can_resume_without_old_worker_dispatching_a_second_write(monkeypatch):
    async def scenario():
        from datetime import datetime, timedelta
        from bson import ObjectId
        client = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=15000)
        name = 'codex_member_outcomes_test_' + uuid4().hex
        existing = set(asyncio.all_tasks())
        blocked, release, old_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        member, writes, reads = {}, [], []
        try:
            db = client[name]
            service, old_engine, new_engine = TaskLifecycle(db), ExecutionEngine(db), ExecutionEngine(db)
            original = old_engine._execute_plan_async
            async def observed(*args, **kwargs):
                try: return await original(*args, **kwargs)
                finally: old_finished.set()
            old_engine._execute_plan_async = observed
            async def execute(command, params, **kwargs):
                if command == 'GET /v2/members':
                    reads.append(command)
                    if len(reads) == 1:
                        blocked.set()
                        await release.wait()
                    return {'data': [dict(member)] if member else [], 'meta': {'total': 1 if member else 0}}
                if command == 'GET /v2/members/{id}/orgs':
                    return {'data': [{'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True}]}
                assert command == 'POST /v2/members'
                writes.append(command)
                member.update(id=41, isVirtual=False, **BODY)
                return dict(member)
            monkeypatch.setattr('src.services.execution_engine.HTTPClient', lambda **kwargs:
                SimpleNamespace(execute=execute, close=AsyncMock()))
            plan = TaskPlanResponse(type='plan_ready', confidence=1, goalReview={'covered': True, 'requirements': [{'requirement': '创建 Alice', 'steps': [1]}]}, plan=[{
                'step': 1, 'description': 'create', 'command': 'POST /v2/members', 'params': {'body': dict(BODY)}}])
            task = await service.plan(TaskRequest(goal='创建 Alice'), ACTOR, AsyncMock(return_value=plan))
            response = await service.execute(task.task_id, 1, ACTOR, old_engine)
            await asyncio.wait_for(blocked.wait(), 5)
            steps = await old_engine.repository.get_steps(response.execution_id)
            assert steps[0].dispatched is False
            await db.executions.update_one({'_id': ObjectId(response.execution_id)},
                {'$set': {'lease_until': datetime.utcnow() - timedelta(seconds=1)}})
            await new_engine.resume_execution(response.execution_id, 7, '19', ACTOR['token'])
            for _ in range(200):
                saved = await service.get(task.task_id, ACTOR)
                if saved['status'] == 'completed': break
                await asyncio.sleep(.01)
            assert saved['status'] == 'completed' and len(writes) == 1
            release.set()
            await asyncio.wait_for(old_finished.wait(), 5)
            assert len(writes) == 1
        finally:
            release.set()
            pending = [t for t in asyncio.all_tasks() if t not in existing and not t.done()]
            for work in pending: work.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await client.drop_database(name)
            assert name not in await client.list_database_names()
            client.close()
    asyncio.run(scenario())
