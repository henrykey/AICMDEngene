import asyncio
import os
import pytest
from uuid import uuid4
from types import SimpleNamespace
from unittest.mock import AsyncMock
from motor.motor_asyncio import AsyncIOMotorClient
from fastapi import HTTPException
from src.core.config import settings
from src.services.system_command_library import SystemCommandLibrary

SPEC="""openapi: 3.0.3
info: {title: Test, version: '1'}
paths:
  /members:
    get:
      summary: List members
      responses: {'200': {description: OK}}
"""

async def main():
    name='codex_system_commands_test_'+uuid4().hex
    client=AsyncIOMotorClient(settings.mongodb_uri,serverSelectionTimeoutMS=5000,socketTimeoutMS=15000)
    db=client[name]
    actor={'member_id':'test-root','token':'mock-only'}
    sync=SimpleNamespace(begin_system_publication=AsyncMock(),finish_system_publication=AsyncMock(),sync_commands_with_auth=AsyncMock(return_value=1),delete_commands_with_auth=AsyncMock(return_value=1))
    service=SystemCommandLibrary(db,sync)
    try:
        await db.commands.insert_one({'_id':'foreign','tenant_id':7,'command_set_id':'other'})
        p=await service.preview(SPEC)
        results=await asyncio.gather(service.publish(SPEC,0,p['source_hash'],actor),service.publish(SPEC,0,p['source_hash'],actor),return_exceptions=True)
        assert sum(isinstance(x,dict) for x in results)==1,results
        assert sum(isinstance(x,HTTPException) and x.status_code==409 for x in results)==1,results
        assert (await service.state())['revision']==1
        assert (await service.publish(SPEC,1,p['source_hash'],actor))['revision']==1
        sync.sync_commands_with_auth.side_effect=RuntimeError('injected')
        try:await service.synchronize(actor)
        except HTTPException as e: assert e.status_code==502
        else:raise AssertionError('failed sync reported success')
        assert (await service.state())['sync_status']=='failed'
        sync.sync_commands_with_auth.side_effect=None
        assert (await service.synchronize(actor))['sync_status']=='synced'
        updated=SPEC.replace('/members:','/roles:')
        p=await service.preview(updated)
        await service.publish(updated,1,p['source_hash'],actor)
        await service.synchronize(actor)
        assert await db.commands.count_documents({'tenant_id':0})==1
        assert await db.commands.count_documents({'_id':'foreign','tenant_id':7})==1
        assert len(sync.delete_commands_with_auth.call_args.args[1])==1
        print('PASS: real Mongo CAS concurrency, no-op import, failed sync retry, replacement cleanup, tenant preservation; DocIntel is mocked')
    finally:
        await client.drop_database(name)
        assert name not in await client.list_database_names()
        print('PASS: temporary database cleaned')
        client.close()

@pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='Explicit opt-in required for isolated remote MongoDB writes')
def test_real_mongo_publication_and_sync_recovery():
    asyncio.run(main())


@pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST') != '1', reason='UUID remote database opt-in required')
@pytest.mark.parametrize('fault', ['stage_partial', 'switch_before_commit', 'switch_after_commit'])
def test_failed_or_unacknowledged_generation_never_exposes_partial_commands_and_retry_preserves_foreign_tenant(fault):
    from pymongo.errors import AutoReconnect
    from tests.test_execution_recovery_mongo import isolated
    from src.services.system_command_library import LIBRARY_ID

    async def scenario(db):
        sync = SimpleNamespace(begin_system_publication=AsyncMock(), finish_system_publication=AsyncMock(),
            sync_commands_with_auth=AsyncMock(side_effect=lambda docs, *args, **kwargs: len(docs)),
            delete_commands_with_auth=AsyncMock(return_value=1))
        service = SystemCommandLibrary(db, sync)
        actor = {'member_id': 'test-root', 'token': 'fixture-only'}
        await db.commands.insert_one({'_id': 'foreign', 'tenant_id': 7, 'command_set_id': 'other'})
        initial = await service.preview(SPEC)
        await service.publish(SPEC, 0, initial['source_hash'], actor)
        await service.synchronize(actor)
        before = await service.state()
        old_commands = await service.commands(before)
        updated = SPEC.replace('/members:', '/roles:') + '''  /orgs:
    get:
      summary: List organizations
      responses: {'200': {description: OK}}
'''
        preview = await service.preview(updated)

        class FaultCollection:
            def __init__(self, collection): self.collection = collection
            def __getattr__(self, name): return getattr(self.collection, name)
            async def insert_many(self, docs):
                if fault == 'stage_partial':
                    await self.collection.insert_many(docs[:1])
                    raise AutoReconnect('Synthetic partial staging failure')
                return await self.collection.insert_many(docs)
            async def update_one(self, query, changes, **kwargs):
                assert query['_id'] == LIBRARY_ID
                if fault == 'switch_after_commit':
                    await self.collection.update_one(query, changes, **kwargs)
                raise AutoReconnect('Synthetic switch acknowledgment failure')

        failing = SystemCommandLibrary(SimpleNamespace(
            commands=FaultCollection(db.commands), command_sets=FaultCollection(db.command_sets)), sync)
        with pytest.raises(AutoReconnect):
            await failing.publish(updated, 1, preview['source_hash'], actor)
        current = await service.state()
        visible = await service.commands(current)
        if fault == 'switch_after_commit':
            assert current['revision'] == 2 and current['sync_status'] == 'pending'
            assert {c['command'] for c in visible} == {'GET /roles', 'GET /orgs'}
            count = await db.commands.count_documents({})
            with pytest.raises(HTTPException) as stale:
                await service.publish(updated, 1, preview['source_hash'], actor)
            assert stale.value.status_code == 409
            assert await db.commands.count_documents({}) == count
        else:
            assert current == before and visible == old_commands
        # Retry from authoritative current state;never infer whether the switch committed.
        latest = await service.preview(updated)
        result = await service.publish(updated, latest['revision'], latest['source_hash'], actor)
        assert result['revision'] == 2
        await service.synchronize(actor)
        final = await service.state()
        assert final['sync_status'] == 'synced' and final['revision'] == 2
        assert {c['command'] for c in await service.commands(final)} == {'GET /roles', 'GET /orgs'}
        assert await db.commands.count_documents({'tenant_id': 0}) == 2
        assert await db.commands.count_documents({'_id': 'foreign', 'tenant_id': 7}) == 1
        sync.finish_system_publication.assert_awaited()
    asyncio.run(isolated(scenario))
