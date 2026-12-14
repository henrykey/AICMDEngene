from copy import copy
import logging
import asyncio
import re
import httpx
from uuid import uuid4
from fastapi import HTTPException
from typing import List, Dict, Any, Optional
from datetime import datetime
from motor.motor_asyncio import AsyncIOMotorDatabase

from src.models.execution import (
    ExecutionRecord,
    ExecutionStatus,
    StepExecution,
    StepStatus,
    ExecutionRequest,
    ExecutionResponse,
    ExecutionDetailResponse,
    UserExecutionSummary,
    RepairHint,
    RollbackRequest,
    RollbackResponse
)
from src.services.execution_replanning import repair_snapshot, read_only_command
from src.services.execution_repository import ExecutionRepository, ExecutionRunLost, ExecutionCancelled
from src.services.task_lifecycle import TaskLifecycle, MEMBERSHIP_CHAT_TIMEOUT_SECONDS
from src.services.membership_contracts import MembershipToolFailure, membership_failure
from src.services.membership_outcomes import CREATE_EFFECT_KINDS, ORGANIZATION_MUTATION_KINDS, ROLE_MUTATION_KINDS, RESOURCE_EFFECT_KINDS, MembershipOutcomeVerifier, describe_effect, describe_mcp_effect, evaluate_goal_requirements, link_readback_evidence, positive_id
from src.services.http_client import HTTPClient
from src.services.membership_client import MembershipClient
from src.core.config import settings
from src.mcp.registry import MCPRegistry

logger = logging.getLogger(__name__)


def _detect_language(text: str) -> str:
    """Detect if text is primarily Chinese or English.

    Returns 'zh' if Chinese characters dominate, 'en' otherwise.
    """
    if not text:
        return 'en'
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    return 'zh' if chinese_chars > len(text) * 0.3 else 'en'


class BilingualMessages:
    """Bilingual message templates for execution-related user-facing responses."""

    MESSAGES = {
        'zh': {
            'detail_success': '已完成 {succeeded}/{total} 个步骤',
            'detail_failed': '{failed} 个步骤失败',
            'detail_skipped': '{skipped} 个步骤已跳过',
            'detail_running': '系统仍在执行中',
            'completed_headline': '任务已完成',
            'completed_summary': '系统已经完成这次请求，正式结果会以自然语言为主，内部步骤已放到调试详情中。',
            'completed_debug': '如需查看具体命令、参数和原始响应，可展开调试详情。',
            'running_headline': '任务执行中',
            'running_summary': '系统正在按规划执行这次请求，界面会持续更新当前进度。',
            'running_next': '等待执行完成后查看最终结果。',
            'running_debug': '调试详情中可查看当前步骤状态和原始返回。',
            'failed_headline': '任务未完整完成',
            'failed_summary': '执行过程中出现异常，系统暂时没有完成这次请求。',
            'failed_next': '可重试本次请求；如需排查原因，请展开调试详情。',
            'failed_debug': '调试详情中保留了失败步骤、错误信息和原始响应。',
            'updated_headline': '任务状态已更新',
            'updated_summary': '系统已更新这次请求的执行状态。',
            'updated_debug': '调试详情中可查看完整步骤轨迹。',
            'repair_missing_dep_summary': '当前计划缺少中间依赖解析步骤，导致后续命令没有拿到必需参数。',
            'repair_missing_dep_action': '请继续教系统如何从上一步结果中提取正确参数，然后重新规划执行。',
            'repair_missing_dep_prompt': '请告诉我：应该怎样从前一步结果中取得后续命令需要的参数。例如是先从成员列表中按 username/fullName 匹配，再提取 member_id。',
            'repair_jsonpath_summary': '当前计划引用了前一步结果，但结果提取路径或中间步骤设计不正确。',
            'repair_jsonpath_action': '请补充更合适的中间步骤或更明确的结果提取方式。',
            'repair_jsonpath_prompt': '请告诉我应如何从已有结果中更准确地定位目标对象或提取字段。',
            'repair_business_action': '这是已确认的业务结果，不需要继续技术修复。',
            'repair_unknown_summary': '执行失败，暂时无法自动修复。',
            'repair_unknown_action': '请查看调试详情后决定是否人工提供新的求解思路。',
        },
        'en': {
            'detail_success': 'Completed {succeeded}/{total} steps',
            'detail_failed': '{failed} steps failed',
            'detail_skipped': '{skipped} steps skipped',
            'detail_running': 'System is still executing',
            'completed_headline': 'Task completed',
            'completed_summary': 'The system has completed this request. Results are returned in natural language; internal steps are in debug details.',
            'completed_debug': 'Expand debug details to view specific commands, parameters, and raw responses.',
            'running_headline': 'Task executing',
            'running_summary': 'The system is executing the plan. Progress will update continuously.',
            'running_next': 'Wait for execution to complete and view final results.',
            'running_debug': 'Debug details show current step status and raw responses.',
            'failed_headline': 'Task not fully completed',
            'failed_summary': 'An exception occurred during execution. The system has not completed this request yet.',
            'failed_next': 'You can retry this request; expand debug details to investigate.',
            'failed_debug': 'Debug details contain failed steps, error messages, and raw responses.',
            'updated_headline': 'Task status updated',
            'updated_summary': 'The system has updated the execution status for this request.',
            'updated_debug': 'Debug details show complete step trajectory.',
            'repair_missing_dep_summary': 'The plan is missing intermediate dependency resolution steps, so subsequent commands did not receive required parameters.',
            'repair_missing_dep_action': 'Please teach the system how to extract correct parameters from previous step results, then replan and execute.',
            'repair_missing_dep_prompt': 'Tell me: How should I obtain parameters needed by subsequent commands from previous step results? For example, match by username/fullName from member list first, then extract member_id.',
            'repair_jsonpath_summary': 'The plan references previous step results, but the extraction path or intermediate step design is incorrect.',
            'repair_jsonpath_action': 'Please add more appropriate intermediate steps or a clearer extraction method.',
            'repair_jsonpath_prompt': 'Tell me how to more accurately locate target objects or extract fields from existing results.',
            'repair_business_action': 'This is a confirmed business outcome; no further technical repair is needed.',
            'repair_unknown_summary': 'Execution failed; cannot auto-repair for now.',
            'repair_unknown_action': 'View debug details and decide whether to provide new manual guidance.',
        },
    }

    @classmethod
    def get(cls, language: str, key: str, **kwargs) -> str:
        """Get a message in the specified language with optional formatting."""
        msg = cls.MESSAGES.get(language, cls.MESSAGES['en']).get(key, '')
        if kwargs and msg:
            try:
                return msg.format(**kwargs)
            except (KeyError, ValueError):
                return msg
        return msg


class ExecutionEngine:
    """执行引擎 - 负责执行计划并管理步骤"""

    def __init__(self, db: AsyncIOMotorDatabase, mcp_registry: Optional[MCPRegistry] = None, planning_engine=None):
        """
        初始化执行引擎

        Args:
            db: MongoDB 异步数据库实例
            mcp_registry: MCP registry for executing MCP commands (optional)
        """
        self.db = db
        self.planning_engine = planning_engine
        self.repository = ExecutionRepository(db)
        self.repository.mcp_registry = mcp_registry
        self.mcp_registry = mcp_registry

    def _extract_member_candidates(self, response_data: Any) -> List[Dict[str, Any]]:
        if isinstance(response_data, dict):
            for key in ("data", "members", "items", "results"):
                value = response_data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
            return [response_data] if any(key in response_data for key in ("id", "fullName", "username")) else []
        if isinstance(response_data, list):
            return [item for item in response_data if isinstance(item, dict)]
        return []

    async def _execute_internal_lookup_member_by_name(
        self,
        step: StepExecution,
        resolved_params: Dict[str, Any],
        step_results: List[StepExecution],
    ) -> tuple[Dict[str, Any], str]:
        member_name = str(resolved_params.get("member_name", "")).strip()
        source_step_number = int(resolved_params.get("source_step", 0) or 0)
        if not member_name:
            raise ValueError("Internal lookup failed: member_name is required")
        if source_step_number <= 0 or source_step_number > len(step_results):
            raise ValueError("Internal lookup failed: source_step is invalid")

        source_step = step_results[source_step_number - 1]
        candidates = self._extract_member_candidates(source_step.response_data)
        exact_matches = [
            item for item in candidates
            if str(item.get("fullName", "")).strip() == member_name
        ]
        if not exact_matches:
            exact_matches = [
                item for item in candidates
                if str(item.get("username", "")).strip() == member_name
                or str(item.get("name", "")).strip() == member_name
            ]

        if len(exact_matches) == 1:
            member = exact_matches[0]
            member_id = member.get("id")
            if member_id is None:
                raise ValueError(f"已找到成员“{member_name}”，但结果中没有可用的 id。")
            content = f"已定位成员“{member_name}”的ID：{member_id}"
            return member, content

        if len(exact_matches) == 0:
            raise ValueError(f"未找到成员“{member_name}”。请确认名称是否正确，或先创建该成员。")

        raise ValueError(f"找到多个名为“{member_name}”的成员，无法唯一确定目标。")

    def _friendly_execution_error(self, error_message: Optional[str], language: str = 'zh') -> Optional[str]:
        if not error_message:
            return None
        lowered = error_message.lower()
        if "could not resolve" in lowered or "failed to extract values" in lowered:
            return BilingualMessages.get(language, 'repair_unknown_summary')
        if "missing 1 required positional argument" in lowered or "invalid parameters for tool" in lowered:
            return BilingualMessages.get(language, 'repair_missing_dep_summary')
        if "timed out" in lowered:
            return BilingualMessages.get(language, 'failed_summary')
        return BilingualMessages.get(language, 'failed_summary')

    def _build_repair_hint(
        self,
        execution: ExecutionRecord,
        steps: List[StepExecution],
    ) -> Optional[RepairHint]:
        if execution.task_id:
            if execution.repair_sealed:
                return None
            try:
                repair_snapshot(execution, steps, self.mcp_registry)
            except HTTPException as error:
                if execution.status in {ExecutionStatus.FAILED, ExecutionStatus.PARTIAL_FAILED, ExecutionStatus.NEEDS_REVIEW}:
                    return RepairHint(recoverable=False, category='review_required', summary=error.detail)
                return None
            return RepairHint(recoverable=True, category='business_clarification',
                summary='已完成的步骤会保留；剩余工作需要调整方案或补充资料。',
                suggestedAction='可在对话中补充成员、部门、角色等业务资料，再确认剩余方案。',
                coachPrompt='请说明未完成部分应使用哪个成员、部门或角色；系统会处理内部命令。')
        failed_steps = [step for step in steps if step.status == StepStatus.FAILED]
        if not failed_steps:
            return None

        failed_step = failed_steps[-1]
        error_text = failed_step.error_message or execution.error_message or ""
        lowered = error_text.lower()

        # Detect language from error text or goal
        language = _detect_language(execution.original_goal or error_text)

        if "missing 1 required positional argument" in lowered or "invalid parameters for tool" in lowered:
            return RepairHint(
                recoverable=True,
                category="missing_intermediate_dependency",
                summary=BilingualMessages.get(language, 'repair_missing_dep_summary'),
                suggestedAction=BilingualMessages.get(language, 'repair_missing_dep_action'),
                coachPrompt=BilingualMessages.get(language, 'repair_missing_dep_prompt'),
            )

        if "could not resolve" in lowered or "failed to extract values" in lowered:
            return RepairHint(
                recoverable=True,
                category="jsonpath_or_result_extraction_failure",
                summary=BilingualMessages.get(language, 'repair_jsonpath_summary'),
                suggestedAction=BilingualMessages.get(language, 'repair_jsonpath_action'),
                coachPrompt=BilingualMessages.get(language, 'repair_jsonpath_prompt'),
            )

        if "未找到成员" in error_text or "找到多个名为" in error_text:
            return RepairHint(
                recoverable=False,
                category="business_outcome_confirmed",
                summary=error_text,
                suggestedAction=BilingualMessages.get(language, 'repair_business_action'),
                coachPrompt=None,
            )

        return RepairHint(
            recoverable=False,
            category="unknown_execution_failure",
            summary=self._friendly_execution_error(error_text, language) or BilingualMessages.get(language, 'repair_unknown_summary'),
            suggestedAction=BilingualMessages.get(language, 'repair_unknown_action'),
            coachPrompt=None,
        )

    def _build_execution_user_summary(
        self,
        execution: ExecutionRecord,
        steps: List[StepExecution],
    ) -> UserExecutionSummary:
        total = len(steps)
        succeeded = sum(1 for step in steps if step.status == StepStatus.SUCCESS)
        failed = sum(1 for step in steps if step.status == StepStatus.FAILED)
        skipped = sum(1 for step in steps if step.status == StepStatus.SKIPPED)
        running = sum(1 for step in steps if step.status == StepStatus.RUNNING)

        # Detect language from original goal
        goal_text = execution.original_goal or ""
        language = _detect_language(goal_text)
        logger.info(f"[Bilingual] detected language: {language} (goal_text len={len(goal_text)})")

        detail_lines = []
        if total:
            detail_lines.append(BilingualMessages.get(language, 'detail_success', succeeded=succeeded, total=total))
        if failed:
            detail_lines.append(BilingualMessages.get(language, 'detail_failed', failed=failed))
        if skipped:
            detail_lines.append(BilingualMessages.get(language, 'detail_skipped', skipped=skipped))
        if running:
            detail_lines.append(BilingualMessages.get(language, 'detail_running'))

        if execution.status == ExecutionStatus.CANCELLED:
            return UserExecutionSummary(headline='后续操作已取消', summary='已完成的操作保留，未执行的步骤已停止。',
                statusLabel='cancelled', detailLines=detail_lines,
                nextAction='如需撤销已完成的业务操作，请另行明确处理范围。')
        if execution.status == ExecutionStatus.NEEDS_REVIEW:
            return UserExecutionSummary(
                headline="执行结果需要核对" if language == 'zh' else "Execution needs reconciliation",
                summary="部分操作的结果尚不明确，系统已停止后续执行。" if language == 'zh' else "Some operation outcomes are unknown; execution has stopped.",
                statusLabel="needs_review", nextAction="核对实际结果后继续；请勿重复提交。" if language == 'zh' else "Reconcile actual results before retrying.",
                detailLines=detail_lines)
        if (execution.status == ExecutionStatus.COMPLETED and execution.task_id and execution.verification.get('status') == 'verified'
                and execution.verification.get('goal', {}).get('status') == 'verified'):
            requirements = execution.verification['goal'].get('requirements', [])
            if requirements and all(item.get('status') == 'query_completed' for item in requirements):
                return UserExecutionSummary(headline='查询已完成', summary='查询已执行，请查看实际返回结果及其适用限制。',
                    statusLabel='completed', nextAction=None, detailLines=detail_lines)
            return UserExecutionSummary(
                headline="结果已核验" if language == 'zh' else "Results verified",
                summary="已核对已确认计划的实际结果。" if language == 'zh' else "The confirmed plan's results have been checked.",
                statusLabel="completed", nextAction=None, detailLines=detail_lines)
        if execution.status == ExecutionStatus.COMPLETED and execution.task_id:
            return UserExecutionSummary(
                headline="步骤已执行，目标待核验" if language == 'zh' else "Steps finished; goal verification pending",
                summary="计划步骤已返回成功，尚需核验实际业务目标。" if language == 'zh' else "Plan steps succeeded; the business goal still needs verification.",
                statusLabel="awaiting_verification", nextAction=None, detailLines=detail_lines)
        if execution.status == ExecutionStatus.COMPLETED:
            return UserExecutionSummary(
                headline=BilingualMessages.get(language, 'completed_headline'),
                summary=BilingualMessages.get(language, 'completed_summary'),
                statusLabel="completed",
                nextAction=None,
                detailLines=detail_lines,
                debugHint=BilingualMessages.get(language, 'completed_debug'),
            )

        if execution.status == ExecutionStatus.RUNNING:
            return UserExecutionSummary(
                headline=BilingualMessages.get(language, 'running_headline'),
                summary=BilingualMessages.get(language, 'running_summary'),
                statusLabel="running",
                nextAction=BilingualMessages.get(language, 'running_next'),
                detailLines=detail_lines,
                debugHint=BilingualMessages.get(language, 'running_debug'),
            )

        if execution.status in {ExecutionStatus.FAILED, ExecutionStatus.PARTIAL_FAILED, ExecutionStatus.TIMEOUT}:
            return UserExecutionSummary(
                headline=BilingualMessages.get(language, 'failed_headline'),
                summary=self._friendly_execution_error(execution.error_message, language) or BilingualMessages.get(language, 'failed_summary'),
                statusLabel="failed",
                nextAction=(
                    ("已达到自动重试上限。请核对已完成内容后补充信息或检查权限。" if language == 'zh' else
                     "Automatic retry limit reached. Review completed work, provide missing information, or check permissions.")
                    if execution.attempts >= 3 else
                    ("系统保留了已完成操作，请补充所需信息或检查当前成员权限。" if language == 'zh' else
                     "Completed work is preserved. Provide missing information or check the current member's permissions.")),
                detailLines=detail_lines,
                debugHint=BilingualMessages.get(language, 'failed_debug'),
            )

        return UserExecutionSummary(
            headline=BilingualMessages.get(language, 'updated_headline'),
            summary=BilingualMessages.get(language, 'updated_summary'),
            statusLabel=str(execution.status),
            nextAction=None,
            detailLines=detail_lines,
            debugHint=BilingualMessages.get(language, 'updated_debug'),
        )

    async def execute_plan(
        self,
        request: ExecutionRequest,
        tenant_id: int,
        user_id: str,
        *, execution_id: Optional[str] = None, task_id: Optional[str] = None,
        task_revision: Optional[int] = None, source_execution_id: Optional[str] = None
    ) -> ExecutionResponse:
        """
        执行计划

        Args:
            request: 执行请求
            tenant_id: 租户 ID
            user_id: 用户 ID

        Returns:
            执行响应
        """
        # 生成 plan_id（用于追踪）
        plan_id = f"plan_{datetime.utcnow().timestamp()}"

        # 创建执行记录
        execution = await self.repository.create_execution(
            tenant_id=tenant_id,
            plan_id=plan_id,
            plan=request.plan,
            global_timeout=request.global_timeout,
            created_by=user_id,
            original_goal=getattr(request, "goal", None),
            execution_id=execution_id, task_id=task_id, task_revision=task_revision,
            source_execution_id=source_execution_id,
        )
        return await self._start_execution(execution, request.auth_token)

    async def _start_execution(self, execution, auth_token, inspection=False, recovery=False):
        if not recovery and execution.status != ExecutionStatus.QUEUED:
            return ExecutionResponse(execution_id=execution.id, status=execution.status,
                total_steps=execution.total_steps, started_at=execution.started_at)
        run_id = uuid4().hex
        if not await self.repository.claim_execution(execution, run_id, inspection=inspection):
            current = await self.repository.get_execution(execution.id, tenant_id=execution.tenant_id,
                user_id=execution.created_by)
            return ExecutionResponse(execution_id=current.id, status=current.status,
                total_steps=current.total_steps, started_at=current.started_at)
        execution.run_generation += 1
        cancelling = await TaskLifecycle(self.db).start_run(execution, run_id)
        if cancelling:
            await self.repository.request_cancel(execution.id, execution.tenant_id, execution.created_by)
        logger.info("Started execution %s", execution.id)
        await self.repository.write_audit_log(tenant_id=execution.tenant_id, category="task_execution",
            action="run_started", resource=f"execution:{execution.id}", subject=execution.created_by,
            payload={"attempt": execution.attempts + (0 if inspection else 1), "inspection": inspection})
        asyncio.create_task(self._execute_plan_async(execution.id, execution.original_plan,
            execution.tenant_id, auth_token, execution.created_by, execution.global_timeout,
            run_id=run_id, inspection=inspection))
        return ExecutionResponse(execution_id=execution.id, status=ExecutionStatus.RUNNING,
            total_steps=execution.total_steps, started_at=execution.started_at)

    def _can_resume(self, execution, steps):
        if execution.repair_sealed:
            return False
        if execution.cancel_requested:
            return execution.status in {ExecutionStatus.QUEUED, ExecutionStatus.FAILED,
                ExecutionStatus.PARTIAL_FAILED, ExecutionStatus.TIMEOUT} or (execution.status == ExecutionStatus.RUNNING and
                execution.lease_until is not None and execution.lease_until <= datetime.utcnow())
        if execution.status == ExecutionStatus.RUNNING:
            return execution.lease_until is not None and execution.lease_until <= datetime.utcnow()
        if execution.status == ExecutionStatus.QUEUED:
            return execution.attempts < 3
        if execution.status not in {ExecutionStatus.FAILED, ExecutionStatus.PARTIAL_FAILED,
                                    ExecutionStatus.TIMEOUT, ExecutionStatus.NEEDS_REVIEW} or execution.attempts >= 3:
            return False
        for step in steps:
            if step.status in {StepStatus.SUCCESS, StepStatus.PENDING, StepStatus.SKIPPED}:
                continue
            if not self._is_read_only_command(step.command) and not (
                step.status == StepStatus.FAILED and step.dispatched is False and step.retryable
            ):
                return False
            if step.status == StepStatus.FAILED and not step.retryable:
                return False
        return any(step.status != StepStatus.SUCCESS for step in steps) or not steps

    async def resume_execution(self, execution_id, tenant_id, user_id, auth_token):
        execution = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
        if not execution:
            raise HTTPException(404, 'Execution not found')
        steps = await self.repository.get_steps(execution_id)
        if not self._can_resume(execution, steps):
            raise HTTPException(409, 'Execution cannot safely resume; inspect its current result')
        completed_steps = sorted(steps, key=lambda step: step.step_number)
        inspection = bool(completed_steps) and len(completed_steps) == len(execution.original_plan) and all(
            step.step_number == index and step.status == StepStatus.SUCCESS and step.command == definition.get('command')
            for index, (step, definition) in enumerate(zip(completed_steps, execution.original_plan), 1))
        return await self._start_execution(execution, auth_token,
            inspection=inspection or execution.cancel_requested or execution.attempts >= 3, recovery=True)

    def _can_reconcile(self, execution, steps):
        if execution.repair_sealed:
            return False
        if execution.status not in {ExecutionStatus.NEEDS_REVIEW, ExecutionStatus.TIMEOUT,
                                    ExecutionStatus.PARTIAL_FAILED, ExecutionStatus.FAILED}:
            return False
        for step in steps:
            effect = self._describe_effect(step.command, step.request_data)
            if step.status == StepStatus.UNKNOWN and effect and step.effect and all(
                step.effect.get(key) == value for key, value in effect.items()
            ) and (effect['kind'] not in CREATE_EFFECT_KINDS or step.effect.get('before') == 'absent'):
                return True
        return False

    async def verify_completed_execution(self, execution_id, tenant_id, user_id, auth_token):
        execution = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
        if not execution or execution.cancel_requested or execution.repair_sealed:
            raise HTTPException(409, '当前执行不能进行只读核验。')
        task = await self.db['assistant_tasks'].find_one({'_id': execution.task_id, 'tenant_id': tenant_id,
            'member_id': user_id, 'execution_id': execution_id, 'confirmed_revision': execution.task_revision,
            'goal_verification_active': True,
            'cancel_requested': {'$ne': True}})
        if not task or execution.status not in {ExecutionStatus.COMPLETED, ExecutionStatus.RUNNING}:
            raise HTTPException(409, '当前任务尚不能只读核验。')
        if execution.status == ExecutionStatus.RUNNING and (execution.lease_until is None or execution.lease_until > datetime.utcnow()):
            raise HTTPException(409, '当前核验仍在运行，请稍后读取进度。')
        steps = sorted(await self.repository.get_steps(execution_id), key=lambda step: step.step_number)
        if len(steps) != len(execution.original_plan) or not steps or any(
                step.step_number != index or step.status != StepStatus.SUCCESS or step.command != definition.get('command')
                for index, (step, definition) in enumerate(zip(steps, execution.original_plan), 1)):
            raise HTTPException(409, '原步骤不完整或仍有未完成操作，不能重放以代替核验。')
        return await self._start_execution(execution, auth_token, inspection=True, recovery=True)

    async def reconcile_execution(self, execution_id, tenant_id, user_id, auth_token):
        execution = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
        if not execution:
            raise HTTPException(404, 'Execution not found')
        steps = await self.repository.get_steps(execution_id)
        if not self._can_reconcile(execution, steps):
            raise HTTPException(409, 'No supported unknown outcome can be reconciled in this state')
        return await self._start_execution(execution, auth_token, inspection=execution.cancel_requested or execution.attempts >= 3, recovery=True)

    async def _prepare_step(self, definition, execution_id, number, run_id):
        for _ in range(3):
            await self.repository.assert_run_owner(execution_id, run_id)
            step = await self.repository.create_step(execution_id=execution_id, step_number=number,
                command=definition.get('command', ''), description=definition.get('description', ''),
                timeout=definition.get('timeout', 30), run_id=run_id)
            if step.status == StepStatus.SUCCESS:
                return step
            status = StepStatus.PENDING
            if step.status in {StepStatus.RUNNING, StepStatus.UNKNOWN, StepStatus.FAILED}:
                if step.status == StepStatus.FAILED and not step.retryable and step.dispatched is False:
                    status = StepStatus.FAILED
                elif not self._is_read_only_command(step.command):
                    status = StepStatus.PENDING if step.dispatched is False else StepStatus.UNKNOWN
                elif step.status == StepStatus.FAILED and not step.retryable:
                    status = StepStatus.FAILED
            adopted = await self.repository.adopt_step(step, run_id, status)
            if adopted:
                return adopted
        raise ExecutionRunLost('Step changed during recovery')

    async def _execute_plan_async(
        self,
        execution_id: str,
        plan: List[Dict[str, Any]],
        tenant_id: int,
        auth_token: str,
        user_id: str,
        global_timeout: int,
        run_id: Optional[str] = None,
        inspection: bool = False
    ):
        """
        异步执行计划

        Args:
            execution_id: 执行记录 ID
            plan: 计划步骤列表
            tenant_id: 租户 ID
            auth_token: JWT token
            user_id: 用户 ID
            global_timeout: 全局超时时间
        """
        step_results: List[StepExecution] = []
        final_status = ExecutionStatus.FAILED
        error_message = None
        cancelled = False
        try:
            for idx, step_def in enumerate(plan, 1):
                if run_id:
                    step = await self._prepare_step(step_def, execution_id, idx, run_id)
                else:
                    step = await self.repository.create_step(execution_id=execution_id, step_number=idx,
                        command=step_def.get("command", ""), description=step_def.get("description", ""),
                        timeout=step_def.get("timeout", 30))
                step_results.append(step)
            current = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
            if current and await self.repository.cancellation_requested(current):
                raise ExecutionCancelled('Task cancellation requested')
            if run_id:
                await asyncio.wait_for(self._reconcile_unknowns(step_results, tenant_id, auth_token, run_id, user_id), timeout=10)
            if inspection and any(step.status != StepStatus.SUCCESS for step in step_results):
                raise ValueError('Automatic recovery attempt budget exhausted')
            if any(step.status == StepStatus.FAILED for step in step_results):
                raise ValueError('A failed operation requires clarification or authorization')
            if any(step.status == StepStatus.UNKNOWN for step in step_results):
                raise ValueError('Unknown write outcome requires reconciliation')
            await asyncio.wait_for(self._execute_all_steps(
                execution_id=execution_id, plan=plan, step_results=step_results,
                tenant_id=tenant_id, auth_token=auth_token, user_id=user_id, run_id=run_id), timeout=global_timeout)
            if all(step.status == StepStatus.SUCCESS for step in step_results):
                final_status = ExecutionStatus.COMPLETED
        except ExecutionCancelled:
            error_message = '取消请求已保存，已停止后续操作；已完成结果保留。'
        except asyncio.CancelledError:
            cancelled = True
            error_message = "Execution interrupted; verify unfinished operations before retrying"
            raise
        except asyncio.TimeoutError:
            final_status = ExecutionStatus.TIMEOUT
            error_message = "Execution timed out; verify interrupted operations before retrying"
            logger.error("Execution %s timed out", execution_id)
        except Exception:
            error_message = "Execution stopped after a step failed"
            logger.error("Execution %s stopped after a step failed", execution_id)
        finally:
            if run_id:
                try:
                    await self.repository.assert_run_owner(execution_id, run_id)
                except ExecutionRunLost:
                    return
            for step in step_results:
                if step.status in {StepStatus.PENDING, StepStatus.RUNNING}:
                    step.status = StepStatus.UNKNOWN if step.status == StepStatus.RUNNING and step.dispatched is not False and not self._is_read_only_command(step.command) else StepStatus.SKIPPED
                    step.error_message = 'Outcome unknown after interruption' if step.status == StepStatus.UNKNOWN else 'Not executed after execution stopped'
                    step.completed_at = datetime.utcnow()
                    await self.repository.update_step(step.id, run_id=run_id, status=step.status,
                        error_message=step.error_message, completed_at=step.completed_at)
            verification = {}
            if run_id:
                try:
                    await asyncio.wait_for(self._reconcile_unknowns(step_results, tenant_id, auth_token, run_id, user_id), timeout=10)
                    if step_results and len(step_results) == len(plan):
                        if all(step.status == StepStatus.SUCCESS for step in step_results):
                            final_status = ExecutionStatus.COMPLETED
                        verification = await asyncio.wait_for(self._verify_effects(step_results, tenant_id, auth_token, run_id, user_id), timeout=10)
                except ExecutionRunLost:
                    return
                except Exception:
                    verification = {'status': 'unavailable', 'checked_at': datetime.utcnow()}
            succeeded = sum(step.status == StepStatus.SUCCESS for step in step_results)
            failed = sum(step.status == StepStatus.FAILED for step in step_results)
            unknown = sum(step.status == StepStatus.UNKNOWN for step in step_results)
            current = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
            cancellation_requested = bool(current and await self.repository.cancellation_requested(current))
            if unknown:
                final_status = ExecutionStatus.NEEDS_REVIEW
            elif cancellation_requested:
                final_status = ExecutionStatus.CANCELLED
                error_message = '后续操作已取消；已完成的操作和结果保留。'
            elif final_status == ExecutionStatus.FAILED and succeeded:
                final_status = ExecutionStatus.PARTIAL_FAILED
            try:
                await self.repository.update_execution(execution_id=execution_id, run_id=run_id,
                    status=final_status, completed_at=datetime.utcnow(), completed_steps=succeeded,
                    failed_steps=failed, unknown_steps=unknown, error_message=error_message, verification=verification)
            except ExecutionRunLost:
                return
            execution = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
            if execution and (not run_id or execution.run_id == run_id):
                lifecycle = TaskLifecycle(self.db, getattr(self, 'mcp_registry', None),
                    planning_timeout_resolver=getattr(getattr(self, 'planning_engine', None), 'planning_timeout_resolver', None))
                pending = bool(getattr(self, 'planning_engine', None) and run_id and not inspection and not cancelled
                    and not cancellation_requested and execution.status in {ExecutionStatus.FAILED, ExecutionStatus.PARTIAL_FAILED}
                    and not self._can_resume(execution, step_results))
                await lifecycle.finish_execution(execution, recovery_pending=pending)
                if run_id and not inspection and not cancelled and not cancellation_requested and self._can_resume(execution, step_results):
                    try:
                        await self.resume_execution(execution_id, tenant_id, user_id, auth_token)
                    except HTTPException as error:
                        if error.status_code != 409:
                            raise
                elif pending:
                    try:
                        await lifecycle.automatic_repair(execution, {'tenant_id': tenant_id, 'member_id': user_id,
                            'token': auth_token}, self.planning_engine, self)
                    except Exception:
                        logger.error('Automatic recovery interrupted for execution %s', execution_id)

    async def _execute_all_steps(
        self,
        execution_id: str,
        plan: List[Dict[str, Any]],
        step_results: List[StepExecution],
        tenant_id: int,
        auth_token: str,
        user_id: Optional[str] = None,
        run_id: Optional[str] = None
    ):
        """
        执行所有步骤

        Args:
            execution_id: 执行记录 ID
            plan: 计划步骤列表
            step_results: 步骤执行记录列表
            tenant_id: 租户 ID
            auth_token: JWT token
        """
        # 顺序执行每个步骤
        for idx, step in enumerate(step_results):
            if run_id:
                await self.repository.assert_run_owner(execution_id, run_id)
            if step.status == StepStatus.SUCCESS:
                continue
            # 检查是否应该跳过此步骤（基于依赖检查）
            should_skip = self._should_skip_step(idx, step_results, plan)

            if should_skip:
                # 跳过此步骤
                await self.repository.update_step(
                    step_id=step.id, run_id=run_id,
                    status=StepStatus.SKIPPED,
                    error_message="Skipped due to failed dependency",
                    completed_at=datetime.utcnow()
                )

                # 写入审计日志
                await self.repository.write_audit_log(
                    tenant_id=tenant_id,
                    category="task_execution",
                    action="step_skipped",
                    resource=f"execution:{step.execution_id}:step:{step.step_number}",
                    subject=user_id,
                    payload={
                        "step_number": step.step_number,
                        "command": step.command,
                        "reason": "dependency_failed"
                    }
                )
                logger.info(f"Step {step.step_number} skipped due to failed dependency")
                continue

            # 执行步骤
            await self._execute_step(
                step=step,
                plan=plan,
                step_results=step_results,
                tenant_id=tenant_id,
                auth_token=auth_token,
                user_id=user_id, run_id=run_id
            )

    def _should_skip_step(
        self,
        current_idx: int,
        step_results: List[StepExecution],
        plan: List[Dict[str, Any]]
    ) -> bool:
        """
        检查步骤是否应该被跳过（基于依赖检查）

        Args:
            current_idx: 当前步骤的索引
            step_results: 步骤执行记录列表
            plan: 计划步骤列表

        Returns:
            True 如果步骤应该被跳过，False 否则
        """
        # 第一个步骤永远不跳过
        if current_idx == 0:
            return False

        # 检查前面的步骤中是否有失败的
        has_failed_dependency = False
        for i in range(current_idx):
            prev_step = step_results[i]
            if prev_step.status == StepStatus.FAILED:
                has_failed_dependency = True
                break

        # 如果没有失败的依赖，不跳过
        if not has_failed_dependency:
            return False

        # 检查当前步骤是否依赖前面的步骤
        # 通过检查参数中是否包含 JSONPath 引用来判断
        current_step_def = plan[current_idx]
        params = current_step_def.get("params", {})

        # 递归检查参数中是否包含 JSONPath 引用（以 $ 开头）
        def contains_jsonpath(obj):
            if isinstance(obj, str):
                return obj.startswith("$")
            elif isinstance(obj, dict):
                return any(contains_jsonpath(v) for v in obj.values())
            elif isinstance(obj, list):
                return any(contains_jsonpath(item) for item in obj)
            return False

        has_dependency = contains_jsonpath(params)

        # 如果有失败的依赖且当前步骤有 JSONPath 引用，则跳过
        return has_dependency

    async def _execute_step(
        self,
        step: StepExecution,
        plan: List[Dict[str, Any]],
        step_results: List[StepExecution],
        tenant_id: int,
        auth_token: str,
        user_id: Optional[str] = None,
        run_id: Optional[str] = None
    ):
        """
        执行单个步骤

        Args:
            step: 步骤执行记录
            plan: 原始计划
            step_results: 已执行的步骤结果
            tenant_id: 租户 ID
            auth_token: JWT token
        """
        if run_id:
            await self.repository.admit_step(step.execution_id, run_id, step.id)
        step_def = plan[step.step_number - 1]  # 获取步骤定义

        # 更新步骤状态为运行中
        await self.repository.update_step(
            step_id=step.id, run_id=run_id,
            status=StepStatus.RUNNING,
            started_at=datetime.utcnow()
        )

        step.status = StepStatus.RUNNING
        step.started_at = datetime.utcnow()

        # 解析参数（解析 JSONPath 引用）
        resolved_params = self._resolve_params(
            params=step_def.get("params", {}),
            step_results=step_results
        )

        # 检查未解析的 JSONPath 引用。
        # 注意：params 中的 None 可能是合法的可选参数（例如 parent_id=None），
        # 只有当 None 是由 JSONPath 解析失败导致时才应判定为错误。
        unresolved_fields = self._find_unresolved_fields(resolved_params, step_def.get('params', {}))
        if unresolved_fields:
            error_msg = f"Step {step.step_number} failed to extract values from previous steps. Could not resolve: {unresolved_fields}. This usually means a previous step did not return the expected data structure."
            logger.error("Step %s has unresolved references", step.step_number)

            # 更新内存中的步骤对象
            step.status = StepStatus.FAILED
            step.error_message = error_msg
            step.completed_at = datetime.utcnow()

            # 更新数据库
            await self.repository.update_step(
                step_id=step.id, run_id=run_id,
                status=StepStatus.FAILED,
                error_message=error_msg,
                completed_at=datetime.utcnow()
            )

            # 写入审计日志
            await self.repository.write_audit_log(
                tenant_id=tenant_id,
                category="task_execution",
                action="step_failed",
                resource=f"execution:{step.execution_id}:step:{step.step_number}",
                subject=user_id,
                payload={
                    "step_number": step.step_number,
                    "command": step.command,
                    "error": "Unresolved JSONPath references"
                }
            )
            raise ValueError(error_msg)

        # 记录请求数据
        step.request_data = resolved_params
        await self.repository.update_step(
            step_id=step.id, run_id=run_id,
            request_data=resolved_params
        )

        # 执行步骤并处理结果
        client = None
        dispatch_started = False
        try:
            response_data = None
            result_content = None  # Human-readable result content

            if step.command == "INTERNAL.lookup_member_by_name":
                response_data, result_content = await self._execute_internal_lookup_member_by_name(
                    step=step,
                    resolved_params=resolved_params,
                    step_results=step_results,
                )
            elif step.command.startswith("MCP."):
                if not self.mcp_registry:
                    raise ValueError("MCP registry is unavailable")
                mcp_name, tool_name = self._parse_command_to_mcp(step.command)
                if not mcp_name or not tool_name:
                    raise ValueError("Invalid MCP command: expected MCP.server.tool")
                # 使用 MCP 执行命令
                logger.info(f"Executing MCP command: {mcp_name}.{tool_name}")

                # Extract and flatten parameters for MCP tools
                # The planning engine puts parameters in body/query/path/headers structure,
                # but MCP tools expect flat parameters at the top level
                mcp_params = self._flatten_mcp_params(resolved_params)
                mcp_params = self._normalize_mcp_params(mcp_name, tool_name, mcp_params)

                # Add auth_token and tenant_id to MCP command execution
                mcp_params["auth_token"] = auth_token
                mcp_params["tenant_id"] = tenant_id


                missing_required_msg = self._validate_required_mcp_params(mcp_name, tool_name, mcp_params)
                if missing_required_msg:
                    logger.error(missing_required_msg)
                    raise ValueError(missing_required_msg)

                effect = self._describe_effect(step.command, resolved_params)
                if effect is not None:
                    client = HTTPClient(base_url=settings.membership_service_url, membership_url=settings.membership_service_url)
                    try:
                        before = await MembershipOutcomeVerifier(client, tenant_id, auth_token).before(effect)
                    except Exception as error:
                        if effect['kind'] in RESOURCE_EFFECT_KINDS and isinstance(error, (httpx.HTTPStatusError, httpx.TransportError, TimeoutError)):
                            step.dispatched = False
                            await self.repository.update_step(step.id, run_id=run_id, dispatched=False)
                            raise
                        before = {'before': 'unavailable'}
                    if effect['kind'] in ORGANIZATION_MUTATION_KINDS and not before.get('organization_before'):
                        raise ValueError('Cannot verify organization and affected members before writing')
                    if effect['kind'] in ROLE_MUTATION_KINDS and not before.get('role_before'):
                        raise ValueError('Cannot verify role and affected members before writing')
                    if effect['kind'] in RESOURCE_EFFECT_KINDS and not before.get('resource_before'):
                        step.dispatched = False
                        await self.repository.update_step(step.id, run_id=run_id, dispatched=False)
                        raise ValueError('Cannot verify resource target and references before writing')
                    if effect['kind'] == 'permission_revoke' and not before.get('permission_before'):
                        raise ValueError('Cannot verify permission revocation target before writing')
                    if effect['kind'] == 'member_delete' and before.get('deletion_before_present') is not True:
                        raise ValueError('Cannot verify deletion target in the authenticated tenant')
                    step.effect = dict(effect, **before, checked_at=datetime.utcnow())
                    await self.repository.update_step(step.id, run_id=run_id, effect=step.effect)
                if run_id:
                    await self.repository.admit_step(step.execution_id, run_id, step.id)
                step.dispatched = True
                await self.repository.update_step(step.id, run_id=run_id, dispatched=True)
                dispatch_started = True
                result = await self.mcp_registry.execute_command(
                    mcp_name=mcp_name,
                    tool_name=tool_name,
                    **mcp_params
                )

                if result.is_error:
                    failure = MembershipToolFailure(result)
                    if mcp_name == 'membership' and failure.failure.get('dispatched') is False:
                        step.dispatched = False
                        await self.repository.update_step(step.id, run_id=run_id, dispatched=False)
                    raise failure

                response_data = result.data if result.data else result.content
                if step.effect is None:
                    effect = self._describe_effect(step.command, resolved_params, response_data)
                    if effect is not None:
                        step.effect = dict(effect, before='resolved_after_success', checked_at=datetime.utcnow())
                if response_data is None:
                    response_data = {"success": True}

                # Capture human-readable content from MCP tool result
                result_content = result.content

                logger.info(f"MCP command executed successfully: {mcp_name}.{tool_name}")
            else:
                client = HTTPClient(base_url=settings.membership_service_url, membership_url=settings.membership_service_url)
                effect = self._describe_effect(step.command, resolved_params)
                if effect is not None:
                    try:
                        before = await MembershipOutcomeVerifier(client, tenant_id, auth_token).before(effect)
                    except Exception as error:
                        if effect['kind'] in RESOURCE_EFFECT_KINDS and isinstance(error, (httpx.HTTPStatusError, httpx.TransportError, TimeoutError)):
                            step.dispatched = False
                            await self.repository.update_step(step.id, run_id=run_id, dispatched=False)
                            raise
                        before = {'before': 'unavailable'}
                    if effect['kind'] in ORGANIZATION_MUTATION_KINDS and not before.get('organization_before'):
                        raise ValueError('Cannot verify organization and affected members before writing')
                    if effect['kind'] in ROLE_MUTATION_KINDS and not before.get('role_before'):
                        raise ValueError('Cannot verify role and affected members before writing')
                    if effect['kind'] in RESOURCE_EFFECT_KINDS and not before.get('resource_before'):
                        step.dispatched = False
                        await self.repository.update_step(step.id, run_id=run_id, dispatched=False)
                        raise ValueError('Cannot verify resource target and references before writing')
                    if effect['kind'] == 'permission_revoke' and not before.get('permission_before'):
                        raise ValueError('Cannot verify permission revocation target before writing')
                    if effect['kind'] == 'member_delete' and before.get('deletion_before_present') is not True:
                        raise ValueError('Cannot verify deletion target in the authenticated tenant')
                    step.effect = dict(effect, **before, checked_at=datetime.utcnow())
                    await self.repository.update_step(step.id, run_id=run_id, effect=step.effect)
                if run_id:
                    await self.repository.admit_step(step.execution_id, run_id, step.id)
                step.dispatched = True
                await self.repository.update_step(step.id, run_id=run_id, dispatched=True)
                dispatch_started = True
                response_data = await client.execute(
                    command=step.command,
                    params=resolved_params,
                    auth_token=auth_token,
                    tenant_id=tenant_id,
                    timeout=step.timeout
                )

            # 记录响应数据
            if response_data is not None:
                # 更新内存中的步骤对象，这样后续步骤可以访问响应数据
                step.response_data = response_data
                if result_content:
                    step.result_content = result_content
                else:
                    logger.debug("Step %s returned no tool text", step.step_number)
                step.status = StepStatus.SUCCESS
                step.completed_at = datetime.utcnow()

                # 同时更新数据库
                await self.repository.update_step(
                    step_id=step.id, run_id=run_id,
                    status=StepStatus.SUCCESS,
                    response_data=response_data, effect=step.effect,
                    result_content=result_content,
                    completed_at=datetime.utcnow()
                )

                # 写入审计日志
                await self.repository.write_audit_log(
                    tenant_id=tenant_id,
                    category="task_execution",
                    action="step_completed",
                    resource=f"execution:{step.execution_id}:step:{step.step_number}",
                    subject=user_id,
                    payload={
                        "step_number": step.step_number,
                        "command": step.command,
                        "success": True
                    }
                )

        except (ExecutionRunLost, ExecutionCancelled):
            raise
        except Exception as e:
            logger.error("Step %s failed", step.step_number)

            # 更新内存中的步骤对象
            step.status = StepStatus.UNKNOWN if dispatch_started and step.dispatched is not False and not self._is_read_only_command(step.command) else StepStatus.FAILED
            step.error_message = str(e)
            if isinstance(e, MembershipToolFailure):
                step.failure = dict(e.failure, code=e.code)
            else:
                step.failure = membership_failure(e, 'STEP_EXECUTION_FAILED',
                    dispatched=step.dispatched is not False).data['failure']
            step.retryable = (self._is_read_only_command(step.command) or step.dispatched is False) and (
                (isinstance(e, MembershipToolFailure) and e.transient) or
                isinstance(e, (httpx.TransportError, TimeoutError)) or
                (isinstance(e, httpx.HTTPStatusError) and (e.response.status_code >= 500 or e.response.status_code == 429)))
            step.completed_at = datetime.utcnow()

            # 记录错误到数据库
            await self.repository.update_step(
                step_id=step.id, run_id=run_id,
                status=step.status,
                error_message=str(e), retryable=step.retryable, failure=step.failure,
                completed_at=datetime.utcnow()
            )

            # 写入审计日志
            await self.repository.write_audit_log(
                tenant_id=tenant_id,
                category="task_execution",
                action="step_failed",
                resource=f"execution:{step.execution_id}:step:{step.step_number}",
                subject=user_id,
                payload={
                    "step_number": step.step_number,
                    "command": step.command,
                    "error": "Step execution failed", "failure_kind": step.failure.get('kind'),
                    "http_status": step.failure.get('status'), "retryable": step.retryable,
                    "dispatched": step.dispatched
                }
            )
            raise

        finally:
            # 清理资源
            if client is not None:
                await client.close()

    async def _reconcile_unknowns(self, steps, tenant_id, auth_token, run_id, user_id):
        candidates = [step for step in steps if step.status == StepStatus.UNKNOWN and step.effect
                      and step.reconciliation.get('run_id') != run_id]
        if not candidates:
            return
        client = HTTPClient(base_url=settings.membership_service_url, membership_url=settings.membership_service_url)
        try:
            verifier = MembershipOutcomeVerifier(client, tenant_id, auth_token)
            for step in candidates:
                effect = self._describe_effect(step.command, step.request_data)
                if effect is None or any(step.effect.get(key) != value for key, value in effect.items()):
                    continue
                if effect['kind'] in CREATE_EFFECT_KINDS and step.effect.get('before') != 'absent':
                    continue
                if effect['kind'] in ORGANIZATION_MUTATION_KINDS:
                    effect = dict(effect, organization_before=step.effect.get('organization_before'))
                if effect['kind'] in ROLE_MUTATION_KINDS:
                    effect = dict(effect, role_before=step.effect.get('role_before'))
                if effect['kind'] in RESOURCE_EFFECT_KINDS:
                    effect = dict(effect, resource_before=step.effect.get('resource_before'), before=step.effect.get('before'))
                if effect['kind'] == 'permission_revoke':
                    effect = dict(effect, permission_before=step.effect.get('permission_before'))
                if effect['kind'] == 'member_delete':
                    effect = dict(effect, **{key: step.effect[key] for key in
                        ('deletion_before_present', 'deletion_role_ids', 'deletion_identity_hashes') if key in step.effect})
                if effect['kind'] == 'member_status':
                    effect = dict(effect, **{key: step.effect[key] for key in
                        ('activation_profile_hash', 'activation_orgs_hash', 'activation_roles_hash') if key in step.effect})
                await self.repository.assert_run_owner(step.execution_id, run_id)
                try:
                    observation = await verifier.observe(effect)
                except Exception:
                    observation = {'status': 'unavailable'}
                await self.repository.assert_run_owner(step.execution_id, run_id)
                step.reconciliation = {'run_id': run_id, 'status': observation['status'], 'checked_at': datetime.utcnow()}
                changes = {'reconciliation': step.reconciliation}
                if observation['status'] == 'verified':
                    step.status, step.response_data = StepStatus.SUCCESS, observation['response']
                    if step.command == 'MCP.membership.assign_role':
                        step.response_data = {'member_id': str(effect['member_id']), 'role_id': str(effect['target_id']),
                                              'resolved_member': None, 'resolved_role': None}
                    elif step.command == 'MCP.membership.assign_member_to_org':
                        step.response_data = dict(step.response_data, member_id=str(effect['member_id']),
                            org_id=str(effect['target_id']), resolved_member=None, resolved_org=None)
                    step.error_message, step.completed_at = None, datetime.utcnow()
                    changes.update(status=step.status, response_data=step.response_data,
                                   error_message=None, completed_at=step.completed_at)
                await self.repository.update_step(step.id, run_id=run_id, **changes)
                await self.repository.write_audit_log(tenant_id=tenant_id, category='task_execution',
                    action='step_reconciled', resource=f'execution:{step.execution_id}:step:{step.step_number}',
                    subject=user_id, payload={'status': observation['status']})
        finally:
            await client.close()

    async def _activation_org_changes(self, source, steps, verifier):
        member = (source.effect or {}).get('member_id')
        later_changes = []
        for later in steps:
            if later.step_number <= source.step_number or later.execution_id != source.execution_id:
                continue
            effect = self._describe_effect(later.command, later.request_data, later.response_data)
            if not effect or effect['kind'] not in {'orgs', 'org_removal'} or effect.get('member_id') != member:
                continue
            if later.status != StepStatus.SUCCESS:
                return {}
            try:
                observed = await verifier.observe(effect)
            except Exception:
                return {}
            if observed['status'] != 'verified':
                return {}
            later_changes.append(later.step_number)
        return {'activation_org_change_steps': later_changes} if later_changes else {}

    async def _verify_effects(self, steps, tenant_id, auth_token, run_id, user_id):
        client = HTTPClient(base_url=settings.membership_service_url, membership_url=settings.membership_service_url)
        checks = []
        try:
            verifier = MembershipOutcomeVerifier(client, tenant_id, auth_token)
            for step in steps:
                await self.repository.assert_run_owner(step.execution_id, run_id)
                if step.status != StepStatus.SUCCESS:
                    checks.append({'step': step.step_number, 'status': 'not_completed'})
                    continue
                if self._is_read_only_command(step.command, params=step.request_data):
                    continue
                effect = self._describe_effect(step.command, step.request_data, step.response_data)
                if effect is None:
                    checks.append({'step': step.step_number, 'status': 'unsupported'})
                    continue
                if (effect['kind'] in ORGANIZATION_MUTATION_KINDS and step.effect
                        and all(step.effect.get(key) == value for key, value in effect.items())):
                    effect = dict(effect, organization_before=step.effect.get('organization_before'))
                if (effect['kind'] in ROLE_MUTATION_KINDS and step.effect
                        and all(step.effect.get(key) == value for key, value in effect.items())):
                    effect = dict(effect, role_before=step.effect.get('role_before'))
                if (effect['kind'] in RESOURCE_EFFECT_KINDS and step.effect
                        and all(step.effect.get(key) == value for key, value in effect.items())):
                    effect = dict(effect, resource_before=step.effect.get('resource_before'), before=step.effect.get('before'))
                if (effect['kind'] == 'permission_revoke' and step.effect
                        and all(step.effect.get(key) == value for key, value in effect.items())):
                    effect = dict(effect, permission_before=step.effect.get('permission_before'))
                if (effect['kind'] == 'member_delete' and step.effect
                        and all(step.effect.get(key) == value for key, value in effect.items())):
                    effect = dict(effect, **{key: step.effect[key] for key in
                        ('deletion_before_present', 'deletion_role_ids', 'deletion_identity_hashes') if key in step.effect})
                if (effect['kind'] == 'member_status' and step.effect
                        and all(step.effect.get(key) == value for key, value in effect.items())):
                    effect = dict(effect, **{key: step.effect[key] for key in
                        ('activation_profile_hash', 'activation_orgs_hash', 'activation_roles_hash') if key in step.effect})
                if effect['kind'] == 'member_status' and 'activation_orgs_hash' in effect:
                    effect.update(await self._activation_org_changes(step, steps, verifier))
                if effect['kind'] == 'member_status' and 'activation_roles_hash' in effect:
                    for later in steps:
                        if later.step_number <= step.step_number:
                            continue
                        subsequent = self._describe_effect(later.command, later.request_data, later.response_data)
                        if subsequent and subsequent['kind'] == 'roles' and subsequent['member_id'] == effect['member_id']:
                            effect.pop('activation_roles_hash')
                            break
                if effect['kind'] == 'permission_revoke' and effect.get('permission_before'):
                    target = effect['permission_before'].get('target')
                    replacements = []
                    for later in steps:
                        if (later.step_number <= step.step_number or later.execution_id != step.execution_id
                                or later.status != StepStatus.SUCCESS or not isinstance(later.effect, dict)
                                or later.effect.get('before') != 'absent' or not isinstance(later.response_data, dict)):
                            continue
                        subsequent = self._describe_effect(later.command, later.request_data, later.response_data)
                        if (not subsequent or subsequent['kind'] not in {'permission_grant', 'role_permission_grant'}
                                or any(later.effect.get(k) != v for k, v in subsequent.items())
                                or {k: subsequent['expected'].get(k) for k in ('subject_type', 'subject_id', 'resource_id')} != target
                                or positive_id(later.response_data.get('id')) is None):
                            continue
                        replacements.append({'expected': subsequent['expected'], 'record_id': positive_id(later.response_data['id'])})
                    if len(replacements) == 1:
                        effect = dict(effect, authorized_replacement=replacements[0])
                observed = {}
                try:
                    observed = await verifier.observe(effect,
                        response_id=step.response_data.get('id') if effect['kind'] in CREATE_EFFECT_KINDS and isinstance(step.response_data, dict) else None)
                    status = observed['status']
                except Exception:
                    status = 'unavailable'
                check = {'step': step.step_number, 'kind': effect['kind'], 'status': status}
                if effect['kind'] == 'organization':
                    check.update(org_id=positive_id((observed.get('response') or {}).get('id')),
                        tenant_id=tenant_id, execution_id=step.execution_id)
                if effect['kind'] in ORGANIZATION_MUTATION_KINDS:
                    check.update(org_id=effect['org_id'], tenant_id=tenant_id, execution_id=step.execution_id,
                        organization_state_hash=observed.get('organization_state_hash'),
                        member_views=observed.get('member_views', {}), affected_org_ids=observed.get('affected_org_ids', []),
                        related_org_views=observed.get('related_org_views', {}), parent_ids=observed.get('parent_ids'))
                if effect['kind'] in ROLE_MUTATION_KINDS | {'role'}:
                    check.update(role_id=observed.get('role_id', effect.get('role_id', effect.get('target_id'))),
                        tenant_id=tenant_id, execution_id=step.execution_id, role_state_hash=observed.get('role_state_hash'),
                        member_views=observed.get('member_views', {}), role_members_hash=observed.get('role_members_hash'),
                        outside_roles_hash=observed.get('outside_roles_hash'))
                if effect['kind'] in RESOURCE_EFFECT_KINDS:
                    check.update(tenant_id=tenant_id, execution_id=step.execution_id, **{key: observed.get(key) for key in
                        ('resource_id', 'resource_code', 'resource_state_hash', 'resource_query_hash', 'resource_directory_hash')})
                if effect['kind'] == 'permission_revoke':
                    check.update(tenant_id=tenant_id, execution_id=step.execution_id,
                        permission_target=observed.get('permission_target'))
                if effect['kind'] == 'role_permission_grant':
                    check.update(role_id=effect['expected']['subject_id'], target_id=effect['expected']['resource_id'],
                        tenant_id=tenant_id, execution_id=step.execution_id)
                if effect['kind'] == 'permission_grant':
                    check.update(member_id=effect['expected']['subject_id'], target_id=effect['expected']['resource_id'],
                        tenant_id=tenant_id, execution_id=step.execution_id)
                    if observed.get('authorization'):
                        check['authorization'] = observed['authorization']
                if effect['kind'] in {'member', 'member_update', 'member_status', 'member_delete', 'orgs', 'roles', 'org_supervisor', 'org_removal'}:
                    member = positive_id(step.response_data.get('id')) if effect['kind'] == 'member' and isinstance(step.response_data, dict) else effect.get('member_id')
                    check.update(member_id=member, target_id=effect.get('target_id'), tenant_id=tenant_id,
                                 execution_id=step.execution_id)
                if effect['kind'] == 'org_removal' and observed.get('remaining_orgs_hash'):
                    check['remaining_orgs_hash'] = observed['remaining_orgs_hash']
                if effect['kind'] == 'member_status' and observed.get('preserved_orgs_hash'):
                    check['preserved_orgs_hash'] = observed['preserved_orgs_hash']
                if effect['kind'] == 'member_status' and observed.get('preserved_roles_hash'):
                    check['preserved_roles_hash'] = observed['preserved_roles_hash']
                if effect['kind'] == 'member_delete' and observed.get('status') == 'verified':
                    check.update(deleted_identity_hashes=observed['deleted_identity_hashes'], deleted_role_ids=observed['deleted_role_ids'])
                checks.append(check)
            await self.repository.assert_run_owner(steps[0].execution_id, run_id)
            task = await self.db['assistant_tasks'].find_one({'execution_id': steps[0].execution_id,
                'tenant_id': tenant_id, 'member_id': user_id, 'execution_run_id': run_id,
                'status': {'$in': ['running', 'cancelling']}}, {'response.goalReview': 1, 'goal_verification_active': 1})
            verification_steps = list(steps)
            refreshed = []
            if task and task.get('goal_verification_active'):
                for index, step in enumerate(steps):
                    if (step.status != StepStatus.SUCCESS or step.command not in {'POST /v2/authz/check', 'POST /v2/permissions/check'}
                            or not self._is_read_only_command(step.command, params=step.request_data)
                            or any(str(v) != str(tenant_id) for k, v in ((step.request_data or {}).get('headers') or {}).items()
                                   if k.lower() == 'x-tenant-id')):
                        continue
                    await self.repository.assert_run_owner(step.execution_id, run_id)
                    try:
                        response = await client.execute(command=step.command, params=step.request_data,
                            auth_token=auth_token, tenant_id=tenant_id)
                        if not isinstance(response, dict) or not isinstance(response.get('allowed'), bool):
                            raise ValueError('Invalid read-only authorization response')
                    except Exception:
                        refreshed.append({'step': step.step_number, 'status': 'unavailable'})
                        checks.append({'step': step.step_number, 'kind': 'authorization_refresh', 'status': 'unavailable',
                            'tenant_id': tenant_id, 'execution_id': step.execution_id})
                        continue
                    await self.repository.assert_run_owner(step.execution_id, run_id)
                    snapshot = copy(step)
                    snapshot.response_data = response
                    verification_steps[index] = snapshot
                    refreshed.append({'step': step.step_number, 'status': 'refreshed', 'allowed': response['allowed']})
            checks.extend(link_readback_evidence(verification_steps, checks, tenant_id))
            goal = evaluate_goal_requirements((task or {}).get('response', {}).get('goalReview'), verification_steps, checks, self._is_read_only_command)
            operation_status = 'verified' if all(check['status'] == 'verified' for check in checks) else 'pending'
            await self.repository.assert_run_owner(steps[0].execution_id, run_id)
            return {'status': 'verified' if operation_status == 'verified' and goal['status'] == 'verified' else 'pending',
                    'operation_status': operation_status, 'goal': goal, 'checks': checks,
                    'reverification': bool(task and task.get('goal_verification_active')),
                    'refreshed_authorization_checks': refreshed, 'checked_at': datetime.utcnow()}

        finally:
            await client.close()

    def _describe_effect(self, command, params, response_data=None):
        if command.startswith('MCP.membership.'):
            tool = command.split('.')[-1]
            normalized = self._normalize_mcp_params('membership', tool, self._flatten_mcp_params(params))
            if tool in {'assign_role', 'assign_member_to_org'} and isinstance(response_data, dict):
                target = 'role_id' if tool == 'assign_role' else 'org_id'
                for key in ('member_id', target):
                    if normalized.get(key) is None and response_data.get(key) is not None:
                        normalized[key] = response_data[key]
            return describe_mcp_effect(command, normalized)
        return describe_effect(command, params)

    def _is_read_only_command(self, command: str, *, params=None) -> bool:
        if command.startswith('MCP.') and params is not None:
            params = self._flatten_mcp_params(params)
        return read_only_command(command, self.mcp_registry, params=params)

    def _contains_none_values(self, obj: Any) -> bool:
        """
        检查对象中是否包含 None 值（表示未解析的引用）

        Args:
            obj: 要检查的对象

        Returns:
            如果包含 None 值，返回 True
        """
        if obj is None:
            return True
        elif isinstance(obj, dict):
            return any(self._contains_none_values(v) for v in obj.values())
        elif isinstance(obj, list):
            return any(self._contains_none_values(item) for item in obj)
        return False

    def _apply_jsonpath_filter(self, items: List[Any], filter_expr: str) -> Optional[Any]:
        """
        应用 JSONPath 过滤器表达式到列表

        支持格式：
        - @.name == 'value'
        - @.id == 123
        - @.field != 'value'
        - @.name == 'USER' && @.active == true

        Args:
            items: 要过滤的项目列表
            filter_expr: 过滤表达式，例如 "@.name == 'IBC-AI'"

        Returns:
            唯一匹配项；条件无效、无匹配或多个匹配时返回 None
        """
        import ast
        import json
        import operator
        import re
        token = re.compile(r"""\s*@\.(\w+)\s*(==|!=|>=|<=|>|<)\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|true|false|null|-?\d+(?:\.\d+)?)\s*""")
        conditions, position = [], 0
        while position < len(filter_expr):
            match = token.match(filter_expr, position)
            if not match:
                return None
            raw = match[3]
            value = ast.literal_eval(raw) if raw.startswith(("'", '"')) else json.loads(raw)
            conditions.append((match[1], match[2], value))
            position = match.end()
            if position == len(filter_expr):
                break
            if not filter_expr.startswith('&&', position):
                return None
            position += 2
            if position == len(filter_expr):
                return None
        operations = {'==': operator.eq, '!=': operator.ne, '>': operator.gt,
                      '<': operator.lt, '>=': operator.ge, '<=': operator.le}
        def matches(item):
            if not isinstance(item, dict):
                return False
            for field, operation, expected in conditions:
                if field not in item or isinstance(item[field], bool) != isinstance(expected, bool):
                    return False
                try:
                    if not operations[operation](item[field], expected):
                        return False
                except TypeError:
                    return False
            return True
        selected = [item for item in items if matches(item)] if conditions else []
        return selected[0] if len(selected) == 1 else None

    def _parse_jsonpath_parts(self, path_str: str) -> List[str]:
        """
        解析 JSONPath 路径字符串，正确处理数组索引和过滤器

        Examples:
            "data[0].id" -> ["data", "[0]", "id"]
            "body.user.name" -> ["body", "user", "name"]
            "items[0].fields[1].value" -> ["items", "[0]", "fields", "[1]", "value"]
            "data[?(@.name == 'IBC-AI')].id" -> ["data", "[?(@.name == 'IBC-AI')]", "id"]

        Args:
            path_str: 路径字符串

        Returns:
            路径部分列表
        """
        import re
        parts = []
        # 使用正则表达式分割：支持字段名、[数字]、和过滤器 [?(...)]
        # 匹配模式：字段名或 [...]（包括 [0]、[?(...)] 等）
        pattern = r'(\w+|\[[^\]]*\])'
        matches = re.findall(pattern, path_str)
        return matches

    def _find_unresolved_fields(self, resolved: Any, original: Any, path: str = "") -> List[str]:
        """
        找出哪些字段无法解析（值为 None）

        Args:
            resolved: 解析后的参数
            original: 原始参数
            path: 当前路径（用于递归）

        Returns:
            无法解析的字段列表
        """
        unresolved = []

        if isinstance(resolved, dict) and isinstance(original, dict):
            for key, value in resolved.items():
                current_path = f"{path}.{key}" if path else key
                if value is None and original.get(key) is not None:
                    # 这个字段在原始参数中有值，但解析后变成了 None
                    unresolved.append(f"{current_path} (original: {original.get(key)})")
                elif isinstance(value, (dict, list)):
                    unresolved.extend(self._find_unresolved_fields(value, original.get(key, {}), current_path))
        elif isinstance(resolved, list) and isinstance(original, list):
            for i, (r_item, o_item) in enumerate(zip(resolved, original)):
                current_path = f"{path}[{i}]"
                unresolved.extend(self._find_unresolved_fields(r_item, o_item, current_path))

        return unresolved

    def _resolve_params(
        self,
        params: Dict[str, Any],
        step_results: List[StepExecution],
        response_schemas: Dict[int, Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        解析参数中的 JSONPath 引用

        Args:
            params: 原始参数
            step_results: 已执行的步骤结果
            response_schemas: 步骤对应命令的响应schema字典，key为step_number, value为response_schema

        Returns:
            解析后的参数
        """
        resolved = params.copy()

        # 递归解析所有字符串值
        def resolve_value(value: Any) -> Any:
            if isinstance(value, str):
                # 检测 JSONPath 引用：多种格式支持
                # $.steps[N].response.body.* 或 $.steps[N].response.data[0].* 等
                if value.startswith("$.steps["):
                    return self._extract_from_jsonpath(value, step_results, response_schemas)
                return value
            elif isinstance(value, dict):
                return {k: resolve_value(v) for k, v in value.items()}
            elif isinstance(value, list):
                return [resolve_value(item) for item in value]
            return value

        return resolve_value(resolved)

    def _extract_from_jsonpath(
        self,
        jsonpath: str,
        step_results: List[StepExecution],
        response_schemas: Dict[int, Dict[str, Any]] = None
    ) -> Any:
        """
        从 JSONPath 提取值

        支持格式：
        - $.steps[N].response.body.field (标准)
        - $.steps[N].response.data[0].field (数组包装)
        - $.steps[N].response.data.field (对象包装)
        - $.steps[N].data[0].field (简化格式)

        优先级：
        1. 使用命令的 response_schema（来自命令集定义）
        2. 如果没有schema，使用智能回退逻辑

        Args:
            jsonpath: JSONPath 表达式
            step_results: 步骤执行结果
            response_schemas: 响应schema映射（步骤号 -> schema定义）

        Returns:
            提取的值
        """
        try:
            # 解析步骤索引
            start_idx = jsonpath.index("[") + 1
            end_idx = jsonpath.index("]")
            step_idx = int(jsonpath[start_idx:end_idx])

            # 获取对应步骤的结果
            # 注意：JSONPath 中的步骤号是 0-indexed，需要转换为 step_number (1-indexed)
            if step_idx >= len(step_results):
                logger.error(f"Invalid step index: {step_idx}, total steps: {len(step_results)}")
                return None

            step = step_results[step_idx]
            if not step.response_data:
                logger.error(f"Step {step.step_number} (index {step_idx}) has no response data")
                return None

            # Compatibility shortcut:
            # some plans still reference list-style JSONPath expressions against
            # MCP.membership.get_member_id results, whose actual payload shape is
            # {member_id, matched_member, ...}. When that happens, resolve
            # directly to response.member_id so execution can continue.
            if isinstance(step.response_data, dict) and "member_id" in step.response_data:
                normalized_jsonpath = jsonpath.replace("full_name", "fullName")
                member_resolution_patterns = (
                    f"$.steps[{step_idx}].response.member_id",
                    f"$.steps[{step_idx}].response.matched_member.id",
                    f"$.steps[{step_idx}].response.id",  # LLM sometimes generates .id instead of .member_id
                )
                if normalized_jsonpath in member_resolution_patterns:
                    return step.response_data.get("member_id")
                if (
                    normalized_jsonpath.startswith(f"$.steps[{step_idx}].response.data[?(")
                    and normalized_jsonpath.endswith(")].id")
                ) or (
                    normalized_jsonpath.startswith(f"$.steps[{step_idx}].response.data[?(")
                    and normalized_jsonpath.endswith("].id")
                ) or (
                    normalized_jsonpath.startswith(f"$.steps[{step_idx}].response.data")
                    and normalized_jsonpath.endswith(".id")
                ):
                    return step.response_data.get("member_id")

            # Compatibility shortcut for role_id resolution:
            # MCP.membership.lookup_role returns {role_id, matched_role, ...} not a list.
            # Some plans still use list-style JSONPath like $.steps[0].response.data[?(@.name == 'X')].id
            if isinstance(step.response_data, dict) and "role_id" in step.response_data:
                normalized_jsonpath = jsonpath
                role_resolution_patterns = (
                    f"$.steps[{step_idx}].response.role_id",
                    f"$.steps[{step_idx}].response.matched_role.id",
                    f"$.steps[{step_idx}].response.id",
                )
                if normalized_jsonpath in role_resolution_patterns:
                    return step.response_data.get("role_id")
                # Handle list-style JSONPath against lookup_role results
                if (
                    normalized_jsonpath.startswith(f"$.steps[{step_idx}].response.data[?(")
                    and normalized_jsonpath.endswith(")].id")
                ) or (
                    normalized_jsonpath.startswith(f"$.steps[{step_idx}].response.data[?(")
                    and normalized_jsonpath.endswith("].id")
                ) or (
                    normalized_jsonpath.startswith(f"$.steps[{step_idx}].response.data")
                    and normalized_jsonpath.endswith(".id")
                ):
                    return step.response_data.get("role_id")

            # 解析路径
            path_str = jsonpath[end_idx + 1:].strip(".")
            if not path_str:
                # 如果没有路径，返回整个响应数据
                return step.response_data

            # 记录原始响应结构用于调试

            # 解析路径，支持 data[0].id 这样的格式
            # 首先需要处理带 [] 的部分
            path_parts = self._parse_jsonpath_parts(path_str)

            # 尝试导航到目标字段
            current = step.response_data
            skipped_response = False

            for i, part in enumerate(path_parts):
                if current is None:
                    logger.error("Result reference encountered a null value")
                    return None

                # 处理过滤器表达式 [?(...)]
                if part.startswith("[?") and part.endswith("]"):
                    # 提取过滤条件，例如 [?(@.name == 'IBC-AI')] -> @.name == 'IBC-AI'
                    filter_expr = part[3:-2]  # 移除 [?( 和 )]
                    
                    if isinstance(current, list):
                        # 尝试应用过滤器
                        filtered = self._apply_jsonpath_filter(current, filter_expr)
                        if filtered is None or (isinstance(filtered, list) and len(filtered) == 0):
                            logger.error("Result resolution or execution operation failed")
                            return None
                        current = filtered
                    else:
                        logger.error(f"Cannot apply filter to non-list type: {type(current).__name__}")
                        return None
                    continue

                # 处理数组索引 [N] 格式
                if part.startswith("[") and part.endswith("]"):
                    index_str = part[1:-1]
                    if isinstance(current, list):
                        try:
                            current = current[int(index_str)]
                        except (IndexError, ValueError):
                            logger.error("Result resolution or execution operation failed")
                            return None
                    else:
                        logger.error("Result resolution or execution operation failed")
                        return None
                    continue

                # 处理对象字段访问
                if isinstance(current, dict):
                    # 如果是 "response" 并且在响应数据的顶层，跳过它
                    # 因为 response_data 本身就是响应的内容
                    if part == "response" and i == 0 and not skipped_response:
                        skipped_response = True
                        continue

                    # 对常见包装层做兼容：部分 MCP 返回的是实体对象而非 {data: ...}
                    # 若路径要求 .data/.body 但当前没有该键，则尝试按后续访问模式自适配。
                    if part not in current and part in {"data", "body"}:
                        next_part = path_parts[i + 1] if i + 1 < len(path_parts) else None
                        if next_part and next_part.startswith("["):
                            # 后续要做 [0] 或过滤器 [?(...)], 统一包装为单元素列表
                            current = [current]
                            continue
                        # 后续是字段访问，跳过这一层包装名
                        continue

                    # 尝试直接访问
                    if part in current:
                        current = current[part]
                    else:
                        logger.error("Result resolution or execution operation failed")
                        return None
                elif isinstance(current, list):
                    # 如果不是 [N] 格式，无法在列表上访问字段
                    logger.error("Result resolution or execution operation failed")
                    return None
                else:
                    logger.error("Result resolution or execution operation failed")
                    return None

            return current

        except Exception:
            logger.error("Result reference resolution failed")
            
            # 智能回退逻辑：尝试多种可能的响应结构
            try:
                start_idx = jsonpath.index("[") + 1
                end_idx = jsonpath.index("]")
                step_idx = int(jsonpath[start_idx:end_idx])
                
                if step_idx >= len(step_results):
                    logger.error(f"Step index {step_idx} out of range (total: {len(step_results)})")
                    return None
                
                step = step_results[step_idx]
                if not step.response_data:
                    logger.error(f"Step {step.step_number} has no response data")
                    return None
                
                # 提取剩余路径和字段名
                remaining = jsonpath[end_idx + 1:].strip(".")
                
                # 解析需要的字段名（最后一个点后面的内容）
                field_name = remaining.split(".")[-1] if "." in remaining else remaining
                if not field_name or field_name in ["response", "body", "data"]:
                    field_name = None
                
                # 尝试的路径优先级
                candidates = []
                
                if isinstance(step.response_data, dict):
                    # 1. response.body.data[0] 的形式
                    if "body" in step.response_data and isinstance(step.response_data.get("body"), dict):
                        body = step.response_data["body"]
                        if "data" in body and isinstance(body.get("data"), list) and body["data"]:
                            candidates.append(body["data"][0])
                    
                    # 2. response.data[0] 的形式
                    if "data" in step.response_data:
                        data = step.response_data["data"]
                        if isinstance(data, list) and data:
                            candidates.append(data[0])
                        elif isinstance(data, dict):
                            candidates.append(data)
                    
                    # 3. 尝试其他常见的列表字段名
                    for key in ["members", "roles", "users", "items", "results"]:
                        if key in step.response_data:
                            val = step.response_data[key]
                            if isinstance(val, list) and val:
                                candidates.append(val[0])
                    
                    # 4. response 本身当作第一项
                    candidates.append(step.response_data)
                
                elif isinstance(step.response_data, list) and step.response_data:
                    # 如果响应本身就是列表
                    candidates.append(step.response_data[0])
                
                # 从候选项中查找字段
                if field_name:
                    possible_field_names = [
                        field_name,  # 原始字段名
                        f"_{field_name}",  # _id 的形式
                        f"{field_name}_id",  # member_id 的形式
                    ]
                    
                    for candidate in candidates:
                        if isinstance(candidate, dict):
                            for possible_name in possible_field_names:
                                if possible_name in candidate:
                                    result = candidate[possible_name]
                                    return result
                
                # 如果没找到特定字段，尝试直接返回第一个项
                if candidates and isinstance(candidates[0], dict) and not field_name:
                    logger.info(f"Fallback: Returning first item from candidates")
                    return candidates[0]
                
                logger.error("Result resolution or execution operation failed")
                # 最后的尝试：打印响应数据供调试
                return None
                
            except Exception:
                logger.error("Result resolution or execution operation failed")
                return None

    async def get_execution(self, execution_id: str, tenant_id: Optional[int] = None, user_id: Optional[str] = None) -> Optional[ExecutionDetailResponse]:
        """
        获取执行详情

        Args:
            execution_id: 执行记录 ID

        Returns:
            执行详情响应
        """
        execution = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
        if not execution:
            task = await self.db['assistant_tasks'].find_one({'execution_id': execution_id,
                'tenant_id': tenant_id, 'member_id': user_id, 'execution_status': 'queued',
                'status': {'$in': ['running', 'cancelling']}})
            if not task:
                return None
            return ExecutionDetailResponse(execution_id=execution_id, status=ExecutionStatus.QUEUED,
                global_timeout=task.get('execution_timeout'), repair_timeout_seconds=task.get('planning_timeout_seconds', MEMBERSHIP_CHAT_TIMEOUT_SECONDS),
                total_steps=len(task.get('response', {}).get('plan', [])), completed_steps=0, failed_steps=0,
                started_at=None, completed_at=None, error_message=None, steps=[],
                task_id=task['_id'], task_revision=task.get('confirmed_revision'),
                current_task_revision=task['revision'], task_state=task['status'],
                cancel_requested=task.get('cancel_requested', False), can_continue_task=TaskLifecycle.can_continue(task),
                original_goal=task['goal'], user_summary=UserExecutionSummary(headline='正在衔接执行记录',
                    summary='已确认的计划已保存，尚未开始业务操作。', statusLabel='queued', detailLines=[]))

        steps = await self.repository.get_steps(execution_id)

        task = None
        if execution.task_id:
            task = await self.db['assistant_tasks'].find_one({'_id': execution.task_id,
                'tenant_id': execution.tenant_id, 'member_id': execution.created_by})
        summary = self._build_execution_user_summary(execution, steps)
        if task and task['status'] == 'cancelled':
            summary = UserExecutionSummary(headline='后续操作已取消', summary='后续方案已停止；已完成的操作和结果保留。',
                statusLabel='cancelled', detailLines=summary.detail_lines)
        return ExecutionDetailResponse(
            successor_execution_id=task.get('execution_id') if task and task.get('execution_id') != execution.id else None,
            task_response=TaskLifecycle.response(task).model_dump(by_alias=True) if task and task.get('response') and task.get('repair_source_execution_id') else None,
            recovery=task.get('recovery', {}) if task else {}, can_continue_task=TaskLifecycle.can_continue(task) if task else False,
            current_task_revision=task['revision'] if task else None,
            task_state=task['status'] if task else None,
            repair_attempts=task.get('repair_count', 0) if task else 0,
            execution_id=execution.id, cancel_requested=execution.cancel_requested,
            can_resume=self._can_resume(execution, steps), can_reconcile=self._can_reconcile(execution, steps), attempts=execution.attempts,
            lease_until=execution.lease_until, global_timeout=execution.global_timeout,
            repair_timeout_seconds=task.get('planning_timeout_seconds', MEMBERSHIP_CHAT_TIMEOUT_SECONDS) if task else MEMBERSHIP_CHAT_TIMEOUT_SECONDS,
            task_id=execution.task_id, task_revision=execution.task_revision,
            status=execution.status,
            total_steps=execution.total_steps,
            completed_steps=execution.completed_steps,
            failed_steps=execution.failed_steps, unknown_steps=execution.unknown_steps, verification=execution.verification,
            started_at=execution.started_at,
            completed_at=execution.completed_at,
            error_message=execution.error_message,
            original_goal=execution.original_goal,
            steps=[step.model_dump(by_alias=True) for step in steps],
            user_summary=summary,
            repair_hint=self._build_repair_hint(execution, steps),
        )

    async def rollback_execution(
        self,
        execution_id: str,
        request: RollbackRequest,
        user_id: str,
        auth_token: str,
        tenant_id: int
    ) -> RollbackResponse:
        """
        回滚执行

        Args:
            execution_id: 执行记录 ID
            request: 回滚请求
            user_id: 用户 ID

        Returns:
            回滚响应
        """
        execution = await self.repository.get_execution(execution_id, tenant_id=tenant_id, user_id=user_id)
        if not execution:
            return RollbackResponse(
                status="error",
                rolled_back_steps=0,
                message="Execution not found"
            )

        if execution.task_id or execution.repair_sealed or execution.source_execution_id:
            raise HTTPException(409, '已复用完成结果的任务不能通过旧执行回滚。')

        # 获取所有步骤
        all_steps = await self.repository.get_steps(execution_id)

        # 过滤需要回滚的步骤（从指定步骤开始，倒序回滚）
        steps_to_rollback = [
            s for s in all_steps
            if s.step_number >= request.rollback_from_step
            and s.status == StepStatus.SUCCESS
            and s.rollback_command
        ]

        # 按步骤编号倒序排列
        steps_to_rollback.sort(key=lambda x: x.step_number, reverse=True)

        from src.core.config import settings
        http_client = HTTPClient(base_url=settings.membership_service_url, membership_url=settings.membership_service_url)
        rolled_back_count = 0

        try:
            for step in steps_to_rollback:
                try:
                    # 执行回滚命令
                    await http_client.execute(
                        command=step.rollback_command,
                        params={},  # 回滚命令通常不需要参数
                        auth_token=auth_token,
                        tenant_id=execution.tenant_id,
                        timeout=30
                    )

                    # 更新回滚状态
                    await self.repository.update_step(
                        step_id=step.id,
                        rollback_status="success"
                    )

                    rolled_back_count += 1

                    # 写入审计日志
                    await self.repository.write_audit_log(
                        tenant_id=execution.tenant_id,
                        category="task_execution",
                        action="step_rolled_back",
                        resource=f"execution:{execution_id}:step:{step.step_number}",
                        subject=user_id,
                        payload={
                            "step_number": step.step_number,
                            "rollback_command": step.rollback_command
                        }
                    )

                except Exception:
                    logger.error("Rollback step %s failed", step.step_number)
                    await self.repository.update_step(
                        step_id=step.id,
                        rollback_status="failed"
                    )

            # 更新执行状态
            await self.repository.update_execution(
                execution_id=execution_id,
                status=ExecutionStatus.ROLLBACK
            )

            return RollbackResponse(
                status="success",
                rolled_back_steps=rolled_back_count,
                message=f"Successfully rolled back {rolled_back_count} steps"
            )

        except Exception as e:
            logger.error("Result resolution or execution operation failed")
            return RollbackResponse(
                status="error",
                rolled_back_steps=rolled_back_count,
                message=f"Rollback failed: {str(e)}"
            )

        finally:
            await http_client.close()

    def _parse_command_to_mcp(self, command: str) -> tuple[Optional[str], Optional[str]]:
        """Only explicit MCP commands select an MCP tool; HTTP commands stay HTTP."""
        parts = command.split(".")
        if len(parts) == 3 and parts[0] == "MCP" and all(
            re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts[1:]
        ):
            return parts[1], parts[2]
        return None, None

    def _normalize_mcp_params(
        self,
        mcp_name: str,
        tool_name: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        normalized = dict(params)

        alias_map = {
            ("membership", "get_member"): {"id": "member_id"},
            ("membership", "update_member"): {"id": "member_id"},
            ("membership", "delete_member"): {"id": "member_id"},
            ("membership", "get_member_orgs"): {"id": "member_id"},
            ("membership", "assign_role"): {"id": "member_id"},
        }

        for source_key, target_key in alias_map.get((mcp_name, tool_name), {}).items():
            if source_key in normalized:
                if target_key in normalized and str(normalized[target_key]) != str(normalized[source_key]):
                    raise ValueError("成员标识相互冲突，请明确操作目标。")
                normalized[target_key] = normalized.pop(source_key)

        return normalized

    def _validate_required_mcp_params(
        self,
        mcp_name: str,
        tool_name: str,
        params: Dict[str, Any],
    ) -> Optional[str]:
        if not self.mcp_registry:
            return None

        tool_info = self.mcp_registry.get_tool_info(mcp_name, tool_name) or {}
        input_schema = tool_info.get("input_schema") or tool_info.get("inputSchema") or {}
        required = [
            name for name in input_schema.get("required", [])
            if name not in {"auth_token", "tenant_id"}
        ]

        missing = []
        for name in required:
            value = params.get(name)
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(name)

        if not missing:
            return None

        return (
            f"Plan is missing required parameters for {mcp_name}.{tool_name}: {', '.join(missing)}. "
            "This usually means the plan omitted an intermediate lookup/resolution step."
        )

    def _flatten_mcp_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Flatten parameters for MCP tool execution.
        
        The planning engine structures parameters like:
        {
            "body": {"username": "alice", "email": "alice@example.com"},
            "headers": {"X-Tenant-ID": 1},
            "query": {"page": 1},
            "path": {"id": "123"}
        }
        
        MCP tools expect flat parameters like:
        {
            "username": "alice",
            "email": "alice@example.com"
        }
        
        This method extracts parameters from body, query, and path,
        and ignores headers (those are handled separately).
        
        Args:
            params: The parameters dictionary from the plan
            
        Returns:
            Flattened parameters dictionary suitable for MCP tools
        """
        flattened = {}
        structured_keys = {"body", "query", "path", "headers"}
        has_structured_params = any(
            key in params and isinstance(params.get(key), dict)
            for key in structured_keys
        )

        if not has_structured_params:
            return params.copy()

        if isinstance(params.get("body"), dict):
            flattened.update(params["body"])

        if isinstance(params.get("query"), dict):
            flattened.update(params["query"])

        if isinstance(params.get("path"), dict):
            flattened.update(params["path"])

        for key, value in params.items():
            if key not in structured_keys:
                flattened[key] = value

        return flattened
