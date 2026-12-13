"""Execution lifecycle and task readback contracts without external services."""
import asyncio
import pytest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.models.execution import ExecutionRecord, ExecutionStatus, StepExecution, StepStatus
from src.services.execution_engine import ExecutionEngine


def test_partial_failure_preserves_completed_and_unstarted_steps():
    async def scenario():
        record = ExecutionRecord(_id='e', tenant_id=7, task_id='a'*32, task_revision=1,
            plan_id='p', total_steps=3, global_timeout=60, created_by='19')
        steps = []
        async def create_step(**kwargs):
            step = StepExecution(_id=str(len(steps)), **kwargs)
            steps.append(step)
            return step
        async def update_execution(execution_id, **updates):
            for key, value in updates.items(): setattr(record, key, value)
        async def update_step(step_id, **updates):
            for key, value in updates.items(): setattr(steps[int(step_id)], key, value)
        repo = SimpleNamespace(create_step=create_step, update_execution=update_execution,
            update_step=update_step, get_execution=AsyncMock(return_value=record), cancellation_requested=AsyncMock(return_value=False))
        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.mcp_registry = None
        engine.repository = repo
        engine.db = {'assistant_tasks': SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))}
        async def execute_all(**kwargs):
            steps[0].status = StepStatus.SUCCESS
            steps[1].status = StepStatus.FAILED
            raise ValueError('simulated failure')
        engine._execute_all_steps = execute_all
        await engine._execute_plan_async('e', [{'command': 'POST /v2/members'},
            {'command': 'POST /v2/members/{id}/roles'}, {'command': 'GET /v2/members/{id}'}], 7, 'token', '19', 60)
        assert record.status == ExecutionStatus.PARTIAL_FAILED
        assert record.completed_steps == 1 and record.failed_steps == 1
        assert steps[2].status == StepStatus.SKIPPED
        change = engine.db['assistant_tasks'].update_one.await_args.args[1]['$set']
        assert change['status'] == 'partial'
        assert change['execution_summary'] == {'succeeded': 1, 'failed': 1, 'total': 3, 'unknown': 0}
    asyncio.run(scenario())


def test_success_counts_only_successful_steps_and_requires_goal_verification():
    async def scenario():
        record = ExecutionRecord(_id='e', tenant_id=7, task_id='a'*32, task_revision=1,
            plan_id='p', total_steps=1, global_timeout=60, created_by='19')
        step = StepExecution(_id='s', execution_id='e', step_number=1, command='GET /v2/members', description='test')
        async def execute_all(**kwargs): step.status = StepStatus.SUCCESS
        async def update_execution(execution_id, **updates):
            for key, value in updates.items(): setattr(record, key, value)
        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.mcp_registry = None
        engine.repository = SimpleNamespace(create_step=AsyncMock(return_value=step),
            update_execution=update_execution, get_execution=AsyncMock(return_value=record), cancellation_requested=AsyncMock(return_value=False))
        engine.db = {'assistant_tasks': SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))}
        engine._execute_all_steps = execute_all
        await engine._execute_plan_async('e', [{'command': 'GET /v2/members'}], 7, 'token', '19', 60)
        change = engine.db['assistant_tasks'].update_one.await_args.args[1]['$set']
        assert change['status'] == 'awaiting_verification'
    asyncio.run(scenario())


def test_unknown_write_outcome_stops_execution_and_requires_reconciliation():
    async def scenario():
        record = ExecutionRecord(_id='e', tenant_id=7, task_id='a'*32, task_revision=1,
            plan_id='p', total_steps=1, global_timeout=60, created_by='19')
        step = StepExecution(_id='s', execution_id='e', step_number=1, command='POST /v2/members', description='test')
        async def execute_all(**kwargs):
            step.status = StepStatus.UNKNOWN
            raise TimeoutError('simulated unknown write')
        async def update_execution(execution_id, **updates):
            for key, value in updates.items(): setattr(record, key, value)
        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.mcp_registry = None
        engine.repository = SimpleNamespace(create_step=AsyncMock(return_value=step),
            update_execution=update_execution, get_execution=AsyncMock(return_value=record), cancellation_requested=AsyncMock(return_value=False))
        engine.db = {'assistant_tasks': SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))}
        engine._execute_all_steps = execute_all
        await engine._execute_plan_async('e', [{'command': 'POST /v2/members'}], 7, 'token', '19', 60)
        assert record.status == ExecutionStatus.NEEDS_REVIEW
        assert record.unknown_steps == 1 and record.completed_steps == 0
        change = engine.db['assistant_tasks'].update_one.await_args.args[1]['$set']
        assert change['status'] == 'needs_review'
        assert change['execution_summary']['unknown'] == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('timeout,queued', [(37, False), (93, False), (45, True)])
def test_execution_detail_reports_authoritative_step_time_budget(timeout, queued):
    async def scenario():
        execution = ExecutionRecord(_id='e', tenant_id=7, created_by='19', plan_id='fixture',
            total_steps=1, global_timeout=timeout, task_id='a'*32)
        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.mcp_registry = None
        engine.repository = SimpleNamespace(get_execution=AsyncMock(return_value=None if queued else execution),
            get_steps=AsyncMock(return_value=[]))
        engine.db = {'assistant_tasks': SimpleNamespace(find_one=AsyncMock(return_value={
            '_id': 'a'*32, 'goal': 'Read members', 'status': 'running', 'revision': 1,
            'execution_timeout': timeout, 'planning_timeout_seconds': 1230, 'confirmed_revision': 1}))}
        detail = await engine.get_execution('e', tenant_id=7, user_id='19')
        assert detail.model_dump()['global_timeout'] == timeout
        assert detail.model_dump()['repair_timeout_seconds'] == 1230
    asyncio.run(scenario())
