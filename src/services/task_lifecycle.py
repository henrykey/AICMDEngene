"""Durable planning and clarification around the existing planner/executors."""
from datetime import datetime, timedelta, timezone
import base64
import json
import re
import asyncio
import logging
from hashlib import sha256
from uuid import uuid4

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError
from bson import ObjectId
from src.models.execution import ExecutionRequest, ExecutionResponse
from src.services.execution_repository import ExecutionRepository, ExecutionRunLost
from src.services.membership_llm_client import MEMBERSHIP_CHAT_TIMEOUT_SECONDS, MembershipChatError
from src.services.task_language import detect_language, task_text
from src.services.execution_replanning import repair_snapshot, repaired_plan, automatic_recovery_decision, read_only_command

from src.models.models import ConversationMessage, GoalCoverageReview, PlanStep, TaskPlanResponse, TaskRequest


TASK_LIST_INDEX = [('tenant_id', 1), ('member_id', 1), ('updated_at', -1), ('_id', -1)]


class TaskLifecycle:
    def __init__(self, db, mcp_registry=None, planning_timeout_resolver=None):
        self.tasks = db['assistant_tasks']
        self.repository = ExecutionRepository(db)
        self.mcp_registry = mcp_registry
        self.planning_timeout_resolver = planning_timeout_resolver

    @staticmethod
    def scope(task_id, actor):
        return {'_id': task_id, 'tenant_id': actor['tenant_id'], 'member_id': actor['member_id']}

    async def get(self, task_id, actor):
        record = await self.tasks.find_one(self.scope(task_id, actor))
        if not record:
            raise HTTPException(404, 'Task not found')
        return record

    async def list_tasks(self, actor, query='', limit=20, cursor=None):
        if not 1 <= limit <= 50 or len(query) > 200:
            raise HTTPException(400, '任务查询参数无效。')
        filters = {'tenant_id': actor['tenant_id'], 'member_id': actor['member_id']}
        if query.strip():
            filters['goal'] = {'$regex': re.escape(query.strip()), '$options': 'i'}
        if cursor:
            try:
                data = json.loads(base64.b64decode(cursor + '=' * (-len(cursor) % 4), altchars=b'-_', validate=True))
                if not isinstance(data, list) or len(data) != 2 or not isinstance(data[1], str) or not re.fullmatch(r'[0-9a-f]{32}', data[1]):
                    raise ValueError('Invalid cursor')
                stamp = datetime.fromisoformat(data[0])
                if stamp.tzinfo is not None:
                    raise ValueError('Invalid cursor timestamp')
                filters['$or'] = [{'updated_at': {'$lt': stamp}}, {'updated_at': stamp, '_id': {'$lt': data[1]}}]
            except (ValueError, TypeError, UnicodeError):
                raise HTTPException(400, '任务分页位置无效，请重新查询。')
        projection = {key: 1 for key in ('goal', 'status', 'revision', 'created_at', 'updated_at', 'execution_id', 'execution_summary')}
        rows = await self.tasks.find(filters, projection).sort([('updated_at', -1), ('_id', -1)]).limit(limit+1).to_list(length=limit+1)
        visible = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = visible[-1]
            next_cursor = base64.urlsafe_b64encode(json.dumps([last['updated_at'].isoformat(), last['_id']]).encode()).decode().rstrip('=')
        return {'items': [{'taskId': row['_id'], 'goal': row['goal'], 'status': row['status'], 'revision': row['revision'],
            'createdAt': row['created_at'].replace(tzinfo=timezone.utc).isoformat(),
            'updatedAt': row['updated_at'].replace(tzinfo=timezone.utc).isoformat(),
            'executionId': row.get('execution_id'), 'executionSummary': row.get('execution_summary')} for row in visible],
            'nextCursor': next_cursor}

    @classmethod
    def view(cls, record):
        if record.get('response'):
            response = cls.response(record)
        else:
            response = TaskPlanResponse(type='task_state', confidence=0, taskId=record['_id'],
                replyLanguage=detect_language(record['goal']), taskRevision=record['revision'], taskState=record['status'], taskGoal=record['goal'],
                executionId=record.get('execution_id'))
        return dict(taskId=record['_id'], **cls.public(record),
                    planResponse=response.model_dump(by_alias=True), canContinue=cls.can_continue(record))

    @staticmethod
    def public(record):
        return {key: record.get(key) for key in (
            'goal', 'status', 'revision', 'history', 'response', 'context', 'created_at', 'updated_at',
            'execution_id', 'execution_status', 'confirmed_revision', 'execution_summary', 'verification',
            'repair_count', 'repair_source_execution_id', 'cancel_requested', 'recovery',
            'planning_lease_until', 'recovery_lease_until', 'automatic_execution_lease_until', 'execution_reservation_until',
            'goal_verification_active', 'goal_verification_lease_until')}

    @staticmethod
    def response(record):
        if not record.get('response'):
            raise HTTPException(409, '任务状态已更新，请读取当前状态后继续。')
        result = TaskPlanResponse(**record['response'])
        return result.model_copy(update={'reply_language': detect_language(record['goal']), 'task_id': record['_id'], 'task_revision': record['revision'],
                                         'task_state': record['status'], 'task_goal': record['goal'],
                                         'execution_id': record.get('execution_id'), 'auto_continue': record['status'] == 'awaiting_confirmation' and record.get('recovery', {}).get('action') == 'continuing_reads'})

    async def plan(self, request, actor, planner, repair_planner=None, automatic=False, failure_fingerprint=None):
        recovery = None
        repair_count = 0
        request_id = request.request_id or uuid4().hex
        if request.task_id:
            record = await self.get(request.task_id, actor)
            if record.get('last_request_id') == request_id:
                if record['status'] == 'planning':
                    raise HTTPException(409, 'This request is still planning')
                if record.get('response'):
                    return self.response(record)
            if request.task_revision is None or request.task_revision != record['revision']:
                raise HTTPException(409, 'Task version changed; reload before replying')
            if record.get('cancel_requested'):
                raise HTTPException(409, '取消请求已保存，不能继续改计划或重复操作。')
            if record['status'] == 'awaiting_verification':
                try:
                    review = GoalCoverageReview.model_validate(record.get('response', {}).get('goalReview'))
                except ValueError:
                    raise HTTPException(409, '请先只读复核原目标，明确未完成事项。')
                if review.covered or not review.missing_requirements or review.unrequested_steps:
                    raise HTTPException(409, '当前结果需要核验，尚不能安全增加操作。')
            if record['status'] not in {'waiting_user', 'awaiting_confirmation', 'failed', 'partial', 'awaiting_verification'} and not (automatic and record['status'] == 'recovering'):
                raise HTTPException(409, '任务正在执行或需要核对结果，请先查看当前进度，不能重复操作。')
            if record.get('execution_id'):
                if repair_planner is None:
                    raise HTTPException(409, 'Persistent task repair is required')
                source = await self.repository.get_execution(record['execution_id'],
                    tenant_id=actor['tenant_id'], user_id=actor['member_id'])
                if not source or source.task_id != record['_id']:
                    raise HTTPException(409, 'Execution does not belong to this task')
                recovery = repair_snapshot(source, await self.repository.get_steps(source.id), self.mcp_registry,
                    allow_goal_completion=record['status'] == 'awaiting_verification' or bool(record.get('goal_completion_requirements')))
                if recovery.get('goal_completion'):
                    missing = (review.missing_requirements if record['status'] == 'awaiting_verification'
                        else record.get('goal_completion_requirements'))
                    if not missing or record.get('confirmed_revision') != source.task_revision:
                        raise HTTPException(409, '原执行或目标缺项未明确，不能补规划。')
                    recovery['missing_requirements'] = list(missing)
                repair_count = record.get('repair_count', 0)
                if record.get('repair_source_execution_id') != source.id:
                    repair_count += 1
                if repair_count > 2:
                    raise HTTPException(409, '已达到两轮改计划上限，请核查阻碍后再处理。')
                try:
                    await self.repository.seal_for_repair(source)
                except ExecutionRunLost:
                    raise HTTPException(409, 'Execution changed before replanning; reload its current state')
        else:
            task_id = sha256(f"{actor['tenant_id']}:{actor['member_id']}:{request_id}".encode()).hexdigest()[:32]
            record = dict(self.scope(task_id, actor), goal=request.goal,
                          context=request.context.model_dump() if request.context else None,
                          status='created', revision=0, history=[], created_at=datetime.utcnow(),
                          updated_at=datetime.utcnow())
            try:
                await self.tasks.update_one({'_id': task_id}, {'$setOnInsert': record}, upsert=True)
            except DuplicateKeyError:
                pass
            record = await self.get(task_id, actor)
            if record['goal'] != request.goal:
                raise HTTPException(409, 'Request ID already belongs to another goal')
            if record['status'] != 'created':
                if record.get('response') and record['status'] != 'planning':
                    return self.response(record)
                raise HTTPException(409, 'This request is still planning')

        history = list(record['history']) + [{'role': 'system' if automatic else 'user', 'content': request.goal}]
        revision = record['revision'] + 1
        query = dict(self.scope(record['_id'], actor), revision=record['revision'], status=record['status'])
        repair_fields = {'repair_source_execution_id': recovery['source_execution_id'],
                         'repair_count': repair_count} if recovery else {}
        if recovery and recovery.get('goal_completion'):
            repair_fields['goal_completion_requirements'] = recovery['missing_requirements']
        if automatic:
            repair_fields.update(automatic_source_execution_id=recovery['source_execution_id'],
                                 automatic_failure_fingerprint=failure_fingerprint)
        timeout = record.get('planning_timeout_seconds', MEMBERSHIP_CHAT_TIMEOUT_SECONDS)
        claimed = await self.tasks.update_one(query, {'$set': {
            'planning_timeout_seconds': timeout, 'status': 'planning', 'revision': revision, 'last_request_id': request_id,
            'history': history, 'updated_at': datetime.utcnow(), 'response': None, 'unapproved_draft': None,
            'planning_lease_until': datetime.utcnow() + timedelta(seconds=timeout + 30), **repair_fields}})
        if claimed.matched_count != 1:
            raise HTTPException(409, 'Task changed; reload before replying')
        # The server owns the original goal and history; client history is not authoritative.
        language = detect_language(record['goal'])
        planning_request = TaskRequest(goal=record['goal'], context=record.get('context'),
            conversationHistory=[ConversationMessage(**turn) for turn in history])
        planning_request._skill_reference = record.get('skill_reference')
        saved = record.get('planning_facts') or {}
        if (record['status'] == 'waiting_user' and recovery is None
                and saved.get('revision') == record['revision']):
            planning_request._planning_facts = saved.get('facts')
        prior = record.get('unapproved_draft') or {}
        prior_review = (record.get('response') or {}).get('goalReview')
        if (record['status'] == 'failed' and not record.get('execution_id') and recovery is None
                and isinstance(prior, dict) and prior.get('revision') == record['revision'] and prior.get('steps')
                and isinstance(prior_review, dict) and prior_review.get('covered') is False):
            planning_request._prior_draft = {'steps': prior['steps'], 'review': prior_review}
        try:
            if self.planning_timeout_resolver:
                timeout = await self.planning_timeout_resolver(actor['tenant_id'], actor['member_id'], actor['token'])
                refreshed = await self.tasks.update_one(dict(self.scope(record['_id'], actor),
                    revision=revision, status='planning'), {'$set': {'planning_timeout_seconds': timeout,
                        'planning_lease_until': datetime.utcnow()+timedelta(seconds=timeout+30)}})
                if refreshed.matched_count != 1:
                    raise HTTPException(409, 'Task changed while resolving model budget; reload its current state')
            pending = repair_planner(planning_request, recovery) if recovery else planner(planning_request)
            result = await asyncio.wait_for(pending, timeout=timeout)
            if not isinstance(result, TaskPlanResponse):
                result = TaskPlanResponse(**result)
            skill_reference = result.skill_use.model_dump() if result.skill_use else None
            if record.get('skill_reference') and skill_reference != record['skill_reference']:
                raise HTTPException(409, 'System Skill changed while continuing this task')
            if result.question and result.type != 'direct_result':
                result = result.model_copy(update={'type': 'clarification_needed', 'plan': None})
            if recovery and result.type == 'plan_ready':
                try:
                    suffix = [step.model_dump(by_alias=True) for step in result.plan or []]
                    safe_plan = repaired_plan(recovery, suffix, self.mcp_registry, result.goal_review)
                    result = TaskPlanResponse(type='plan_ready', confidence=result.confidence,
                        plan=safe_plan, userPlan=result.user_plan, goalReview=result.goal_review, assistantMessage=result.assistant_message or
                        task_text('confirm_remaining', language))
                except ValueError as error:
                    result = TaskPlanResponse(type='clarification_needed', confidence=0,
                        question=str(error), assistantMessage=str(error))
            direct_read = result.type == 'read_plan'
            if direct_read:
                review = result.goal_review
                if (recovery or record.get('execution_id') or not result.plan or len(result.plan) != 1
                        or result.plan[0].step != 1
                        or not read_only_command(result.plan[0].command, self.mcp_registry, params=result.plan[0].params)
                        or review is None or not review.covered or not review.requirements
                        or any(item.verification_kind != 'query' or item.steps != [1] for item in review.requirements)):
                    raise HTTPException(409, '该请求不能直接执行，请生成完整方案。')
                result = result.model_copy(update={'type': 'plan_ready'})
            if result.type == 'plan_ready' and result.plan:
                state = 'awaiting_confirmation'
            elif result.type == 'clarification_needed' and result.question:
                state = 'waiting_user'
            else:
                state = 'failed'
            message = result.assistant_message or result.question
            if message:
                history.append({'role': 'assistant', 'content': message})
            recovery_update = {'recovery': {'action': 'continuing_reads', 'message': task_text('reading_now', language)},
                'automatic_execution_lease_until': datetime.utcnow()+timedelta(seconds=30),
                'execution_timeout': 60} if direct_read else (
                    {'recovery': {}, 'automatic_execution_lease_until': None}
                    if not record.get('execution_id') and (record.get('recovery') or {}).get('action') == 'continuing_reads' else {})
            if recovery:
                suffix = list(result.plan or [])[len(recovery['prefix']):]
                safe_reads = automatic and state == 'awaiting_confirmation' and suffix and all(
                    read_only_command(step.command, self.mcp_registry) for step in suffix)
                if safe_reads and result.user_plan:
                    result = result.model_copy(update={'user_plan': result.user_plan.model_copy(update={
                        'headline': task_text('checking_title', language), 'next_action': task_text('checking_auto', language)})})
                recovery_update = {'recovery': {'action': 'continuing_reads' if safe_reads else state,
                    'message': task_text('checking', language) if safe_reads else result.question or result.assistant_message or task_text('confirm_suffix', language)},
                    'automatic_execution_lease_until': datetime.utcnow()+timedelta(seconds=30) if safe_reads else None}
            stored = result.model_dump(by_alias=True, exclude={'task_id', 'task_revision', 'task_state', 'task_goal', 'execution_id', 'auto_continue'})
            updated = await self.tasks.update_one(dict(self.scope(record['_id'], actor),
                revision=revision, status='planning'), {'$set': {
                    'status': state, 'response': stored, 'history': history, 'skill_reference': skill_reference,
                    'planning_facts': {'revision': revision, 'facts': planning_request._planning_facts}
                        if state == 'waiting_user' and recovery is None and planning_request._planning_facts else None,
                    'unapproved_draft': {'revision': revision, 'steps': planning_request._unapproved_draft}
                        if state == 'failed' and recovery is None and planning_request._unapproved_draft else None,
                    'updated_at': datetime.utcnow(), **recovery_update}})
            if updated.matched_count != 1:
                raise HTTPException(409, 'Task changed while planning; reload its current state')
        except Exception as error:
            if isinstance(error, MembershipChatError):
                message = error.user_message(language)
            elif isinstance(error, asyncio.TimeoutError):
                message = '规划超时，任务已保存。请重试。' if language == 'zh' else 'Planning timed out. Your task was saved. Please retry.'
            else:
                message = ('暂时无法完成规划，任务已保存。请稍后重试或补充说明。' if language == 'zh'
                           else 'Planning failed. Your task was saved. Please retry or add more details.')
            failure = TaskPlanResponse(type='planning_failed', confidence=0, assistantMessage=message)
            failure_fields = {'recovery': {'action': 'stopped', 'reason': 'planning_failed',
                'message': failure.assistant_message}} if automatic else {}
            updated = await self.tasks.update_one(dict(self.scope(record['_id'], actor), revision=revision,
                status='planning'), {'$set': {'status': 'failed',
                    'response': failure.model_dump(by_alias=True),
                    'unapproved_draft': {'revision': revision, 'steps': planning_request._unapproved_draft}
                        if recovery is None and planning_request._unapproved_draft else None,
                    'updated_at': datetime.utcnow(), **failure_fields}})
            if isinstance(error, HTTPException):
                raise
            if updated.matched_count != 1:
                raise HTTPException(409, 'Task changed while planning; reload its current state')
        return self.response(await self.get(record['_id'], actor))

    async def cancel(self, task_id, revision, actor):
        record = await self.get(task_id, actor)
        if record.get('cancel_requested') and revision in {record['revision'], record['revision'] - 1}:
            if record.get('execution_id'):
                await self.repository.request_cancel(record['execution_id'], actor['tenant_id'], actor['member_id'])
            return self.public(record)
        if record['revision'] != revision:
            raise HTTPException(409, 'Task version changed; reload before cancelling')
        running = record['status'] == 'running'
        if record.get('execution_id') and not running and record['status'] not in {'recovering', 'verifying'} and record.get('repair_source_execution_id') != record['execution_id']:
            raise HTTPException(409, '当前执行已经停止，请查看结果或核对未确认操作。')
        if not running and record['status'] not in {'created', 'planning', 'waiting_user', 'awaiting_confirmation', 'failed', 'recovering', 'verifying'}:
            raise HTTPException(409, 'Task cannot be cancelled in its current state')
        changes = {'status': 'cancelling' if running else 'cancelled', 'revision': revision + 1,
            'cancel_requested': True, 'cancel_requested_by': actor['member_id'],
            'cancel_requested_at': datetime.utcnow(), 'updated_at': datetime.utcnow()}
        if not running:
            changes['response'] = None
        updated = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision,
            status=record['status']), {'$set': changes})
        if updated.matched_count != 1:
            raise HTTPException(409, 'Task changed; reload before cancelling')
        if record.get('execution_id'):
            await self.repository.request_cancel(record['execution_id'], actor['tenant_id'], actor['member_id'])
        return self.public(await self.get(task_id, actor))

    async def execute(self, task_id, revision, actor, engine, timeout=60, cancelled_reservation=False):
        record = await self.get(task_id, actor)
        if record.get('cancel_requested') and not cancelled_reservation:
            raise HTTPException(409, '取消请求已保存，不能重新执行该任务。')
        if (record['status'] == 'awaiting_confirmation' and not record.get('execution_id')
                and (record.get('recovery') or {}).get('action') == 'continuing_reads'
                and not all(read_only_command(step['command'], self.mcp_registry, params=step.get('params'))
                            for step in record['response']['plan'])):
            raise HTTPException(409, '该方案需要用户确认，不能自动执行。')
        repairing = record.get('repair_source_execution_id') == record.get('execution_id') and record.get('execution_id') is not None
        if record.get('execution_id') and not repairing:
            if record.get('confirmed_revision') != revision:
                raise HTTPException(409, 'This execution belongs to another confirmed task version')
        else:
            if record['revision'] != revision or record['status'] != 'awaiting_confirmation':
                raise HTTPException(409, 'A current confirmed plan is required')
            if not record.get('response', {}).get('plan'):
                raise HTTPException(409, 'Task has no executable plan')
            if record['response'].get('goalReview') is not None and record['response']['goalReview'].get('covered') is not True:
                raise HTTPException(409, '方案尚未覆盖完整业务目标，请重新规划后确认。')
            execution_id = str(ObjectId())
            claimed = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision,
                status='awaiting_confirmation'), {'$set': {'status': 'running', 'revision': revision + 1,
                    'confirmed_revision': revision, 'execution_id': execution_id,
                    'execution_status': 'queued', 'execution_timeout': timeout, 'execution_generation': 0,
                    'execution_run_id': None, 'execution_reservation_until': datetime.utcnow()+timedelta(seconds=30), 'updated_at': datetime.utcnow()}})
            if claimed.matched_count != 1:
                # A concurrent confirmation can only replay the same reserved execution.
                record = await self.get(task_id, actor)
                if not record.get('execution_id') or record.get('confirmed_revision') != revision:
                    raise HTTPException(409, 'Task changed before execution')
            else:
                record = await self.get(task_id, actor)
        request = ExecutionRequest(plan=record['response']['plan'], goal=record['goal'],
            global_timeout=record['execution_timeout'], auth_token=actor['token'])
        source = record.get('repair_source_execution_id')
        response = await engine.execute_plan(request, actor['tenant_id'], actor['member_id'],
            execution_id=record['execution_id'], task_id=task_id, task_revision=revision,
            **({'source_execution_id': source} if source and source != record['execution_id'] else {}))
        if isinstance(response, ExecutionResponse):
            current = await self.get(task_id, actor)
            response = response.model_copy(update={'task_id': task_id, 'current_task_revision': current['revision'],
                                                   'task_state': current['status']})
        return response

    async def start_run(self, execution, run_id):
        if not execution.task_id:
            return
        current = await self.tasks.find_one({'_id': execution.task_id, 'tenant_id': execution.tenant_id,
            'member_id': execution.created_by, 'execution_id': execution.id}, {'cancel_requested': 1, 'goal_verification_active': 1})
        cancelling = bool(current and current.get('cancel_requested'))
        updated = await self.tasks.update_one({'_id': execution.task_id, 'tenant_id': execution.tenant_id,
            'member_id': execution.created_by, 'execution_id': execution.id,
            'confirmed_revision': execution.task_revision,
            '$or': [{'execution_generation': {'$lt': execution.run_generation}},
                    {'execution_generation': {'$exists': False}}]}, {'$set': {'status': 'cancelling' if cancelling else 'running',
                'execution_status': 'running', 'execution_run_id': run_id,
                'execution_generation': execution.run_generation, 'updated_at': datetime.utcnow(),
                **({'goal_verification_lease_until': datetime.utcnow()+timedelta(seconds=execution.global_timeout+30)}
                   if current and current.get('goal_verification_active') else {})}})
        if updated.matched_count != 1:
            raise ValueError('Execution is no longer bound to the confirmed task')
        return cancelling

    async def finish_execution(self, execution, recovery_pending=False):
        if not execution.task_id:
            return
        status = {'cancelled': 'cancelled', 'completed': 'awaiting_verification', 'partial_failed': 'partial',
                  'failed': 'failed', 'timeout': 'needs_review', 'needs_review': 'needs_review'}.get(execution.status, 'running')
        if (execution.status == 'completed' and execution.verification.get('status') == 'verified'
                and execution.verification.get('goal', {}).get('status') == 'verified'):
            status = 'completed'
        query = {'_id': execution.task_id, 'tenant_id': execution.tenant_id,
            'member_id': execution.created_by, 'execution_id': execution.id,
            'confirmed_revision': execution.task_revision, 'execution_run_id': execution.run_id,
            'execution_generation': execution.run_generation, 'status': {'$in': ['running', 'cancelling']}}
        changes = {'status': status, 'execution_status': execution.status, 'verification': execution.verification,
            'updated_at': datetime.utcnow(), 'execution_summary': {'succeeded': execution.completed_steps,
                'failed': execution.failed_steps, 'total': execution.total_steps, 'unknown': execution.unknown_steps}}
        language = detect_language(getattr(execution, "original_goal", None))
        changes.update(goal_verification_active=False)
        if execution.verification.get('reverification'):
            changes['recovery'] = {'action': 'verification_finished', 'message': task_text('verified_read', language)}
        if recovery_pending and status in {'failed', 'partial'}:
            changes.update(status='recovering', recovery_lease_until=datetime.utcnow() + timedelta(seconds=60),
                           recovery={'action': 'evaluating', 'message': task_text('evaluating', language)})
        # Cancellation and ordinary completion compete on the same authoritative task flag.
        finished = await self.tasks.update_one(dict(query, cancel_requested={'$ne': True}), {'$set': changes})
        if finished.matched_count != 1:
            cancelled_status = 'needs_review' if execution.unknown_steps else 'cancelled'
            changes.update(status=cancelled_status, execution_status=cancelled_status,
                           recovery={'action': 'stopped', 'reason': 'cancelled', 'message': task_text('cancelled', language)})
            cancelled = await self.tasks.update_one(dict(query, cancel_requested=True), {'$set': changes})
            if cancelled.matched_count == 1:
                execution.cancel_requested = True
                execution.status = cancelled_status
                await self.repository.update_execution(execution.id, run_id=execution.run_id,
                    status=cancelled_status, cancel_requested=True)


    async def automatic_repair(self, execution, actor, planner, engine):
        record = await self.get(execution.task_id, actor)
        if record.get('execution_id') != execution.id or record['status'] != 'recovering':
            return
        steps = await self.repository.get_steps(execution.id)
        decision = automatic_recovery_decision(execution, steps, record, self.mcp_registry)
        query = dict(self.scope(record['_id'], actor), revision=record['revision'],
                     execution_id=execution.id, status='recovering')
        if decision['action'] == 'stopped':
            await self.tasks.update_one(query, {'$set': {'status': 'partial' if execution.completed_steps else 'failed',
                'recovery': decision, 'updated_at': datetime.utcnow()}})
            return
        async def repair(request, snapshot):
            return await planner.repair_task(request, snapshot,
                actor['tenant_id'], actor['member_id'], actor['token'])
        request = TaskRequest(goal=task_text('resume', detect_language(record['goal'])), taskId=record['_id'],
            taskRevision=record['revision'], requestId=sha256(('automatic:'+execution.id).encode()).hexdigest()[:32])
        try:
            result = await self.plan(request, actor, None, repair_planner=repair, automatic=True,
                                     failure_fingerprint=decision['fingerprint'])
            current = await self.get(record['_id'], actor)
            if current.get('recovery', {}).get('action') == 'continuing_reads' and current.get('execution_id') == execution.id and current['revision'] == result.task_revision:
                await self.execute(record['_id'], result.task_revision, actor, engine, execution.global_timeout)
        except HTTPException as error:
            if error.status_code != 409:
                raise

    async def reverify(self, task_id, revision, actor, planner, engine, recovery=False):
        record = await self.get(task_id, actor)
        eligible = record['status'] in {'completed', 'awaiting_verification'} or (
            recovery and record.get('goal_verification_active') and self.can_continue(record))
        if record['revision'] != revision or record.get('cancel_requested') or not eligible or not record.get('execution_id'):
            raise HTTPException(409, '当前任务不能重新核验，请刷新状态。')
        execution = await self.repository.get_execution(record['execution_id'], tenant_id=actor['tenant_id'], user_id=actor['member_id'])
        if (not execution or execution.task_id != task_id or execution.original_goal != record['goal']
                or record.get('confirmed_revision') != execution.task_revision or execution.repair_sealed or execution.cancel_requested):
            raise HTTPException(409, '原执行不能进行只读核验。')
        steps = sorted(await self.repository.get_steps(execution.id), key=lambda step: step.step_number)
        if execution.status not in {'completed', 'running'} or len(steps) != len(execution.original_plan) or not steps or any(
                step.step_number != index or step.status != 'success' or step.command != definition.get('command')
                for index, (step, definition) in enumerate(zip(steps, execution.original_plan), 1)):
            raise HTTPException(409, '仍有未完成或未知操作，请先核对执行结果。')
        if execution.status == 'running' and (not recovery or execution.lease_until is None or execution.lease_until > datetime.utcnow()):
            raise HTTPException(409, '核验仍在运行，请稍后读取状态。')
        review_timeout = record.get('planning_timeout_seconds', MEMBERSHIP_CHAT_TIMEOUT_SECONDS)
        if self.planning_timeout_resolver:
            review_timeout = await self.planning_timeout_resolver(actor['tenant_id'], actor['member_id'], actor['token'])
        claimed = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision, status=record['status']),
            {'$set': {'status': 'verifying', 'revision': revision+1, 'goal_verification_active': True,
                'goal_verification_lease_until': datetime.utcnow()+timedelta(seconds=review_timeout+30), 'updated_at': datetime.utcnow(),
                'recovery': {'action': 'verifying_results', 'message': task_text('verifying', detect_language(record['goal']))}}})
        if claimed.matched_count != 1:
            raise HTTPException(409, '任务已由另一请求接续，请刷新。')
        query = dict(self.scope(task_id, actor), revision=revision+1, status='verifying',
                     cancel_requested={'$ne': True}, goal_verification_lease_until={'$gt': datetime.utcnow()})
        await self.repository.write_audit_log(tenant_id=actor['tenant_id'], category='task_execution',
            action='goal_verification_started', resource=f'task:{task_id}', subject=actor['member_id'], payload={'revision': revision+1})
        response = dict(record.get('response') or {})
        review = None
        try:
            review = GoalCoverageReview.model_validate(response.get('goalReview'))
            if not review.covered or response.get('plan') != execution.original_plan or {
                    index for item in review.requirements for index in item.steps} != set(range(1, len(steps)+1)):
                review = None
        except (ValueError, TypeError):
            pass
        pending_goal = record.get('verification', {}).get('goal', {})
        if (review is not None and any(item.verification_kind == 'state' for item in review.requirements)
                and pending_goal.get('status') == 'pending'
                and all(read_only_command(step.command, self.mcp_registry, params=step.request_data) for step in steps)):
            review = None
        verification = record.get('verification') or {}
        writes = {step.step_number for step in steps if not read_only_command(step.command, self.mcp_registry, params=step.request_data)}
        if review is not None and writes and verification.get('operation_status') == 'verified':
            query_steps = {number for item in review.requirements if item.verification_kind == 'query' for number in item.steps}
            linked_reads = {item['step'] for item in verification.get('checks', [])
                if item.get('status') == 'verified' and item.get('execution_id') == execution.id
                and item.get('evidence_steps') and set(item['evidence_steps']) <= writes}
            if any(item.get('reason') == 'no_state_evidence'
                    and any(number in query_steps and number < min(writes) for number in item.get('steps', []))
                    and any(number in linked_reads and number > min(writes) for number in item.get('steps', []))
                    for item in pending_goal.get('requirements', [])):
                # Pre-write queries are baselines, not post-state proof. Rebind through the existing reviewer.
                review = None
        try:
            if review is None:
                request = TaskRequest(goal=record['goal'], context=record.get('context'),
                    conversationHistory=[ConversationMessage(**turn) for turn in record['history']])
                review = await asyncio.wait_for(planner.review_completed_task(request,
                    [PlanStep(**definition) for definition in execution.original_plan], actor['tenant_id'], actor['member_id'], actor['token']), timeout=review_timeout)
                review = GoalCoverageReview.model_validate(review)
                if review.covered and {index for item in review.requirements for index in item.steps} != set(range(1, len(steps)+1)):
                    raise ValueError('Invalid review positions')
            response.update(plan=execution.original_plan, goalReview=review.model_dump())
        except Exception as error:
            logging.getLogger(__name__).warning('Completed goal review failed error_type=%s', type(error).__name__)
            review = None
            response.update(goalReview=None, assistantMessage=task_text('verify_retry', detect_language(record['goal'])))
        query['goal_verification_lease_until'] = {'$gt': datetime.utcnow()}
        if review is None or not review.covered:
            response.update(type='goal_review_failed', assistantMessage=response.get('assistantMessage') if review is None else
                task_text('incomplete', detect_language(record['goal'])))
            saved = await self.tasks.update_one(query, {'$set': {'status': 'awaiting_verification', 'response': response,
                'goal_verification_active': False, 'updated_at': datetime.utcnow(),
                'recovery': {'action': 'goal_incomplete' if review is not None and review.missing_requirements and not review.unrequested_steps else 'verification_stopped',
                    'message': response['assistantMessage']}}})
            if saved.matched_count != 1:
                raise HTTPException(409, '任务状态已变化，旧核验答案已丢弃。')
            try:
                await self.repository.update_execution(execution.id, run_id=execution.run_id,
                    verification=dict(execution.verification, status='pending', goal={
                        'status': 'unreviewed' if review is None else 'pending', 'requirements': [], 'reason': 'review_incomplete'}))
            except ExecutionRunLost:
                pass
            return self.public(await self.get(task_id, actor))
        saved = await self.tasks.update_one(query, {'$set': {'response': response,
            'goal_verification_lease_until': datetime.utcnow()+timedelta(seconds=30), 'updated_at': datetime.utcnow()}})
        if saved.matched_count != 1:
            raise HTTPException(409, '任务状态已变化，旧核验答案已丢弃。')
        await engine.verify_completed_execution(execution.id, actor['tenant_id'], actor['member_id'], actor['token'])
        return self.public(await self.get(task_id, actor))

    @staticmethod
    def can_continue(record):
        if record['status'] == 'awaiting_verification' and record.get('recovery', {}).get('action') == 'goal_incomplete':
            try:
                review = GoalCoverageReview.model_validate(record.get('response', {}).get('goalReview'))
            except ValueError:
                return False
            return (not record.get('cancel_requested') and not review.covered and bool(review.missing_requirements)
                and not review.unrequested_steps and bool(record.get('execution_id'))
                and record.get('automatic_goal_source_execution_id') != record['execution_id']
                and record.get('repair_count', 0) < 2)
        if record.get('goal_verification_active') and record['status'] in {'verifying', 'running'}:
            lease = record.get('goal_verification_lease_until')
        elif record['status'] == 'created':
            lease = record['created_at'] + timedelta(seconds=120)
        elif record['status'] in {'running', 'cancelling'} and record.get('execution_status') == 'queued' and not record.get('execution_generation'):
            lease = record.get('execution_reservation_until')
        elif record['status'] == 'awaiting_confirmation' and record.get('recovery', {}).get('action') == 'continuing_reads':
            lease = record.get('automatic_execution_lease_until')
        elif record['status'] in {'planning', 'recovering'}:
            lease = record.get('planning_lease_until') if record['status'] == 'planning' else record.get('recovery_lease_until')
        else:
            return False
        return lease is not None and lease <= datetime.utcnow()

    async def continue_task(self, task_id, revision, actor, planner, engine):
        record = await self.get(task_id, actor)
        if record['revision'] != revision or not self.can_continue(record) or (record.get('cancel_requested') and record['status'] != 'cancelling'):
            raise HTTPException(409, '当前任务仍在处理或版本已更新，请先读取最新状态。')
        if record.get('goal_verification_active'):
            return await self.reverify(task_id, revision, actor, planner, engine, recovery=True)
        if record['status'] == 'awaiting_verification':
            review = GoalCoverageReview.model_validate(record['response']['goalReview'])
            claimed = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision,
                status='awaiting_verification', cancel_requested={'$ne': True},
                automatic_goal_source_execution_id={'$ne': record['execution_id']}), {'$set': {
                    'status': 'recovering', 'recovery_lease_until': datetime.utcnow()+timedelta(seconds=60),
                    'automatic_goal_source_execution_id': record['execution_id'],
                    'goal_completion_requirements': review.missing_requirements,
                    'recovery': {'action': 'evaluating_goal', 'message': task_text('supplement', detect_language(record['goal']))},
                    'updated_at': datetime.utcnow()}})
            if claimed.matched_count != 1:
                raise HTTPException(409, '目标补规划已被领取，请读取最新进度。')
            execution = await self.repository.get_execution(record['execution_id'],
                tenant_id=actor['tenant_id'], user_id=actor['member_id'])
            if not execution or execution.task_id != task_id:
                raise HTTPException(409, '原执行无法安全恢复。')
            await self.automatic_repair(execution, actor, planner, engine)
        elif record['status'] == 'created':
            response = TaskPlanResponse(type='planning_failed', confidence=0,
                assistantMessage=task_text('saved', detect_language(record['goal'])))
            updated = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision, status='created'),
                {'$set': {'status': 'failed', 'revision': revision+1, 'response': response.model_dump(by_alias=True),
                          'updated_at': datetime.utcnow()}})
            if updated.matched_count != 1:
                raise HTTPException(409, 'Task changed before recovery')
        elif record['status'] in {'running', 'cancelling'}:
            await self.execute(task_id, record['confirmed_revision'], actor, engine, record['execution_timeout'],
                               cancelled_reservation=record['status'] == 'cancelling')
        elif record['status'] == 'awaiting_confirmation':
            if record.get('repair_source_execution_id'):
                source = await self.repository.get_execution(record['repair_source_execution_id'],
                    tenant_id=actor['tenant_id'], user_id=actor['member_id'])
                if not source or source.task_id != task_id:
                    raise HTTPException(409, 'Repair source could not be recovered')
                snapshot = repair_snapshot(source, await self.repository.get_steps(source.id), self.mcp_registry,
                    allow_goal_completion=bool(record.get('goal_completion_requirements')))
                suffix = record['response']['plan'][len(snapshot['prefix']):]
            else:
                suffix = record['response']['plan']
            if not suffix or not all(read_only_command(step['command'], self.mcp_registry, params=step.get('params')) for step in suffix):
                raise HTTPException(409, '该方案需要用户确认，不能自动执行。')
            await self.execute(task_id, revision, actor, engine, record['execution_timeout'])
        elif record['status'] == 'planning':
            response = TaskPlanResponse(type='planning_failed', confidence=0,
                assistantMessage=task_text('interrupted', detect_language(record['goal'])))
            updated = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision, status='planning',
                planning_lease_until=record['planning_lease_until']), {'$set': {'status': 'failed', 'revision': revision+1,
                    'response': response.model_dump(by_alias=True), 'updated_at': datetime.utcnow(),
                    'recovery': {'action': 'stopped', 'reason': 'planning_interrupted', 'message': response.assistant_message}}})
            if updated.matched_count != 1:
                raise HTTPException(409, 'Task changed before recovery')
        else:
            claimed = await self.tasks.update_one(dict(self.scope(task_id, actor), revision=revision, status='recovering',
                recovery_lease_until=record['recovery_lease_until']), {'$set': {
                    'recovery_lease_until': datetime.utcnow()+timedelta(seconds=60)}})
            if claimed.matched_count != 1:
                raise HTTPException(409, 'Task recovery was claimed by another request')
            execution = await self.repository.get_execution(record['execution_id'],
                tenant_id=actor['tenant_id'], user_id=actor['member_id'])
            if not execution or execution.task_id != task_id:
                raise HTTPException(409, 'Task execution could not be recovered')
            await self.automatic_repair(execution, actor, planner, engine)
        return self.public(await self.get(task_id, actor))
