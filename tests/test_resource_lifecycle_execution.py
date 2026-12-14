"""Offline resource execution/recovery through real HTTPClient, memory persistence and MockTransport."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import httpx
import pytest
from src.models.execution import StepExecution, StepStatus
from src.services.execution_engine import ExecutionEngine
from src.services.http_client import HTTPClient
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.services.membership_contracts import MembershipToolFailure
from tests.test_resource_lifecycle_outcomes import fixture, BODY, ROW, OTHER, GRANT


@pytest.fixture
async def resource_mcp_server():
    server = MembershipMCPServer()
    await server.http_client.close()
    try:
        yield server
    finally:
        await server.http_client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,mode', [(operation, mode)
    for operation in ['create', 'mcp_create', 'update', 'delete']
    for mode in ['success', 'lost_response', 'scope_unverified', 'preservation_changed']])
async def test_resource_execution_persists_baselines_and_recovers_without_replaying(monkeypatch, operation, mode, resource_mcp_server):
    state, verifier = fixture([OTHER] if operation.endswith('create') else None)
    if mode == 'scope_unverified': state['incomplete'] = True
    writes = []
    async def transport(request):
        assert request.headers['Authorization'] == 'Bearer fixture' and request.headers['X-Tenant-ID'] == '7'
        if request.method == 'GET':
            query = dict(request.url.params)
            if 'resource_id' in query: query['resource_id'] = int(query['resource_id'])
            data = await verifier.client.execute('GET ' + request.url.path, {'query': query}, tenant_id=7, auth_token='fixture')
            return httpx.Response(200, json=data)
        writes.append(request.method + ' ' + request.url.path)
        payload = json.loads(request.content) if request.content else {}
        if operation.endswith('create'): state['resources'].append(dict(ROW, **payload))
        elif operation == 'update': state['resources'][1].update(payload)
        else: state['resources'].pop()
        if mode == 'preservation_changed': state['resources'][0]['name'] = 'Changed outside target'
        if mode == 'lost_response': raise httpx.ReadTimeout('Synthetic committed response lost', request=request)
        return httpx.Response(204) if operation == 'delete' else httpx.Response(201 if operation.endswith('create') else 200, json=state['resources'][-1])
    def client(**kwargs):
        c = HTTPClient.__new__(HTTPClient); c.base_url = c.membership_url = 'http://membership.test'
        c.client = httpx.AsyncClient(transport=httpx.MockTransport(transport)); return c
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', client)
    monkeypatch.setattr(HTTPClient, '_is_token_expired', lambda *args: False)
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.repository = SimpleNamespace(update_step=AsyncMock(), assert_run_owner=AsyncMock(), admit_step=AsyncMock(), write_audit_log=AsyncMock())
    engine.mcp_registry = None
    command, params = {
        'create': ('POST /v2/resources', {'body': deepcopy(BODY)}),
        'mcp_create': ('MCP.membership.create_resource', {'body': deepcopy(BODY)}),
        'update': ('PUT /v2/resources/{id}', {'path': {'id': 51}, 'body': {'name': 'Renamed'}}),
        'delete': ('DELETE /v2/resources/{id}', {'path': {'id': 51}}),
    }[operation]
    if operation == 'mcp_create':
        resource_mcp_server.http_client = client()
        async def execute_tool(mcp_name, tool_name, **params):
            assert mcp_name == 'membership' and tool_name == 'create_resource'
            return await resource_mcp_server.execute_tool(tool_name, **params)
        engine.mcp_registry = SimpleNamespace(
            get_tool_info=lambda _, name: resource_mcp_server.get_tool(name).get_info(),
            execute_command=AsyncMock(side_effect=execute_tool))
    source = StepExecution(_id='write', execution_id='execution', step_number=1, command=command, description='Change synthetic resource')
    if mode == 'scope_unverified':
        with pytest.raises(ValueError, match='Cannot verify resource'):
            await engine._execute_step(source, [{'params': params}], [], 7, 'fixture', '19')
        assert not writes and source.dispatched is False
        return
    if mode == 'lost_response':
        with pytest.raises(MembershipToolFailure if operation == 'mcp_create' else httpx.ReadTimeout):
            await engine._execute_step(source, [{'params': params}], [], 7, 'fixture', '19')
        assert source.status == StepStatus.UNKNOWN
    else:
        await engine._execute_step(source, [{'params': params}], [], 7, 'fixture', '19')
        assert source.status == StepStatus.SUCCESS
    assert len(writes) == 1 and source.effect['resource_before']['version'] == 1
    assert any(call.kwargs.get('effect', {}).get('resource_before') for call in engine.repository.update_step.await_args_list)
    # Reconstruct the persisted step into a new engine: reconciliation/final verification must retain the baseline.
    source = StepExecution.model_validate(source.model_dump())
    engine2 = ExecutionEngine.__new__(ExecutionEngine); engine2.repository = engine.repository; engine2.mcp_registry = engine.mcp_registry
    if mode == 'lost_response':
        await engine2._reconcile_unknowns([source], 7, 'fixture', 'run-A', '19')
        assert source.status == StepStatus.SUCCESS and source.reconciliation['status'] == 'verified'
    query = {'system_code': BODY['system_code']}
    read = StepExecution(_id='read', execution_id='execution', step_number=2, command='GET /v2/resources', description='Read synthetic resource result', status='success', request_data={'query': query}, response_data=await verifier.client.execute('GET /v2/resources', {'query': query}, tenant_id=7, auth_token='fixture'))
    review = {'covered': True, 'requirements': [{'requirement': str(n), 'steps': [n], 'verification_kind': 'state'} for n in (1, 2)]}
    engine2.db = {'assistant_tasks': SimpleNamespace(find_one=AsyncMock(return_value={'response': {'goalReview': review}, 'goal_verification_active': True}))}
    result = await engine2._verify_effects([source, read], 7, 'fixture', 'run-A', '19')
    assert result['status'] == ('pending' if mode == 'preservation_changed' else 'verified')
    assert len(writes) == 1
    if mode != 'preservation_changed':
        assert result['goal']['status'] == 'verified'
        assert result['checks'][1]['evidence_steps'] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize('command,params', [('POST /v2/resources', {'body': BODY}), ('MCP.membership.create_resource', BODY)])
@pytest.mark.parametrize('status', [401, 403, 503, None])
async def test_preflight_preserves_auth_and_transient_failure_without_dispatch(monkeypatch, command, params, status):
    from tests.test_execution_transport import fixture as engine_fixture
    engine, client = engine_fixture(monkeypatch)
    request = httpx.Request('GET', 'http://membership.test/v2/resources')
    error = (httpx.HTTPStatusError('Synthetic preflight denied', request=request,
        response=httpx.Response(status, request=request)) if status is not None
        else httpx.ReadTimeout('Synthetic preflight timeout', request=request))
    client.execute.side_effect = error
    step = StepExecution(_id='preflight', execution_id='execution', step_number=1, command=command, description='Check resource before writing')
    with pytest.raises(type(error)):
        await engine._execute_step(step, [{'params': deepcopy(params)}], [], 7, 'fixture', '19')
    assert step.status == StepStatus.FAILED and step.dispatched is False
    assert step.failure['dispatched'] is False and step.failure.get('status') == status
    assert step.retryable is (status in (503, None))
    assert all(call.kwargs['command'].startswith('GET ') for call in client.execute.await_args_list)
    engine.mcp_registry.execute_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_mcp_resource_absence_completes_a_query_without_a_write_or_recovery(monkeypatch, resource_mcp_server):
    from tests.test_org_creation_contracts import page
    requests = []
    async def transport(request):
        requests.append(request)
        assert request.method == 'GET' and request.url.path == '/v2/resources'
        return httpx.Response(200, json=page([]))
    def client(**kwargs):
        value = HTTPClient.__new__(HTTPClient)
        value.base_url = value.membership_url = 'http://membership.test'
        value.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        return value
    monkeypatch.setattr('src.services.execution_engine.HTTPClient', client)
    monkeypatch.setattr(HTTPClient, '_is_token_expired', lambda *args: False)
    resource_mcp_server.http_client = client()
    engine = ExecutionEngine.__new__(ExecutionEngine)
    engine.repository = SimpleNamespace(update_step=AsyncMock(), assert_run_owner=AsyncMock(),
        admit_step=AsyncMock(), write_audit_log=AsyncMock())
    async def execute_tool(mcp_name, tool_name, **params):
        assert mcp_name == 'membership' and tool_name == 'lookup_resource'
        return await resource_mcp_server.execute_tool(tool_name, **params)
    engine.mcp_registry = SimpleNamespace(
        get_tool_info=lambda _, name: resource_mcp_server.get_tool(name).get_info(),
        execute_command=AsyncMock(side_effect=execute_tool))
    query = StepExecution(_id='query', execution_id='execution', step_number=1,
        command='MCP.membership.lookup_resource', description='Check whether synthetic resource exists', run_id='run-A')
    await engine._execute_step(query, [{'params': {'query': 'absent.resource'}}], [], 7, 'fixture', '19')
    assert query.status == StepStatus.SUCCESS and query.response_data['status'] == 'not_found'
    assert not query.failure and len(requests) == 1
    review = {'covered': True, 'requirements': [{'requirement': 'Report resource presence or absence',
        'steps': [1], 'verification_kind': 'query'}]}
    engine.db = {'assistant_tasks': SimpleNamespace(find_one=AsyncMock(return_value={
        'response': {'goalReview': review}, 'goal_verification_active': True}))}
    result = await engine._verify_effects([query], 7, 'fixture', 'run-A', '19')
    assert result['status'] == 'verified' and result['goal']['status'] == 'verified'
    assert len(requests) == 1
