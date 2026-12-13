"""Independent readback for organization and position creation, never write retries."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.membership_outcomes import describe_effect, describe_mcp_effect, MembershipOutcomeVerifier
from tests.test_org_creation_contracts import ROOT, DEPT
from tests.test_role_creation_contracts import ROLE

ORG_BODY = {'name': '财务部', 'type': 'dept', 'parentId': 7, 'isTemporary': False}
ROLE_BODY = {key: value for key, value in ROLE.items() if key != 'id'}


def verifier(orgs=None, roles=None):
    async def execute(command, **kwargs):
        assert kwargs['tenant_id'] == 7 and kwargs['auth_token'] == 'caller'
        assert command.startswith('GET ')
        rows = (orgs if orgs is not None else [ROOT, DEPT]) if command == 'GET /v2/orgs' else (roles if roles is not None else [ROLE])
        return {'data': deepcopy(rows), 'meta': {'total': len(rows)}}
    client = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    return MembershipOutcomeVerifier(client, 7, 'caller'), client


@pytest.mark.parametrize('kind,body,tool,params', [
    ('org', ORG_BODY, 'create_org', {'name': '财务部', 'parent_id': 7}),
    ('role', ROLE_BODY, 'create_role', ROLE_BODY),
])
async def test_http_and_mcp_creation_have_same_effect_and_readback(kind, body, tool, params):
    effect = describe_effect('POST /v2/'+('orgs' if kind == 'org' else 'roles'), {'body': body})
    assert effect is not None and effect == describe_mcp_effect('MCP.membership.'+tool, params)
    service, client = verifier()
    result = await service.observe(effect, response_id=12 if kind == 'org' else 5)
    assert result['status'] == 'verified'
    assert all(call.kwargs['command'].startswith('GET ') for call in client.execute.await_args_list)


@pytest.mark.parametrize('kind', ['org', 'role'])
async def test_creation_before_evidence_is_absent_or_present_from_complete_directory(kind):
    effect = describe_effect('POST /v2/'+('orgs' if kind == 'org' else 'roles'), {'body': ORG_BODY if kind == 'org' else ROLE_BODY})
    assert effect is not None
    service, _ = verifier()
    assert await service.before(effect) == {'before': 'present'}
    service, _ = verifier(orgs=[ROOT], roles=[])
    assert await service.before(effect) == {'before': 'absent'}


@pytest.mark.parametrize('change', [{'parentId': None}, {'tenantId': 8}, {'type': 'team'}, {'isTemporary': True}])
async def test_wrong_organization_scope_or_attributes_cannot_verify(change):
    effect = describe_effect('POST /v2/orgs', {'body': ORG_BODY})
    assert effect is not None
    service, _ = verifier(orgs=[ROOT, dict(DEPT, **change)])
    try:
        observed = await service.observe(effect)
        assert observed['status'] != 'verified'
    except ValueError:
        pass


@pytest.mark.parametrize('change', [{'org_id': 7}, {'headcount': 99}, {'is_unique': True}, {'active': False}, {'description': '不同职责'}])
async def test_wrong_role_scope_or_attributes_cannot_verify(change):
    effect = describe_effect('POST /v2/roles', {'body': ROLE_BODY})
    assert effect is not None
    service, _ = verifier(roles=[dict(ROLE, **change)])
    assert (await service.observe(effect))['status'] != 'verified'


@pytest.mark.parametrize('kind', ['org', 'role'])
async def test_duplicate_or_wrong_response_identity_is_not_verified(kind):
    effect = describe_effect('POST /v2/'+('orgs' if kind == 'org' else 'roles'), {'body': ORG_BODY if kind == 'org' else ROLE_BODY})
    assert effect is not None
    service, _ = verifier()
    assert (await service.observe(effect, response_id=999))['status'] == 'mismatch'
    service, _ = verifier(orgs=[ROOT, DEPT, dict(DEPT, id=14)], roles=[ROLE, dict(ROLE, id=6)])
    assert (await service.observe(effect))['status'] == 'ambiguous'


@pytest.mark.parametrize('command,body', [('POST /v2/orgs', dict(ORG_BODY, validUntil='2099-01-01T00:00:00Z')),
    ('POST /v2/roles', dict(ROLE_BODY, code='obsolete'))])
def test_unsupported_create_fields_do_not_receive_partial_verification(command, body):
    assert describe_effect(command, {'body': body}) is None


async def test_parent_must_be_present_in_same_tenant_directory():
    effect = describe_effect('POST /v2/orgs', {'body': dict(ORG_BODY, parentId=999)})
    service, _ = verifier(orgs=[ROOT, dict(DEPT, parentId=999)])
    with pytest.raises(ValueError):
        await service.observe(effect)


async def test_incomplete_structure_directory_never_proves_creation_absence_or_success():
    from src.services.membership_directory import DirectoryIncomplete
    effect = describe_effect('POST /v2/orgs', {'body': ORG_BODY})
    service, client = verifier()
    client.execute.side_effect = [{'data': [ROOT], 'meta': {'total': 2}}, {'data': [], 'meta': {'total': 2}}]
    with pytest.raises(DirectoryIncomplete):
        await service.before(effect)
    client.execute.side_effect = [{'data': [ROOT], 'meta': {'total': 2}}, {'data': [], 'meta': {'total': 2}}]
    with pytest.raises(DirectoryIncomplete):
        await service.observe(effect)


@pytest.mark.parametrize('kind', ['org', 'role'])
def test_replanning_cannot_repeat_completed_structure_create_across_transports(kind):
    from src.services.execution_replanning import repaired_plan
    resource, body = ('orgs', ORG_BODY) if kind == 'org' else ('roles', ROLE_BODY)
    completed = {'command': 'POST /v2/'+resource, 'params': {'body': body}}
    pending = {'command': 'POST /v2/'+resource, 'params': {'body': dict(body, name='另一个目标')}}
    snapshot = {'prefix': [completed], 'remaining': [pending]}
    params = {'name': ORG_BODY['name'], 'parent_id': 7} if kind == 'org' else ROLE_BODY
    duplicate = {'command': 'MCP.membership.create_'+kind, 'params': params}
    with pytest.raises(ValueError, match='重复'):
        repaired_plan(snapshot, [duplicate])
    allowed = dict(duplicate, params=dict(params, name='另一个目标'))
    assert len(repaired_plan(snapshot, [allowed])) == 2
