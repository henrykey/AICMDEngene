"""Readback contract tests against the actual Membership response shapes."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from src.services.membership_outcomes import MembershipOutcomeVerifier, describe_effect
from src.services.membership_directory import DirectoryIncomplete, read_directory

MEMBER = {'id': 41, 'username': 'alice', 'email': 'alice@example.invalid', 'isVirtual': False}
AFFILIATION = {'tenant_id': 7, 'member_id': 41, 'org_id': 12, 'active': True, 'relation_type': 'secondary', 'valid_until': None}
CREATE = describe_effect('POST /v2/members', {'body': {'username': 'alice', 'email': 'alice@example.invalid'}})


def fixture(members=None, affiliations=None, roles=None):
    async def respond(command, params, tenant_id, auth_token):
        assert tenant_id == 7 and auth_token == 'caller'
        assert command.startswith('GET ')
        if command == 'GET /v2/members':
            assert params['query']['keyword'] == 'alice'
            return {'data': members if members is not None else [dict(MEMBER)], 'meta': {'total': len(members) if members is not None else 1}}
        if command.endswith('/orgs'):
            return {'data': affiliations if affiliations is not None else [dict(AFFILIATION)]}
        if command.endswith('/roles'):
            return roles if roles is not None else [{'role': {'id': 5}, 'org_id': 12}]
        raise AssertionError(command)
    client = AsyncMock()
    client.execute.side_effect = respond
    return MembershipOutcomeVerifier(client, 7, 'caller'), client


def test_exact_member_readback_preserves_tenant_and_requires_complete_directory():
    verifier, client = fixture()
    result = asyncio.run(verifier.observe(CREATE, response_id=41))
    assert result['status'] == 'verified' and result['response']['id'] == 41
    assert len(client.execute.await_args_list) == 2


@pytest.mark.parametrize('rows,status', [([], 'missing'), ([dict(MEMBER, email='other@example.invalid')], 'mismatch'),
    ([dict(MEMBER), dict(MEMBER, id=42)], 'ambiguous')])
def test_missing_mismatched_or_ambiguous_member_is_not_verified(rows, status):
    verifier, _ = fixture(members=rows)
    assert asyncio.run(verifier.observe(CREATE))['status'] == status


def test_member_outside_actual_tenant_cannot_be_verified():
    verifier, _ = fixture(affiliations=[dict(AFFILIATION, tenant_id=8)])
    with pytest.raises(ValueError): asyncio.run(verifier.observe(CREATE))
    verifier, _ = fixture(affiliations=[])
    assert asyncio.run(verifier.observe(CREATE))['status'] == 'missing_tenant_membership'


@pytest.mark.parametrize('body', [
    {'username': 'alice', 'email': 'a@b.invalid', 'password': 'not-stored-by-verifier'},
    {'username': 'alice', 'email': 'a@b.invalid', 'description': 'not returned by actual DTO'},
    {'username': 'alice', 'email': 'a@b.invalid', 'is_virtual': True},
])
def test_unobservable_or_unsupported_create_fields_are_not_claimed_verified(body):
    assert describe_effect('POST /v2/members', {'body': body}) is None


def test_preflight_distinguishes_existing_identity_from_absence():
    verifier, _ = fixture(members=[])
    assert asyncio.run(verifier.before(CREATE)) == {'before': 'absent'}
    verifier, _ = fixture()
    assert asyncio.run(verifier.before(CREATE)) == {'before': 'present'}


@pytest.mark.parametrize('kind,body', [('orgs', {'org_id': 12}), ('roles', {'role_id': 5, 'org_id': 12})])
def test_assignment_readback_uses_exact_member_org_role_and_validity(kind, body):
    verifier, _ = fixture()
    effect = describe_effect(f'POST /v2/members/{{id}}/{kind}', {'path': {'id': 41}, 'body': body})
    assert asyncio.run(verifier.observe(effect))['status'] == 'verified'
    invalid = deepcopy(effect)
    invalid['target_id'] = 999
    assert asyncio.run(verifier.observe(invalid))['status'] == 'mismatch'


def test_role_record_does_not_prove_effective_permissions_or_requested_expiry():
    verifier, _ = fixture(roles=[{'role': {'id': 5}, 'org_id': 12, 'expires_at': '2099-01-01T00:00:00Z'}])
    effect = describe_effect('POST /v2/members/{id}/roles', {'path': {'id': 41}, 'body': {'role_id': 5}})
    assert asyncio.run(verifier.observe(effect))['status'] == 'mismatch'
    effect['expected']['expires_at'] = '2099-01-01T00:00:00+00:00'
    assert asyncio.run(verifier.observe(effect))['status'] == 'verified'
    assert describe_effect('POST /v2/members/{id}/permissions', {'path': {'id': 41}, 'body': {}}) is None


def test_incomplete_directory_never_becomes_absence_proof():
    client = AsyncMock()
    client.execute.side_effect = [
        {'data': [dict(MEMBER)], 'meta': {'total': 2}},
        {'data': [], 'meta': {'total': 2}},
    ]
    with pytest.raises(DirectoryIncomplete):
        asyncio.run(read_directory(client, 'GET /v2/members', 'caller', 7))
