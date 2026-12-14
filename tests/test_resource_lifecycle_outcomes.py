"""Resource outcomes use tenant-owned identities and complete authoritative readbacks."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.services.membership_outcomes import describe_effect, describe_mcp_effect, MembershipOutcomeVerifier, link_readback_evidence
from src.services.membership_directory import DirectoryIncomplete

BODY = {'system_code': 'ai.resource.test', 'name': 'Synthetic resource', 'type': 'function'}
ROW = dict(BODY, id=51, tenant_id=7, description=None, access_mode='whitelist', active=True,
           created_at='2026-12-14T00:00:00Z', created_by=19)
OTHER = dict(ROW, id=5, system_code='existing.read', name='Existing')
GRANT = {'id': 81, 'tenant_id': 7, 'resource_id': 51, 'subject_type': 'member', 'subject_id': 41, 'rwx_mask': 1}


def fixture(rows=None):
    state = {'resources': deepcopy([OTHER, ROW] if rows is None else rows), 'grants': [], 'incomplete': False}
    async def execute(command, params, **kwargs):
        assert kwargs == {'tenant_id': 7, 'auth_token': 'fixture'}
        assert command in {'GET /v2/resources', 'GET /v2/permissions'}
        query = params['query']
        if command == 'GET /v2/permissions':
            rows = [r for r in state['grants'] if r['resource_id'] == query['resource_id']]
        else:
            rows = state['resources']
            if 'system_code' in query:
                rows = [r for r in rows if r['system_code'] == query['system_code']]
                local = [r for r in rows if r['tenant_id'] == 7]
                rows = local or rows
            else:
                rows = list({r['system_code']: r for r in sorted(rows, key=lambda r: r['tenant_id'])}.values())
        return {'data': deepcopy(rows), 'meta': {'total': len(rows) + int(state['incomplete'])}}
    client = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    return state, MembershipOutcomeVerifier(client, 7, 'fixture')


@pytest.mark.parametrize('command,params,kind', [
    ('POST /v2/resources', {'body': BODY}, 'resource'),
    ('PUT /v2/resources/{id}', {'path': {'id': 51}, 'body': {'name': 'Renamed'}}, 'resource_update'),
    ('DELETE /v2/resources/51', {}, 'resource_delete'),
])
def test_resource_writes_are_supported_effects(command, params, kind):
    effect = describe_effect(command, params)
    assert effect is not None and effect['kind'] == kind


def test_mcp_resource_create_has_the_same_effect_as_http():
    assert describe_mcp_effect('MCP.membership.create_resource', BODY) == describe_effect('POST /v2/resources', {'body': BODY}) is not None


@pytest.mark.parametrize('command,params', [
    ('POST /v2/resources', {'body': dict(BODY, active=False)}),
    ('POST /v2/resources', {'body': dict(BODY, owner=41)}),
    ('POST /v2/resources', {'body': dict(BODY, name=' ')}),
    ('POST /v2/resources', {'body': dict(BODY, type='unknown')}),
    ('POST /v2/resources', {'body': dict(BODY, access_mode='unknown')}),
    ('PUT /v2/resources/51', {'path': {'id': 52}, 'body': {'name': 'Wrong ID'}}),
    ('PUT /v2/resources/{id}', {'path': {'id': True}, 'body': {'name': 'Wrong ID'}}),
    ('PUT /v2/resources/51', {'body': {'system_code': 'another'}}),
    ('PUT /v2/resources/51', {'body': {'active': 'false'}}),
    ('PUT /v2/resources/51', {'body': {}}),
    ('DELETE /v2/resources/51', {'body': {'force': True}}),
    ('DELETE /v2/resources/51', {'query': {'tenant_id': 8}}),
])
def test_unobservable_fields_and_conflicting_scope_are_not_partially_verified(command, params):
    assert describe_effect(command, params) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['none', 'wrong_tenant', 'wrong_id', 'wrong_name', 'duplicate', 'other_resource', 'extra_grant'])
async def test_create_uses_exact_code_identity_and_preserves_other_resources(change):
    state, v = fixture([OTHER]); effect = describe_effect('POST /v2/resources', {'body': BODY}); assert effect
    effect.update(await v.before(effect)); assert effect['before'] == 'absent'
    state['resources'].append(deepcopy(ROW))
    if change == 'wrong_tenant': state['resources'][-1]['tenant_id'] = 8
    if change == 'wrong_id': state['resources'][-1]['id'] = 52
    if change == 'wrong_name': state['resources'][-1]['name'] = 'Wrong'
    if change == 'duplicate': state['resources'].append(dict(ROW, id=52))
    if change == 'other_resource': state['resources'][0]['name'] = 'Changed'
    if change == 'extra_grant': state['grants'] = [deepcopy(GRANT)]
    try:
        result = await v.observe(effect, response_id=51)
        assert (result['status'] == 'verified') is (change == 'none')
    except ValueError:
        assert change == 'wrong_tenant'


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['update', 'delete'])
@pytest.mark.parametrize('change', ['none', 'wrong_tenant', 'other_resource', 'other_field', 'grants', 'missing_baseline'])
async def test_mutation_keeps_unrequested_state_and_checks_references(operation, change):
    state, v = fixture()
    command, params = ('PUT /v2/resources/51', {'body': {'name': 'Renamed'}}) if operation == 'update' else ('DELETE /v2/resources/51', {})
    effect = describe_effect(command, params); assert effect
    effect.update(await v.before(effect))
    if operation == 'update': state['resources'][1]['name'] = 'Renamed'
    else: state['resources'].pop()
    if change == 'wrong_tenant': effect['resource_before']['tenant_id'] = 8
    if change == 'other_resource': state['resources'][0]['name'] = 'Changed'
    if change == 'other_field':
        if operation == 'update': state['resources'][1]['description'] = 'Unrequested'
        else: state['resources'].append(deepcopy(ROW))
    if change == 'grants': state['grants'] = [deepcopy(GRANT)]
    if change == 'missing_baseline': effect.pop('resource_before')
    assert ((await v.observe(effect))['status'] == 'verified') is (change == 'none')


@pytest.mark.asyncio
async def test_delete_never_hides_dangling_grants_or_silently_revokes_them():
    state, v = fixture(); state['grants'] = [deepcopy(GRANT)]
    effect = describe_effect('DELETE /v2/resources/51', {}); assert effect; effect.update(await v.before(effect))
    state['resources'].pop()
    assert (await v.observe(effect))['status'] == 'remaining_resource_grants'
    assert state['grants'] == [GRANT]
    assert all(c.kwargs['command'].startswith('GET ') for c in v.client.execute.await_args_list)


@pytest.mark.asyncio
async def test_delete_can_reveal_global_template_without_deleting_or_modifying_it():
    template = dict(ROW, id=151, tenant_id=0, name='Global template')
    state, v = fixture([OTHER, template, ROW])
    effect = describe_effect('DELETE /v2/resources/51', {}); assert effect; effect.update(await v.before(effect))
    state['resources'] = [r for r in state['resources'] if r['id'] != 51]
    result = await v.observe(effect)
    assert result['status'] == 'verified'
    assert template in state['resources']


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['duplicate', 'foreign', 'global', 'incomplete'])
async def test_preflight_rejects_ambiguous_or_unowned_mutation(change):
    state, v = fixture()
    if change == 'duplicate': state['resources'].append(dict(ROW, id=52))
    if change == 'foreign': state['resources'][1]['tenant_id'] = 8
    if change == 'global': state['resources'][1]['tenant_id'] = 0
    if change == 'incomplete': state['incomplete'] = True
    effect = describe_effect('DELETE /v2/resources/51', {}); assert effect
    with pytest.raises((ValueError, DirectoryIncomplete)): await v.before(effect)


@pytest.mark.asyncio
async def test_existing_code_cannot_be_created_again():
    _, v = fixture(); effect = describe_effect('POST /v2/resources', {'body': BODY}); assert effect
    with pytest.raises(ValueError): await v.before(effect)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['none', 'tenant', 'execution', 'wrong_row', 'incomplete', 'filtered', 'before_write', 'source_failed', 'wrong_check_id', 'source_changed', 'malformed_meta'])
async def test_resource_readback_binds_same_execution_target_and_current_state(change):
    state, v = fixture([OTHER]); effect = describe_effect('POST /v2/resources', {'body': BODY}); assert effect; effect.update(await v.before(effect))
    state['resources'].append(deepcopy(ROW)); observed = await v.observe(effect, response_id=51)
    assert observed['status'] == 'verified'
    source = SimpleNamespace(step_number=1, command='POST /v2/resources', request_data={'body': BODY}, response_data=deepcopy(ROW), effect=effect, status='success', execution_id='run-A')
    read = SimpleNamespace(step_number=2, command='GET /v2/resources', request_data={'query': {'system_code': BODY['system_code']}}, response_data={'data': [deepcopy(ROW)], 'meta': {'total': 1}}, status='success', execution_id='run-A')
    check = dict(observed, step=1, kind='resource', tenant_id=7, execution_id='run-A')
    if change == 'tenant': check['tenant_id'] = 8
    if change == 'execution': check['execution_id'] = 'other'
    if change == 'wrong_row': read.response_data['data'][0]['name'] = 'Different'
    if change == 'incomplete': read.response_data['meta']['total'] = 2
    if change == 'filtered': read.request_data['query']['active'] = True
    if change == 'before_write': read.step_number = 0
    if change == 'source_failed': source.status = 'failed'
    if change == 'wrong_check_id': check['resource_id'] = 52
    if change == 'source_changed': source.request_data = {'body': dict(BODY, name='Different request')}
    if change == 'malformed_meta': read.response_data['meta'] = 1
    assert bool(link_readback_evidence([source, read], [check], 7)) is (change == 'none')


@pytest.mark.asyncio
@pytest.mark.parametrize('change_grant', [False, True])
async def test_resource_rename_allows_only_the_derived_grant_display_name_to_change(change_grant):
    state, v = fixture()
    state['grants'] = [dict(GRANT, grant_type='allow', resource_name=ROW['name'], created_by=19, created_at='2026-12-14T00:00:00Z')]
    effect = describe_effect('PUT /v2/resources/51', {'body': {'name': 'Renamed'}}); assert effect
    effect.update(await v.before(effect))
    state['resources'][1]['name'] = 'Renamed'
    # PermissionManagementServiceImpl.convertToPermissionGrant derives resource_name from the resource row.
    state['grants'][0]['resource_name'] = 'Renamed'
    if change_grant: state['grants'][0]['rwx_mask'] = 7
    assert ((await v.observe(effect))['status'] == 'verified') is (not change_grant)
