import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.services.system_command_library import parse_openapi, command_diff
from src.routers.system_commands import require_system_root

SPEC = '''openapi: 3.0.3
info: {title: Test, version: '1'}
paths:
  /members/{id}:
    parameters:
      - {name: id, in: path, required: true, schema: {type: integer}}
    patch:
      summary: Update member
      responses: {'204': {description: OK}}
'''


def test_openapi_preserves_path_parameters_and_patch_risk():
    commands = parse_openapi(SPEC)
    assert commands[0]['parameters'][0]['name'] == 'id'
    assert commands[0]['riskLevel'] == 'high'
    assert commands[0]['command'] == 'PATCH /members/{id}'


def test_diff_is_idempotent_and_detects_updates_and_removal():
    commands = parse_openapi(SPEC)
    assert command_diff(commands, commands) == {'added': [], 'updated': [], 'removed': [], 'unchanged': ['PATCH /members/{id}']}
    changed = [dict(commands[0], summary='New summary')]
    assert command_diff(commands, changed)['updated'] == ['PATCH /members/{id}']
    assert command_diff(commands, [])['removed'] == ['PATCH /members/{id}']


@pytest.mark.parametrize('document', ['hello', 'openapi: 3.0.0\npaths: {}', 'openapi: 3.0.0\npaths: { /a: {get: {$ref: https://example.com/x}}}'])
def test_invalid_or_unsupported_spec_never_becomes_empty_replacement(document):
    with pytest.raises(HTTPException):
        parse_openapi(document)


def test_current_membership_spec_parses_all_operations():
    import yaml
    document = Path('docs/membership_docs/membership_v2.4_openapi.yaml').read_text()
    commands = parse_openapi(document)
    paths = yaml.safe_load(document)['paths']
    expected = {f"{method.upper()} {path}" for path, operations in paths.items() for method in operations
                if method in ('get', 'post', 'put', 'patch', 'delete', 'options', 'head', 'trace')}
    assert {x['command'] for x in commands} == expected
    assert len(commands) == len(expected)


def test_root_authorization_uses_membership_validation(monkeypatch):
    from src.mcp.auth_jwt import MCPJWTAuth
    validate = AsyncMock(return_value={'valid': True, 'is_super_admin': False, 'member_id': 7})
    monkeypatch.setattr(MCPJWTAuth, 'validate_token', validate)
    request = Request({'type': 'http', 'headers': [(b'authorization', b'Bearer session'), (b'x-tenant-id', b'0'), (b'x-user-id', b'1')]})
    with pytest.raises(HTTPException) as error:
        asyncio.run(require_system_root(request))
    assert error.value.status_code == 403
    validate.return_value = {'valid': True, 'is_super_admin': True, 'member_id': 9}
    actor = asyncio.run(require_system_root(request))
    assert actor == {'member_id': '9', 'token': 'session'}


def test_missing_token_is_rejected():
    request = Request({'type': 'http', 'headers': []})
    with pytest.raises(HTTPException) as error:
        asyncio.run(require_system_root(request))
    assert error.value.status_code == 401

# In-memory collection contract: no dev/production database connections.
class Cursor:
    def __init__(self, rows): self.rows = rows
    def __aiter__(self):
        async def values():
            for row in self.rows: yield dict(row)
        return values()


def matches(row, query):
    for key, expected in query.items():
        if key == '$or':
            if not any(matches(row, part) for part in expected): return False
        elif isinstance(expected, dict):
            for op, value in expected.items():
                if op == '$exists' and (key in row) != value: return False
                if op == '$lte' and (key not in row or row[key] > value): return False
                if op == '$ne' and row.get(key) == value: return False
        elif row.get(key) != expected: return False
    return True


class Collection:
    def __init__(self): self.rows = []
    async def find_one(self, query):
        return next((dict(r) for r in self.rows if matches(r, query)), None)
    def find(self, query): return Cursor([r for r in self.rows if matches(r, query)])
    async def insert_many(self, rows): self.rows.extend(dict(r) for r in rows)
    async def delete_many(self, query): self.rows = [r for r in self.rows if not matches(r, query)]
    async def update_one(self, query, change, upsert=False):
        from pymongo.errors import DuplicateKeyError
        row = next((r for r in self.rows if matches(r, query)), None)
        inserted = False
        if row is None and upsert:
            if any(r['_id'] == query['_id'] for r in self.rows): raise DuplicateKeyError('conflict')
            row = {'_id': query['_id']}; self.rows.append(row); inserted = True
        if row is None: return SimpleNamespace(matched_count=0, upserted_id=None)
        row.update(change.get('$set', {}))
        for key in change.get('$unset', {}): row.pop(key, None)
        return SimpleNamespace(matched_count=0 if inserted else 1, upserted_id=row['_id'] if inserted else None)
    async def find_one_and_update(self, query, change, **kwargs):
        row = await self.find_one(query)
        if row is None: return None
        await self.update_one(query, change)
        return await self.find_one({'_id': row['_id']})


def test_publication_sync_failure_retry_replacement_and_tenant_preservation():
    from src.services.system_command_library import SystemCommandLibrary
    from src.services.command_document_builder import CommandDocumentBuilder
    async def scenario():
        db = SimpleNamespace(command_sets=Collection(), commands=Collection())
        db.commands.rows.append({'_id': 'other', 'tenant_id': 7, 'command_set_id': 'other'})
        sync = SimpleNamespace(begin_system_publication=AsyncMock(), finish_system_publication=AsyncMock(), sync_commands_with_auth=AsyncMock(side_effect=OSError()), delete_commands_with_auth=AsyncMock(return_value=1))
        service = SystemCommandLibrary(db, sync)
        actor = {'member_id': '9', 'token': 'session'}
        preview = await service.preview(SPEC)
        state = await service.publish(SPEC, preview['revision'], preview['source_hash'], actor)
        assert state['revision'] == 1 and state['sync_status'] == 'pending'
        same = await service.publish(SPEC, 1, preview['source_hash'], actor)
        assert same['revision'] == 1 and len(db.commands.rows) == 2
        with pytest.raises(HTTPException) as failure: await service.synchronize(actor)
        assert failure.value.status_code == 502
        assert (await service.state())['sync_status'] == 'failed'
        sync.sync_commands_with_auth.side_effect = None
        sync.sync_commands_with_auth.return_value = 1
        assert (await service.synchronize(actor))['sync_status'] == 'synced'
        sync.delete_commands_with_auth.reset_mock()
        previous_documents = (await service.state())['docintel_document_ids']
        old = (await service.commands(await service.state()))[0]
        assert CommandDocumentBuilder().build_docintel_document_from_command(old, 'system')['externalId'] == old['docintel_external_id']
        updated = SPEC.replace('/members/{id}', '/people/{id}')
        preview = await service.preview(updated)
        assert preview['diff']['removed'] == ['PATCH /members/{id}']
        await service.publish(updated, 1, preview['source_hash'], actor)
        await service.synchronize(actor)
        assert sync.delete_commands_with_auth.call_args.args == (0, previous_documents)
        sync.delete_commands_with_auth.assert_awaited_once_with(0, previous_documents, user_id='9', auth_token='session')
        assert {row['_id'] for row in db.commands.rows if row.get('tenant_id') == 7} == {'other'}
        assert len(db.commands.rows) == 2
        with pytest.raises(HTTPException): await service.publish(SPEC, 1, preview['source_hash'], actor)
    asyncio.run(scenario())


def test_sync_lock_and_partial_sync_are_not_success():
    from src.services.system_command_library import SystemCommandLibrary
    from datetime import datetime, timedelta
    async def scenario():
        db = SimpleNamespace(command_sets=Collection(), commands=Collection())
        sync = SimpleNamespace(begin_system_publication=AsyncMock(), finish_system_publication=AsyncMock(), sync_commands_with_auth=AsyncMock(return_value=0))
        service = SystemCommandLibrary(db, sync); actor = {'member_id': '9', 'token': 'session'}
        p = await service.preview(SPEC)
        await service.publish(SPEC, 0, p['source_hash'], actor)
        db.command_sets.rows[0]['sync_lease_until'] = datetime.utcnow() + timedelta(minutes=1)
        with pytest.raises(HTTPException) as conflict: await service.synchronize(actor)
        assert conflict.value.status_code == 409
        sync.sync_commands_with_auth.assert_not_awaited()
        db.command_sets.rows[0]['sync_lease_until'] = datetime.utcnow() - timedelta(seconds=1)
        with pytest.raises(HTTPException): await service.synchronize(actor)
        assert (await service.state())['sync_status'] == 'failed'
    asyncio.run(scenario())


def test_http_system_endpoints_reject_nonroot_and_legacy_tenant_zero(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from src.routers import system_commands, command_sets
    from src.mcp.auth_jwt import MCPJWTAuth
    async def scenario():
        app = FastAPI()
        app.include_router(system_commands.router, prefix='/v1/command-sets')
        app.include_router(command_sets.router, prefix='/v1/command-sets')
        db = SimpleNamespace(command_sets=Collection(), commands=Collection())
        app.state.placeholder = None
        app.mongodb = db
        app.docintel_command_sync = None
        validate = AsyncMock(return_value={'valid': True, 'is_super_admin': False, 'member_id': 9})
        monkeypatch.setattr(MCPJWTAuth, 'validate_token', validate)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.get('/v1/command-sets/system/library')).status_code == 401
            headers = {'Authorization': 'Bearer session', 'X-Tenant-ID': '0'}
            assert (await client.get('/v1/command-sets/system/library', headers=headers)).status_code == 403
            assert (await client.post('/v1/command-sets/', json={'name': 'bypass'}, headers=headers)).status_code == 403
            validate.return_value['is_super_admin'] = True
            response = await client.get('/v1/command-sets/system/library', headers=headers)
            assert response.status_code == 200 and response.json()['tenant_id'] == 0
            preview = (await client.post('/v1/command-sets/system/openapi/preview', json={'document': SPEC}, headers=headers)).json()
            response = await client.post('/v1/command-sets/system/openapi/apply', json={'document': SPEC, 'revision': preview['revision'], 'source_hash': preview['source_hash']}, headers=headers)
            assert response.status_code == 200 and response.json()['revision'] == 1
            assert (await client.post('/v1/command-sets/system/sync', headers=headers)).status_code == 503
    asyncio.run(scenario())


def test_legacy_inventory_does_not_expose_system_generations():
    from src.services.planning_engine import PlanningEngine
    engine = PlanningEngine(SimpleNamespace())
    assert asyncio.run(engine.get_available_commands(0)) == []


def test_system_sync_requires_explicit_complete_acknowledgment(monkeypatch):
    import httpx
    from src.services.docintel_client import DocIntelClient
    async def scenario():
        client = DocIntelClient('http://docs')
        response = httpx.Response(200, json={}, request=httpx.Request('POST', 'http://docs'))
        mocked = AsyncMock()
        mocked.__aenter__.return_value.post.return_value = response
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: mocked)
        with pytest.raises(ValueError):
            await client.bulk_upsert_command_documents(0, [{'externalId': 'command:0:a'}], auth_token='session')
    asyncio.run(scenario())


def test_duplicate_yaml_path_is_rejected_instead_of_silently_dropping_commands():
    duplicated = SPEC + "  /members/{id}: {}\n"
    with pytest.raises(HTTPException) as error:
        parse_openapi(duplicated)
    assert error.value.status_code == 422


def test_publication_acknowledgment_is_required_before_local_success():
    from src.services.system_command_library import SystemCommandLibrary
    async def run():
        db = SimpleNamespace(command_sets=Collection(), commands=Collection())
        calls = []
        async def begin(*args, **kwargs): calls.append('begin')
        async def batch(*args, **kwargs):
            calls.append('batch')
            assert args[0][0]['library_publication']
            assert args[0][0]['library_revision'] == 1
            return len(args[0])
        async def finish(publication, success, **kwargs):
            calls.append('complete' if success else 'fail')
            if success: raise OSError('missing publication acknowledgment')
        sync = SimpleNamespace(begin_system_publication=begin, sync_commands_with_auth=batch, finish_system_publication=finish)
        service = SystemCommandLibrary(db, sync)
        preview = await service.preview(SPEC)
        await service.publish(SPEC, 0, preview['source_hash'], {'member_id': '9'})
        with pytest.raises(HTTPException): await service.synchronize({'member_id': '9', 'token': 'session'})
        assert calls == ['begin', 'batch', 'complete', 'fail']
        assert (await service.state())['sync_status'] == 'failed'
    asyncio.run(run())
