import asyncio
import json
import inspect
from unittest.mock import patch

from src.services.task_language import task_language, reply_language

import httpx
import pytest
from fastapi import HTTPException
from src.services.membership_llm_client import MembershipLLMClient


def configured_transport(handler):
    async def send(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'purpose': 'membership.assistant', 'providers': [{'timeout': 600}]})
        result = handler(request)
        return await result if inspect.isawaitable(result) else result
    return httpx.MockTransport(send)


@pytest.mark.asyncio
async def test_concurrent_actors_are_forwarded_and_scope_is_reset():
    adapter = MembershipLLMClient()
    calls = []
    async def send(request):
        await asyncio.sleep(0)
        calls.append(request)
        return httpx.Response(200, json={"schemaValid": True, "output": {"tenant": request.headers["X-Tenant-ID"]}})
    real_client = httpx.AsyncClient
    def factory(**kwargs):
        return real_client(transport=configured_transport(send), **kwargs)
    async def run(tenant):
        with task_language(["List members", "查询成员"][tenant]), adapter.request_scope(tenant, tenant + 1, "token-" + str(tenant)):
            return json.loads(await adapter.generate_response([{"role": "user", "content": "private"}], response_format={"type": "json_object"}))
    with patch("src.services.membership_llm_client.httpx.AsyncClient", side_effect=factory):
        results = await asyncio.gather(run(0), run(1))
    assert results == [{"tenant": "0"}, {"tenant": "1"}]
    for request in calls:
        tenant = request.headers["X-Tenant-ID"]
        assert request.headers["Authorization"] == "Bearer token-" + tenant
        assert request.headers["X-User-ID"] == str(int(tenant) + 1)
        body = json.loads(request.content)
        assert body["repairOnValidationFailure"] is False
        assert body["jsonSchema"] == {"type": "object"}
        assert "private" in body["prompt"]
        language = "en" if tenant == "0" else "zh"
        assert f"Reply language: {language}" in body["prompt"]
        assert reply_language.get() is None
        assert request.url.path == "/v2/documents/llm/structured-complete"
    with pytest.raises(HTTPException) as error:
        await adapter.generate_response([], response_format={"type": "json_object"})
    assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant,user,token,status", [(-1, 2, "t", 400), (True, 2, "t", 400), (1, None, "t", 401), (1, 2, None, 401)])
async def test_invalid_identity_never_makes_request(tenant, user, token, status):
    adapter = MembershipLLMClient()
    with patch("src.services.membership_llm_client.httpx.AsyncClient") as client:
        with adapter.request_scope(tenant, user, token), pytest.raises(HTTPException) as error:
            await adapter.generate_response([], response_format={"type": "json_object"})
    assert error.value.status_code == status
    client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,expected", [(401, {"secret": "private"}, 401), (403, {}, 403), (429, {}, 429), (200, {"schemaValid": False, "output": {"secret": "private"}}, 502), (200, [], 502)])
async def test_failure_does_not_expose_body_or_credentials(status, body, expected, caplog):
    adapter = MembershipLLMClient()
    real_client = httpx.AsyncClient
    def factory(**kwargs):
        return real_client(transport=configured_transport(lambda request: httpx.Response(status, json=body)), **kwargs)
    with patch("src.services.membership_llm_client.httpx.AsyncClient", side_effect=factory):
        with adapter.request_scope(1, 2, "secret-token"), pytest.raises(HTTPException) as error:
            await adapter.generate_response([{"role": "user", "content": "private"}], response_format={"type": "json_object"})
    assert error.value.status_code == expected
    assert "private" not in str(error.value) + caplog.text
    assert "secret-token" not in str(error.value) + caplog.text


@pytest.mark.asyncio
async def test_nested_scope_and_cancellation_restore_actor():
    adapter = MembershipLLMClient()
    with adapter.request_scope(1, 2, "outer"):
        with pytest.raises(asyncio.CancelledError):
            with adapter.request_scope(0, 3, "inner"):
                raise asyncio.CancelledError()
        assert adapter._actor.get() == (1, 2, "outer")
    assert adapter._actor.get() is None

@pytest.mark.asyncio
async def test_structured_error_preserves_only_safe_code(monkeypatch):
    adapter = MembershipLLMClient()
    original = httpx.AsyncClient
    def factory(**kwargs):
        return original(transport=configured_transport(lambda request: httpx.Response(422, json={
            'code': 'LLM_OUTPUT_NOT_JSON', 'message': 'PRIVATE-PROMPT', 'details': ['PRIVATE-MODEL-RESPONSE']})), **kwargs)
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient', factory)
    with adapter.request_scope(1, 2, 'secret-token'), pytest.raises(HTTPException) as error:
        await adapter.generate_response([], response_format={'type': 'json_object'})
    assert getattr(error.value, 'code', None) == 'LLM_OUTPUT_NOT_JSON'
    assert 'PRIVATE' not in str(error.value)


@pytest.mark.asyncio
async def test_size_diagnostics_never_log_successful_prompt_output_or_credentials(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger='src.services.membership_llm_client')
    adapter = MembershipLLMClient()
    original = httpx.AsyncClient
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient', lambda **kwargs:
        original(transport=configured_transport(lambda request: httpx.Response(200, json={
            'schemaValid': True, 'output': {'answer': 'PRIVATE_OUTPUT_CANARY'}})), **kwargs))
    with adapter.request_scope(1, '19', 'PRIVATE_TOKEN_CANARY'):
        await adapter.generate_response([{'role':'user','content':'PRIVATE_INPUT_CANARY'}], response_format={'type':'json_object'})
    assert 'Membership Chat input size:' in caplog.text and 'Membership Chat output size:' in caplog.text
    assert all(value not in caplog.text for value in ('PRIVATE_INPUT_CANARY','PRIVATE_OUTPUT_CANARY','PRIVATE_TOKEN_CANARY'))


@pytest.mark.asyncio
async def test_assistant_model_and_budget_use_only_its_independent_purpose(monkeypatch):
    requests = []
    def send(request):
        requests.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json={'purpose': 'membership.assistant', 'providers': [{'timeout': 42}]})
        return httpx.Response(200, json={'schemaValid': True, 'output': {'ok': True}})
    original = httpx.AsyncClient
    monkeypatch.setattr('src.services.membership_llm_client.httpx.AsyncClient',
        lambda **kwargs: original(transport=httpx.MockTransport(send), **kwargs))
    adapter = MembershipLLMClient()
    with adapter.request_scope(1, '19', 'test-token'):
        assert json.loads(await adapter.generate_response([], response_format={'type': 'json_object'})) == {'ok': True}
    assert requests[0].url.path == '/v2/llm/usage-configs/membership.assistant/resolved'
    assert json.loads(requests[1].content)['purpose'] == 'membership.assistant'
    assert requests[1].extensions['timeout']['read'] == 72


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome,status,code', [
    ([], 503, 'LLM_NOT_CONFIGURED'),
    (None, 503, 'LLM_CONFIG_INVALID'),
    (httpx.ConnectError('private'), 503, 'LLM_CONFIG_UNREACHABLE'),
    (httpx.ReadTimeout('private'), 504, 'LLM_CONFIG_TIMEOUT'),
])
async def test_model_configuration_errors_are_distinct(outcome, status, code):
    def resolve(request):
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(200, json={'purpose': 'membership.assistant', 'providers': outcome})
    client = httpx.AsyncClient(transport=httpx.MockTransport(resolve))
    with patch('src.services.membership_llm_client.httpx.AsyncClient', return_value=client), pytest.raises(HTTPException) as caught:
        await MembershipLLMClient().timeout_seconds(1, 2, 'secret')
    assert caught.value.status_code == status
    assert caught.value.detail == {'code': code}


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome,code', [
    (httpx.ConnectError('private'), 'LLM_UNREACHABLE'),
    (httpx.ReadTimeout('private'), 'LLM_TIMEOUT'),
    (httpx.Response(503, json={'code': 'LLM_NOT_CONFIGURED', 'message': 'private'}), 'LLM_NOT_CONFIGURED'),
    (httpx.Response(502, json={'code': 'LLM_PROVIDER_FAILURE', 'message': 'private'}), 'LLM_PROVIDER_FAILURE'),
])
async def test_model_call_errors_only_expose_known_codes(outcome, code):
    def complete(request):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    adapter = MembershipLLMClient()
    original = httpx.AsyncClient
    with patch('src.services.membership_llm_client.httpx.AsyncClient',
               side_effect=lambda **kw: original(transport=configured_transport(complete), **kw)):
        with adapter.request_scope(1, 2, 'secret'), pytest.raises(HTTPException) as caught:
            await adapter.generate_response([], response_format={'type': 'json_object'})
    assert caught.value.detail == {'code': code}
