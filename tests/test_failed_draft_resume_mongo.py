"""Durable same-owner prior draft handoff;no model or Membership business calls."""
import asyncio,os
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.models.models import TaskRequest,TaskPlanResponse
from src.services.task_lifecycle import TaskLifecycle
from tests.test_execution_recovery_mongo import isolated,ACTOR
from tests.test_failed_draft_persistence import DRAFT
from tests.test_failed_draft_resume import FAILED,NEGATIVE

pytestmark=pytest.mark.skipif(os.getenv('RUN_SYSTEM_COMMAND_MONGO_TEST')!='1',reason='Explicit isolated task Mongo opt-in required')


def test_failed_draft_reloads_for_its_owner_and_only_new_review_makes_it_confirmable():
    async def scenario(db):
        async def reject(request):request._unapproved_draft=DRAFT;return FAILED
        service=TaskLifecycle(db);first=await service.plan(TaskRequest(goal='Create department'),ACTOR,reject)
        with pytest.raises(HTTPException) as denied:await service.execute(first.task_id,1,ACTOR,AsyncMock())
        assert denied.value.status_code==409
        captured={}
        async def correct(request):
            captured.update(request._prior_draft or {})
            return TaskPlanResponse(type='plan_ready',confidence=1,plan=DRAFT,
                goalReview={'covered':True,'requirements':[{'requirement':'Create department','steps':[1]}]})
        other=TaskLifecycle(db)
        with pytest.raises(HTTPException) as denied:
            await other.plan(TaskRequest(goal='Continue',taskId=first.task_id,taskRevision=1),dict(ACTOR,tenant_id=8),correct)
        assert denied.value.status_code==404
        result=await other.plan(TaskRequest(goal='Use latest corrections',taskId=first.task_id,taskRevision=1),ACTOR,correct)
        assert captured=={'steps':DRAFT,'review':NEGATIVE.model_dump()}
        assert result.type=='plan_ready' and result.task_revision==2 and result.task_state=='awaiting_confirmation'
        saved=await other.get(first.task_id,ACTOR)
        assert not saved.get('execution_id') and saved['unapproved_draft'] is None
        assert '_prior_draft' not in other.view(saved) and 'unapproved_draft' not in other.view(saved)
    asyncio.run(isolated(scenario))
