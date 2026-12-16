import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from src.services.command_retriever import CommandRetriever
from src.services.docintel_client import DocIntelClient
from src.services.system_command_library import SystemCommandLibrary, LIBRARY_NAME
from src.services.command_document_builder import CommandDocumentBuilder


def fixtures():
    state = {'sync_status': 'synced', 'source_hash': 'a' * 64, 'revision': 3, 'publication_id': 'b' * 32}
    command = {'command': 'POST /v2/members', 'source_type': 'command', 'summary': 'Create member',
               'description': 'Create', 'parameters': [{'name': 'email', 'in': 'body', 'required': True, 'schema': {'type': 'string'}}],
               'riskLevel': 'high', 'response_schema': {'type': 'object'}}
    metadata = {'command': command['command'], 'source_name': LIBRARY_NAME, 'source_type': 'command',
                'library_revision': 3, 'library_source_hash': state['source_hash'], 'library_publication': state['publication_id']}
    hit = {'title': 'Create', 'metadata': metadata, 'totalScore': .9}
    library = SimpleNamespace(state=AsyncMock(return_value=state), commands=AsyncMock(return_value=[command]))
    client = SimpleNamespace(search_system_commands=AsyncMock(return_value={'results': [hit]}), search_commands=AsyncMock(return_value={'results': []}))
    return state, command, hit, library, client


def test_system_hit_restores_authoritative_parameter_and_response_contract():
    state, command, hit, library, client = fixtures()
    async def run():
        result = await CommandRetriever(client, system_library=library).retrieve('创建成员', 7, auth_token='session')
        candidate = result['prompt_candidates'][0]
        assert candidate['parameters'] == command['parameters']
        assert candidate['response_schema'] == command['response_schema']
        assert candidate['riskLevel'] == 'high'
        client.search_system_commands.assert_awaited_once()
        assert client.search_system_commands.call_args.kwargs['tenant_id'] == 7
    asyncio.run(run())


@pytest.mark.parametrize('change', ['source_name', 'library_revision', 'library_source_hash', 'library_publication', 'command'])
def test_foreign_or_stale_contract_is_rejected_without_fallback(change):
    state, command, hit, library, client = fixtures()
    hit['metadata'][change] = 'foreign'
    async def run():
        with pytest.raises(RuntimeError, match='stale or foreign'):
            await CommandRetriever(client, system_library=library).retrieve('create', 7, auth_token='session')
        client.search_commands.assert_not_awaited()
    asyncio.run(run())


def test_revocation_or_unavailable_publication_does_not_fall_back_to_legacy_commands():
    state, command, hit, library, client = fixtures()
    request = httpx.Request('POST', 'http://docs/system/search')
    client.search_system_commands.side_effect = httpx.HTTPStatusError('denied', request=request, response=httpx.Response(403, request=request))
    async def run():
        with pytest.raises(RuntimeError):
            await CommandRetriever(client, system_library=library).retrieve('create', 7, auth_token='session')
        client.search_commands.assert_not_awaited()
        state['sync_status'] = 'pending'
        with pytest.raises(RuntimeError, match='not synchronized'):
            await CommandRetriever(client, system_library=library).retrieve('create', 7, auth_token='session')
    asyncio.run(run())


def test_version_changes_during_search_are_rejected():
    state, command, hit, library, client = fixtures()
    library.state.side_effect = [state, dict(state, publication_id='new')]
    with pytest.raises(RuntimeError, match='changed during retrieval'):
        asyncio.run(CommandRetriever(client, system_library=library).retrieve('create', 7, auth_token='session'))


def test_explicit_external_source_does_not_query_membership_system_library():
    state, command, hit, library, client = fixtures()
    client.search_commands.return_value = {'results': [{'metadata': {'command': 'MCP.office.read', 'source_name': 'office'}, 'title': 'Read', 'totalScore': .8}]}
    result = asyncio.run(CommandRetriever(client, system_library=library).retrieve('read', 7, source_names=['office'], auth_token='session'))
    assert result['prompt_candidates'][0]['command'] == 'MCP.office.read'
    client.search_system_commands.assert_not_awaited()
    library.state.assert_not_awaited()


def test_system_library_includes_registered_membership_mcp_schema():
    tool = {'name': 'list_members', 'description': 'List', 'tags': ['membership', 'lookup'],
            'inputSchema': {'type': 'object', 'properties': {'limit': {'type': 'integer', 'minimum': 1}}, 'required': ['limit']}}
    registry = SimpleNamespace(get_mcp=lambda name: SimpleNamespace(get_info=lambda: {'tools': [tool]}))
    library = SystemCommandLibrary(None, None, registry)
    commands = library.import_commands("openapi: 3.0.3\npaths: {/v2/members: {get: {responses: {'200': {description: OK}}}}}")
    mcp = next(c for c in commands if c['source_type'] == 'mcp_tool')
    assert mcp['command'] == 'MCP.membership.list_members'
    assert mcp['parameters'][0]['schema']['minimum'] == 1
    doc = CommandDocumentBuilder().build_docintel_document_from_command(dict(mcp, tenant_id=0), LIBRARY_NAME)
    assert doc['metadata']['source_type'] == 'mcp_tool'


def test_publication_client_preserves_root_and_caller_identity(monkeypatch):
    requests = []
    async def handler(request):
        requests.append(request)
        if str(request.url).endswith('/search'):
            return httpx.Response(200, json={'results': []})
        return httpx.Response(200, json={'publication_id': 'b'*32, 'status': 'SYNCING'})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    async def run():
        client = DocIntelClient('http://docs')
        await client.begin_system_publication('b'*32, 3, 'a'*64, 2, user_id='9', auth_token='root-session')
        await client.search_system_commands('query', 7, user_id='12', auth_token='tenant-session')
        assert requests[0].headers['X-Tenant-ID'] == '0'
        assert requests[0].headers['Authorization'] == 'Bearer root-session'
        assert requests[1].headers['X-Tenant-ID'] == '7'
        assert requests[1].headers['Authorization'] == 'Bearer tenant-session'
        with pytest.raises(ValueError): await client.search_system_commands('query', 0, auth_token='root-session')
    asyncio.run(run())


def test_real_membership_registry_is_included_with_current_openapi():
    from pathlib import Path
    from src.mcp.registry import MCPRegistry
    from src.mcp_servers.membership_mcp import MembershipMCPServer
    from src.services.system_command_library import parse_openapi
    async def run():
        server = MembershipMCPServer()
        try:
            registry = MCPRegistry(); registry.register_mcp(server)
            library = SystemCommandLibrary(None, None, registry)
            document = Path('docs/membership_docs/membership_v2.4_openapi.yaml').read_text()
            commands = library.import_commands(document)
            assert len(commands) == len(parse_openapi(document)) + len(server.get_tools())
            assert {command['command'] for command in commands if command['source_type'] == 'mcp_tool'} == {
                'MCP.membership.' + tool.name for tool in server.get_tools()}
            assert all('input_schema' in command for command in commands if command['source_type'] == 'mcp_tool')
        finally:
            await server.http_client.client.aclose()
    asyncio.run(run())


def test_rebuild_never_combines_equal_source_names_from_different_tenants():
    from bson import ObjectId
    from src.services.docintel_command_sync import DocIntelCommandSyncService
    class Cursor:
        def __init__(self, values): self.values = values
        def __aiter__(self):
            async def iterate():
                for item in self.values: yield item
            return iterate()
    a, b = ObjectId(), ObjectId()
    docs = [{'command_set_id': str(a), 'tenant_id': 7}, {'command_set_id': str(b), 'tenant_id': 8}]
    sets = [{'_id': a, 'name': 'same'}, {'_id': b, 'name': 'same'}]
    collections = {'commands': SimpleNamespace(find=lambda query: Cursor(docs)),
                   'command_sets': SimpleNamespace(find=lambda query: Cursor(sets))}
    service = DocIntelCommandSyncService(None, collections)
    service.sync_commands = AsyncMock(return_value=1)
    assert asyncio.run(service.rebuild_from_mongo()) == 2
    batches = [call.args[0] for call in service.sync_commands.call_args_list]
    assert [{item['tenant_id'] for item in batch} for batch in batches] == [{7}, {8}]


@pytest.mark.parametrize('types,available,expected', [
    (None, True, ['POST /v2/permissions', 'GET /v2/permissions']),
    (['command'], False, ['GET /v2/permissions']),
    (['mcp_tool'], True, []),
])
def test_grant_contracts_supplement_only_eligible_published_hits(types, available, expected):
    _, command, hit, library, client = fixtures()
    legacy = 'POST /v2/roles/{id}/permissions'
    command['command'] = hit['metadata']['command'] = legacy
    library.commands.return_value += [
        dict(command, command='POST /v2/permissions', available=available),
        dict(command, command='GET /v2/permissions'),
    ]
    result = asyncio.run(CommandRetriever(client, system_library=library).retrieve(
        'grant', 7, auth_token='session', source_types=types, source_names=['membership']))
    assert [c['command'] for c in result['raw_candidates'] if c['command'] != legacy] == expected


@pytest.mark.parametrize('hit_name,companion', [
    ('GET /v2/roles/{id}/permissions', 'GET /v2/permissions'),
    ('POST /v2/permissions/check', 'POST /v2/authz/check'),
])
def test_permission_readbacks_preserve_scope_and_never_supplement_a_write(hit_name, companion):
    def contract(name):
        return {'command': name, 'sourceName': LIBRARY_NAME, 'sourceType': 'command'}
    inventory = {n: contract(n) for n in (hit_name, companion, 'POST /v2/permissions')}
    candidates = [inventory[hit_name]]
    result = CommandRetriever._grant_contracts(candidates, inventory, None)
    assert result == candidates + [inventory[companion]]
    assert CommandRetriever._grant_contracts(result, inventory, None) == result
    foreign = [dict(candidates[0], sourceName='other')]
    assert CommandRetriever._grant_contracts(foreign, inventory, None) == foreign
