import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from src.services.command_retriever import CommandRetriever
from src.services.docintel_client import DocIntelClient


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1, 20, 100])
async def test_system_search_rerank_budget_covers_requested_results(monkeypatch, limit):
    original = httpx.AsyncClient
    requests = []
    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={'results': []})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    await DocIntelClient('http://membership').search_system_commands('create and verify', 1, top_k=limit,
                                                                    user_id='2', auth_token='session')
    assert requests[0]['topK'] == limit
    assert requests[0]['n2'] == max(5, limit)


@pytest.mark.asyncio
async def test_duplicate_hits_do_not_consume_explicit_candidate_budget():
    def hit(name, score):
        return {'metadata': {'command': name, 'source_name': 'external'}, 'title': name, 'totalScore': score}
    client = SimpleNamespace(search_commands=AsyncMock(return_value={'results': [
        hit('GET /members', .9), hit('GET /members', .8), hit('GET /roles', .7)]}))
    result = await CommandRetriever(client, prompt_top_k=1).retrieve('members and roles', 1, candidate_limit=2)
    assert [x['command'] for x in result['prompt_candidates']] == ['GET /members', 'GET /roles']
    assert result['diagnostics']['raw_candidate_count'] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('backend', [None, 'auto', 'docintel'])
async def test_ui_auto_retrieval_preserves_the_existing_docintel_scope(backend):
    client = SimpleNamespace(search_commands=AsyncMock(return_value={'results': [
        {'metadata': {'command': 'GET /v2/orgs', 'source_name': 'membership'},
         'title': 'List organizations', 'totalScore': .9}]}))
    result = await CommandRetriever(client).retrieve('列一下现有机构', 7, preferred_backend=backend,
        source_types=['command'], source_names=['membership'], user_id='19', auth_token='fixture')
    assert result['diagnostics']['retrieval_backend'] == 'docintel'
    assert [row['command'] for row in result['prompt_candidates']] == ['GET /v2/orgs']
    client.search_commands.assert_awaited_once_with(query='列一下现有机构', tenant_id=7,
        top_k=30, source_types=['command'], source_names=['membership'], user_id='19', auth_token='fixture')


@pytest.mark.asyncio
@pytest.mark.parametrize('backend', ['elasticsearch', 'database', '', 'AUTO'])
async def test_unknown_ui_retrieval_backends_still_fail_before_access(backend):
    client = SimpleNamespace(search_commands=AsyncMock())
    with pytest.raises(ValueError, match='Unsupported command retrieval backend'):
        await CommandRetriever(client).retrieve('list', 7, preferred_backend=backend)
    client.search_commands.assert_not_awaited()
