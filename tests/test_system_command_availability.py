import asyncio
from unittest.mock import AsyncMock
import pytest
from src.services.system_command_library import parse_openapi, LIBRARY_NAME
from src.services.command_retriever import CommandRetriever
from tests.test_system_command_shared_retrieval import fixtures

SPEC = """openapi: 3.0.3
paths:
  /v2/members/{id}:
    get:
      description: Read member
      x-implementation-notes: Returns actual member details.
      responses: {'200': {description: OK}}
  /v2/members/lookup:
    get:
      description: Lookup member
      x-spring-profile: legacy
      x-implementation-notes: Legacy only; do not assume this route exists in the default profile.
      responses: {'200': {description: OK}}
"""


def test_import_keeps_catalog_entries_but_marks_legacy_unavailable_and_preserves_limits():
    commands = {c['command']:c for c in parse_openapi(SPEC)}
    assert len(commands) == 2
    assert commands['GET /v2/members/lookup']['available'] is False
    assert commands['GET /v2/members/{id}']['available'] is True
    assert 'Returns actual member details.' in commands['GET /v2/members/{id}']['description']
    assert 'Legacy only' in commands['GET /v2/members/lookup']['description']


def test_unavailable_contract_cannot_reappear_through_stale_private_copy():
    state, command, hit, library, client = fixtures()
    disabled = dict(command, command='GET /v2/members/lookup', available=False)
    disabled_hit = dict(hit, metadata=dict(hit['metadata'], command=disabled['command']))
    library.commands.return_value = [command,disabled]
    client.search_system_commands.return_value = {'results':[disabled_hit,hit]}
    client.search_commands.return_value = {'results':[{'metadata':{'command':disabled['command'],'source_name':'old-private-copy'},'title':'old','totalScore':1}]}
    result = asyncio.run(CommandRetriever(client,system_library=library).retrieve('create and read',7,source_types=['command'],auth_token='session'))
    assert [c['command'] for c in result['prompt_candidates']] == [command['command']]
    assert all(c['command'] != disabled['command'] for c in result['raw_candidates'])


def test_only_unavailable_matches_fail_without_private_fallback():
    state, command, hit, library, client = fixtures()
    command['available'] = False
    client.search_commands.return_value = {'results':[dict(hit,metadata={'command':command['command'],'source_name':'old-private-copy'})]}
    with pytest.raises(RuntimeError,match='unavailable'):
        asyncio.run(CommandRetriever(client,system_library=library).retrieve('create',7,source_types=['command'],auth_token='session'))


def test_explicitly_disabled_operation_is_retained_but_not_plannable():
    spec=SPEC.replace('description: Read member','description: Read member\n      x-assistant-available: false')
    commands={c['command']:c for c in parse_openapi(spec)}
    assert len(commands)==2 and commands['GET /v2/members/{id}']['available'] is False


@pytest.mark.parametrize('value',['"false"','0','null','[]'])
def test_invalid_availability_marker_is_rejected_instead_of_becoming_enabled(value):
    from fastapi import HTTPException
    spec=SPEC.replace('description: Read member','description: Read member\n      x-assistant-available: '+value)
    with pytest.raises(HTTPException) as error:parse_openapi(spec)
    assert error.value.status_code==422
