import json
from unittest.mock import AsyncMock

import pytest

from src.models.models import PlanStep, TaskRequest
from src.services.planning_engine import PlanningEngine


def grant(subject=7, resource=19, kind='role', mask=1):
    return 'POST /v2/permissions', {'body': dict(subject_type=kind, subject_id=subject,
        resource_id=resource, grant_type='allow', rwx_mask=mask)}


READ = 'GET /v2/permissions', {'query': {'subject_type': 'role', 'subject_id': 7, 'resource_id': 19}}
DELETE = 'DELETE /v2/permissions/{id}', {'path': {'id': 81}}
REVOKE = 'DELETE /v2/roles/{id}/permissions/{permission_id}', {'path': {'id': 7, 'permission_id': 19}}


async def review(rows):
    engine = PlanningEngine(None)
    steps, batches, spans, answers = [], [], [], []
    for i, (command, params) in enumerate(rows):
        steps.append(PlanStep(step=i+1, description='check', command=command, params=params))
        batches.append(({'id': str(i), 'description': 'check', 'depends_on': []}, [{'command': command}]))
        spans.append({'start': i, 'end': i+1})
        answers.append(json.dumps({'covered': True, 'requirements': [{'requirement': 'ok', 'steps': [i+1]}]}))
    engine._generate_plan_response = AsyncMock(side_effect=answers)
    return await engine._review_intent_slices(batches, spans, steps, None)


@pytest.mark.asyncio
@pytest.mark.parametrize('first,second', [
    (grant(), grant()), (grant(), grant('7', '19', mask=3)),
    (grant(), ('POST /v2/permissions/grant', grant()[1])),
    (grant(resource='$.steps[0].result.id'), grant(resource='$.steps[0].result.id')),
    (DELETE, REVOKE), (REVOKE, DELETE), (DELETE, DELETE), (REVOKE, REVOKE),
])
async def test_duplicate_or_unresolved_permission_writes_override_positive_slice_reviews(first, second):
    result = await review([first, READ, second])
    assert not result.covered and result.unrequested_steps == [3]
    assert not result.question


@pytest.mark.asyncio
@pytest.mark.parametrize('rows', [
    [grant(), READ, READ], [grant(), grant(8)], [grant(), grant(resource=20)],
    [grant(), grant(kind='member')], [REVOKE, grant()], [grant(), REVOKE, grant()],
    [DELETE, ('DELETE /v2/permissions/{id}', {'path': {'id': 82}})],
])
async def test_independent_targets_readbacks_and_replacement_are_not_duplicates(rows):
    assert (await review(rows)).covered


@pytest.mark.asyncio
async def test_duplicate_dynamic_record_removals():
    remove = (DELETE[0], {'path': {'id': '$.steps[0].response.id'}})
    result = await review([READ, remove, remove])
    assert not result.covered and result.unrequested_steps == [3]


@pytest.mark.asyncio
async def test_recovery_cannot_reissue_a_completed_grant():
    engine = PlanningEngine(None)
    step = PlanStep(step=1, description='grant', command=grant()[0], params=grant()[1])
    engine.repair_plan = AsyncMock(return_value={'plan': [step.model_dump()]})
    engine._review_goal_coverage = AsyncMock(side_effect=AssertionError('must stop before model review'))
    steps, result, question = await engine._ensure_goal_coverage(
        TaskRequest(goal='grant'), [step], 7, '19', 'caller',
        recovery={'prefix': [step.model_dump()], 'completed_steps': [], 'failures': []})
    assert steps == [] and not result.covered and result.unrequested_steps == [2] and not question
    engine.repair_plan.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('question', [None, 'confirm?'])
async def test_no_confirmable_plan_when_duplicate_grants_persist(monkeypatch, question):
    engine = PlanningEngine(None)
    engine.get_available_commands = AsyncMock(return_value=[{'command': grant()[0], 'summary': 'grant'}])
    engine._get_system_state = AsyncMock(return_value='')
    engine._get_existing_orgs = AsyncMock(return_value=[])
    draft = {'plan': [dict(command=grant()[0], description='grant', params=grant()[1])] * 2,
             'confidence': 1, 'question': question}
    monkeypatch.setattr('src.services.planning_engine.llm_client.generate_response',
                        AsyncMock(return_value=json.dumps(draft)))
    engine._repair_draft_plan = AsyncMock(return_value=draft)
    result = await engine.plan_task(TaskRequest(goal='grant'), 7, '19', 'caller')
    assert result.type != 'plan_ready' and not result.plan
