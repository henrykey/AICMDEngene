from fastapi import APIRouter, Request, Depends, HTTPException
from src.models.models import TaskRequest, TaskPlanResponse
from src.core.execution_auth import require_execution_actor
from src.services.planning_engine import PlanningEngine
from src.services.task_mode_selector import TaskModeSelector
from pydantic import BaseModel, Field, ConfigDict
from src.services.task_lifecycle import TaskLifecycle
import logging

logger = logging.getLogger(__name__)

router = APIRouter()
mode_selector = TaskModeSelector()

def get_planning_engine(request: Request) -> PlanningEngine:
    return PlanningEngine(
        request.app.mongodb,
        getattr(request.app, 'mcp_registry', None),
        getattr(request.app, 'command_retriever', None),
        skill_client=getattr(request.app, 'docintel_client', None),
    )

def get_execution_engine(request: Request):
    from src.services.execution_engine import ExecutionEngine
    return ExecutionEngine(request.app.mongodb, getattr(request.app, 'mcp_registry', None),
                           planning_engine=get_planning_engine(request))


def get_task_lifecycle(request: Request):
    return TaskLifecycle(request.app.mongodb, getattr(request.app, 'mcp_registry', None),
        planning_timeout_resolver=get_planning_engine(request).planning_timeout_resolver)


@router.post("/", response_model=TaskPlanResponse)
async def create_task(
    task_request: TaskRequest,
    http_request: Request,
    actor=Depends(require_execution_actor),
    engine: PlanningEngine = Depends(get_planning_engine),
    lifecycle=Depends(get_task_lifecycle),
):
    """
    Plan a task based on natural language goal.
    """
    tenant_id = actor['tenant_id']
    user_id = actor['member_id']
    auth_token = actor['token']
    if task_request.context:
        for supplied, actual in ((task_request.context.tenant_id, str(tenant_id)),
                                 (task_request.context.user_id, user_id)):
            if supplied is not None and supplied != actual:
                raise HTTPException(403, 'Planning context does not match authenticated identity')

    async def plan(planning_request):
        requested_mode = planning_request.context.planning_mode if planning_request.context else None
        resolved_mode = mode_selector.resolve_mode(planning_request.goal, requested_mode)

        if resolved_mode == "mcp" and len(planning_request.conversation_history or []) <= 1:
            direct_mcp_executor = getattr(http_request.app, "direct_mcp_executor", None)
            if direct_mcp_executor:
                direct_result = await direct_mcp_executor.try_execute(
                    goal=planning_request.goal,
                    tenant_id=tenant_id,
                    auth_token=auth_token,
                    user_id=user_id,
                    candidate_limit=planning_request.context.candidate_limit if planning_request.context else None,
                    preferred_mcp_servers=planning_request.context.preferred_mcp_servers if planning_request.context else None,
                    requested_mode=requested_mode or "auto",
                )
                if direct_result:
                    return direct_result

        response = await engine.plan_task(planning_request, tenant_id, user_id=user_id, auth_token=auth_token)
        return response

    async def repair(planning_request, recovery):
        return await engine.repair_task(planning_request, recovery, tenant_id, user_id, auth_token)

    response = await lifecycle.plan(task_request, actor, plan, repair_planner=repair)
    if response.auto_continue and not response.execution_id:
        await lifecycle.execute(response.task_id, response.task_revision, actor, get_execution_engine(http_request))
        return lifecycle.response(await lifecycle.get(response.task_id, actor))
    return response


class TaskSearch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field('', max_length=200)
    limit: int = Field(20, ge=1, le=50)
    cursor: str | None = Field(None, max_length=256)


@router.post("/search")
async def search_tasks(body: TaskSearch, actor=Depends(require_execution_actor), lifecycle=Depends(get_task_lifecycle)):
    return await lifecycle.list_tasks(actor, query=body.query, limit=body.limit, cursor=body.cursor)


@router.get("/{task_id}")
async def get_task(task_id: str, actor=Depends(require_execution_actor), lifecycle=Depends(get_task_lifecycle)):
    record = await lifecycle.get(task_id, actor)
    return lifecycle.view(record)


class TaskVersion(BaseModel):
    revision: int = Field(ge=0)


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, body: TaskVersion, actor=Depends(require_execution_actor), lifecycle=Depends(get_task_lifecycle)):
    return await lifecycle.cancel(task_id, body.revision, actor)


@router.post("/{task_id}/continue")
async def continue_task(task_id: str, body: TaskVersion, actor=Depends(require_execution_actor),
                        lifecycle=Depends(get_task_lifecycle), engine=Depends(get_execution_engine)):
    return await lifecycle.continue_task(task_id, body.revision, actor, engine.planning_engine, engine)


class TaskVerificationVersion(TaskVersion):
    model_config = ConfigDict(extra="forbid")


@router.post("/{task_id}/verify")
async def verify_task(task_id: str, body: TaskVerificationVersion, actor=Depends(require_execution_actor),
                      lifecycle=Depends(get_task_lifecycle), engine=Depends(get_execution_engine)):
    return await lifecycle.reverify(task_id, body.revision, actor, engine.planning_engine, engine)
