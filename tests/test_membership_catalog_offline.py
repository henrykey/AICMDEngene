"""Exercise every registered Membership tool against an in-memory HTTP boundary."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.mcp_servers.membership_mcp import MembershipMCPServer

CASES = {
    'list_members': {}, 'get_member': {'member_id': '20'}, 'get_member_id': {'query': 'employee'},
    'create_member': {'username': 'new-employee', 'email': 'new@example.invalid'},
    'update_member': {'member_id': '20', 'full_name': 'Updated Employee'},
    'delete_member': {'member_id': '20'}, 'update_member_password': {'member_id': '20', 'password': 'new-test-value', 'current_password': 'old-test-value'},
    'list_roles': {}, 'lookup_role': {'query': 'Reader'}, 'create_role': {'name': 'New Role', 'org_id': 2},
    'assign_role': {'member_id': '20', 'role_id': '6'}, 'list_orgs': {}, 'lookup_org': {'query': 'Department'},
    'get_org': {'org_id': '2'}, 'create_org': {'name': 'New Office'}, 'lookup_resource': {'query': 'Members'},
    'get_subject_permissions': {'subject_type': 'member', 'subject_id': '20'},
    'get_member_effective_permissions': {'member_id': '20'}, 'get_member_roles': {'member_id': '20'},
    'create_resource': {'system_code': 'test-resource', 'name': 'Test Resource', 'type': 'function'},
    'update_org': {'org_id': '2', 'name': 'Updated Department'}, 'delete_org': {'org_id': '2'},
    'assign_member_to_org': {'member_id': '20', 'org_id': '2'}, 'get_member_orgs': {'member_id': '20'},
    'remove_member_from_org': {'member_id': '20', 'org_id': '2'}, 'get_org_hierarchy': {'org_id': '2'},
    'render_org_chart': {'org_id': '2'},
    'submit_audit_event': {'category': 'MEMBER', 'action': 'READ', 'actor': {'id': '1', 'type': 'MEMBER'}},
    'submit_audit_events_batch': {'events': [{'tenant_id': 1, 'category': 'MEMBER', 'action': 'READ', 'actor': {'id': '1', 'type': 'MEMBER'}}]},
    'manage_tenant': {'action': 'list'}, 'manage_agent': {'action': 'list'}, 'manage_settings': {'action': 'list'},
    'query_audit_logs': {}, 'manage_auth_session': {'action': 'check_authz', 'resource': 'member', 'permission_action': 'read'},
    'list_llm_providers': {}, 'get_llm_provider': {'name': 'test-provider'},
    'create_llm_provider': {'name': 'test-provider', 'model': 'test-model'},
    'update_llm_provider': {'name': 'test-provider', 'model': 'test-model'},
    'delete_llm_provider': {'name': 'test-provider'}, 'set_llm_provider_enabled': {'name': 'test-provider', 'enabled': False},
    'set_active_llm_provider': {'name': 'test-provider'}, 'list_llm_usage_configs': {},
    'upsert_llm_usage_config': {'purpose': 'translation', 'providerNames': ['test-provider']},
    'delete_llm_usage_config': {'purpose': 'translation'}, 'resolve_llm_usage_config': {'purpose': 'translation'},
}


@pytest.mark.asyncio
@pytest.mark.parametrize('tool_name', sorted(CASES))
async def test_registered_tool_request_contract_reaches_only_stubbed_http(tool_name):
    server = MembershipMCPServer()
    await server.http_client.close()
    assert set(CASES) == set(server.tools)
    member = {'id': 20, 'tenantId': 1, 'username': 'employee', 'fullName': 'Test Employee', 'email': 'employee@example.invalid', 'status': 'active'}
    org = {'id': 2, 'tenantId': 1, 'name': 'Department', 'type': 'DEPARTMENT', 'parentId': None, 'active': True}
    role = {'id': 6, 'org_id': 2, 'name': 'Reader', 'active': True, 'is_position': False}
    def page(rows):
        return {'data': rows, 'meta': {'page': 1, 'page_size': 100, 'total': len(rows), 'total_pages': 1}}
    async def respond(command, params, auth_token=None, tenant_id=None, **kwargs):
        assert auth_token in {'stub', 'audit-stub'} and int(tenant_id) == 1
        assert command.startswith(('GET /v2/', 'POST /v2/', 'PUT /v2/', 'PATCH /v2/', 'DELETE /v2/'))
        assert isinstance(params, dict)
        method, path = command.split(' ', 1)
        if method != 'GET':
            return {'success': True, 'id': 30, 'provider': {'name': 'test-provider'}, 'allowed': True}
        if path == '/v2/members': return page([member])
        if path == '/v2/orgs': return page([org])
        if path == '/v2/roles': return page([role])
        if path == '/v2/resources':
            resources = [{'id': 1, 'tenant_id': 1, 'system_code': 'member', 'name': 'Members', 'type': 'function', 'access_mode': 'whitelist', 'active': True}]
            code = (params.get('query') or {}).get('system_code')
            return page([row for row in resources if code is None or row['system_code'] == code])
        if '/members/' in path and path.endswith('/permissions'): return {'member_id': 20, 'direct_permissions': [], 'role_permissions': []}
        if '/roles/' in path and path.endswith('/permissions'): return []
        if '/members/' in path and path.endswith('/roles'): return page([{'role': role, 'org_id': 2}])
        if '/members/' in path and path.endswith('/orgs'): return page([{'org_id': 2, 'member_id': 20, 'tenant_id': 1, 'active': True}])
        if re.fullmatch(r'/v2/members/\{[^}]+\}', path): return member
        if re.fullmatch(r'/v2/orgs/\{[^}]+\}', path): return org
        return {'data': [], 'meta': {'total': 0}, 'providers': [], 'configs': [], 'tenants': [], 'agents': []}
    server.http_client = SimpleNamespace(execute=AsyncMock(side_effect=respond))
    server._resolve_audit_auth_token = AsyncMock(return_value='audit-stub')
    result = await server.execute_tool(tool_name, auth_token='stub', tenant_id=1, **CASES[tool_name])
    assert not result.is_error, (tool_name, result.error_code)
    assert server.http_client.execute.await_count >= 1
