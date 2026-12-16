"""Readback predicates for explicitly supported Membership effects, never write retries."""
import re
import hashlib
import json
import httpx
from datetime import datetime, timezone
from src.services.membership_directory import read_directory
from src.services.membership_contracts import member_create_payload


CREATE_EFFECT_KINDS = {'member', 'organization', 'role', 'permission_grant', 'role_permission_grant', 'resource'}
RESOURCE_EFFECT_KINDS = {'resource', 'resource_update', 'resource_delete'}
ORGANIZATION_MUTATION_KINDS = {'organization_update', 'organization_status', 'organization_delete'}
ROLE_MUTATION_KINDS = {'role_update', 'role_delete', 'role_revoke'}


def positive_id(value):
    if isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
        return None
    return int(value)


def activation_profile_hash(profile):
    keys = ('id', 'username', 'email', 'fullName', 'nickname', 'phone', 'isVirtual', 'agentType', 'ownerMemberId', 'createdAt')
    return hashlib.sha256(json.dumps({key: profile.get(key) for key in keys}, sort_keys=True).encode()).hexdigest()


def affiliation_hash(rows):
    if not isinstance(rows, list) or any(not isinstance(row, dict) or positive_id(row.get('org_id')) is None for row in rows):
        raise ValueError('Affiliation identity could not be verified')
    return hashlib.sha256(json.dumps(sorted(rows, key=lambda row: int(row['org_id'])), sort_keys=True).encode()).hexdigest()


def member_roles_hash(rows):
    if (not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get('role'), dict)
            or positive_id(row['role'].get('id')) is None for row in rows)):
        raise ValueError('Member role identities could not be verified')
    return hashlib.sha256(json.dumps(sorted(rows, key=lambda row: int(row['role']['id'])), sort_keys=True).encode()).hexdigest()


def same_time(actual, expected):
    if actual is None or expected is None:
        return actual is expected
    try:
        return datetime.fromisoformat(actual.replace('Z', '+00:00')) == datetime.fromisoformat(expected.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return False


def supervisor_matches(view, org_id, role_id):
    if (not isinstance(view, dict) or positive_id(view.get('org_id')) != org_id
            or positive_id(view.get('supervisor_role_id')) != role_id
            or not isinstance(view.get('options'), list)):
        return False
    options = view['options']
    return (all(isinstance(row, dict) and positive_id(row.get('role_id')) is not None for row in options)
            and sum(positive_id(row['role_id']) == role_id for row in options) == 1)


def _organization_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _organization_profile_hash(row, expected):
    excluded = set(expected) | {'updatedAt'}
    for key, derived in [('name', 'originalName'), ('type', 'originalType'), ('active', 'status')]:
        if key in expected:
            excluded.add(derived)
    return _organization_hash({key: value for key, value in row.items() if key not in excluded})


def _role_profile_hash(row, expected):
    ignored = {'updatedAt'} if expected else set()
    ignored.update(expected)
    if 'name' in expected: ignored.add('originalName')
    if 'description' in expected: ignored.add('originalDescription')
    return _organization_hash({key: value for key, value in row.items() if key not in ignored})


def _role_assignment_hash(rows, role_id, omit_target):
    member_roles_hash(rows)
    normalized = [dict(row, role={'id': role_id}) if row['role']['id'] == role_id else row
        for row in rows if not (omit_target and row['role']['id'] == role_id)]
    return _organization_hash(sorted(normalized, key=_organization_hash))


def describe_effect(command, params):
    body = params.get('body', {})
    if not isinstance(body, dict):
        return None
    resource = re.fullmatch(r'(POST|PUT|DELETE) /v2/resources(?:/(\{id\}|[0-9]+))?', command)
    if resource:
        method, literal = resource.groups()
        path = params.get('path') or {}
        if params.get('query') or set(path) - {'id'}:
            return None
        if method == 'POST':
            if literal or path or set(body) - {'system_code', 'name', 'description', 'type', 'access_mode', 'active'}:
                return None
            if any(not isinstance(body.get(key), str) or not body[key].strip() for key in ('system_code', 'name', 'type')):
                return None
            if 'active' in body and body['active'] is not True:
                return None
            expected = dict(body, access_mode=body.get('access_mode', 'whitelist'), active=True)
        else:
            resource_id = positive_id(path.get('id', literal))
            if (literal is None or resource_id is None or literal.isdigit() and int(literal) != resource_id):
                return None
            if method == 'DELETE':
                return None if body else {'kind': 'resource_delete', 'resource_id': resource_id, 'expected': {}}
            if not body or set(body) - {'name', 'description', 'type', 'access_mode', 'active'}:
                return None
            expected = dict(body)
        if ('name' in expected and (not isinstance(expected['name'], str) or not expected['name'].strip())
                or 'description' in expected and expected['description'] is not None and not isinstance(expected['description'], str)
                or 'type' in expected and expected['type'] not in ('function', 'data')
                or 'access_mode' in expected and expected['access_mode'] not in ('whitelist', 'blacklist')
                or 'active' in expected and not isinstance(expected['active'], bool)):
            return None
        return ({'kind': 'resource', 'expected': expected} if method == 'POST'
                else {'kind': 'resource_update', 'resource_id': resource_id, 'expected': expected})
    organization = re.fullmatch(r'(PATCH|DELETE|POST) /v2/orgs/(\{id\}|[0-9]+)(?:/(activate|deactivate))?', command)
    if organization:
        method, literal, action = organization.groups()
        path = params.get('path') or {}
        org_id = positive_id(path.get('id', literal))
        if (org_id is None or params.get('query') or set(path) - {'id'}
                or any(positive_id(value) != org_id for value in path.values())
                or literal.isdigit() and int(literal) != org_id):
            return None
        if method == 'POST' and action and not body:
            return {'kind': 'organization_status', 'org_id': org_id, 'expected': {'active': action == 'activate'}}
        if method == 'DELETE' and action is None and not body:
            return {'kind': 'organization_delete', 'org_id': org_id, 'expected': {}}
        if method != 'PATCH' or action or not body or set(body) - {'name', 'description', 'type', 'parentId', 'isTemporary'}:
            return None
        if any(key in body and (not isinstance(body[key], str) or not body[key].strip()) for key in ('name', 'description', 'type')):
            return None
        if ('parentId' in body and body['parentId'] is not None and positive_id(body['parentId']) is None
                or 'isTemporary' in body and not isinstance(body['isTemporary'], bool)):
            return None
        return {'kind': 'organization_update', 'org_id': org_id, 'expected': dict(body)}
    role = re.fullmatch(r'(PATCH|DELETE|POST) /v2/roles/(\{id\}|[0-9]+)(?:/members(?:/(\{memberId\}|[0-9]+))?)?', command)
    if role:
        method, literal, member_literal = role.groups()
        path = params.get('path') or {}
        role_id = positive_id(path.get('id', literal))
        if (role_id is None or params.get('query') or set(path) - {'id', 'memberId'}
                or literal.isdigit() and int(literal) != role_id):
            return None
        if '/members' in command:
            if method == 'POST' and member_literal is None and set(body) == {'memberId'} and set(path) <= {'id'}:
                return describe_effect('POST /v2/members/{id}/roles', {'path': {'id': body['memberId']}, 'body': {'role_id': role_id}})
            member_id = positive_id(path.get('memberId', member_literal))
            if (method != 'DELETE' or member_literal is None or body or member_id is None
                    or member_literal and member_literal.isdigit() and int(member_literal) != member_id):
                return None
            return {'kind': 'role_revoke', 'member_id': member_id, 'target_id': role_id, 'expected': {}}
        if set(path) - {'id'}:
            return None
        if method == 'DELETE' and not body:
            return {'kind': 'role_delete', 'role_id': role_id, 'expected': {}}
        if (method != 'PATCH' or not body or set(body) - {'name', 'description', 'active'}
                or any(key in body and not isinstance(body[key], str) for key in ('name', 'description'))
                or 'name' in body and not body['name'].strip()
                or 'active' in body and not isinstance(body['active'], bool)):
            return None
        return {'kind': 'role_update', 'role_id': role_id, 'expected': dict(body)}
    deletion = re.fullmatch(r'DELETE /v2/members/(\{id\}|\{member_id\}|[0-9]+)', command)
    if deletion:
        path = params.get('path') or {}
        member = positive_id(path.get('id', path.get('member_id', deletion[1])))
        if (member is None or body or params.get('query') or set(path) - {'id', 'member_id'}
                or any(positive_id(value) != member for value in path.values())
                or (deletion[1].isdigit() and int(deletion[1]) != member)):
            return None
        return {'kind': 'member_delete', 'member_id': member, 'expected': {}}
    if command == 'POST /v2/roles/grant':
        if params.get('path') or params.get('query') or set(body) - {'member_id', 'role_id', 'org_id', 'expires_at'}:
            return None
        return describe_effect('POST /v2/members/{id}/roles', {'path': {'id': body.get('member_id')},
            'body': {key: value for key, value in body.items() if key != 'member_id'}})
    profile = re.fullmatch(r'(PATCH|PUT) /v2/members/(\{id\}|\{member_id\}|[0-9]+)', command)
    activation = re.fullmatch(r'POST /v2/members/(\{id\}|\{member_id\}|[0-9]+)/(activate|deactivate)', command)
    if profile or activation:
        match = profile or activation
        literal = match[2] if profile else match[1]
        path = params.get('path') or {}
        member = positive_id(path.get('id', path.get('member_id', literal)))
        if (member is None or params.get('query') or set(path) - {'id', 'member_id'}
                or any(positive_id(value) != member for value in path.values())
                or (str(literal).isdigit() and int(literal) != member)):
            return None
        if activation:
            return None if body else {'kind': 'member_status', 'member_id': member, 'expected': {'status': 'active' if activation[2] == 'activate' else 'inactive'}}
        if (not body or set(body) - {'fullName', 'nickname', 'email', 'phone', 'status'}
                or any(value is not None and not isinstance(value, str) for value in body.values())
                or ('status' in body and body['status'] not in {'active', 'inactive', 'suspended'})):
            return None
        return {'kind': 'member_update', 'member_id': member, 'expected': dict(body)}
    removal = re.fullmatch(r'DELETE /v2/members/(\{id\}|\{member_id\}|[0-9]+)/orgs/(\{org_id\}|[0-9]+)', command)
    if removal:
        path = params.get('path') or {}
        member = positive_id(path.get('id', path.get('member_id', removal[1])))
        target = positive_id(path.get('org_id', removal[2]))
        if member is None or target is None or body or params.get('query'):
            return None
        return {'kind': 'org_removal', 'member_id': member, 'target_id': target, 'expected': {}}
    supervisor = re.fullmatch(r'PUT /v2/orgs/(\{id\}|[0-9]+)/supervisor-role', command)
    if supervisor:
        org_id = positive_id((params.get('path') or {}).get('id', supervisor[1]))
        role_id = positive_id(body.get('supervisor_role_id'))
        if org_id is None or role_id is None or set(body) != {'supervisor_role_id'}:
            return None
        return {'kind': 'org_supervisor', 'org_id': org_id, 'target_id': role_id,
                'expected': {'supervisor_role_id': role_id}}
    role_permission_removal = re.fullmatch(r'DELETE /v2/roles/(\{id\}|[0-9]+)/permissions/(\{permission_id\}|[0-9]+)', command)
    if role_permission_removal:
        path = params.get('path') or {}
        role = positive_id(path.get('id', role_permission_removal[1]))
        resource = positive_id(path.get('permission_id', role_permission_removal[2]))
        if role is None or resource is None or body or params.get('query') or set(path) - {'id', 'permission_id'}:
            return None
        return {'kind': 'permission_revoke', 'role_id': role, 'resource_id': resource}
    revocation = re.fullmatch(r'DELETE /v2/permissions/(\{id\}|[0-9]+)', command)
    if revocation:
        path = params.get('path') or {}
        identifier = positive_id(path.get('id', revocation[1]))
        if identifier is None or body or params.get('query') or set(path) - {'id'}:
            return None
        return {'kind': 'permission_revoke', 'permission_id': identifier}
    if command == 'POST /v2/permissions/revoke':
        if (set(body) != {'member_id', 'permission_id'} or params.get('path') or params.get('query')
                or positive_id(body['member_id']) is None or positive_id(body['permission_id']) is None):
            return None
        return {'kind': 'permission_revoke', 'member_id': positive_id(body['member_id']),
                'resource_id': positive_id(body['permission_id'])}
    if command == 'POST /v2/permissions':
        required = {'subject_type', 'subject_id', 'resource_id', 'grant_type', 'rwx_mask'}
        if not required <= body.keys() or set(body) - required - {'expires_at'}:
            return None
        if (body['subject_type'] not in {'member', 'role'} or positive_id(body['subject_id']) is None
                or positive_id(body['resource_id']) is None or not isinstance(body['grant_type'], str)
                or body['grant_type'] not in {'allow', 'deny'}
                or isinstance(body['rwx_mask'], bool) or not isinstance(body['rwx_mask'], int)
                or not 0 <= body['rwx_mask'] <= 7):
            return None
        return {'kind': 'permission_grant' if body['subject_type'] == 'member' else 'role_permission_grant', 'expected': dict(body,
            subject_id=positive_id(body['subject_id']), resource_id=positive_id(body['resource_id']))}
    if command == 'POST /v2/members':
        allowed = {'username', 'email', 'fullName', 'nickname', 'phone', 'isVirtual', 'agentType', 'ownerMemberId'}
        if set(body) - allowed or not all(isinstance(body.get(key), str) and body[key].strip() for key in ('username', 'email')):
            return None
        expected = dict(body, isVirtual=body.get('isVirtual', False))
        if not isinstance(expected['isVirtual'], bool) or (expected['isVirtual'] and
            (not isinstance(expected.get('agentType'), str) or not expected['agentType'].strip() or positive_id(expected.get('ownerMemberId')) is None)):
            return None
        return {'kind': 'member', 'expected': expected}
    if command in {'POST /v2/orgs', 'POST /v2/roles'}:
        organization = command.endswith('/orgs')
        allowed = ({'name', 'type', 'parentId', 'description', 'isTemporary'} if organization else
                   {'name', 'org_id', 'description', 'is_position', 'active', 'headcount', 'is_unique'})
        if set(body) - allowed or not isinstance(body.get('name'), str) or not body['name'].strip():
            return None
        expected = dict(body)
        if organization:
            if body.get('parentId') is not None and positive_id(body['parentId']) is None:
                return None
            expected.update(type=body.get('type', 'dept'), parentId=positive_id(body.get('parentId')),
                            isTemporary=body.get('isTemporary', False))
            if not isinstance(expected['isTemporary'], bool) or not isinstance(expected['type'], str):
                return None
        else:
            if positive_id(body.get('org_id')) is None:
                return None
            expected.update(org_id=positive_id(body['org_id']), is_position=body.get('is_position', False), active=body.get('active', True))
            if not all(isinstance(expected[key], bool) for key in ('is_position', 'active')):
                return None
            if body.get('headcount') is not None and (isinstance(body['headcount'], bool) or not isinstance(body['headcount'], int) or body['headcount'] < 0):
                return None
            if body.get('is_unique') is not None and not isinstance(body['is_unique'], bool):
                return None
        return {'kind': 'organization' if organization else 'role', 'expected': expected}
    match = re.fullmatch(r'POST /v2/members/(\{id\}|\{member_id\}|[0-9]+)/(orgs|roles)', command)
    if not match:
        return None
    path = params.get('path', {})
    member = positive_id(path.get('id', path.get('member_id', match[1])))
    kind = match[2]
    allowed = {'org_id', 'relation_type', 'valid_until'} if kind == 'orgs' else {'role_id', 'org_id', 'expires_at'}
    target = positive_id(body.get('org_id' if kind == 'orgs' else 'role_id'))
    if member is None or target is None or set(body) - allowed:
        return None
    return {'kind': kind, 'member_id': member, 'target_id': target, 'expected': body}


def describe_mcp_effect(command, params):
    if command == 'MCP.membership.create_resource':
        body = {key: value for key, value in params.items() if key not in {'auth_token', 'tenant_id'}}
        # None means omitted; an explicit empty description must remain observable.
        if body.get('description') is None:
            body.pop('description', None)
        body['access_mode'] = body.get('access_mode', 'whitelist')
        return describe_effect('POST /v2/resources', {'body': body})
    if command == 'MCP.membership.delete_member':
        if set(params) - {'member_id', 'auth_token', 'tenant_id'}:
            return None
        return describe_effect('DELETE /v2/members/{id}', {'path': {'id': params.get('member_id')}})
    if command == 'MCP.membership.update_member':
        allowed = {'member_id', 'full_name', 'nickname', 'email', 'phone', 'status', 'auth_token', 'tenant_id'}
        if set(params) - allowed:
            return None
        body = {'fullName' if key == 'full_name' else key: value for key, value in params.items()
                if key not in {'member_id', 'auth_token', 'tenant_id'} and value is not None}
        return describe_effect('PUT /v2/members/{id}', {'path': {'id': params.get('member_id')}, 'body': body})
    if command in {'MCP.membership.create_org', 'MCP.membership.create_role'}:
        body = {key: value for key, value in params.items() if key not in {'auth_token', 'tenant_id'}}
        if command.endswith('create_org'):
            if body.pop('valid_until', None) is not None:
                return None
            force = body.pop('force_create', False)
            if not isinstance(force, bool):
                return None
            for source, target in (('parent_id', 'parentId'), ('is_temporary', 'isTemporary')):
                if source in body:
                    body[target] = body.pop(source)
            body.setdefault('type', 'company' if body.get('parentId') is None else 'dept')
            return describe_effect('POST /v2/orgs', {'body': body})
        return describe_effect('POST /v2/roles', {'body': body})
    if command == 'MCP.membership.create_member':
        allowed = {'username', 'email', 'password', 'is_virtual', 'agent_type', 'owner_member_id',
                   'full_name', 'nickname', 'phone', 'auth_token', 'tenant_id'}
        if set(params) - allowed or not {'username', 'email'} <= params.keys():
            return None
        try:
            body = member_create_payload(**{key: value for key, value in params.items() if key not in {'auth_token', 'tenant_id'}})
        except ValueError:
            return None
        return describe_effect('POST /v2/members', {'body': body})
    mapping = {'MCP.membership.assign_role': ('roles', 'role_id', {'member_query', 'role_query'}),
               'MCP.membership.assign_member_to_org': ('orgs', 'org_id', {'member_query', 'org_query'})}
    if command not in mapping:
        return None
    path, target_key, queries = mapping[command]
    allowed = {'id', 'member_id', target_key, 'auth_token', 'tenant_id'} | queries
    if path == 'orgs':
        allowed.add('relation_type')
    if set(params) - allowed:
        return None
    member, target = positive_id(params.get('member_id')), positive_id(params.get(target_key))
    if member is None or target is None:
        return None
    body = {target_key: target}
    if params.get('relation_type') is not None:
        body['relation_type'] = params['relation_type']
    return describe_effect(f'POST /v2/members/{{id}}/{path}', {'path': {'id': member}, 'body': body})


class MembershipOutcomeVerifier:
    def __init__(self, client, tenant_id, auth_token):
        self.client, self.tenant_id, self.auth_token = client, tenant_id, auth_token

    async def read(self, command, params):
        return await self.client.execute(command=command, params=params,
            tenant_id=self.tenant_id, auth_token=self.auth_token)

    async def members(self, username):
        rows = await read_directory(self.client, 'GET /v2/members', self.auth_token, self.tenant_id,
                                    query={'keyword': username})
        return [row for row in rows if row.get('username') == username]

    async def structure_candidates(self, effect):
        orgs = await read_directory(self.client, 'GET /v2/orgs', self.auth_token, self.tenant_id)
        if any(positive_id(row.get('tenantId')) != self.tenant_id or 'parentId' not in row for row in orgs):
            raise ValueError('Organization scope could not be verified')
        expected = effect['expected']
        if effect['kind'] == 'organization':
            if expected['parentId'] is not None and expected['parentId'] not in {positive_id(row['id']) for row in orgs}:
                raise ValueError('Organization parent scope could not be verified')
            return [row for row in orgs if row.get('name') == expected['name'] and row.get('parentId') == expected['parentId']]
        org_ids = {positive_id(row['id']) for row in orgs}
        rows = await read_directory(self.client, 'GET /v2/roles', self.auth_token, self.tenant_id)
        normalized = []
        for row in rows:
            org = positive_id(row.get('org_id', row.get('orgId')))
            if org is None or org not in org_ids or ('org_id' in row and 'orgId' in row and positive_id(row['org_id']) != positive_id(row['orgId'])):
                raise ValueError('Role scope could not be verified')
            normalized.append(dict(row, org_id=org))
        return [row for row in normalized if row.get('name') == expected['name']]

    async def grant_records(self, effect):
        expected = effect['expected']
        rows = await read_directory(self.client, 'GET /v2/permissions', self.auth_token, self.tenant_id,
            query={'subject_type': expected['subject_type'], 'subject_id': expected['subject_id'], 'resource_id': expected['resource_id']})
        if any(positive_id(row.get('tenant_id')) != self.tenant_id or row.get('subject_type') != expected['subject_type']
                or positive_id(row.get('subject_id')) != expected['subject_id']
                or positive_id(row.get('resource_id')) != expected['resource_id']
                or positive_id(row.get('id')) is None or not isinstance(row.get('grant_type'), str)
                or row['grant_type'] not in {'allow', 'deny'}
                or ('active' in row and row['active'] is not True)
                or isinstance(row.get('rwx_mask'), bool) or not isinstance(row.get('rwx_mask'), int)
                or not 0 <= row['rwx_mask'] <= 7 for row in rows):
            raise ValueError('Grant record scope could not be verified')
        return rows

    async def observe_grant(self, effect, response_id):
        expected = effect['expected']
        rows = await self.grant_records(effect)
        if len(rows) != 1:
            return {'status': 'ambiguous' if rows else 'missing'}
        row = rows[0]
        if (response_id is not None and positive_id(row['id']) != positive_id(response_id)) or any(
                row.get(key) != value for key, value in expected.items() if key != 'expires_at') or not same_time(
                    row.get('expires_at'), expected.get('expires_at')):
            return {'status': 'mismatch'}
        if row.get('expires_at') is not None:
            try:
                expiry = datetime.fromisoformat(row['expires_at'].replace('Z', '+00:00'))
                if expiry <= datetime.now(timezone.utc):
                    return {'status': 'expired'}
            except (ValueError, TypeError, AttributeError):
                raise ValueError('Grant expiry could not be verified') from None
        if effect['kind'] == 'role_permission_grant':
            await self.permission_subject(row)
            # A role grant is a record, not a claim about any member's effective decision.
            return {'status': 'verified', 'response': row}
        if not await self.affiliations(expected['subject_id']):
            return {'status': 'missing_tenant_membership'}
        definition = await self.read('GET /v2/permissions/{id}', {'path': {'id': expected['resource_id']}})
        if not isinstance(definition, dict):
            raise ValueError('Permission definition could not be verified')
        resource, action = definition.get('resource'), definition.get('action')
        if (positive_id(definition.get('id')) != expected['resource_id']
                or positive_id(definition.get('tenant_id')) != self.tenant_id or definition.get('active') is not True
                or not all(isinstance(value, str) and value.strip() and value == value.strip() for value in (resource, action))
                or definition.get('code') != resource + '.' + action):
            return {'status': 'invalid_permission_definition'}
        result = await self.read('POST /v2/authz/check', {'body': {
            'on_behalf_of': expected['subject_id'], 'resource': resource, 'action': action}})
        if not isinstance(result, dict) or not isinstance(result.get('allowed'), bool):
            return {'status': 'invalid_authorization'}
        decision = {'evaluated': True, 'member_id': expected['subject_id'],
                    'resource': resource, 'action': action, 'allowed': result['allowed']}
        if result['allowed'] is not (expected['grant_type'] == 'allow'):
            return {'status': 'authorization_mismatch', 'authorization': decision}
        return {'status': 'verified', 'response': row, 'authorization': decision}

    async def permission_subject(self, row):
        if row.get('subject_type') == 'member':
            if not await self.affiliations(positive_id(row.get('subject_id')), active_only=False):
                raise ValueError('Permission member tenant ownership could not be verified')
        elif row.get('subject_type') == 'role':
            role = await self.read('GET /v2/roles/{id}', {'path': {'id': positive_id(row.get('subject_id'))}})
            orgs = await self.organization_directory()
            if (not isinstance(role, dict) or positive_id(role.get('id')) != positive_id(row.get('subject_id'))
                    or positive_id(role.get('org_id', role.get('orgId'))) not in {positive_id(x.get('id')) for x in orgs}):
                raise ValueError('Permission role tenant ownership could not be verified')
        else:
            raise ValueError('Permission subject is unsupported')

    async def permission_directory(self):
        rows = await read_directory(self.client, 'GET /v2/permissions', self.auth_token, self.tenant_id)
        if (any(not isinstance(row, dict) or positive_id(row.get('id')) is None
                or positive_id(row.get('tenant_id')) != self.tenant_id for row in rows)
                or len({row['id'] for row in rows}) != len(rows)):
            raise ValueError('Permission directory scope could not be verified')
        return sorted([{k: v for k, v in row.items() if k != 'resource_name'} for row in rows], key=lambda x: x['id'])

    async def permission_before(self, effect):
        rows = await self.permission_directory()
        matches = [row for row in rows if (row['id'] == effect['permission_id'] if 'permission_id' in effect else
            row.get('subject_type') == ('member' if 'member_id' in effect else 'role')
            and row.get('subject_id') == effect.get('member_id', effect.get('role_id'))
            and row.get('resource_id') == effect['resource_id'])]
        if len(matches) != 1:
            raise ValueError('Permission revocation target is missing or ambiguous')
        row = matches[0]
        await self.permission_subject(row)
        return {'permission_before': {'version': 1, 'tenant_id': self.tenant_id,
            'effect': dict(effect), 'record_id': row['id'],
            'target': {k: row[k] for k in ('subject_type', 'subject_id', 'resource_id')},
            'outside_hash': _organization_hash([x for x in rows if x['id'] != row['id']])}}

    async def observe_permission_revoke(self, effect):
        before = effect.get('permission_before')
        identity = {k: v for k, v in effect.items() if k not in {'permission_before', 'authorized_replacement'}}
        if (not isinstance(before, dict) or before.get('version') != 1 or before.get('tenant_id') != self.tenant_id
                or before.get('effect') != identity or positive_id(before.get('record_id')) is None):
            return {'status': 'missing_permission_baseline'}
        rows = await self.permission_directory()
        if any(row['id'] == before['record_id'] for row in rows):
            return {'status': 'permission_still_present'}
        protected_rows = rows
        replacement = effect.get('authorized_replacement')
        if replacement is not None:
            expected = replacement.get('expected') if isinstance(replacement, dict) else None
            descriptor = describe_effect('POST /v2/permissions', {'body': expected})
            target = before.get('target') or {}
            identifier = positive_id(replacement.get('record_id')) if isinstance(replacement, dict) else None
            matches = [row for row in rows if row['id'] == identifier]
            if (descriptor is None or identifier is None or identifier == before['record_id'] or len(matches) != 1
                    or any(expected.get(k) != target.get(k) for k in ('subject_type', 'subject_id', 'resource_id'))
                    or any(matches[0].get(k) != v for k, v in expected.items() if k != 'expires_at')
                    or not same_time(matches[0].get('expires_at'), expected.get('expires_at'))):
                return {'status': 'invalid_permission_replacement'}
            protected_rows = [row for row in rows if row['id'] != identifier]
        if _organization_hash(protected_rows) != before['outside_hash']:
            return {'status': 'unrelated_permissions_changed'}
        return {'status': 'verified', 'response': {'id': before['record_id'], 'deleted': True},
                'permission_target': before.get('target')}

    async def before(self, effect):
        if effect['kind'] == 'permission_revoke':
            return await self.permission_before(effect)
        if effect['kind'] in RESOURCE_EFFECT_KINDS:
            return await self.resource_before(effect)
        if effect['kind'] in ORGANIZATION_MUTATION_KINDS:
            return await self.organization_before(effect)
        if effect['kind'] in ROLE_MUTATION_KINDS:
            return await self.role_before(effect)
        if effect['kind'] == 'member_delete':
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': effect['member_id']}})
            if not isinstance(profile, dict) or positive_id(profile.get('id')) != effect['member_id']:
                raise ValueError('Member identity could not be verified')
            if not await self.affiliations(effect['member_id'], active_only=False):
                raise ValueError('Member tenant ownership could not be verified')
            roles = await self.read('GET /v2/members/{id}/roles', {'path': {'id': effect['member_id']}})
            member_roles_hash(roles)
            identities = [hashlib.sha256(profile[key].strip().lower().encode()).hexdigest()
                for key in ('username', 'email') if isinstance(profile.get(key), str) and profile[key].strip()]
            return {'deletion_before_present': True, 'deletion_role_ids': sorted({int(row['role']['id']) for row in roles}),
                    'deletion_identity_hashes': identities}
        if effect['kind'] == 'member_status':
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': effect['member_id']}})
            if not isinstance(profile, dict) or positive_id(profile.get('id')) != effect['member_id']:
                raise ValueError('Member identity could not be verified')
            rows = await self.affiliations(effect['member_id'], active_only=False)
            baseline = {'activation_profile_hash': activation_profile_hash(profile), 'activation_orgs_hash': affiliation_hash(rows)}
            try:
                roles = await self.read('GET /v2/members/{id}/roles', {'path': {'id': effect['member_id']}})
                baseline['activation_roles_hash'] = member_roles_hash(roles)
            except Exception:
                # Missing role evidence must not become a claim that roles were preserved.
                pass
            return baseline
        if effect['kind'] not in CREATE_EFFECT_KINDS:
            return {'before': 'not_required'}
        if effect['kind'] in {'permission_grant', 'role_permission_grant'}:
            return {'before': 'present' if await self.grant_records(effect) else 'absent'}
        matches = (await self.members(effect['expected']['username']) if effect['kind'] == 'member'
                   else await self.structure_candidates(effect))
        return {'before': 'absent' if not matches else 'present'}

    async def resources(self, system_code=None):
        rows = await read_directory(self.client, 'GET /v2/resources', self.auth_token, self.tenant_id,
            query={'system_code': system_code} if system_code is not None else None)
        if any(positive_id(row.get('id')) is None or isinstance(row.get('tenant_id'), bool)
                or row.get('tenant_id') not in {0, self.tenant_id}
                or not isinstance(row.get('system_code'), str) or not row['system_code'].strip()
                or system_code is not None and row['system_code'] != system_code for row in rows):
            raise ValueError('Resource identity and tenant scope could not be verified')
        return sorted(rows, key=lambda row: int(row['id']))

    async def resource_grants(self, resource_id):
        rows = await read_directory(self.client, 'GET /v2/permissions', self.auth_token, self.tenant_id,
            query={'resource_id': resource_id})
        if any(positive_id(row.get('id')) is None or isinstance(row.get('tenant_id'), bool) or row.get('tenant_id') != self.tenant_id
                or positive_id(row.get('resource_id')) != resource_id for row in rows):
            raise ValueError('Resource grant scope could not be verified')
        # resource_name is a projection of Resource.name, not a grant mutation.
        return sorted([{key: value for key, value in row.items() if key != 'resource_name'} for row in rows],
            key=lambda row: int(row['id']))

    async def resource_before(self, effect):
        rows = await self.resources()
        creating = effect['kind'] == 'resource'
        target = None
        if creating:
            code = effect['expected']['system_code']
        else:
            matches = [row for row in rows if row['id'] == effect['resource_id'] and row['tenant_id'] == self.tenant_id]
            if len(matches) != 1:
                raise ValueError('Resource target is not uniquely owned by the authenticated tenant')
            target = matches[0]; code = target['system_code']
        matches = await self.resources(code)
        local = [row for row in matches if row['tenant_id'] == self.tenant_id]
        if creating and local or not creating and (len(local) != 1 or local[0] != target):
            raise ValueError('Resource code is already present or ambiguous')
        grants = [] if creating else await self.resource_grants(effect['resource_id'])
        return {'before': 'absent' if creating else 'present', 'resource_before': {
            'version': 1, 'tenant_id': self.tenant_id, 'kind': effect['kind'], 'system_code': code,
            'resource_id': None if creating else effect['resource_id'],
            'profile_hash': _organization_hash({key: value for key, value in (target or {}).items() if key not in effect['expected']}),
            'outside_hash': _organization_hash([row for row in rows if row['system_code'] != code]),
            'grants_hash': _organization_hash(grants)}}

    async def observe_resource(self, effect, response_id=None):
        before = effect.get('resource_before')
        creating = effect['kind'] == 'resource'
        if (not isinstance(before, dict) or before.get('version') != 1 or before.get('tenant_id') != self.tenant_id
                or before.get('kind') != effect['kind'] or before.get('resource_id') != effect.get('resource_id')
                or not isinstance(before.get('system_code'), str)
                or creating and (effect.get('before') != 'absent' or before['system_code'] != effect['expected']['system_code'])):
            return {'status': 'missing_resource_baseline'}
        code = before['system_code']; rows = await self.resources(); matches = await self.resources(code)
        if _organization_hash([row for row in rows if row['system_code'] != code]) != before['outside_hash']:
            return {'status': 'unrelated_resource_changed'}
        local = [row for row in matches if row['tenant_id'] == self.tenant_id]
        deleting = effect['kind'] == 'resource_delete'
        if deleting:
            if local or any(row['id'] == effect['resource_id'] for row in rows):
                return {'status': 'resource_still_present'}
            resource_id = effect['resource_id']; row = {'id': resource_id, 'deleted': True}
        else:
            if len(local) != 1:
                return {'status': 'ambiguous' if local else 'missing'}
            row = local[0]; resource_id = positive_id(row['id'])
            if ((response_id is not None and resource_id != positive_id(response_id))
                    or not creating and resource_id != effect['resource_id']
                    or any(key not in row or row[key] != value for key, value in effect['expected'].items())):
                return {'status': 'resource_definition_mismatch'}
            if not creating and _organization_hash({key: value for key, value in row.items() if key not in effect['expected']}) != before['profile_hash']:
                return {'status': 'resource_preservation_mismatch'}
        grants = await self.resource_grants(resource_id)
        if deleting and grants:
            return {'status': 'remaining_resource_grants'}
        if _organization_hash(grants) != before['grants_hash']:
            return {'status': 'resource_grants_changed'}
        return {'status': 'verified', 'response': row, 'resource_id': resource_id, 'resource_code': code,
            'resource_state_hash': _organization_hash(row), 'resource_query_hash': _organization_hash(matches),
            'resource_directory_hash': _organization_hash(rows)}

    async def role_before(self, effect):
        role_id = effect.get('role_id', effect.get('target_id'))
        role = await self.read('GET /v2/roles/{id}', {'path': {'id': role_id}})
        if positive_id(role.get('id')) != role_id or positive_id(role.get('org_id')) is None:
            raise ValueError('Role identity could not be verified')
        org = await self.read('GET /v2/orgs/{id}', {'path': {'id': role['org_id']}})
        if positive_id(org.get('tenantId')) != self.tenant_id or positive_id(org.get('id')) != role['org_id']:
            raise ValueError('Role tenant scope could not be verified')
        roles = await read_directory(self.client, 'GET /v2/roles', self.auth_token, self.tenant_id)
        members = await read_directory(self.client, f'GET /v2/roles/{role_id}/members', self.auth_token, self.tenant_id)
        member_ids = [positive_id(row.get('id')) for row in members]
        if None in member_ids or len(member_ids) != len(set(member_ids)):
            raise ValueError('Role members could not be verified')
        member_ids.sort()
        permissions = await self.read('GET /v2/roles/{id}/permissions', {'path': {'id': role_id}})
        if not isinstance(permissions, list):
            raise ValueError('Role permissions could not be verified')
        related = [effect['member_id']] if effect['kind'] == 'role_revoke' else member_ids
        views = []
        for member_id in related:
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': member_id}})
            affiliations = await self.affiliations(member_id, active_only=False)
            assignments = await self.read('GET /v2/members/{id}/roles', {'path': {'id': member_id}})
            if positive_id(profile.get('id')) != member_id or not affiliations:
                raise ValueError('Role member tenant scope could not be verified')
            views.append({'id': member_id, 'profile_hash': _organization_hash(profile),
                'orgs_hash': affiliation_hash(affiliations), 'roles_hash': _role_assignment_hash(assignments, role_id, effect['kind'] == 'role_revoke')})
        return {'role_before': {'version': 1, 'role_id': role_id, 'tenant_id': self.tenant_id,
            'profile_hash': _role_profile_hash(role, effect['expected']), 'member_ids': member_ids,
            'permissions_hash': _organization_hash(permissions), 'members': views,
            'outside_roles_hash': _organization_hash(sorted([row for row in roles if positive_id(row.get('id')) != role_id], key=lambda row: row['id']))}}

    async def observe_role(self, effect):
        before = effect.get('role_before')
        role_id = effect.get('role_id', effect.get('target_id'))
        if (not isinstance(before, dict) or before.get('version') != 1
                or before.get('role_id') != role_id or before.get('tenant_id') != self.tenant_id):
            return {'status': 'missing_role_baseline'}
        roles = await read_directory(self.client, 'GET /v2/roles', self.auth_token, self.tenant_id)
        outside = sorted([row for row in roles if positive_id(row.get('id')) != role_id], key=lambda row: row['id'])
        if _organization_hash(outside) != before['outside_roles_hash']:
            return {'status': 'unrelated_role_changed'}
        if effect['kind'] == 'role_delete':
            if before['member_ids'] or any(positive_id(row.get('id')) == role_id for row in roles):
                return {'status': 'role_deletion_mismatch'}
            try:
                await self.read('GET /v2/roles/{id}', {'path': {'id': role_id}})
                return {'status': 'role_still_present'}
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
            return {'status': 'verified', 'response': {'id': role_id, 'deleted': True}, 'role_id': role_id, 'outside_roles_hash': before['outside_roles_hash']}
        role = await self.read('GET /v2/roles/{id}', {'path': {'id': role_id}})
        if (positive_id(role.get('id')) != role_id or any(role.get(key) != value for key, value in effect['expected'].items())
                or _role_profile_hash(role, effect['expected']) != before['profile_hash']):
            return {'status': 'role_definition_mismatch'}
        permissions = await self.read('GET /v2/roles/{id}/permissions', {'path': {'id': role_id}})
        if _organization_hash(permissions) != before['permissions_hash']:
            return {'status': 'role_permissions_changed'}
        members = await read_directory(self.client, f'GET /v2/roles/{role_id}/members', self.auth_token, self.tenant_id)
        expected_ids = [mid for mid in before['member_ids'] if effect['kind'] != 'role_revoke' or mid != effect['member_id']]
        if sorted(row.get('id') for row in members) != expected_ids:
            return {'status': 'role_members_mismatch'}
        views = {}
        for member in before['members']:
            mid = member['id']
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': mid}})
            affiliations = await self.affiliations(mid, active_only=False)
            assignments = await self.read('GET /v2/members/{id}/roles', {'path': {'id': mid}})
            if (effect['kind'] == 'role_revoke' and any(positive_id(row['role'].get('id')) == role_id for row in assignments)
                    or _organization_hash(profile) != member['profile_hash'] or affiliation_hash(affiliations) != member['orgs_hash']
                    or _role_assignment_hash(assignments, role_id, effect['kind'] == 'role_revoke') != member['roles_hash']):
                return {'status': 'role_member_preservation_mismatch'}
            views[str(mid)] = {'profile_hash': _organization_hash(profile), 'orgs_hash': affiliation_hash(affiliations),
                'roles_hash': member_roles_hash(assignments)}
        return {'status': 'verified', 'response': role, 'role_id': role_id, 'role_state_hash': _organization_hash(role),
            'member_views': views, 'role_members_hash': _organization_hash(sorted(row['id'] for row in members)),
            'outside_roles_hash': before['outside_roles_hash']}

    async def organization_directory(self):
        rows = await read_directory(self.client, 'GET /v2/orgs', self.auth_token, self.tenant_id)
        if any(positive_id(row.get('tenantId')) != self.tenant_id or positive_id(row.get('id')) is None
                or 'parentId' not in row for row in rows):
            raise ValueError('Organization directory scope could not be verified')
        return rows

    async def organization_before(self, effect):
        target = await self.read('GET /v2/orgs/{id}', {'path': {'id': effect['org_id']}})
        if positive_id(target.get('id')) != effect['org_id'] or positive_id(target.get('tenantId')) != self.tenant_id:
            raise ValueError('Organization target scope could not be verified')
        rows = await self.organization_directory()
        related = {effect['org_id']}
        while True:
            more = {int(row['id']) for row in rows if positive_id(row.get('parentId')) in related}
            if more <= related:
                break
            related.update(more)
        affected = related if effect['kind'] == 'organization_delete' else {effect['org_id']}
        inactive = [row['id'] for row in rows if row.get('type') == 'system_inactive']
        if len(inactive) != 1:
            raise ValueError('Inactive organization scope could not be verified')
        members = await read_directory(self.client, 'GET /v2/members', self.auth_token, self.tenant_id)
        baseline = []
        for member in members:
            member_id = positive_id(member.get('id'))
            if member_id is None:
                raise ValueError('Member directory identity could not be verified')
            affiliations = await self.affiliations(member_id, active_only=False)
            if not any(int(row['org_id']) in related for row in affiliations):
                continue
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': member_id}})
            roles = await self.read('GET /v2/members/{id}/roles', {'path': {'id': member_id}})
            if positive_id(profile.get('id')) != member_id:
                raise ValueError('Affected member identity could not be verified')
            baseline.append({'id': member_id, 'profile_hash': activation_profile_hash(profile),
                'status': profile.get('status'), 'roles_hash': member_roles_hash(roles),
                'orgs_hash': affiliation_hash(affiliations),
                'affiliations': {str(row['org_id']): _organization_hash(row) for row in affiliations}})
        return {'organization_before': {'version': 2, 'org_id': effect['org_id'], 'tenant_id': self.tenant_id,
            'related_org_ids': sorted(related),
            'affected_org_ids': sorted(affected), 'inactive_org_id': inactive[0],
            'profile_hash': _organization_profile_hash(target, effect['expected']),
            'outside_orgs_hash': _organization_hash(sorted([row for row in rows if int(row['id']) not in affected], key=lambda row: int(row['id']))),
            'members': baseline}}

    async def observe_organization(self, effect):
        before = effect.get('organization_before')
        if (not isinstance(before, dict) or before.get('version') != 2 or before.get('org_id') != effect['org_id']
                or before.get('tenant_id') != self.tenant_id):
            return {'status': 'missing_organization_baseline'}
        rows = await self.organization_directory()
        affected = set(before['affected_org_ids'])
        outside = sorted([row for row in rows if int(row['id']) not in affected], key=lambda row: int(row['id']))
        if _organization_hash(outside) != before['outside_orgs_hash']:
            return {'status': 'unrelated_organization_changed'}
        if effect['kind'] == 'organization_delete':
            if any(int(row['id']) in affected for row in rows):
                return {'status': 'organization_still_present'}
            response = {'id': effect['org_id'], 'deleted': True}
        else:
            response = await self.read('GET /v2/orgs/{id}', {'path': {'id': effect['org_id']}})
            if (positive_id(response.get('id')) != effect['org_id'] or positive_id(response.get('tenantId')) != self.tenant_id
                    or any(response.get(key) != value for key, value in effect['expected'].items())
                    or _organization_profile_hash(response, effect['expected']) != before['profile_hash']):
                return {'status': 'organization_mismatch'}
        parent_ids = None
        if effect['kind'] == 'organization_update' and 'parentId' in effect['expected']:
            hierarchy = await self.read('GET /v2/orgs/{id}/hierarchy',
                {'path': {'id': effect['org_id']}, 'query': {'direction': 'both', 'max_depth': 1}})
            parents = hierarchy.get('ancestors') if isinstance(hierarchy, dict) else None
            if (not isinstance(parents, list) or positive_id(hierarchy.get('org_id')) != effect['org_id']
                    or hierarchy.get('direction') != 'both' or type(hierarchy.get('max_depth')) is not int
                    or hierarchy['max_depth'] != 1 or any(positive_id(value) is None for value in parents)):
                return {'status': 'organization_hierarchy_unavailable'}
            parent_ids = sorted(int(value) for value in parents)
            expected_parents = [] if effect['expected']['parentId'] is None else [int(effect['expected']['parentId'])]
            if parent_ids != expected_parents:
                return {'status': 'organization_parent_mismatch'}
        views = {}
        for member in before['members']:
            member_id = member['id']
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': member_id}})
            affiliations = await self.affiliations(member_id, active_only=False)
            roles = await self.read('GET /v2/members/{id}/roles', {'path': {'id': member_id}})
            if (positive_id(profile.get('id')) != member_id or activation_profile_hash(profile) != member['profile_hash']
                    or profile.get('status') != member['status']
                    or member_roles_hash(roles) != member['roles_hash']):
                return {'status': 'member_preservation_mismatch'}
            if effect['kind'] != 'organization_delete':
                if affiliation_hash(affiliations) != member['orgs_hash']:
                    return {'status': 'member_preservation_mismatch'}
            else:
                current = {str(row['org_id']): _organization_hash(row) for row in affiliations}
                unaffected = {key: value for key, value in member['affiliations'].items() if int(key) not in affected}
                if (not affiliations or any(int(key) in affected for key in current)
                        or any(current.get(key) != value for key, value in unaffected.items())
                        or set(current) - set(unaffected) - {str(before['inactive_org_id'])}):
                    return {'status': 'member_destination_mismatch'}
            views[str(member_id)] = {'profile_hash': _organization_hash(profile),
                'orgs_hash': affiliation_hash(affiliations), 'roles_hash': member_roles_hash(roles)}
        return {'status': 'verified', 'response': response, 'organization_state_hash': _organization_hash(response),
                'member_views': views, 'parent_ids': parent_ids, 'affected_org_ids': before['affected_org_ids'],
                'related_org_views': {str(row['id']): _organization_hash(row) for row in rows
                    if int(row['id']) in before['related_org_ids']}}

    async def affiliations(self, member_id, active_only=True):
        params = {'path': {'id': member_id}}
        if active_only:
            params['query'] = {'active': True}
        response = await self.read('GET /v2/members/{id}/orgs', params)
        rows = response.get('data') if isinstance(response, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) or
            positive_id(row.get('tenant_id')) != self.tenant_id or positive_id(row.get('member_id')) != member_id for row in rows):
            raise ValueError('Affiliation scope could not be verified')
        if not active_only:
            return rows
        now = datetime.now(timezone.utc)
        active = []
        for row in rows:
            if row.get('active') is not True:
                continue
            try:
                start = datetime.fromisoformat(row['valid_from'].replace('Z', '+00:00')) if row.get('valid_from') else None
                end = datetime.fromisoformat(row['valid_until'].replace('Z', '+00:00')) if row.get('valid_until') else None
                if (start is None or start <= now) and (end is None or end > now):
                    active.append(row)
            except (ValueError, TypeError):
                raise ValueError('Affiliation validity could not be verified')
        return active

    async def observe(self, effect, response_id=None):
        if effect['kind'] in RESOURCE_EFFECT_KINDS:
            return await self.observe_resource(effect, response_id)
        if effect['kind'] in ROLE_MUTATION_KINDS:
            return await self.observe_role(effect)
        if effect['kind'] in ORGANIZATION_MUTATION_KINDS:
            return await self.observe_organization(effect)
        if effect['kind'] == 'member_delete':
            if (effect.get('deletion_before_present') is not True or not isinstance(effect.get('deletion_role_ids'), list)
                    or any(positive_id(role) is None for role in effect['deletion_role_ids'])):
                return {'status': 'missing_deletion_baseline'}
            try:
                await self.read('GET /v2/members/{id}', {'path': {'id': effect['member_id']}})
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
            else:
                return {'status': 'member_still_present'}
            if await self.affiliations(effect['member_id'], active_only=False):
                return {'status': 'remaining_affiliations'}
            for role in effect['deletion_role_ids']:
                members = await read_directory(self.client, f'GET /v2/roles/{role}/members', self.auth_token, self.tenant_id)
                if any(positive_id(row.get('id')) is None for row in members):
                    raise ValueError('Role member identities could not be verified')
                if any(positive_id(row['id']) == effect['member_id'] for row in members):
                    return {'status': 'remaining_role_assignment'}
            return {'status': 'verified', 'response': {'id': effect['member_id'], 'deleted': True},
                    'deleted_identity_hashes': effect.get('deletion_identity_hashes', []),
                    'deleted_role_ids': effect['deletion_role_ids']}
        if effect['kind'] in {'member_update', 'member_status'}:
            profile = await self.read('GET /v2/members/{id}', {'path': {'id': effect['member_id']}})
            if (not isinstance(profile, dict) or positive_id(profile.get('id')) != effect['member_id']
                    or any(key not in profile or profile[key] != value for key, value in effect['expected'].items())):
                return {'status': 'mismatch'}
            if not await self.affiliations(effect['member_id']):
                return {'status': 'missing_tenant_membership'}
            result = {'status': 'verified', 'response': profile}
            if effect['kind'] == 'member_status' and 'activation_profile_hash' in effect:
                rows = await self.affiliations(effect['member_id'], active_only=False)
                if (activation_profile_hash(profile) != effect['activation_profile_hash']
                        or not effect.get('activation_org_change_steps') and affiliation_hash(rows) != effect.get('activation_orgs_hash')):
                    return {'status': 'preservation_mismatch'}
                if not effect.get('activation_org_change_steps'):
                    result['preserved_orgs_hash'] = effect['activation_orgs_hash']
            if effect['kind'] == 'member_status' and 'activation_roles_hash' in effect:
                roles = await self.read('GET /v2/members/{id}/roles', {'path': {'id': effect['member_id']}})
                if member_roles_hash(roles) != effect['activation_roles_hash']:
                    return {'status': 'role_preservation_mismatch'}
                result['preserved_roles_hash'] = effect['activation_roles_hash']
            # Profile status is global. The directory computes the effective status in this tenant.
            if effect['kind'] == 'member_status' and effect['expected'].get('status') == 'active':
                username = profile.get('username')
                if not isinstance(username, str) or not username.strip():
                    return {'status': 'missing_member_identity'}
                matches = await self.members(username)
                if (len(matches) != 1 or positive_id(matches[0].get('id')) != effect['member_id']
                        or matches[0].get('status') != profile['status']):
                    return {'status': 'tenant_status_mismatch'}
            return result
        if effect['kind'] == 'org_removal':
            rows = await self.affiliations(effect['member_id'], active_only=False)
            if any(positive_id(row.get('org_id')) is None for row in rows):
                raise ValueError('Affiliation organization could not be verified')
            if any(positive_id(row['org_id']) == effect['target_id'] for row in rows):
                return {'status': 'mismatch'}
            remaining = await self.affiliations(effect['member_id'])
            if not any(row.get('relation_type') == 'primary' for row in remaining):
                return {'status': 'missing_tenant_membership'}
            return {'status': 'verified', 'response': {}, 'remaining_orgs_hash': affiliation_hash(rows)}
        if effect['kind'] == 'org_supervisor':
            view = await self.read('GET /v2/orgs/{id}/supervisor-role', {'path': {'id': effect['org_id']}})
            if not supervisor_matches(view, effect['org_id'], effect['target_id']):
                return {'status': 'mismatch'}
            return {'status': 'verified', 'response': {'org_id': effect['org_id'],
                    'supervisor_role_id': effect['target_id']}}
        if effect['kind'] == 'permission_revoke':
            return await self.observe_permission_revoke(effect)
        if effect['kind'] in {'permission_grant', 'role_permission_grant'}:
            return await self.observe_grant(effect, response_id)
        if effect['kind'] in {'organization', 'role'}:
            rows = await self.structure_candidates(effect)
            if len(rows) != 1:
                return {'status': 'ambiguous' if rows else 'missing'}
            row = rows[0]
            identifier = positive_id(row.get('id'))
            if identifier is None or (response_id is not None and identifier != positive_id(response_id)):
                return {'status': 'mismatch'}
            if any(row.get(key) != value for key, value in effect['expected'].items()):
                return {'status': 'mismatch'}
            result = {'status': 'verified', 'response': row}
            if effect['kind'] == 'role':
                result.update(role_id=identifier, role_state_hash=_organization_hash(row))
            return result
        if effect['kind'] == 'member':
            candidates = await self.members(effect['expected']['username'])
            if len(candidates) != 1:
                return {'status': 'ambiguous' if candidates else 'missing'}
            member = candidates[0]
            identifier = positive_id(member.get('id'))
            if identifier is None or (response_id is not None and identifier != positive_id(response_id)):
                return {'status': 'mismatch'}
            if any(member.get(key) != value for key, value in effect['expected'].items()):
                return {'status': 'mismatch'}
            if not await self.affiliations(identifier):
                return {'status': 'missing_tenant_membership'}
            return {'status': 'verified', 'response': member}
        member_id = effect['member_id']
        affiliations = await self.affiliations(member_id)
        if not affiliations:
            return {'status': 'missing_tenant_membership'}
        expected = effect['expected']
        if effect['kind'] == 'orgs':
            candidates = [row for row in affiliations if positive_id(row.get('org_id')) == effect['target_id']]
            candidates = [row for row in candidates if
                ('relation_type' not in expected or row.get('relation_type') == expected['relation_type']) and
                same_time(row.get('valid_until'), expected.get('valid_until'))]
            return {'status': 'verified', 'response': candidates[0]} if len(candidates) == 1 else {'status': 'mismatch'}
        rows = await self.read('GET /v2/members/{id}/roles', {'path': {'id': member_id}})
        if not isinstance(rows, list):
            raise ValueError('Role assignment response could not be verified')
        candidates = [row for row in rows if isinstance(row, dict) and isinstance(row.get('role'), dict) and
            positive_id(row['role'].get('id')) == effect['target_id']]
        candidates = [row for row in candidates if same_time(row.get('expires_at'), expected.get('expires_at')) and
            (expected.get('org_id') is None or positive_id(row.get('org_id')) == positive_id(expected['org_id']))]
        return {'status': 'verified', 'response': {}} if len(candidates) == 1 else {'status': 'mismatch'}


def _organization_readback_links(steps, checks, tenant_id):
    by_step = {step.step_number: step for step in steps}
    links = []
    for read in steps:
        params = read.request_data or {}
        if (read.status != 'success' or not read.command.startswith('GET ') or params.get('body')
                or any(str(value) != str(tenant_id) for key, value in (params.get('headers') or {}).items()
                       if key.lower() == 'x-tenant-id')):
            continue
        query, path = params.get('query') or {}, params.get('path') or {}
        detail = re.fullmatch(r'GET /v2/orgs/(\{id\}|[0-9]+)', read.command)
        member = re.fullmatch(r'GET /v2/members/(\{id\}|[0-9]+)(?:/(orgs|roles))?', read.command)
        directory = read.command == 'GET /v2/orgs'
        candidates = []
        for check in checks:
            source = by_step.get(check.get('step'))
            if (check.get('kind') not in ORGANIZATION_MUTATION_KINDS | {'organization'}
                    or check.get('status') != 'verified' or check.get('tenant_id') != tenant_id
                    or check.get('execution_id') != read.execution_id or source is None
                    or source.status != 'success' or source.execution_id != read.execution_id
                    or source.step_number >= read.step_number):
                continue
            effect = describe_effect(source.command, source.request_data or {})
            org_id = positive_id(check.get('org_id'))
            if (not effect or effect['kind'] != check['kind'] or org_id is None
                    or effect.get('org_id', org_id) != org_id):
                continue
            matched = False
            if directory or detail:
                if directory:
                    response = read.response_data if isinstance(read.response_data, dict) else {}
                    rows, meta = response.get('data'), response.get('meta') or {}
                    if (path or set(query) - {'page', 'page_size'} or positive_id(query.get('page', 1)) != 1
                            or not isinstance(rows, list) or meta.get('total') != len(rows)
                            or any(not isinstance(row, dict) or positive_id(row.get('tenantId')) != tenant_id for row in rows)):
                        continue
                else:
                    if (query or set(path) - {'id'} or positive_id(path.get('id', detail[1])) is None
                            or not isinstance(read.response_data, dict)):
                        continue
                    rows = [read.response_data]
                if effect['kind'] == 'organization_delete':
                    before = (getattr(source, 'effect', None) or {}).get('organization_before') or {}
                    affected = before.get('affected_org_ids', [])
                    matched = (directory and before.get('tenant_id') == tenant_id and before.get('org_id') == org_id
                        and affected == check.get('affected_org_ids') and bool(affected)
                        and not any(positive_id(row.get('id')) in affected for row in rows)
                        and _organization_hash(sorted(rows, key=lambda row: int(row['id']))) == before.get('outside_orgs_hash'))
                else:
                    read_org_id = positive_id(path.get('id', detail[1])) if detail else org_id
                    before = (getattr(source, 'effect', None) or {}).get('organization_before') or {}
                    if (detail and read_org_id != org_id and effect['kind'] in ORGANIZATION_MUTATION_KINDS
                            and before.get('version') == 2 and before.get('org_id') == org_id
                            and before.get('tenant_id') == tenant_id and read_org_id in before.get('related_org_ids', [])
                            and positive_id(read.response_data.get('id')) == read_org_id
                            and positive_id(read.response_data.get('tenantId')) == tenant_id):
                        matched = _organization_hash(read.response_data) == check.get('related_org_views', {}).get(str(read_org_id))
                    found = [row for row in rows if positive_id(row.get('id')) == org_id]
                    if read_org_id == org_id and len(found) == 1 and positive_id(found[0].get('tenantId')) == tenant_id:
                        row = found[0]
                        matched = all(row.get(key) == value for key, value in effect['expected'].items())
                        if effect['kind'] == 'organization':
                            source_id = positive_id((source.response_data or {}).get('id')) if isinstance(source.response_data, dict) else None
                            matched = (matched and source_id == org_id and len([item for item in rows
                                if item.get('name') == effect['expected']['name']
                                and item.get('parentId') == effect['expected']['parentId']]) == 1)
                        else:
                            matched = matched and _organization_hash(row) == check.get('organization_state_hash')
            elif member and effect['kind'] in ORGANIZATION_MUTATION_KINDS:
                member_id = positive_id(path.get('id', member[1]))
                proof = check.get('member_views', {}).get(str(member_id))
                if proof and not set(path) - {'id'}:
                    suffix = member[2]
                    if suffix == 'orgs' and (not query or query == {'active': False}):
                        rows = read.response_data.get('data') if isinstance(read.response_data, dict) else None
                        matched = (isinstance(rows, list) and all(isinstance(row, dict)
                            and positive_id(row.get('tenant_id')) == tenant_id and positive_id(row.get('member_id')) == member_id for row in rows)
                            and affiliation_hash(rows) == proof.get('orgs_hash'))
                    elif suffix == 'roles' and not query and isinstance(read.response_data, list):
                        matched = member_roles_hash(read.response_data) == proof.get('roles_hash')
                    elif suffix is None and not query and isinstance(read.response_data, dict):
                        matched = (positive_id(read.response_data.get('id')) == member_id
                            and _organization_hash(read.response_data) == proof.get('profile_hash'))
            if matched:
                candidates.append({'step': read.step_number, 'kind': effect['kind'], 'status': 'verified',
                    'org_id': org_id, 'tenant_id': tenant_id, 'execution_id': read.execution_id,
                    'evidence_steps': [source.step_number]})
        if candidates:
            links.append(max(candidates, key=lambda row: row['evidence_steps'][0]))
    return links


def _role_readback_links(steps, checks, tenant_id):
    by_step = {step.step_number: step for step in steps}
    links = []
    for read in steps:
        params = read.request_data or {}; path = params.get('path') or {}; query = params.get('query') or {}
        if (read.status != 'success' or params.get('body') or any(str(value) != str(tenant_id)
                for key, value in (params.get('headers') or {}).items() if key.lower() == 'x-tenant-id')):
            continue
        role_read = re.fullmatch(r'GET /v2/roles/(\{id\}|[0-9]+)(/members)?', read.command)
        member_read = re.fullmatch(r'GET /v2/members/(\{id\}|[0-9]+)(?:/(roles|orgs))?', read.command)
        directory = read.command == 'GET /v2/roles'
        for check in checks:
            source = by_step.get(check.get('step'))
            if (check.get('kind') not in ROLE_MUTATION_KINDS | {'role', 'roles'} or check.get('status') != 'verified'
                    or check.get('tenant_id') != tenant_id or check.get('execution_id') != read.execution_id
                    or source is None or source.status != 'success' or source.execution_id != read.execution_id
                    or source.step_number >= read.step_number):
                continue
            effect = describe_effect(source.command, source.request_data or {})
            role_id = positive_id(check.get('role_id', check.get('target_id')))
            if not effect or effect['kind'] != check['kind'] or role_id is None:
                continue
            if effect['kind'] in ROLE_MUTATION_KINDS:
                before = (getattr(source, 'effect', None) or {}).get('role_before') or {}
                if before.get('version') != 1 or before.get('role_id') != role_id or before.get('tenant_id') != tenant_id:
                    continue
            matched = False
            if directory or role_read:
                if directory or role_read[2]:
                    data = read.response_data if isinstance(read.response_data, dict) else {}
                    rows = data.get('data'); meta = data.get('meta') or {}
                    if (set(query) - {'page', 'page_size', 'limit'} or positive_id(query.get('page', 1)) != 1
                            or not isinstance(rows, list) or meta.get('total') != len(rows)
                            or any(not isinstance(row, dict) or positive_id(row.get('id')) is None for row in rows)
                            or len({row['id'] for row in rows}) != len(rows)):
                        continue
                else:
                    if query or not isinstance(read.response_data, dict): continue
                    rows = [read.response_data]
                if role_read and (set(path) - {'id'} or positive_id(path.get('id', role_read[1])) != role_id):
                    continue
                if role_read and role_read[2]:
                    if effect['kind'] == 'roles':
                        matched = any(positive_id(row['id']) == check.get('member_id') for row in rows)
                    else:
                        matched = _organization_hash(sorted(row['id'] for row in rows)) == check.get('role_members_hash')
                elif effect['kind'] == 'role_delete':
                    matched = (directory and not any(row['id'] == role_id for row in rows)
                        and _organization_hash(sorted(rows, key=lambda row: row['id'])) == check.get('outside_roles_hash'))
                else:
                    found = [row for row in rows if row.get('id') == role_id]
                    matched = len(found) == 1 and _organization_hash(found[0]) == check.get('role_state_hash')
            elif member_read and not query and set(path) <= {'id'}:
                mid = positive_id(path.get('id', member_read[1])); view = check.get('member_views', {}).get(str(mid))
                if view:
                    suffix = member_read[2]
                    if suffix == 'roles' and isinstance(read.response_data, list):
                        matched = member_roles_hash(read.response_data) == view['roles_hash']
                    elif suffix == 'orgs' and isinstance(read.response_data, dict) and isinstance(read.response_data.get('data'), list):
                        matched = affiliation_hash(read.response_data['data']) == view['orgs_hash']
                    elif suffix is None:
                        matched = _organization_hash(read.response_data) == view['profile_hash']
            if matched:
                links.append({'step': read.step_number, 'kind': effect['kind'], 'status': 'verified',
                    'role_id': role_id, 'tenant_id': tenant_id, 'execution_id': read.execution_id, 'evidence_steps': [source.step_number]})
                break
    return links


def _resource_readback_links(steps, checks, tenant_id):
    by_step = {step.step_number: step for step in steps}
    links = []
    for read in steps:
        params = read.request_data or {}; query = params.get('query') or {}
        if (read.command != 'GET /v2/resources' or read.status != 'success' or params.get('body') or params.get('path')
                or set(query) - {'system_code', 'page', 'page_size', 'limit'} or positive_id(query.get('page', 1)) != 1
                or any(str(value) != str(tenant_id) for key, value in (params.get('headers') or {}).items() if key.lower() == 'x-tenant-id')):
            continue
        data = read.response_data if isinstance(read.response_data, dict) else {}; rows = data.get('data'); meta = data.get('meta') or {}
        if (not isinstance(rows, list) or not isinstance(meta, dict) or isinstance(meta.get('total'), bool) or meta.get('total') != len(rows)
                or any(not isinstance(row, dict) or positive_id(row.get('id')) is None
                    or isinstance(row.get('tenant_id'), bool) or row.get('tenant_id') not in {0, tenant_id} for row in rows)
                or len({row['id'] for row in rows}) != len(rows)):
            continue
        digest = _organization_hash(sorted(rows, key=lambda row: int(row['id'])))
        for check in checks:
            source = by_step.get(check.get('step'))
            if (check.get('kind') not in RESOURCE_EFFECT_KINDS or check.get('status') != 'verified'
                    or check.get('tenant_id') != tenant_id or check.get('execution_id') != read.execution_id
                    or source is None or source.status != 'success' or source.execution_id != read.execution_id
                    or source.step_number >= read.step_number):
                continue
            source_params = dict(source.request_data or {})
            if source.command.startswith('MCP.'):
                for key in ('body', 'path', 'query'):
                    source_params.update(source_params.pop(key, {}) or {})
            effect = (describe_mcp_effect(source.command, source_params) if source.command.startswith('MCP.')
                else describe_effect(source.command, source_params))
            before = (getattr(source, 'effect', None) or {}).get('resource_before') or {}
            if (not effect or effect['kind'] != check['kind'] or before.get('version') != 1
                    or before.get('tenant_id') != tenant_id or before.get('kind') != effect['kind']
                    or before.get('system_code') != check.get('resource_code')
                    or any((getattr(source, 'effect', None) or {}).get(key) != value for key, value in effect.items())
                    or positive_id(check.get('resource_id')) is None
                    or effect['kind'] != 'resource' and effect['resource_id'] != check['resource_id']
                    or effect['kind'] == 'resource' and (not isinstance(source.response_data, dict)
                        or positive_id(source.response_data.get('id')) != check['resource_id'])):
                continue
            expected_hash = check.get('resource_directory_hash')
            if 'system_code' in query:
                if query['system_code'] != check.get('resource_code'):
                    continue
                expected_hash = check.get('resource_query_hash')
            if digest == expected_hash:
                links.append({'step': read.step_number, 'kind': check['kind'], 'status': 'verified',
                    'resource_id': check['resource_id'], 'tenant_id': tenant_id, 'execution_id': read.execution_id,
                    'evidence_steps': [source.step_number]})
                break
    return links


def _permission_readback_links(steps, checks, tenant_id):
    links = []
    by_step = {step.step_number: step for step in steps}
    for step in steps:
        if step.command != 'GET /v2/permissions' or step.status != 'success':
            continue
        params, response = step.request_data or {}, step.response_data
        query = params.get('query') or {}
        if (params.get('body') or params.get('path') or not isinstance(query, dict)
                or set(query) - {'subject_type', 'subject_id', 'resource_id', 'page', 'page_size'}
                or query.get('subject_type') not in {'member', 'role'}
                or positive_id(query.get('subject_id')) is None or positive_id(query.get('resource_id')) is None
                or any(str(v) != str(tenant_id) for k, v in (params.get('headers') or {}).items() if k.lower() == 'x-tenant-id')
                or not isinstance(response, dict) or not isinstance(response.get('data'), list)
                or response.get('meta', {}).get('total') != len(response['data'])):
            continue
        target = {k: query[k] if k == 'subject_type' else positive_id(query[k])
                  for k in ('subject_type', 'subject_id', 'resource_id')}
        matches = []
        for check in checks:
            source = by_step.get(check.get('step'))
            if (check.get('status') != 'verified' or check.get('tenant_id') != tenant_id
                    or check.get('execution_id') != step.execution_id or source is None
                    or source.status != 'success' or source.execution_id != step.execution_id
                    or source.step_number >= step.step_number):
                continue
            effect = describe_effect(source.command, source.request_data or {})
            if not effect or effect['kind'] != check.get('kind'):
                continue
            if effect['kind'] in {'permission_grant', 'role_permission_grant'}:
                expected = effect['expected']; rows = response['data']
                if (any(expected.get(k) != v for k, v in target.items()) or check.get('target_id') != target['resource_id']
                        or len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get('tenant_id') != tenant_id
                        or positive_id(rows[0].get('id')) is None or not isinstance(source.response_data, dict)
                        or positive_id(rows[0]['id']) != positive_id(source.response_data.get('id'))
                        or any(rows[0].get(k) != v for k, v in expected.items() if k != 'expires_at')
                        or not same_time(rows[0].get('expires_at'), expected.get('expires_at'))):
                    continue
            elif effect['kind'] == 'permission_revoke':
                before = (getattr(source, 'effect', None) or {}).get('permission_before') or {}
                if (response['data'] or before.get('target') != target or check.get('permission_target') != target
                        or before.get('tenant_id') != tenant_id or before.get('version') != 1
                        or before.get('effect') != effect):
                    continue
            else:
                continue
            matches.append(check)
        if len(matches) == 1:
            links.append({'step': step.step_number, 'kind': matches[0]['kind'], 'status': 'verified',
                'tenant_id': tenant_id, 'execution_id': step.execution_id, 'evidence_steps': [matches[0]['step']]})
    return links


def link_readback_evidence(steps, checks, tenant_id):
    """Bind member and authorization readbacks to fresh verified effects in this execution."""
    by_step = {step.step_number: step for step in steps}
    links = (_organization_readback_links(steps, checks, tenant_id) + _role_readback_links(steps, checks, tenant_id)
             + _resource_readback_links(steps, checks, tenant_id) + _permission_readback_links(steps, checks, tenant_id))
    for step in steps:
        if step.command == 'GET /v2/members' and step.status == 'success':
            params, response = step.request_data or {}, step.response_data
            query = params.get('query') or {}
            keyword = query.get('keyword')
            if (isinstance(keyword, str) and keyword.strip() and not params.get('path') and not params.get('body')
                    and set(query) <= {'keyword', 'page', 'page_size'} and isinstance(response, dict)
                    and response.get('data') == [] and (response.get('meta') or {}).get('total') == 0
                    and all(str(value) == str(tenant_id) for key, value in (params.get('headers') or {}).items() if key.lower() == 'x-tenant-id')):
                identity = hashlib.sha256(keyword.strip().lower().encode()).hexdigest()
                for check in checks:
                    source = by_step.get(check.get('step'))
                    if (check.get('kind') == 'member_delete' and check.get('status') == 'verified'
                            and check.get('tenant_id') == tenant_id and check.get('execution_id') == step.execution_id
                            and identity in check.get('deleted_identity_hashes', []) and source is not None
                            and source.status == 'success' and source.execution_id == step.execution_id
                            and source.step_number < step.step_number and isinstance(getattr(source, 'effect', None), dict)
                            and source.effect.get('member_id') == check.get('member_id')
                            and source.effect.get('deletion_before_present') is True
                            and identity in source.effect.get('deletion_identity_hashes', [])):
                        links.append({'step': step.step_number, 'kind': 'member_delete', 'status': 'verified',
                            'member_id': check['member_id'], 'tenant_id': tenant_id, 'execution_id': step.execution_id,
                            'evidence_steps': [source.step_number]})
        if step.command in {'GET /v2/members', 'GET /v2/members/{id}/orgs', 'GET /v2/members/{member_id}/orgs', 'GET /v2/members/{id}/roles', 'GET /v2/members/{member_id}/roles'}:
            params, response = step.request_data or {}, step.response_data
            query, path = params.get('query') or {}, params.get('path') or {}
            rows = (response if step.command.endswith('/roles') and isinstance(response, list)
                    else response.get('data') if isinstance(response, dict) else None)
            same_tenant = all(str(value) == str(tenant_id) for key, value in (params.get('headers') or {}).items() if key.lower() == 'x-tenant-id')
            for check in checks:
                source = by_step.get(check.get('step'))
                if (step.status != 'success' or not same_tenant or not isinstance(rows, list)
                        or check.get('kind') != 'member_status' or check.get('status') != 'verified'
                        or check.get('tenant_id') != tenant_id or check.get('execution_id') != step.execution_id
                        or source is None or source.status != 'success' or source.execution_id != step.execution_id
                        or source.step_number >= step.step_number):
                    continue
                effect = describe_effect(source.command, source.request_data or {})
                if not effect or effect['kind'] != 'member_status' or effect['member_id'] != check.get('member_id'):
                    continue
                matched = False
                if step.command == 'GET /v2/members':
                    matched = (not path and bool(query.get('keyword')) and set(query) <= {'keyword', 'page', 'page_size'}
                        and isinstance(response.get('meta'), dict) and response['meta'].get('total') == 1
                        and len(rows) == 1 and isinstance(rows[0], dict) and positive_id(rows[0].get('id')) == effect['member_id']
                        and rows[0].get('status') == effect['expected']['status'])
                elif (step.command.endswith('/roles') and not query
                        and positive_id(path.get('id', path.get('member_id'))) == effect['member_id']
                        and check.get('preserved_roles_hash') and isinstance(getattr(source, 'effect', None), dict)
                        and source.effect.get('activation_roles_hash') == check['preserved_roles_hash']):
                    matched = member_roles_hash(rows) == check['preserved_roles_hash']
                elif (step.command.endswith('/orgs') and positive_id(path.get('id', path.get('member_id'))) == effect['member_id']
                        and (not query or query == {'active': False}) and rows
                        and all(isinstance(row, dict) and positive_id(row.get('tenant_id')) == tenant_id
                            and positive_id(row.get('member_id')) == effect['member_id'] for row in rows)
                        and check.get('preserved_orgs_hash') and isinstance(getattr(source, 'effect', None), dict)
                        and source.effect.get('activation_orgs_hash') == check['preserved_orgs_hash']):
                    matched = affiliation_hash(rows) == check['preserved_orgs_hash']
                if matched:
                    links.append({'step': step.step_number, 'kind': 'member_status', 'status': 'verified',
                        'member_id': effect['member_id'], 'tenant_id': tenant_id, 'execution_id': step.execution_id,
                        'evidence_steps': [source.step_number]})
        supervisor = re.fullmatch(r'GET /v2/orgs/(\{id\}|[0-9]+)/supervisor-role', step.command)
        if supervisor:
            params = step.request_data or {}
            org_id = positive_id((params.get('path') or {}).get('id', supervisor[1]))
            if (step.status != 'success' or org_id is None or params.get('query') or params.get('body')
                    or any(str(value) != str(tenant_id) for key, value in (params.get('headers') or {}).items()
                           if key.lower() == 'x-tenant-id')):
                continue
            candidates = []
            for check in checks:
                source = by_step.get(check.get('step'))
                if (check.get('kind') != 'org_supervisor' or check.get('status') != 'verified'
                        or check.get('tenant_id') != tenant_id or check.get('execution_id') != step.execution_id
                        or source is None or source.status != 'success' or source.execution_id != step.execution_id
                        or source.step_number >= step.step_number):
                    continue
                effect = describe_effect(source.command, source.request_data or {})
                if (effect and effect['kind'] == 'org_supervisor' and effect['org_id'] == org_id
                        and effect['target_id'] == positive_id(check.get('target_id'))
                        and supervisor_matches(step.response_data, org_id, effect['target_id'])):
                    candidates.append(check)
            if len(candidates) == 1:
                links.append({'step': step.step_number, 'kind': 'org_supervisor', 'status': 'verified',
                    'tenant_id': tenant_id, 'execution_id': step.execution_id,
                    'target_id': candidates[0]['target_id'], 'evidence_steps': [candidates[0]['step']]})
            continue
        if step.command in {'POST /v2/authz/check', 'POST /v2/permissions/check'}:
            params, response = step.request_data or {}, step.response_data
            body = params.get('body')
            subject = 'on_behalf_of' if step.command == 'POST /v2/authz/check' else 'member_id'
            if (step.status != 'success' or not isinstance(body, dict) or params.get('path') or params.get('query')
                    or set(body)-{subject, 'resource', 'action'} or not isinstance(response, dict)
                    or not isinstance(response.get('allowed'), bool)):
                continue
            member = positive_id(body.get(subject))
            if member is None or any(str(value) != str(tenant_id) for key, value in (params.get('headers') or {}).items()
                    if key.lower() == 'x-tenant-id'):
                continue
            candidates = []
            for check in checks:
                source = by_step.get(check.get('step'))
                decision = check.get('authorization') or {}
                if (check.get('kind') != 'permission_grant' or check.get('status') != 'verified'
                        or check.get('member_id') != member or check.get('tenant_id') != tenant_id
                        or check.get('execution_id') != step.execution_id or source is None
                        or source.execution_id != step.execution_id or source.status != 'success'
                        or source.step_number >= step.step_number or decision.get('evaluated') is not True
                        or decision.get('member_id') != member or decision.get('resource') != body.get('resource')
                        or decision.get('action') != body.get('action') or decision.get('allowed') is not response['allowed']):
                    continue
                effect = describe_effect(source.command, source.request_data or {})
                if (not effect or effect['kind'] != 'permission_grant' or effect['expected']['subject_id'] != member
                        or effect['expected']['resource_id'] != positive_id(check.get('target_id'))
                        or decision['allowed'] is not (effect['expected']['grant_type'] == 'allow')):
                    continue
                candidates.append(check)
            if len(candidates) == 1:
                links.append({'step': step.step_number, 'kind': 'authorization', 'status': 'verified',
                    'member_id': member, 'tenant_id': tenant_id, 'execution_id': step.execution_id,
                    'authorization': dict(candidates[0]['authorization']), 'evidence_steps': [candidates[0]['step']]})
            continue
        match = re.fullmatch(r'GET /v2/members/(\{id\}|\{member_id\}|[0-9]+)(?:/(permissions|orgs|roles))?', step.command)
        if not match or step.status != 'success':
            continue
        params = step.request_data or {}
        path, query = params.get('path') or {}, params.get('query') or {}
        member = positive_id(path.get('id', path.get('member_id', match[1])))
        kind = match[2] if match[2] in {'orgs', 'roles'} else 'member'
        if member is None or not isinstance(query, dict):
            continue
        if any(str(value) != str(tenant_id) for key, value in (params.get('headers') or {}).items() if key.lower() == 'x-tenant-id'):
            continue
        if kind == 'orgs' and (not query or query == {'active': False}):
            rows = step.response_data.get('data') if isinstance(step.response_data, dict) else None
            default_matches = (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
                and positive_id(rows[0].get('tenant_id')) == tenant_id
                and positive_id(rows[0].get('member_id')) == member
                and positive_id(rows[0].get('org_id')) == 999999 + tenant_id
                and rows[0].get('relation_type') == 'primary' and rows[0].get('active') is True)
            creations = []
            for check in checks:
                source = by_step.get(check.get('step'))
                if (check.get('kind') != 'member' or check.get('status') != 'verified'
                        or check.get('member_id') != member or check.get('tenant_id') != tenant_id
                        or check.get('execution_id') != step.execution_id or source is None
                        or source.status != 'success' or source.execution_id != step.execution_id
                        or source.step_number >= step.step_number or not isinstance(source.response_data, dict)
                        or positive_id(source.response_data.get('id')) != member):
                    continue
                effect = (describe_mcp_effect(source.command, source.request_data or {})
                          if source.command.startswith('MCP.') else describe_effect(source.command, source.request_data or {}))
                if effect and effect['kind'] == 'member':
                    creations.append(check['step'])
            if default_matches and len(creations) == 1:
                links.append({'step': step.step_number, 'kind': 'orgs', 'status': 'verified',
                    'member_id': member, 'tenant_id': tenant_id, 'execution_id': step.execution_id,
                    'evidence_steps': creations})
                continue
        if kind == 'orgs' and (set(query) - {'active'} or query.get('active', True) is not True):
            continue
        if kind in {'member', 'roles'} and set(query) - ({'org_id'} if match[2] else set()):
            continue
        if query.get('org_id') is not None and positive_id(query['org_id']) is None:
            continue
        candidates = [check for check in checks if (check.get('kind') == kind
            or kind == 'orgs' and check.get('kind') == 'org_removal'
            or kind == 'member' and check.get('kind') in {'member_update', 'member_status'})
            and check.get('member_id') == member and check.get('tenant_id') == tenant_id
            and check.get('execution_id') == step.execution_id
            and check.get('step') in by_step and by_step[check['step']].execution_id == step.execution_id]
        if not candidates or any(check.get('status') != 'verified' for check in candidates):
            continue
        response = step.response_data
        if kind == 'member':
            matched = isinstance(response, dict) and positive_id(response.get('member_id', response.get('id'))) == member
            for check in candidates:
                if check.get('kind') not in {'member_update', 'member_status'}:
                    continue
                source = by_step[check['step']]
                effect = (describe_mcp_effect(source.command, source.request_data or {})
                          if source.command.startswith('MCP.') else describe_effect(source.command, source.request_data or {}))
                matched = matched and source.status == 'success' and source.step_number < step.step_number and bool(effect) and all(
                    key in response and response[key] == value for key, value in effect['expected'].items())
        elif kind == 'orgs':
            rows = response.get('data') if isinstance(response, dict) else None
            matched = isinstance(rows, list) and all(isinstance(row, dict)
                and positive_id(row.get('tenant_id')) == tenant_id and positive_id(row.get('member_id')) == member for row in rows)
            def matches_org(check):
                if check.get('kind') == 'org_removal':
                    source = by_step[check['step']]
                    effect = describe_effect(source.command, source.request_data or {})
                    return ((not query or query == {'active': True} and affiliation_hash(rows) == check.get('remaining_orgs_hash')) and source.status == 'success' and source.step_number < step.step_number
                        and effect is not None and effect['kind'] == 'org_removal'
                        and effect['member_id'] == member and effect['target_id'] == check.get('target_id')
                        and all(positive_id(row.get('org_id')) is not None for row in rows)
                        and not any(positive_id(row['org_id']) == effect['target_id'] for row in rows))
                return sum(positive_id(row.get('org_id')) == check.get('target_id') and row.get('active') is True
                    for row in rows) == 1
            matched = matched and all(matches_org(check) for check in candidates)
        else:
            rows = response if isinstance(response, list) else []
            matched = bool(rows) and all(sum(isinstance(row, dict) and isinstance(row.get('role'), dict)
                and positive_id(row['role'].get('id')) == check.get('target_id')
                and (query.get('org_id') is None or positive_id(row.get('org_id', row['role'].get('org_id'))) == positive_id(query['org_id']))
                for row in rows) == 1 for check in candidates)
        if matched:
            links.append({'step': step.step_number, 'kind': kind, 'status': 'verified',
                'member_id': member, 'tenant_id': tenant_id, 'execution_id': step.execution_id,
                'evidence_steps': [check['step'] for check in candidates]})
    return links


def evaluate_goal_requirements(proposal, steps, checks, read_only):
    """Link the saved business checklist to current observations, never infer intent."""
    from src.models.models import GoalCoverageReview
    try:
        review = GoalCoverageReview.model_validate(proposal)
    except (ValueError, TypeError):
        return {'status': 'unreviewed', 'requirements': [], 'reason': 'missing_or_invalid_review'}
    by_step = {step.step_number: step for step in steps}
    referenced = {number for requirement in review.requirements for number in requirement.steps}
    if not review.covered or len(by_step) != len(steps) or referenced != set(by_step):
        return {'status': 'pending', 'requirements': [], 'reason': 'stale_review'}
    observed = {check['step']: check for check in checks}
    results = []
    for requirement in review.requirements:
        selected = [by_step[number] for number in requirement.steps]
        writes = [step for step in selected if not read_only(step.command, params=getattr(step, 'request_data', None))]
        status, reason = 'pending', 'step_not_successful'
        if selected and all(step.status == 'success' for step in selected):
            if requirement.verification_kind == 'query':
                status, reason = ('pending', 'query_contains_write') if writes else ('query_completed', None)
            elif not writes:
                linked = all(observed.get(step.step_number, {}).get('status') == 'verified'
                    and observed.get(step.step_number, {}).get('evidence_steps')
                    and all(number in by_step and by_step[number].status == 'success'
                        and not read_only(by_step[number].command, params=getattr(by_step[number], 'request_data', None))
                        and observed.get(number, {}).get('status') == 'verified'
                        and getattr(by_step[number], 'execution_id', None) == getattr(step, 'execution_id', None)
                        for number in observed[step.step_number]['evidence_steps']) for step in selected)
                status, reason = ('verified', None) if linked else ('pending', 'no_state_evidence')
            elif all(observed.get(step.step_number, {}).get('status') == 'verified' for step in writes):
                status, reason = 'verified', None
            else:
                reason = 'effect_pending'
        results.append({'requirement': requirement.requirement, 'steps': requirement.steps,
                        'verification_kind': requirement.verification_kind, 'status': status, 'reason': reason})
    return {'status': 'verified' if all(item['status'] in {'verified', 'query_completed'} for item in results) else 'pending',
            'requirements': results}
