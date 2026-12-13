"""Kill a test worker after commit;fresh processes recover through a loopback HTTP fixture."""
import asyncio
import base64
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import multiprocessing
import os
import threading
import time
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from bson import ObjectId
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorClient
import pytest

from src.core.config import settings
from src.mcp.registry import MCPRegistry
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.models.models import TaskPlanResponse, TaskRequest
from src.services.execution_engine import ExecutionEngine
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated

pytestmark = pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1',
    reason='Isolated remote Mongo opt-in required')
BODY = {'username': 'g44_process_fixture', 'email': 'g44_process_fixture@example.invalid'}


def worker(connection, database, endpoint, actor, mode, task_id=None, execution_id=None):
    os.environ['NO_PROXY'] = os.environ['no_proxy'] = '*'
    logging.disable(logging.CRITICAL)
    settings.membership_service_url = endpoint
    async def run():
        mongo = AsyncIOMotorClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000)
        registry = MCPRegistry() if mode == 'mcp' else None
        server = MembershipMCPServer() if registry else None
        if registry: registry.register_mcp(server)
        service = TaskLifecycle(mongo[database], registry)
        engine = ExecutionEngine(mongo[database], registry)
        try:
            current_task, current_execution = task_id, execution_id
            if current_task is None:
                plan = [
                    {'step': 1, 'command': 'MCP.membership.create_member' if registry else 'POST /v2/members',
                     'description': 'Create fixture member', 'params': dict(BODY) if registry else {'body': dict(BODY)}},
                    {'step': 2, 'command': 'MCP.membership.get_member' if registry else 'GET /v2/members/{id}',
                     'description': 'Read fixture member', 'params': {'member_id': '$.steps[0].response.id'} if registry else
                     {'path': {'id': '$.steps[0].response.id'}}}]
                prepared = TaskPlanResponse(type='plan_ready', confidence=1, plan=plan, goalReview={'covered': True,
                    'requirements': [{'requirement': 'Create fixture member', 'steps': [1]},
                                     {'requirement': 'Read fixture member', 'steps': [2], 'verification_kind': 'query'}]})
                task = await service.plan(TaskRequest(goal='Create and read fixture member'), actor, AsyncMock(return_value=prepared))
                started = await service.execute(task.task_id, 1, actor, engine)
                connection.send({'task_id': task.task_id, 'execution_id': started.execution_id})
                await asyncio.Event().wait()
            else:
                try: await engine.resume_execution(current_execution, 7, '19', actor['token'])
                except HTTPException as error:
                    connection.send({'http_status': error.status_code})
                    return
                for _ in range(300):
                    saved = await service.get(current_task, actor)
                    if saved['status'] == 'completed':
                        connection.send({'status': saved['status'], 'goal_verified': saved['verification']['goal']['status'] == 'verified'})
                        return
                    await asyncio.sleep(.01)
                connection.send({'status': saved['status']})
        finally:
            if server: await server.http_client.close()
            mongo.close()
    try: asyncio.run(run())
    except Exception as error: connection.send({'error_type': type(error).__name__})
    finally: connection.close()


@pytest.mark.parametrize('mode', ['http', 'mcp'])
def test_worker_death_after_commit_and_two_fresh_recovery_processes_do_not_repeat_write(mode):
    async def scenario(db):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': int(time.time()) + 3600}).encode()).decode().rstrip('=')
        actor = {'tenant_id': 7, 'member_id': '19', 'token': 'fixture.' + payload + '.not-a-real-signature'}
        committed, release = threading.Event(), threading.Event()
        members, writes = [], []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def answer(self, value):
                encoded = json.dumps(value).encode()
                self.send_response(200);self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)));self.end_headers()
                try: self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError): pass
            def do_POST(self):
                assert self.path == '/v2/members' and self.headers['X-Tenant-ID'] == '7'
                assert self.headers['Authorization'] == 'Bearer ' + actor['token']
                value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                assert all(value[key] == item for key, item in BODY.items())
                writes.append(self.path);members.append(dict(BODY, id=41, isVirtual=False));committed.set()
                release.wait(30);self.answer(members[0])
            def do_GET(self):
                assert self.headers['X-Tenant-ID'] == '7'
                assert self.headers['Authorization'] == 'Bearer ' + actor['token']
                path = urlsplit(self.path).path
                if path == '/v2/members': self.answer({'data': members, 'meta': {'total': len(members)}})
                elif path == '/v2/members/41': self.answer(members[0])
                elif path == '/v2/members/41/orgs':
                    self.answer({'data': [{'tenant_id': 7, 'member_id': 41, 'org_id': 1007, 'active': True}]})
                else: raise AssertionError('Unexpected fixture route')
        http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True);thread.start()
        context = multiprocessing.get_context('spawn');processes, connections = [], []
        endpoint = 'http://127.0.0.1:' + str(http.server_port)
        def start(task_id=None, execution_id=None):
            parent, child = context.Pipe()
            process = context.Process(target=worker, args=(child, db.name, endpoint, actor, mode, task_id, execution_id))
            process.start();child.close();processes.append(process);connections.append(parent)
            return process, parent
        try:
            old, ready = start()
            assert ready.poll(15), 'Initial fixture worker did not reserve a task'
            started = ready.recv();assert set(started) == {'task_id', 'execution_id'}
            assert committed.wait(15), 'Fixture business write was not committed'
            before = await db.executions.find_one({'_id': ObjectId(started['execution_id'])})
            assert before['status'] == 'running'
            old.terminate();old.join(5);assert not old.is_alive();release.set()
            await db.executions.update_one({'_id': before['_id']}, {'$set': {'lease_until': datetime.utcnow() - timedelta(seconds=1)}})
            fresh = [start(started['task_id'], started['execution_id']) for _ in range(2)]
            results = []
            for process, connection in fresh:
                assert connection.poll(20), 'Fresh fixture worker did not finish recovery'
                results.append(connection.recv());process.join(5);assert process.exitcode == 0
            assert any(result.get('status') == 'completed' and result.get('goal_verified') for result in results)
            assert all(result.get('status') == 'completed' or result.get('http_status') == 409 for result in results)
            assert len(writes) == 1 and len(members) == 1
            assert await db.executions.count_documents({}) == 1
            restored = await db.executions.find_one({'_id': before['_id']})
            assert restored['run_id'] != before['run_id'] and restored['attempts'] == 2
            assert await db.step_executions.count_documents({'status': 'success'}) == 2
            assert await db.step_executions.count_documents({}) == 2
        finally:
            release.set()
            for process in processes:
                if process.is_alive(): process.terminate()
                process.join(5)
            for connection in connections: connection.close()
            http.shutdown();http.server_close();thread.join(5)
    asyncio.run(isolated(scenario))
