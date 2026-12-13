"""Offline contract fidelity: no database, model, or business API calls."""
import asyncio
from types import SimpleNamespace
import pytest
from src.services.system_command_library import SystemCommandLibrary, parse_openapi
from src.services.command_retriever import CommandRetriever
from src.services.command_document_builder import CommandDocumentBuilder
from src.mcp_servers.membership_mcp import MembershipMCPServer

SPEC = '''openapi: 3.0.3
paths:
  /checks:
    post:
      summary: Check permission
      description: Check current authorization without granting permissions.
      requestBody:
        $ref: '#/components/requestBodies/Check'
      responses:
        '202':
          $ref: '#/components/responses/Accepted'
        '403':
          description: Forbidden
components:
  requestBodies:
    Check:
      required: true
      content:
        application/json:
          schema:
            $ref: '#/components/schemas/Request'
  schemas:
    Request:
      type: object
      required: [action]
      properties:
        action: {type: string, enum: [read]}
    Result:
      type: object
      properties:
        allowed: {type: boolean}
  responses:
    Accepted:
      description: Accepted for evaluation, not a completed business mutation.
      content:
        application/json:
          schema:
            $ref: '#/components/schemas/Result'
'''


def test_import_retains_closed_request_response_contract_and_errors():
    command = parse_openapi(SPEC)[0]
    assert command['responses']['403']['description'] == 'Forbidden'
    assert command['components']['schemas']['Request']['required'] == ['action']
    assert command['components']['schemas']['Result']['properties']['allowed']['type'] == 'boolean'
    assert command['components']['responses']['Accepted']['description'].startswith('Accepted')
    assert command['response_schema']['type'] == 'object'
    restored = CommandRetriever._system_contract(dict(command, source_type='command'))
    assert restored['responses'] == command['responses']
    assert restored['components'] == command['components']


def test_status_only_response_uses_actual_success_codes():
    text = 'openapi: 3.0.3\npaths:\n  /job:\n    post:\n      responses:\n        "202": {description: Queued}\n'
    assert parse_openapi(text)[0]['response_schema']['success_codes'] == [202]


def test_local_json_pointer_escaping_is_supported():
    text = SPEC.replace('schemas/Result', 'schemas/Result~1Value').replace('    Result:', '    Result/Value:')
    command = parse_openapi(text)[0]
    assert 'Result/Value' in command['components']['schemas']


def test_mcp_import_and_retrieval_preserve_output_and_use_cases():
    tool = {'name': 'inspect', 'description': 'Inspect member', 'semantic_description': 'Read current member details.',
            'output_description': 'Returns member_id and roles; does not evaluate effective permissions.',
            'use_cases': ['Inspect a member'], 'tags': ['membership', 'lookup'],
            'inputSchema': {'type': 'object', 'properties': {}}}
    registry = SimpleNamespace(get_mcp=lambda name: SimpleNamespace(get_info=lambda: {'tools': [tool]}))
    commands = SystemCommandLibrary(None, None, registry).import_commands(SPEC)
    command = next(c for c in commands if c['command'].startswith('MCP.'))
    assert command['output_description'] == tool['output_description']
    assert command['use_cases'] == tool['use_cases']
    assert CommandRetriever._system_contract(command)['output_description'] == tool['output_description']
    doc = CommandDocumentBuilder().build_from_command(command, 'system', 'audit', {})
    assert tool['output_description'] in doc['retrieval_text']


def test_membership_tool_descriptions_do_not_promise_unbounded_lists_or_wrong_result_shapes():
    server = MembershipMCPServer()
    try:
        assert '分页' in server.tools['list_members'].output_description
        assert 'data' in server.tools['list_members'].output_description
        assert 'org_id' in server.tools['get_member_orgs'].output_description
        assert 'data' in server.tools['get_member_orgs'].output_description
        assert '第一页' in server.tools['lookup_resource'].semantic_description
        assert '权限' in server.tools['manage_agent'].semantic_description
    finally:
        asyncio.run(server.http_client.close())


def test_recursive_schema_contract_is_retained_without_unbounded_expansion():
    spec = '''openapi: 3.0.3
paths:
  /tree:
    get:
      responses:
        '200':
          description: Tree
          content:
            application/json:
              schema: {$ref: '#/components/schemas/Node'}
components:
  schemas:
    Node:
      type: object
      properties:
        children:
          type: array
          items: {$ref: '#/components/schemas/Node'}
'''
    command = parse_openapi(spec)[0]
    assert command['components']['schemas']['Node']['properties']['children']['items']['$ref'].endswith('/Node')


def test_all_current_http_commands_keep_local_references_resolvable():
    from pathlib import Path
    commands = parse_openapi(Path('/Users/kehongwei/workspace/membership/docs/membership_v2.4_openapi.yaml').read_text())
    assert len(commands) == 537
    for command in commands:
        root = {'components': command['components']}
        def visit(node):
            if isinstance(node, dict):
                if '$ref' in node:
                    target = root
                    for token in node['$ref'][2:].split('/'):
                        target = target[token.replace('~1', '/').replace('~0', '~')]
                for child in node.values():
                    visit(child)
            elif isinstance(node, list):
                for child in node:
                    visit(child)
        visit({'parameters': command['parameters'], 'request_body': command['request_body'],
               'responses': command['responses'], 'components': command['components']})


def test_all_45_membership_tools_have_schema_handler_and_output_contracts():
    import inspect
    server = MembershipMCPServer()
    try:
        assert len(server.tools) == 45
        for name, tool in server.tools.items():
            signature = inspect.signature(tool.handler)
            properties = tool.input_schema['properties']
            assert set(properties) <= set(signature.parameters), name
            assert set(tool.input_schema.get('required', [])) <= set(properties), name
            for key, parameter in signature.parameters.items():
                if parameter.default is inspect.Parameter.empty:
                    assert key in tool.input_schema.get('required', []), (name, key)
            assert all(value.get('description') for value in properties.values()), name
            assert '权限' in tool.semantic_description, name
            assert '业务副作用' in tool.semantic_description, name
            assert tool.output_description, name
        assert 'PUT' in server.tools['update_llm_provider'].semantic_description
        assert '局部合并' in server.tools['update_llm_provider'].semantic_description
    finally:
        asyncio.run(server.http_client.close())


@pytest.mark.asyncio
async def test_member_update_sends_only_actual_member_update_fields():
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={'id': 20}))
    result = await server.execute_tool('update_member', member_id='20', full_name='Test Employee',
        nickname='Employee', phone='test-phone', email='employee@example.invalid', status='inactive',
        auth_token='stub', tenant_id=1)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['body'] == {
        'fullName': 'Test Employee', 'nickname': 'Employee', 'phone': 'test-phone',
        'email': 'employee@example.invalid', 'status': 'inactive'}
    assert {'username', 'is_virtual'}.isdisjoint(server.tools['update_member'].input_schema['properties'])


@pytest.mark.asyncio
@pytest.mark.parametrize('obsolete', [{'username': 'new-name'}, {'is_virtual': True}])
async def test_unsupported_member_update_field_rejects_entire_call_before_dispatch(obsolete):
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={'id': 20}))
    result = await server.execute_tool('update_member', member_id='20', email='employee@example.invalid',
        auth_token='stub', tenant_id=1, **obsolete)
    assert result.is_error
    assert result.data['failure']['dispatched'] is False
    server.http_client.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_password_tool_accepts_current_password_without_changing_reset_contract():
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={'status_code': 204}))
    result = await server.execute_tool('update_member_password', member_id='20', password='new-test-value',
        current_password='current-test-value', auth_token='stub', tenant_id=1)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['body'] == {
        'newPassword': 'new-test-value', 'currentPassword': 'current-test-value'}
    assert 'current_password' in server.tools['update_member_password'].input_schema['properties']
    assert '本人' in server.tools['update_member_password'].semantic_description
    server.http_client.execute.reset_mock()
    result = await server.execute_tool('update_member_password', member_id='20', password='new-test-value', auth_token='stub', tenant_id=1)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['body'] == {'newPassword': 'new-test-value'}


@pytest.mark.parametrize('body_required', [True, False])
async def test_flattened_required_fields_respect_optional_parent_and_body(body_required):
    from src.routers.command_sets import _extract_request_body_parameters
    operation = {'requestBody': {'required': body_required, 'content': {'application/json': {'schema': {
        'type': 'object', 'required': ['name'], 'properties': {'name': {'type': 'string'},
        'optional': {'type': 'object', 'required': ['child'], 'properties': {'child': {'type': 'string'}}}}}}}}}
    parameters = {p['name']: p for p in _extract_request_body_parameters(operation)}
    assert parameters['name']['required'] is body_required
    assert parameters['optional.child']['required'] is False


def test_required_array_body_is_not_advertised_as_optional():
    from src.routers.command_sets import _extract_request_body_parameters
    operation = {'requestBody': {'required': True, 'content': {'application/json': {'schema': {'type': 'array', 'items': {'type': 'string'}}}}}}
    parameters = _extract_request_body_parameters(operation)
    assert parameters[0]['name'] == 'body'
    assert parameters[0]['required'] is True


@pytest.mark.parametrize('public', [False, True])
def test_command_authentication_scheme_is_closed_and_respects_public_override(public):
    text = '''openapi: 3.0.3
security: [{bearerAuth: []}]
paths:
  /read:
    get:
      responses: {'200': {description: Read result}}
components:
  securitySchemes:
    bearerAuth: {type: http, scheme: bearer, bearerFormat: JWT}
'''
    import yaml
    spec = yaml.safe_load(text)
    if public:
        spec['paths']['/read']['get']['security'] = []
    command = parse_openapi(yaml.safe_dump(spec))[0]
    if public:
        assert command['security'] == []
        assert 'securitySchemes' not in command['components']
    else:
        assert command['components']['securitySchemes']['bearerAuth']['scheme'] == 'bearer'


def test_mcp_schema_expresses_id_or_query_and_both_assignment_targets():
    from jsonschema import Draft7Validator
    server = MembershipMCPServer()
    try:
        cases = {
            'get_member': ({'query': 'employee'}, {}),
            'get_org': ({'org_id': '2'}, {}),
            'get_member_roles': ({'member_id': '20'}, {}),
            'get_member_effective_permissions': ({'query': 'employee'}, {}),
            'assign_role': ({'member_query': 'employee', 'role_id': '6'}, {'member_id': '20'}),
            'assign_member_to_org': ({'member_id': '20', 'org_query': 'Department'}, {'org_id': '2'}),
            'get_subject_permissions': ({'subject_type': 'member', 'subject_id': '20'}, {'subject_type': 'member'})}
        for name, (valid, invalid) in cases.items():
            validator = Draft7Validator(server.tools[name].input_schema)
            assert validator.is_valid(valid), name
            assert not validator.is_valid(invalid), name
    finally:
        asyncio.run(server.http_client.close())


@pytest.mark.asyncio
async def test_auth_session_refresh_sends_refresh_credential_and_rejects_nonexistent_grant():
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={'access_token': 'stub'}))
    result = await server.execute_tool('manage_auth_session', action='refresh_token', refresh_token='refresh-stub', auth_token='caller-stub', tenant_id=1)
    assert not result.is_error
    assert server.http_client.execute.await_args.kwargs['params']['body'] == {'grant_type': 'refresh_token', 'refresh_token': 'refresh-stub'}
    server.http_client.execute.reset_mock()
    result = await server.execute_tool('manage_auth_session', action='issue_token', grant_type='password', username='employee', password='stub', auth_token='caller-stub', tenant_id=1)
    assert result.is_error
    server.http_client.execute.assert_not_awaited()
    assert server.tools['manage_auth_session'].input_schema['properties']['grant_type']['enum'] == ['refresh_token']


@pytest.mark.asyncio
async def test_auth_session_missing_refresh_credential_is_not_dispatched():
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={}))
    result = await server.execute_tool('manage_auth_session', action='refresh_token', auth_token='stub', tenant_id=1)
    assert result.is_error
    server.http_client.execute.assert_not_awaited()


def test_all_current_command_documents_fit_single_chunk_without_losing_parameter_meanings():
    from pathlib import Path
    server = MembershipMCPServer()
    try:
        registry = SimpleNamespace(get_mcp=lambda name: server)
        commands = SystemCommandLibrary(None, None, registry).import_commands(Path('/Users/kehongwei/workspace/membership/docs/membership_v2.4_openapi.yaml').read_text())
        builder = CommandDocumentBuilder()
        oversized = []
        for command in commands:
            document = builder.build_from_command(dict(command, tenant_id=0), 'membership-system-openapi', 'audit', {})
            text = document['retrieval_text']
            if len(text.encode('utf-16-le')) // 2 > 3000:
                oversized.append((command['command'], len(text)))
            for name in document['parameter_names']:
                assert name in text, (command['command'], name)
            for description in document['parameter_descriptions']:
                assert description in text, command['command']
        assert oversized == []
    finally:
        asyncio.run(server.http_client.close())


def test_provider_tool_body_fields_are_supported_by_authoritative_api_schema():
    import yaml
    from pathlib import Path
    spec = yaml.safe_load(Path('/Users/kehongwei/workspace/membership/docs/membership_v2.4_openapi.yaml').read_text())
    fields = set(spec['components']['schemas']['LlmProvider']['properties'])
    server = MembershipMCPServer()
    try:
        for name in ('create_llm_provider', 'update_llm_provider'):
            declared = set(server.tools[name].input_schema['properties']) - {'auth_token', 'tenant_id'}
            assert declared <= fields, (name, sorted(declared - fields))
    finally:
        asyncio.run(server.http_client.close())


@pytest.mark.asyncio
@pytest.mark.parametrize('obsolete', ['apiKeyRef', 'topP', 'costPer1kTokens', 'supportedFormats'])
async def test_unsupported_provider_fields_are_rejected_before_dispatch(obsolete):
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={'success': True}))
    for name in ('create_llm_provider', 'update_llm_provider'):
        result = await server.execute_tool(name, name='test-provider', auth_token='stub', tenant_id=1, **{obsolete: 'unsupported'})
        assert result.is_error
        assert result.error_code == 'INVALID_PARAMS'
        assert result.data['failure']['dispatched'] is False
        server.http_client.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_create_and_update_build_supported_payload_without_binding_self_twice():
    from unittest.mock import AsyncMock
    server = MembershipMCPServer()
    await server.http_client.close()
    server.http_client = SimpleNamespace(execute=AsyncMock(return_value={'success': True, 'provider': {'name': 'test-provider'}}))
    for name in ('create_llm_provider', 'update_llm_provider'):
        result = await server.execute_tool(name, name='test-provider', model='test-model', enabled=False, auth_token='stub', tenant_id=1)
        assert not result.is_error, result.error_code
        assert server.http_client.execute.await_args.kwargs['params']['body'] == {'name': 'test-provider', 'model': 'test-model', 'enabled': False}


def test_request_parameter_projection_excludes_read_only_response_properties():
    from src.routers.command_sets import _extract_request_body_parameters
    operation = {'requestBody': {'required': True, 'content': {'application/json': {'schema': {
        'type': 'object', 'properties': {'id': {'type': 'string', 'readOnly': True}, 'name': {'type': 'string'}}}}}}}
    assert [p['name'] for p in _extract_request_body_parameters(operation)] == ['name']
