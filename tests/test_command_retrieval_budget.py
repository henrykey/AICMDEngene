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
