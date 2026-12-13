from fastapi import APIRouter, Depends, HTTPException, Request
from motor.motor_asyncio import AsyncIOMotorDatabase
from typing import Optional

from src.models.execution import (
    TaskExecutionRequest,
    ExecutionResponse,
    ExecutionDetailResponse,
    RollbackRequest,
    RollbackResponse
)
from src.services.execution_engine import ExecutionEngine
from src.core.execution_auth import require_execution_actor, require_matching_token
from src.routers.tasks import get_task_lifecycle, get_execution_engine as get_engine

router = APIRouter()


def get_db(request: Request) -> AsyncIOMotorDatabase:
    """获取数据库实例"""
    return request.app.mongodb


@router.post("/", response_model=ExecutionResponse)
async def execute_plan(
    request: TaskExecutionRequest,
    actor=Depends(require_execution_actor),
    engine: ExecutionEngine = Depends(get_engine),
    lifecycle=Depends(get_task_lifecycle),
):
    require_matching_token(request.auth_token, actor)
    return await lifecycle.execute(request.task_id, request.task_revision, actor, engine, request.global_timeout)


@router.post("/{execution_id}/resume", response_model=ExecutionResponse)
async def resume_execution(execution_id: str, actor=Depends(require_execution_actor),
                           engine: ExecutionEngine = Depends(get_engine)):
    return await engine.resume_execution(execution_id, actor['tenant_id'], actor['member_id'], actor['token'])


@router.post("/{execution_id}/reconcile", response_model=ExecutionResponse)
async def reconcile_execution(execution_id: str, actor=Depends(require_execution_actor),
                              engine: ExecutionEngine = Depends(get_engine)):
    return await engine.reconcile_execution(execution_id, actor['tenant_id'], actor['member_id'], actor['token'])


@router.get("/{execution_id}", response_model=ExecutionDetailResponse)
async def get_execution(
    execution_id: str,
    actor=Depends(require_execution_actor),
    engine: ExecutionEngine = Depends(get_engine)
):
    """
    获取执行详情

    Args:
        execution_id: 执行记录 ID
        tenant_id: 租户 ID（用于权限验证）
        engine: 执行引擎

    Returns:
        执行详情，包含所有步骤的状态

    Raises:
        HTTPException: 执行记录不存在或无权限访问
    """
    execution = await engine.get_execution(execution_id, tenant_id=actor['tenant_id'], user_id=actor['member_id'])

    if not execution:
        raise HTTPException(status_code=404, detail="Execution not found")

    return execution


@router.post("/{execution_id}/rollback", response_model=RollbackResponse)
async def rollback_execution(
    execution_id: str,
    request: RollbackRequest,
    actor=Depends(require_execution_actor),
    engine: ExecutionEngine = Depends(get_engine)
):
    """
    回滚执行

    从指定步骤开始，倒序回滚所有已成功的步骤

    Args:
        execution_id: 执行记录 ID
        request: 回滚请求，包含回滚起始步骤
        tenant_id: 租户 ID（用于权限验证）
        engine: 执行引擎

    Returns:
        回滚响应，包含回滚的步骤数量

    Raises:
        HTTPException: 执行记录不存在或回滚失败
    """
    execution = await engine.get_execution(execution_id, tenant_id=actor['tenant_id'], user_id=actor['member_id'])
    if not execution:
        raise HTTPException(status_code=404, detail="Execution not found")
    try:
        return await engine.rollback_execution(
            execution_id, request, actor['member_id'], actor['token'], actor['tenant_id'])

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Rollback failed")


@router.get("/")
async def list_executions(
    actor=Depends(require_execution_actor),
    db: AsyncIOMotorDatabase = Depends(get_db),
    skip: int = 0,
    limit: int = 50,
    status: Optional[str] = None
):
    """
    列出执行记录

    Args:
        tenant_id: 租户 ID
        db: 数据库实例
        skip: 跳过的记录数
        limit: 返回的记录数
        status: 可选的状态过滤

    Returns:
        执行记录列表
    """
    query = {"tenant_id": actor["tenant_id"], "created_by": actor["member_id"]}
    if status:
        query["status"] = status

    cursor = db["executions"].find(query).skip(skip).limit(limit).sort("started_at", -1)
    results = []
    async for doc in cursor:
        # 返回简要信息，不包含步骤详情
        results.append({
            "execution_id": str(doc["_id"]),
            "status": doc.get("status"),
            "total_steps": doc.get("total_steps"),
            "completed_steps": doc.get("completed_steps", 0),
            "failed_steps": doc.get("failed_steps", 0),
            "started_at": doc.get("started_at"),
            "completed_at": doc.get("completed_at")
        })

    return results
