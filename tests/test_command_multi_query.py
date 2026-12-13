from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from src.services.command_retriever import CommandRetriever
from src.services.system_command_library import LIBRARY_NAME


def hit(command, score=.8):
    return {'metadata': {'command': command, 'source_name': 'external'}, 'title': command, 'totalScore': score}


@pytest.mark.asyncio
async def test_merges_independent_outcomes_without_duplicate_budget_or_scope_changes():
    client = SimpleNamespace(search_commands=AsyncMock(side_effect=[
        {'results': [hit('POST /members'), hit('GET /members')]},
        {'results': [hit('GET /members'), hit('GET /permissions')]}]))
    result = await CommandRetriever(client).retrieve('create and verify', 7, candidate_limit=3,
        search_queries=['create', 'verify'], source_types=['command'], user_id='19', auth_token='session')
    assert {row['command'] for row in result['prompt_candidates']} == {
        'POST /members', 'GET /members', 'GET /permissions'}
    assert result['prompt_candidates'][0]['command'] == 'GET /members'
    assert result['diagnostics']['search_query_count'] == 2
    assert result['diagnostics']['raw_candidate_count'] == 3
    for call in client.search_commands.await_args_list:
        assert call.kwargs['tenant_id'] == 7 and call.kwargs['user_id'] == '19'
        assert call.kwargs['auth_token'] == 'session' and call.kwargs['source_types'] == ['command']
    assert [call.kwargs['query'] for call in client.search_commands.await_args_list] == ['create', 'verify']


def shared_fixture():
    state = {'sync_status': 'synced', 'revision': 3, 'source_hash': 'a', 'publication_id': 'p'}
    command = {'command': 'POST /members', 'summary': 'Create', 'description': 'Create', 'source_type': 'command'}
    row = hit(command['command'])
    row['metadata'].update(source_name=LIBRARY_NAME, library_revision=3, library_source_hash='a', library_publication='p')
    library = SimpleNamespace(state=AsyncMock(return_value=state), commands=AsyncMock(return_value=[command]))
    client = SimpleNamespace(search_system_commands=AsyncMock(return_value={'results': [row]}),
                             search_commands=AsyncMock(return_value={'results': []}))
    return state, library, client


@pytest.mark.asyncio
async def test_batch_rejects_publication_change_after_individual_queries_succeed():
    state, library, client = shared_fixture()
    library.state.side_effect = [state] * 5 + [dict(state, publication_id='new')]
    with pytest.raises(RuntimeError, match='changed during multi-query'):
        await CommandRetriever(client, system_library=library).retrieve('create and verify', 7,
            search_queries=['create', 'verify'], source_names=[LIBRARY_NAME], auth_token='session')
    assert client.search_system_commands.await_count == 2
    client.search_commands.assert_not_awaited()


@pytest.mark.asyncio
async def test_denied_second_query_never_returns_first_query_as_partial_success():
    state, library, client = shared_fixture()
    first = client.search_system_commands.return_value
    request = httpx.Request('POST', 'http://membership/search')
    client.search_system_commands.side_effect = [first, httpx.HTTPStatusError('denied', request=request,
        response=httpx.Response(403, request=request))]
    with pytest.raises(RuntimeError, match='unavailable'):
        await CommandRetriever(client, system_library=library).retrieve('create and verify', 7,
            search_queries=['create', 'verify'], source_names=[LIBRARY_NAME], auth_token='session')
    client.search_commands.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('queries', [[], [''], ['valid', ' '], ['q'] * 9])
async def test_invalid_query_batch_never_calls_search(queries):
    client = SimpleNamespace(search_commands=AsyncMock())
    with pytest.raises(ValueError):
        await CommandRetriever(client).retrieve('goal', 7, search_queries=queries)
    client.search_commands.assert_not_awaited()
