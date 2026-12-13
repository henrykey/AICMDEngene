"""Synthetic canaries must not escape through assistant operational logs."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.mcp.auth_jwt import MCPJWTAuth, JWTAuthConfig
from src.mcp.tool import Tool
from src.mcp.registry import MCPRegistry
from src.core.config import settings, setup_logging
from src.mcp_servers.membership_mcp import MembershipMCPServer
from src.models.models import TaskRequest
from src.services.docintel_client import DocIntelClient
from src.services.planning_engine import PlanningEngine
from src.services.command_retriever import CommandRetriever
from src.services.execution_repository import ExecutionRepository
from src.services.execution_engine import ExecutionEngine

CANARIES = ('G45_PRIVATE_DOCUMENT', 'G45_PRIVATE_PROMPT', 'G45_PRIVATE_MODEL_RESPONSE', 'G45_PRIVATE_CREDENTIAL')
PRIVATE = '|'.join(CANARIES)


def assert_private_absent(caplog):
    assert not any(value in caplog.text for value in CANARIES)


@pytest.mark.parametrize('status', [400, 500])
def test_docintel_error_body_and_url_are_not_logged(monkeypatch, caplog, status):
    async def respond(request): return httpx.Response(status, json={'message': PRIVATE})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    setup_logging(settings)
    async def scenario():
        client = DocIntelClient('http://membership.test', search_path='/search?private=' + PRIVATE)
        with pytest.raises(httpx.HTTPStatusError):
            await client.search_commands(PRIVATE, 7, auth_token=PRIVATE)
    with caplog.at_level(logging.DEBUG): asyncio.run(scenario())
    assert_private_absent(caplog)


@pytest.mark.parametrize('case', ['success', 'rejected', 'transport'])
def test_remote_authentication_does_not_log_subject_or_provider_error(monkeypatch, caplog, case):
    response = httpx.Response(200 if case == 'success' else 403,
        request=httpx.Request('GET', 'http://membership.test/v2/auth/validate'),
        json={'valid': True, 'tenant_id': 7, 'member_id': 19, 'sub': PRIVATE, 'error_message': PRIVATE})
    lookup = AsyncMock(side_effect=httpx.ConnectError(PRIVATE)) if case == 'transport' else AsyncMock(return_value=response)
    context = AsyncMock();context.__aenter__.return_value = SimpleNamespace(get=lookup)
    monkeypatch.setattr('src.mcp.auth_jwt.httpx.AsyncClient', lambda **kwargs: context)
    auth = MCPJWTAuth(JWTAuthConfig('http://membership.test'))
    with caplog.at_level(logging.DEBUG):
        if case == 'success': asyncio.run(auth.validate_token(PRIVATE))
        else:
            with pytest.raises(HTTPException): asyncio.run(auth.validate_token(PRIVATE))
    assert_private_absent(caplog)


@pytest.mark.parametrize('error_type', [TypeError, RuntimeError])
def test_mcp_exception_traceback_is_not_an_operational_log(caplog, error_type):
    async def scenario():
        server = MembershipMCPServer()
        async def fail(**kwargs): raise error_type(PRIVATE)
        server.register_tool(Tool('privacy_fixture', 'fixture', {}, fail))
        try:
            result = await server.execute_tool('privacy_fixture')
            assert result.is_error
        finally: await server.http_client.close()
    with caplog.at_level(logging.DEBUG): asyncio.run(scenario())
    assert_private_absent(caplog)


def test_unknown_tool_name_is_not_logged(caplog):
    async def scenario():
        server = MembershipMCPServer()
        try: assert (await server.execute_tool(PRIVATE)).is_error
        finally: await server.http_client.close()
    with caplog.at_level(logging.DEBUG): asyncio.run(scenario())
    assert_private_absent(caplog)


@pytest.mark.parametrize('tool,params', [('delete_member', {'member_id': '41'}),
    ('assign_role', {'member_id': '41', 'role_query': PRIVATE})])
def test_membership_tool_error_does_not_log_query_or_upstream_payload(monkeypatch, caplog, tool, params):
    client = SimpleNamespace(execute=AsyncMock(side_effect=ValueError(PRIVATE)), close=AsyncMock())
    monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: client)
    async def scenario():
        server = MembershipMCPServer()
        try:
            result = await server.execute_tool(tool, **params, auth_token=PRIVATE, tenant_id=7)
            assert result.is_error
            client.execute.assert_awaited()
        finally: await server.http_client.close()
    with caplog.at_level(logging.DEBUG): asyncio.run(scenario())
    assert_private_absent(caplog)


@pytest.mark.parametrize('phase', ['initial', 'repair'])
def test_command_retrieval_error_does_not_log_source_content(caplog, phase):
    planner = PlanningEngine(None, command_retriever=SimpleNamespace(retrieve=AsyncMock(side_effect=ValueError(PRIVATE))))
    planner._command_search_queries = AsyncMock(return_value=['member'])
    async def scenario():
        if phase == 'initial':
            with pytest.raises(RuntimeError):
                await planner.plan_task(TaskRequest(goal='List members'), 7, '19', 'fixture')
        else:
            with pytest.raises(RuntimeError):
                await planner._retrieve_commands_for_goal('List members', 7, None, user_id='19', auth_token='fixture')
    with caplog.at_level(logging.DEBUG): asyncio.run(scenario())
    assert_private_absent(caplog)


def test_retriever_failure_does_not_log_exception_payload(caplog):
    retriever = CommandRetriever(docintel_client=SimpleNamespace(search_commands=AsyncMock(side_effect=ValueError(PRIVATE))))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError): asyncio.run(retriever.retrieve('List members', 7, source_types=['command']))
    assert_private_absent(caplog)


def test_existing_directory_guard_does_not_log_upstream_body(caplog):
    registry = SimpleNamespace(execute_command=AsyncMock(side_effect=ValueError(PRIVATE)))
    planner = PlanningEngine(None, mcp_registry=registry)
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(planner._get_existing_orgs(7, 'fixture')) == []
    assert_private_absent(caplog)


def test_audit_storage_failure_does_not_log_rejected_document(caplog):
    repository = ExecutionRepository({'events': SimpleNamespace(insert_one=AsyncMock(side_effect=ValueError(PRIVATE)))})
    with caplog.at_level(logging.DEBUG):
        asyncio.run(repository.write_audit_log(7, 'task_execution', 'step_failed', 'execution:fixture', '19', {'status': 'failed'}))
    assert_private_absent(caplog)


def test_unknown_mcp_name_is_not_logged(caplog):
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(MCPRegistry().execute_command(PRIVATE, 'fixture')).is_error
    assert_private_absent(caplog)


def test_audit_token_exchange_does_not_log_response_body(monkeypatch, caplog):
    response = httpx.Response(403, request=httpx.Request('POST', 'http://membership.test/v2/auth/system-token'), json={'error': PRIVATE})
    client = SimpleNamespace(client=SimpleNamespace(post=AsyncMock(return_value=response)),
        _is_token_expired=lambda value: False, close=AsyncMock())
    monkeypatch.setattr('src.mcp_servers.membership_mcp.HTTPClient', lambda **kwargs: client)
    async def scenario():
        server = MembershipMCPServer()
        try: assert await server._resolve_audit_auth_token(7, PRIVATE) == PRIVATE
        finally: await server.http_client.close()
    with caplog.at_level(logging.DEBUG): asyncio.run(scenario())
    assert_private_absent(caplog)


def test_result_reference_failure_does_not_log_private_path_literal(caplog):
    engine = ExecutionEngine.__new__(ExecutionEngine)
    step = SimpleNamespace(step_number=1, response_data={CANARIES[0]: None})
    with caplog.at_level(logging.DEBUG):
        assert engine._extract_from_jsonpath('$.steps[0].response.' + CANARIES[0] + '.id', [step]) is None
    assert_private_absent(caplog)
