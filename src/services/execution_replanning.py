"""Safety rules for a successor plan that reuses persisted completed work."""
from copy import deepcopy
import re

from fastapi import HTTPException
from src.services.membership_outcomes import describe_effect, describe_mcp_effect
from src.models.models import GoalCoverageReview


def read_only_command(command, registry=None, *, params=None):
    if command == 'MCP.membership.manage_auth_session':
        return isinstance(params, dict) and params.get('action') == 'check_authz'
    if command in {'POST /v2/authz/check', 'POST /v2/permissions/check', 'INTERNAL.lookup_member_by_name'} or re.match(r'^(GET|HEAD|OPTIONS) /', command):
        return True
    parts = command.split('.')
    if len(parts) != 3 or parts[0] != 'MCP' or registry is None:
        return False
    tags = set((registry.get_tool_info(parts[1], parts[2]) or {}).get('tags', []))
    return bool(tags & {'lookup', 'list', 'search', 'read'}) and not bool(tags & {
        'create', 'update', 'delete', 'assign', 'grant', 'revoke', 'management', 'security', 'dangerous_tool'})


def _denied_resource_read(execution, steps):
    if (execution.status != 'partial_failed' or execution.unknown_steps or len(steps) != 2
            or steps[0].command != 'POST /v2/resources' or steps[0].status != 'success'
            or steps[1].command != 'GET /api/v1/resources/{systemCode}' or steps[1].status != 'failed'
            or steps[1].failure.get('status') != 403):
        return None
    created = steps[0].response_data
    if not isinstance(created, dict) or not created.get('id') or created.get('tenant_id') != execution.tenant_id:
        return None
    code = created.get('system_code')
    write, read = (row.get('params', {}) for row in execution.original_plan)
    if (not isinstance(code, str) or not code.strip()
            or write.get('headers') != {'X-Tenant-ID': execution.tenant_id}
            or write.get('body', {}).get('system_code') != code
            or read != {'path': {'systemCode': code}}):
        return None
    return {'headers': {'X-Tenant-ID': execution.tenant_id}, 'query': {'system_code': code}}


def validate_resource_suffix(snapshot, suffix):
    params = snapshot.get('resource_readback')
    if params and (len(suffix) != 1 or suffix[0].get('command') != 'GET /v2/resources'
                   or suffix[0].get('params') != params):
        raise ValueError('只能在当前租户按创建成功的资源系统代码查回一次。')


def repair_snapshot(execution, steps, registry=None, *, allow_goal_completion=False):
    if execution.cancel_requested or (execution.status not in {'failed', 'partial_failed'}
            and not (allow_goal_completion and execution.status == 'completed')):
        raise HTTPException(409, '当前执行尚不能安全改计划，请先完成恢复或结果核对。')
    steps = sorted(steps, key=lambda step: step.step_number)
    if len(steps) != len(execution.original_plan) or [step.step_number for step in steps] != list(range(1, len(steps) + 1)):
        raise HTTPException(409, '步骤记录不完整，不能安全改计划。')
    resource_readback = _denied_resource_read(execution, steps)
    prefix = []
    for definition, step in zip(execution.original_plan, steps):
        if definition.get('command') != step.command:
            raise HTTPException(409, '步骤记录与原计划不一致。')
        if step.status == 'success':
            if len(prefix) != step.step_number - 1 or step.rollback_status:
                raise HTTPException(409, '已完成结果不能安全复用，请先核查执行记录。')
            prefix.append(deepcopy(definition))
        elif step.status not in {'failed', 'skipped', 'pending'}:
            raise HTTPException(409, '存在未知操作结果，请先核对，不能重做任务。')
        elif step.failure.get('status') in {401, 403} and not resource_readback:
            raise HTTPException(409, '当前身份权限不足，请处理授权后再继续。')
        elif not read_only_command(step.command, registry) and step.dispatched is not False:
            raise HTTPException(409, '存在未确认的写入结果，请先核对。')
    goal_completion = execution.status == 'completed'
    if goal_completion and (len(prefix) != len(steps) or not steps or execution.verification.get('goal', {}).get('status') == 'verified'):
        raise HTTPException(409, '只有完整成功且目标仍未完成的执行可补规划。')
    if len(prefix) == len(steps) and not goal_completion:
        raise HTTPException(409, '已执行的任务应核验结果，无需重新执行。')
    return {'resource_readback': resource_readback, 'source_execution_id': execution.id, 'prefix': prefix, 'goal_completion': goal_completion,
            'completed_steps': [step.model_dump(include={'step_number', 'command', 'description', 'status',
                'response_data', 'result_content'}) for step in steps[:len(prefix)]],
            'remaining': deepcopy(execution.original_plan[len(prefix):]),
            'failures': [{'step_number': step.step_number, 'status': step.status, 'failure': step.failure,
                          'error_message': step.error_message} for step in steps[len(prefix):]]}


def operation(command):
    return {'MCP.membership.create_member': 'POST /v2/members',
            'MCP.membership.create_org': 'POST /v2/orgs',
            'MCP.membership.create_role': 'POST /v2/roles',
            'MCP.membership.assign_role': 'POST /v2/members/{id}/roles',
            'MCP.membership.assign_member_to_org': 'POST /v2/members/{id}/orgs'}.get(command, command)


def effect_for(definition):
    command, params = definition['command'], definition.get('params', {})
    if command.startswith('MCP.membership.'):
        flat = dict(params)
        for key in ('body', 'query', 'path'):
            flat.update(params.get(key, {}))
            flat.pop(key, None)
        return describe_mcp_effect(command, flat)
    return describe_effect(command, params)


def distinct_writes(left, right):
    old, new = effect_for(left), effect_for(right)
    if not old or not new or old['kind'] != new['kind']:
        return False
    if old['kind'] == 'member':
        return all(old['expected'].get(key) and new['expected'].get(key) and
                   old['expected'][key] != new['expected'][key] for key in ('username', 'email'))
    if old['kind'] in {'organization', 'role'}:
        old_name, new_name = old['expected']['name'].strip().casefold(), new['expected']['name'].strip().casefold()
        return old_name != new_name or (old['kind'] == 'organization' and old['expected']['parentId'] != new['expected']['parentId'])
    return (old.get('member_id'), old.get('target_id')) != (new.get('member_id'), new.get('target_id'))


def repaired_plan(snapshot, suffix, registry=None, goal_review=None):
    if not suffix:
        raise ValueError('尚未形成剩余工作的可执行方案，请补充业务资料。')
    validate_resource_suffix(snapshot, suffix)
    goal_completion = snapshot.get('goal_completion', False)
    if goal_completion:
        try:
            review = GoalCoverageReview.model_validate(goal_review)
        except ValueError:
            raise ValueError('剩余方案尚未通过原目标复核，请先补齐方案。')
        positions = {index for item in review.requirements for index in item.steps}
        if not review.covered or positions != set(range(1, len(snapshot['prefix'])+len(suffix)+1)):
            raise ValueError('剩余方案必须通过完整原目标复核，才能交给用户确认。')
    permitted = {operation(step['command']) for step in snapshot['remaining']
                 if not read_only_command(step['command'], registry)}
    for step in suffix:
        if read_only_command(step['command'], registry):
            continue
        key = operation(step['command'])
        if key not in permitted and not goal_completion:
            raise ValueError('新方案增加了原剩余任务之外的写入操作，需要重新明确业务范围。')
        for completed in snapshot['prefix']:
            if operation(completed['command']) == key and not distinct_writes(completed, step):
                raise ValueError('新方案可能重复已完成的写入，已停止，请明确剩余操作目标。')
    plan = deepcopy(snapshot['prefix']) + deepcopy(suffix)
    for number, step in enumerate(plan, 1):
        step['step'] = number
    return plan


def automatic_recovery_decision(execution, steps, task, registry=None):
    """Known safety and budget rules stay deterministic; the planner handles meaning."""
    import hashlib
    import json
    if execution.cancel_requested or task.get('cancel_requested'):
        return {'action': 'stopped', 'reason': 'cancelled', 'message': '取消已登记，系统不会继续自动调整。'}
    if execution.unknown_steps or execution.status == 'needs_review':
        return {'action': 'stopped', 'reason': 'unknown_outcome', 'message': '操作结果尚未明确，请先核对实际结果。'}
    if any(step.failure.get('status') in {401, 403} for step in steps):
        return {'action': 'stopped', 'reason': 'permission', 'message': '当前身份无法完成操作，请处理登录或授权。'}
    if execution.attempts >= 3 or task.get('repair_count', 0) >= 2:
        return {'action': 'stopped', 'reason': 'budget', 'message': '已达到自动恢复预算，系统已停止，请检查未完成事项。'}
    goal_completion = (execution.status == 'completed' and bool(task.get('goal_completion_requirements'))
        and task.get('automatic_goal_source_execution_id') == execution.id)
    try:
        repair_snapshot(execution, steps, registry, allow_goal_completion=goal_completion)
    except HTTPException as error:
        return {'action': 'stopped', 'reason': 'unsafe', 'message': error.detail}
    evidence = [(execution.original_plan[step.step_number - 1], step.failure)
                for step in steps if step.status == 'failed']
    if goal_completion:
        evidence = ['goal_completion', task['goal_completion_requirements']]
    fingerprint = hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()
    if task.get('automatic_failure_fingerprint') == fingerprint and task.get('automatic_source_execution_id') != execution.id:
        return {'action': 'stopped', 'reason': 'repeated_failure', 'message': '调整后仍出现同一失败，系统已停止重复尝试。'}
    return {'action': 'replanning', 'fingerprint': fingerprint,
            'message': '正在保留完成结果，调整剩余方案。'}
