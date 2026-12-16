import logging
from typing import List, Optional, Dict, Any
from motor.motor_asyncio import AsyncIOMotorDatabase
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from datetime import datetime, timedelta
from hashlib import sha256

from src.services.execution_replanning import repair_snapshot, validate_resource_suffix

from src.models.execution import (
    ExecutionRecord,
    ExecutionStatus,
    StepExecution,
    StepStatus
)

logger = logging.getLogger(__name__)


class ExecutionCancelled(RuntimeError):
    """A durable cancellation prevents admission of another operation."""


class ExecutionRunLost(RuntimeError):
    """The worker no longer owns this persisted execution."""


class ExecutionRepository:
    """执行数据仓储"""

    def __init__(self, db: AsyncIOMotorDatabase):
        """
        初始化仓储

        Args:
            db: MongoDB 异步数据库实例
        """
        self.db = db

    async def create_execution(
        self,
        tenant_id: int,
        plan_id: str,
        plan: list,
        global_timeout: int,
        created_by: str,
        original_goal: Optional[str] = None,
        execution_id: Optional[str] = None,
        task_id: Optional[str] = None,
        task_revision: Optional[int] = None,
        source_execution_id: Optional[str] = None,
    ) -> ExecutionRecord:
        """
        创建执行记录

        Args:
            tenant_id: 租户 ID
            plan_id: 计划 ID
            plan: 计划步骤列表
            global_timeout: 全局超时时间
            created_by: 创建者用户 ID

        Returns:
            创建的执行记录
        """
        preserved_steps = 0
        if source_execution_id:
            source = await self.get_execution(source_execution_id, tenant_id=tenant_id, user_id=created_by)
            if not source or not source.repair_sealed or source.task_id != task_id:
                raise ValueError('Repair source is not sealed for this task')
            snapshot = repair_snapshot(source, await self.get_steps(source.id), getattr(self, 'mcp_registry', None),
                allow_goal_completion=source.status == ExecutionStatus.COMPLETED)
            preserved_steps = len(snapshot['prefix'])
            validate_resource_suffix(snapshot, plan[preserved_steps:])
            if plan[:preserved_steps] != snapshot['prefix']:
                raise ValueError('Completed plan prefix changed')
        execution = ExecutionRecord(
            source_execution_id=source_execution_id, preserved_steps=preserved_steps,
            tenant_id=tenant_id,
            task_id=task_id, task_revision=task_revision, status=ExecutionStatus.QUEUED,
            plan_id=plan_id,
            total_steps=len(plan),
            global_timeout=global_timeout,
            created_by=created_by,
            original_goal=original_goal,
            original_plan=plan,
        )

        identifier = ObjectId(execution_id) if execution_id else ObjectId()
        document = execution.model_dump(by_alias=True, exclude={"id"})
        document['_id'] = identifier
        try:
            await self.db['executions'].insert_one(document)
        except DuplicateKeyError:
            existing = await self.get_execution(str(identifier), tenant_id=tenant_id)
            if not existing or existing.created_by != created_by or existing.task_id != task_id or existing.task_revision != task_revision or existing.original_plan != plan or existing.source_execution_id != source_execution_id:
                raise ValueError('Execution identity conflict')
            return existing
        execution.id = str(identifier)
        return execution

    async def claim_execution(self, execution, run_id, inspection=False):
        if execution.status not in {ExecutionStatus.QUEUED, ExecutionStatus.RUNNING, ExecutionStatus.FAILED,
                ExecutionStatus.PARTIAL_FAILED, ExecutionStatus.TIMEOUT, ExecutionStatus.NEEDS_REVIEW} and not (inspection and execution.status == ExecutionStatus.COMPLETED):
            return False
        now = datetime.utcnow()
        query = {'_id': ObjectId(execution.id), 'tenant_id': execution.tenant_id,
            'created_by': execution.created_by, 'status': execution.status, 'repair_sealed': {'$ne': True},
            'run_id': execution.run_id, 'run_generation': execution.run_generation, 'attempts': execution.attempts}
        if execution.status == ExecutionStatus.RUNNING:
            query['lease_until'] = {'$lte': now}
        if not inspection and execution.attempts >= 3:
            return False
        change = {'$set': {'status': ExecutionStatus.RUNNING, 'run_id': run_id,
            'lease_until': now + timedelta(seconds=execution.global_timeout + 30), 'completed_at': None}}
        change['$inc'] = {'run_generation': 1}
        if not inspection:
            change['$inc']['attempts'] = 1
        result = await self.db['executions'].update_one(query, change)
        return result.modified_count == 1

    async def request_cancel(self, execution_id, tenant_id, user_id):
        await self.db['executions'].update_one({'_id': ObjectId(execution_id),
            'tenant_id': tenant_id, 'created_by': user_id}, {'$set': {'cancel_requested': True}})

    async def cancellation_requested(self, execution):
        if execution.cancel_requested:
            return True
        if execution.task_id:
            task = await self.db['assistant_tasks'].find_one({'_id': execution.task_id,
                'tenant_id': execution.tenant_id, 'member_id': execution.created_by,
                'execution_id': execution.id, 'cancel_requested': True}, {'_id': 1})
            if task:
                await self.request_cancel(execution.id, execution.tenant_id, execution.created_by)
                return True
        return False

    async def admit_step(self, execution_id, run_id, step_id):
        execution = await self.get_execution(execution_id)
        if not execution:
            raise ExecutionRunLost('Execution not found')
        await self.assert_run_owner(execution_id, run_id)
        if await self.cancellation_requested(execution):
            raise ExecutionCancelled('Task cancellation requested')
        result = await self.db['executions'].update_one({'_id': ObjectId(execution_id),
            'status': ExecutionStatus.RUNNING, 'run_id': run_id,
            'lease_until': {'$gt': datetime.utcnow()}, 'cancel_requested': {'$ne': True}},
            {'$set': {'admitted_step_id': step_id, 'admitted_at': datetime.utcnow()}})
        if result.matched_count != 1:
            await self.assert_run_owner(execution_id, run_id)
            raise ExecutionCancelled('Task cancellation requested')

    async def seal_for_repair(self, execution):
        result = await self.db['executions'].update_one({'_id': ObjectId(execution.id),
            'tenant_id': execution.tenant_id, 'created_by': execution.created_by,
            'status': execution.status, 'run_id': execution.run_id,
            'run_generation': execution.run_generation}, {'$set': {'repair_sealed': True}})
        if result.matched_count != 1:
            raise ExecutionRunLost('Source execution changed before repair')

    async def assert_run_owner(self, execution_id, run_id):
        if not await self.db['executions'].find_one({'_id': ObjectId(execution_id), 'run_id': run_id,
                'status': ExecutionStatus.RUNNING, 'lease_until': {'$gt': datetime.utcnow()}}):
            raise ExecutionRunLost('Execution lease is no longer owned by this worker')

    async def adopt_step(self, step, run_id, status):
        changes = {'run_id': run_id, 'status': status}
        if status == StepStatus.PENDING:
            changes.update(error_message=None, completed_at=None, retryable=False, dispatched=False, failure={})
        result = await self.db['step_executions'].update_one({'_id': ObjectId(step.id),
            'run_id': step.run_id, 'status': step.status}, {'$set': changes})
        if result.matched_count != 1:
            return None
        for key, value in changes.items():
            setattr(step, key, value)
        return step

    async def get_execution(self, execution_id: str, tenant_id: Optional[int] = None, user_id: Optional[str] = None) -> Optional[ExecutionRecord]:
        """
        获取执行记录

        Args:
            execution_id: 执行记录 ID

        Returns:
            执行记录，不存在则返回 None
        """
        if not ObjectId.is_valid(execution_id):
            return None
        query = {"_id": ObjectId(execution_id)}
        if tenant_id is not None:
            query['tenant_id'] = tenant_id
        if user_id is not None:
            query['created_by'] = user_id
        doc = await self.db["executions"].find_one(query)
        if doc:
            return ExecutionRecord(**doc)
        return None

    async def update_execution(
        self,
        execution_id: str,
        run_id: Optional[str] = None,
        **updates
    ) -> bool:
        """
        更新执行记录

        Args:
            execution_id: 执行记录 ID
            **updates: 要更新的字段

        Returns:
            是否更新成功
        """
        query = {"_id": ObjectId(execution_id)}
        if run_id is not None:
            query['run_id'] = run_id
        result = await self.db["executions"].update_one(query, {"$set": updates})
        if run_id is not None and result.matched_count != 1:
            raise ExecutionRunLost('Execution ownership changed')
        logger.info(f"Updated execution {execution_id}: {list(updates.keys())}")
        return result.modified_count > 0

    async def create_step(
        self,
        execution_id: str,
        step_number: int,
        command: str,
        description: str,
        timeout: int,
        run_id: Optional[str] = None
    ) -> StepExecution:
        """
        创建步骤执行记录

        Args:
            execution_id: 执行记录 ID
            step_number: 步骤编号
            command: 命令字符串
            description: 步骤描述
            timeout: 超时时间

        Returns:
            创建的步骤执行记录
        """
        step = StepExecution(
            execution_id=execution_id, run_id=run_id, dispatched=False,
            step_number=step_number,
            command=command,
            description=description,
            timeout=timeout,
            status=StepStatus.PENDING
        )

        execution = await self.get_execution(execution_id)
        if execution and execution.source_execution_id and step_number <= execution.preserved_steps:
            source_steps = await self.get_steps(execution.source_execution_id)
            source = next((item for item in source_steps if item.step_number == step_number), None)
            if not source or source.status != StepStatus.SUCCESS or source.command != command or source.rollback_status:
                raise ValueError('Completed source step cannot be reused')
            step = source.model_copy(deep=True, update={'id': None, 'execution_id': execution_id,
                'run_id': run_id, 'source_step_id': source.id})

        identifier = ObjectId(sha256(f'{execution_id}:{step_number}'.encode()).hexdigest()[:24])
        document = step.model_dump(by_alias=True, exclude={"id"})
        document['_id'] = identifier
        try:
            await self.db['step_executions'].insert_one(document)
        except DuplicateKeyError:
            existing = await self.db['step_executions'].find_one({'_id': identifier})
            if existing['execution_id'] != execution_id or existing['command'] != command:
                raise ValueError('Step identity conflict')
            return StepExecution(**existing)
        step.id = str(identifier)
        return step

    async def update_step(
        self,
        step_id: str,
        run_id: Optional[str] = None,
        **updates
    ) -> bool:
        """
        更新步骤执行记录

        Args:
            step_id: 步骤 ID
            **updates: 要更新的字段

        Returns:
            是否更新成功
        """
        query = {"_id": ObjectId(step_id)}
        if run_id is not None:
            query['run_id'] = run_id
        result = await self.db["step_executions"].update_one(query, {"$set": updates})
        if run_id is not None and result.matched_count != 1:
            raise ExecutionRunLost('Step ownership changed')
        return result.modified_count > 0

    async def get_steps(
        self,
        execution_id: str,
        status: Optional[StepStatus] = None
    ) -> List[StepExecution]:
        """
        获取执行记录的所有步骤

        Args:
            execution_id: 执行记录 ID
            status: 可选的状态过滤

        Returns:
            步骤执行记录列表
        """
        query = {"execution_id": execution_id}
        if status:
            query["status"] = status

        cursor = self.db["step_executions"].find(query)
        steps = []
        async for doc in cursor:
            steps.append(StepExecution(**doc))
        return steps

    async def write_audit_log(
        self,
        tenant_id: int,
        category: str,
        action: str,
        resource: str,
        subject: str,
        payload: Dict[str, Any]
    ):
        """
        写入审计日志（遵循 Membership 审计事件格式）

        Args:
            tenant_id: 租户 ID
            category: 类别（如 task_execution）
            action: 操作（如 plan_started）
            resource: 资源标识
            subject: 主体（用户 ID）
            payload: 载荷数据
        """
        try:
            await self.db["events"].insert_one({
                "tenant_id": tenant_id,
                "category": category,
                "action": action,
                "resource": resource,
                "subject": subject,
                "payload_masked": self._mask_sensitive_data(payload),
                "occurred_at": datetime.utcnow()
            })
            logger.info(f"Audit log written: {action} on {resource}")
        except Exception as e:
            logger.error("Audit event write failed error_type=%s", type(e).__name__)

    def _mask_sensitive_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        脱敏敏感数据

        Args:
            data: 原始数据

        Returns:
            脱敏后的数据
        """
        # 简单脱敏：移除或掩盖特定字段
        masked = data.copy()

        sensitive_keys = ["password", "token", "secret", "key", "api_key"]
        for key in list(masked.keys()):
            if any(sensitive in key.lower() for sensitive in sensitive_keys):
                if isinstance(masked[key], str):
                    masked[key] = "***"
                elif isinstance(masked[key], dict):
                    # 递归脱敏字典
                    masked[key] = self._mask_sensitive_data(masked[key])
                elif isinstance(masked[key], list):
                    masked[key] = "[MASKED]"

        return masked
