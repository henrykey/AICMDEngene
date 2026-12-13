"""A member grant needs exact scoped records AND authoritative authorization."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from src.services.membership_outcomes import MembershipOutcomeVerifier, describe_effect

BODY = {'subject_type': 'member', 'subject_id': 41, 'resource_id': 88, 'grant_type': 'allow', 'rwx_mask': 1}
ROW = dict(BODY, id=501, tenant_id=7)
DEFINITION = {'id': 88, 'tenant_id': 7, 'code': 'member.read', 'resource': 'member', 'action': 'read', 'active': True}


def verifier(rows=None, allowed=True, definition=None, affiliation=None):
    async def execute(command, params, **kwargs):
        assert kwargs == {'tenant_id': 7, 'auth_token': 'caller'}
        if command == 'GET /v2/permissions':
            assert params['query']['subject_type'] == 'member' and params['query']['subject_id'] == 41 and params['query']['resource_id'] == 88
            values = deepcopy([ROW] if rows is None else rows)
            return {'data': values, 'meta': {'total': len(values)}}
        if command == 'GET /v2/members/{id}/orgs':
            assert params['path']['id'] == 41
            return {'data': deepcopy([{'tenant_id': 7, 'member_id': 41, 'org_id': 12, 'active': True}] if affiliation is None else affiliation)}
        if command == 'GET /v2/permissions/{id}':
            assert params == {'path': {'id': 88}}
            return deepcopy(DEFINITION if definition is None else definition)
        assert command == 'POST /v2/authz/check'
        assert params == {'body': {'on_behalf_of': 41, 'resource': 'member', 'action': 'read'}}
        return {'allowed': allowed}
    client = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    return MembershipOutcomeVerifier(client, 7, 'caller'), client


def test_explicit_member_grant_is_a_supported_effect_but_unproved_variants_are_not():
    effect = describe_effect('POST /v2/permissions', {'body': BODY})
    assert effect == {'kind': 'permission_grant', 'expected': BODY}
    for values in [dict(BODY, subject_type='role'), dict(BODY, subject_type='org'), dict(BODY, subject_id=True),
                   dict(BODY, resource_id=-1), dict(BODY, resource_id=0), dict(BODY, rwx_mask=True),
                   dict(BODY, rwx_mask=8), dict(BODY, org_id=12), dict(BODY, grant_type='ALLOW'), dict(BODY, grant_type=[]), dict(BODY, grant_type={}),
                   {key: value for key, value in BODY.items() if key != 'grant_type'}]:
        assert describe_effect('POST /v2/permissions', {'body': values}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('grant_type,allowed', [('allow', True), ('deny', False)])
async def test_grant_record_and_actual_authorization_are_independently_required(grant_type, allowed):
    body = dict(BODY, grant_type=grant_type)
    service, client = verifier(rows=[dict(ROW, grant_type=grant_type)], allowed=allowed)
    result = await service.observe(describe_effect('POST /v2/permissions', {'body': body}), response_id=501)
    assert result['status'] == 'verified'
    assert result['authorization'] == {'evaluated': True, 'member_id': 41, 'resource': 'member', 'action': 'read', 'allowed': allowed}
    assert sum(call.kwargs['command'] == 'POST /v2/authz/check' for call in client.execute.await_args_list) == 1
    assert all(call.kwargs['command'] != 'POST /v2/permissions' for call in client.execute.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [{'subject_id': 42}, {'subject_type': 'role'}, {'tenant_id': 8}, {'resource_id': 89},
    {'active': False}, {'rwx_mask': 7}, {'rwx_mask': True}, {'grant_type': 'deny'}, {'expires_at': '2099-01-01T00:00:00Z'}])
async def test_foreign_or_different_record_never_verifies(change):
    service, _ = verifier(rows=[dict(ROW, **change)])
    try:
        result = await service.observe(describe_effect('POST /v2/permissions', {'body': BODY}))
        assert result['status'] != 'verified'
    except ValueError:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed', [False, None, 1, 'true'])
async def test_allow_record_alone_or_invalid_decision_never_verifies(allowed):
    service, _ = verifier(allowed=allowed)
    result = await service.observe(describe_effect('POST /v2/permissions', {'body': BODY}))
    assert result['status'] != 'verified'


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [{'id': 89}, {'tenant_id': 0}, {'active': False}, {'code': 'role.read'},
    {'resource': None}, {'action': ''}])
async def test_wrong_or_inactive_permission_definition_cannot_verify(change):
    service, client = verifier(definition=dict(DEFINITION, **change))
    try:
        result = await service.observe(describe_effect('POST /v2/permissions', {'body': BODY}))
        assert result['status'] != 'verified'
    except ValueError:
        pass
    assert not any(call.kwargs['command'] == 'POST /v2/authz/check' for call in client.execute.await_args_list)


@pytest.mark.asyncio
async def test_expiry_duplicates_response_identity_and_tenant_membership_are_not_inferred():
    effect = describe_effect('POST /v2/permissions', {'body': BODY})
    for kwargs, response_id in [({'rows': [dict(ROW, expires_at='2000-01-01T00:00:00Z')]}, None),
        ({'rows': [ROW, dict(ROW, id=502)]}, None), ({}, 999), ({'affiliation': []}, None)]:
        service, _ = verifier(**kwargs)
        result = await service.observe(effect, response_id=response_id)
        assert result['status'] != 'verified'
    service, _ = verifier(rows=[])
    assert await service.before(effect) == {'before': 'absent'}
    service, _ = verifier()
    assert await service.before(effect) == {'before': 'present'}


@pytest.mark.asyncio
async def test_incomplete_grant_directory_and_permission_failures_are_not_success():
    from src.services.membership_directory import DirectoryIncomplete
    service, client = verifier()
    client.execute.side_effect = [{'data': [ROW], 'meta': {'total': 2}}, {'data': [], 'meta': {'total': 2}}]
    with pytest.raises(DirectoryIncomplete): await service.before(describe_effect('POST /v2/permissions', {'body': BODY}))
    service, client = verifier()
    client.execute.side_effect = PermissionError('synthetic denied read')
    with pytest.raises(PermissionError): await service.observe(describe_effect('POST /v2/permissions', {'body': BODY}))


@pytest.mark.asyncio
async def test_expired_matching_record_is_not_current_authorization_but_future_expiry_is_supported():
    body = dict(BODY, expires_at='2000-01-01T00:00:00Z')
    service, _ = verifier(rows=[dict(ROW, expires_at=body['expires_at'])])
    assert (await service.observe(describe_effect('POST /v2/permissions', {'body': body})))['status'] == 'expired'
    body['expires_at'] = '2099-01-01T00:00:00Z'
    service, _ = verifier(rows=[dict(ROW, expires_at='2099-01-01T08:00:00+08:00')])
    assert (await service.observe(describe_effect('POST /v2/permissions', {'body': body})))['status'] == 'verified'
