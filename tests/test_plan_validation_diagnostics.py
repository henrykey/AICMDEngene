import json
from unittest.mock import AsyncMock
import pytest
from src.models.models import TaskRequest
from src.services.planning_engine import PlanningEngine, llm_client


@pytest.mark.asyncio
async def test_validation_logs_field_locations_without_inputs_or_credentials(monkeypatch, caplog):
    engine = PlanningEngine(None)
    engine.get_available_commands = AsyncMock(return_value=[{'command':'POST /v2/members', 'description':'Create'}])
    engine._get_existing_orgs = AsyncMock(return_value=[])
    value = {'confidence':1, 'plan':[{'step':1, 'command':'POST /v2/members',
                                     'description':'Create', 'params':'PRIVATE-MODEL-INPUT'}]}
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value=json.dumps(value)))
    response = await engine.plan_task(TaskRequest(goal='create'), 1, '2', 'SECRET-CALLER-TOKEN')
    assert response.type == 'planning_failed'
    assert "fields=[['params']]" in caplog.text and 'dict_type' in caplog.text
    assert 'PRIVATE-MODEL-INPUT' not in caplog.text and 'SECRET-CALLER-TOKEN' not in caplog.text
