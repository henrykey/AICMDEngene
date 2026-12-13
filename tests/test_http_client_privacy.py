import asyncio
import logging

import httpx
import pytest
from src.core.config import settings, setup_logging
from src.services.http_client import HTTPClient


@pytest.mark.parametrize('status', [400, 401])
def test_member_queries_and_authentication_responses_are_not_logged(monkeypatch, caplog, status):
    async def respond(request):
        return httpx.Response(status, json={'detail': 'private-member-body', 'token': 'private-response-token'})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(HTTPClient, '_is_token_expired', lambda *args: False)
    setup_logging(settings)
    async def scenario():
        client = HTTPClient(base_url='http://membership.test', membership_url='http://membership.test')
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await client.execute('GET /v2/members', {'query': {'keyword': 'private-member-query'}}, 'private-caller-token', 7)
        finally:
            await client.close()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    for value in ('private-member-query', 'private-member-body', 'private-response-token', 'private-caller-token'):
        assert value not in caplog.text
