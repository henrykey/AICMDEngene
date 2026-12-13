"""Configured assistant model budgets; no provider or business calls."""
import httpx
import pytest
from fastapi import HTTPException
from src.services.membership_llm_client import MembershipLLMClient


@pytest.mark.asyncio
async def test_adapter_waits_for_configured_fallback_chain_with_same_actor(monkeypatch):
    requests = []
    async def send(request):
        requests.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json={'purpose': 'membership.assistant', 'providers': [
                {'timeout': 600}, {'timeout': 300}, {'timeout': 300}]})
        return httpx.Response(200, json={'schemaValid': True, 'output': {'ok': True}})
    original = httpx.AsyncClient
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient',
        lambda **kwargs: original(transport=httpx.MockTransport(send), **kwargs))
    client = MembershipLLMClient()
    with client.request_scope(1, '19', 'private-token'):
        await client.generate_response([], response_format={'type': 'json_object'})
    assert [(r.method, r.url.path) for r in requests] == [
        ('GET', '/v2/llm/usage-configs/membership.assistant/resolved'),
        ('POST', '/v2/documents/llm/structured-complete')]
    assert requests[1].extensions['timeout']['read'] == 1230
    for request in requests:
        assert request.headers['X-Tenant-ID'] == '1'
        assert request.headers['X-User-ID'] == '19'
        assert request.headers['Authorization'] == 'Bearer private-token'


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body', [(403, {'secret': 'private'}), (200, {'purpose': 'chat', 'providers': [{'timeout': 600}]}),
    (200, {'purpose': 'docintel.chat', 'providers': [{'timeout': 600}]}),
    (200, {'purpose': 'membership.assistant', 'providers': []}),
    (200, {'purpose': 'membership.assistant', 'providers': [{'timeout': -1}]}),
    (200, {'purpose': 'membership.assistant', 'providers': [{'timeout': True}]})])
async def test_unavailable_or_invalid_budget_never_dispatches_model(monkeypatch, status, body):
    requests = []
    def send(request):
        requests.append(request)
        return httpx.Response(status, json=body)
    original = httpx.AsyncClient
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient',
        lambda **kwargs: original(transport=httpx.MockTransport(send), **kwargs))
    client = MembershipLLMClient()
    with client.request_scope(1, '19', 'private-token'), pytest.raises(HTTPException) as error:
        await client.generate_response([], response_format={'type': 'json_object'})
    assert [r.method for r in requests] == ['GET']
    assert error.value.status_code == (403 if status == 403 else 503)
    assert 'private' not in str(error.value)
