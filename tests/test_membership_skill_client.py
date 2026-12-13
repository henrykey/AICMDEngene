import asyncio
import httpx
import pytest
from fastapi import HTTPException
from src.services.docintel_client import DocIntelClient

REF = {'name': 'membership-management', 'version': '1.0.0', 'hash': 'a' * 64}


def mock_api(monkeypatch, status=200, body=None):
    calls = []
    original = httpx.AsyncClient
    def handler(request):
        calls.append(request)
        assert request.headers['authorization'] == 'Bearer session'
        assert request.headers['x-tenant-id'] == '1'
        assert request.headers['x-user-id'] == '6'
        assert request.url.path == '/v2/skills/system/membership-management/instructions'
        return httpx.Response(status, json=dict(REF, text='Use current contracts') if body is None else body)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    return DocIntelClient('http://membership'), calls


def load(client, **kwargs):
    return asyncio.run(client.load_membership_skill(1, user_id='6', auth_token='session', **kwargs))


def test_reads_only_business_guidance_without_management_or_root(monkeypatch):
    client, calls = mock_api(monkeypatch)
    result = load(client)
    assert result == {'reference': REF, 'text': 'Use current contracts'}
    assert len(calls) == 1
    assert not calls[0].url.params
    assert 'session' not in str(result)


@pytest.mark.parametrize('status', [401, 403, 404, 503])
def test_denied_unavailable_disabled_or_revoked_never_falls_back(monkeypatch, status):
    client, calls = mock_api(monkeypatch, status=status)
    with pytest.raises(HTTPException) as error:
        load(client)
    assert error.value.status_code == (status if status in [401, 403] else 503)
    assert len(calls) == 1


@pytest.mark.parametrize('body', [[], {}, dict(REF, name='other', text='bad'), dict(REF, hash='invalid', text='bad'), dict(REF, text=''), dict(REF, text='x'*65537)])
def test_invalid_identity_or_content_is_rejected(monkeypatch, body):
    client, _ = mock_api(monkeypatch, body=body)
    with pytest.raises(HTTPException) as error:
        load(client)
    assert error.value.status_code == 502


def test_pinned_version_and_hash_forwarded_and_checked(monkeypatch):
    client, calls = mock_api(monkeypatch)
    assert load(client, reference=REF)['reference'] == REF
    assert dict(calls[0].url.params) == {'version': REF['version'], 'hash': REF['hash']}
    monkeypatch.undo()
    client, _ = mock_api(monkeypatch, body=dict(REF, hash='b'*64, text='new'))
    with pytest.raises(HTTPException) as error:
        load(client, reference=REF)
    assert error.value.status_code == 409


@pytest.mark.parametrize('label', ['.guide', '_guide', '-guide'])
def test_version_labels_match_store_contract(monkeypatch, label):
    client, _ = mock_api(monkeypatch, body=dict(REF, version=label, text='guide'))
    assert load(client)['reference']['version'] == label


@pytest.mark.parametrize('label', ['../escape', '.', '..', 'x'*65])
def test_unsafe_saved_version_rejected_before_http(monkeypatch, label):
    client, calls = mock_api(monkeypatch)
    with pytest.raises(HTTPException) as error:
        load(client, reference=dict(REF, version=label))
    assert error.value.status_code == 409
    assert calls == []
