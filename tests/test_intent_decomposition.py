import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.models.models import TaskRequest
from src.services.planning_engine import PlanningEngine


@pytest.mark.asyncio
async def test_decomposition_preserves_explicit_constraints_and_order_before_retrieval():
    goal = ('在已有部门16创建模拟成员alice，不设置密码，分配已有角色20；'
            '先查重和核对部门角色，最后读回成员、归属和角色；'
            '不新建部门、角色或权限，不删除任何对象。')
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'intents': [
            {'id': 'member', 'module': 'member', 'description': '查重并创建成员alice', 'depends_on': []},
            {'id': 'org', 'module': 'org', 'description': '核对并关联已有部门16', 'depends_on': ['member']},
            {'id': 'role', 'module': 'role', 'description': '核对并分配已有角色20', 'depends_on': ['member', 'org']},
        ]}, ensure_ascii=False))
    result = await engine._decompose_business_intents(TaskRequest(goal=goal), None)
    assert [intent['module'] for intent in result] == ['member', 'org', 'role']
    assert result[2]['depends_on'] == ['member', 'org']
    messages = engine._generate_plan_response.await_args.kwargs['messages']
    assert goal in messages[-1]['content']


@pytest.mark.asyncio
@pytest.mark.parametrize('intents', [
    [],
    [{'id': 'a', 'module': 'member', 'description': 'create', 'depends_on': ['missing']}],
    [{'id': 'a', 'module': 'member', 'description': 'create', 'depends_on': ['a']}],
    [{'id': 'a', 'module': 'member', 'description': 'create', 'depends_on': []},
     {'id': 'a', 'module': 'role', 'description': 'assign', 'depends_on': []}],
])
async def test_invalid_decomposition_stops_before_retrieval(intents):
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'intents': intents}))
    with pytest.raises(HTTPException) as error:
        await engine._decompose_business_intents(TaskRequest(goal='Create member and assign role'), None)
    assert error.value.status_code == 502


@pytest.mark.asyncio
async def test_all_membership_domains_and_repeated_entities_are_supported():
    intents = [
        {'id': f'{module}-{i}', 'module': module, 'description': f'{module} object {i}', 'depends_on': []}
        for i, module in enumerate(['member', 'member', 'org', 'role', 'resource', 'permission'])
    ]
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'intents': intents}))
    result = await engine._decompose_business_intents(TaskRequest(goal='Manage members, org, roles, resources and permissions'), None)
    assert result == intents
    assert len([intent for intent in result if intent['module'] == 'member']) == 2


@pytest.mark.asyncio
async def test_planning_entry_splits_before_any_command_retrieval():
    from types import SimpleNamespace
    retriever = SimpleNamespace(retrieve=AsyncMock(side_effect=RuntimeError('stop before provider')))
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._review_intent_inventory = AsyncMock()
    engine._decompose_business_intents = AsyncMock(return_value=[
        {'id': 'resource', 'module': 'resource', 'description': '查询资源', 'depends_on': []},
        {'id': 'permission', 'module': 'permission', 'description': '查询权限', 'depends_on': ['resource']},
    ])
    engine._command_search_queries = AsyncMock(return_value=['查询资源'])
    request = TaskRequest(goal='查询资源及其权限', context={'includeSystemState': False})
    with pytest.raises(RuntimeError):
        await engine._plan_task(request, 7, '19', 'fixture', skill={'text': 'membership', 'reference': {}})
    engine._decompose_business_intents.assert_awaited_once_with(request, {'text': 'membership', 'reference': {}})
    assert retriever.retrieve.await_args.kwargs['goal'] != request.goal


@pytest.mark.asyncio
async def test_each_intent_uses_its_own_commands_and_global_step_references():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'confidence': 1, 'plan': [{'description': '创建成员', 'command': 'POST /v2/members', 'params': {'body': {'username': 'alice'}}}]}),
        json.dumps({'confidence': .9, 'plan': [{'description': '加入部门', 'command': 'POST /v2/members/{id}/orgs', 'params': {'path': {'id': '$.steps[0].response.id'}, 'body': {'org_id': 16}}}]}),
    ])
    result = await engine._plan_each_intent([
        ({'id': 'member', 'description': '创建成员alice，不设置密码', 'depends_on': []}, [{'command': 'POST /v2/members'}]),
        ({'id': 'org', 'description': '放入已有部门16，不新建部门', 'depends_on': ['member']}, [{'command': 'POST /v2/members/{id}/orgs'}]),
    ], 7, TaskRequest(goal='创建alice并加入部门16'), None)
    assert [row['step'] for row in result['plan']] == [1, 2]
    assert result['plan'][1]['params']['path']['id'] == '$.steps[0].response.id'
    calls = engine._generate_plan_response.await_args_list
    assert '不设置密码' in str(calls[0].kwargs['messages'])
    assert '不新建部门' in str(calls[1].kwargs['messages'])
    assert 'POST /v2/members/{id}/orgs' not in str(calls[0].kwargs['messages'])


@pytest.mark.asyncio
async def test_intent_draft_rejects_unretrieved_command_and_future_reference():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'confidence': 1, 'plan': [{'description': 'bad', 'command': 'DELETE /v2/roles/1', 'params': {}}]}))
    with pytest.raises(ValueError):
        await engine._plan_each_intent([({'id': 'role', 'description': '查询角色', 'depends_on': []}, [{'command': 'GET /v2/roles'}])], 7, TaskRequest(goal='查询角色'), None)
    assert engine._generate_plan_response.await_count == 2
    engine._generate_plan_response.return_value = json.dumps({
        'confidence': 1, 'plan': [{'description': 'bad', 'command': 'GET /v2/roles', 'params': {'id': '$.steps[0].response.id'}}]})
    with pytest.raises(ValueError):
        await engine._plan_each_intent([({'id': 'role', 'description': '查询角色', 'depends_on': []}, [{'command': 'GET /v2/roles'}])], 7, TaskRequest(goal='查询角色'), None)


@pytest.mark.asyncio
async def test_actual_planner_uses_separate_intents_and_returns_existing_plan_format():
    from types import SimpleNamespace
    from src.models.models import GoalCoverageReview
    engine = PlanningEngine(None, command_retriever=SimpleNamespace(retrieve=AsyncMock()))
    engine._review_intent_inventory = AsyncMock()
    engine._decompose_business_intents = AsyncMock(return_value=[
        {'id': 'resource', 'module': 'resource', 'description': '查询资源R', 'depends_on': []},
        {'id': 'permission', 'module': 'permission', 'description': '查询资源R的权限', 'depends_on': ['resource']},
    ])
    engine._command_search_queries = AsyncMock(side_effect=lambda goal, *_: [goal])
    async def retrieve(**kwargs):
        command = 'GET /v2/resources' if kwargs['goal'] == '查询资源R' else 'GET /v2/permissions'
        row = {'command': command, 'description': 'read'}
        return {'prompt_candidates': [row], 'raw_candidates': [row], 'diagnostics': {}}
    engine.command_retriever.retrieve.side_effect = retrieve
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'confidence': 1, 'plan': [{'description': '查询资源R', 'command': 'GET /v2/resources', 'params': {}}]}),
        json.dumps({'confidence': 1, 'plan': [{'description': '查询权限', 'command': 'GET /v2/permissions', 'params': {}}]}),
    ])
    engine._get_existing_orgs = AsyncMock(return_value=[])
    review = GoalCoverageReview(covered=True, requirements=[{'requirement': '查询资源与权限', 'verification_kind': 'query', 'steps': [1, 2]}])
    async def coverage(request, steps, tenant_id, user_id, auth_token, **kwargs):
        assert (tenant_id, user_id, auth_token) == (7, '19', 'fixture')
        assert request.goal == '查询资源R及其权限，不修改数据'
        return steps, review, None
    engine._review_intent_slices = AsyncMock(return_value=review)
    result = await engine._plan_task(TaskRequest(goal='查询资源R及其权限，不修改数据',
        context={'includeSystemState': False}), 7, '19', 'fixture', skill={'text': 'membership', 'reference': {}})
    assert result.type == 'plan_ready'
    assert [step.command for step in result.plan] == ['GET /v2/resources', 'GET /v2/permissions']
    assert [call.kwargs['goal'] for call in engine.command_retriever.retrieve.await_args_list] == ['查询资源R', '查询资源R的权限']
    assert all(call.kwargs['tenant_id'] == 7 and call.kwargs['user_id'] == '19'
               for call in engine.command_retriever.retrieve.await_args_list)


@pytest.mark.asyncio
async def test_missing_business_information_asks_before_retrieval():
    from types import SimpleNamespace
    retriever = SimpleNamespace(retrieve=AsyncMock())
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._review_intent_inventory = AsyncMock()
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'question': '请选择目标部门'}))
    result = await engine._plan_task(TaskRequest(goal='把成员加入部门'), 7, '19', 'fixture',
                                     skill={'text': 'membership', 'reference': {}})
    assert result.type == 'clarification_needed'
    assert result.question == '请选择目标部门'
    retriever.retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_command_publication_change_aborts_before_plan_generation():
    from types import SimpleNamespace
    library = SimpleNamespace(state=AsyncMock(side_effect=[
        {'sync_status': 'synced', 'publication_id': 'a', 'revision': 1},
        {'sync_status': 'synced', 'publication_id': 'b', 'revision': 2},
    ]))
    row = {'command': 'GET /v2/resources'}
    retriever = SimpleNamespace(system_library=library, retrieve=AsyncMock(return_value={
        'prompt_candidates': [row], 'raw_candidates': [row], 'diagnostics': {}}))
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._review_intent_inventory = AsyncMock()
    engine._decompose_business_intents = AsyncMock(return_value=[
        {'id': 'r', 'module': 'resource', 'description': '查询资源', 'depends_on': []}])
    engine._command_search_queries = AsyncMock(return_value=['查询资源'])
    engine._generate_plan_response = AsyncMock()
    with pytest.raises(RuntimeError, match='changed during intent retrieval'):
        await engine._plan_task(TaskRequest(goal='查询资源'), 7, '19', 'fixture',
                                skill={'text': 'membership', 'reference': {}})
    engine._generate_plan_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_prior_parameters_are_not_exposed_to_later_model_calls():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'confidence': 1, 'plan': [{'description': '创建成员', 'command': 'POST /v2/members',
            'params': {'body': {'password': 'sensitive-fixture'}}}]}),
        json.dumps({'confidence': 1, 'plan': [{'description': '查询成员', 'command': 'GET /v2/members/{id}',
            'params': {'path': {'id': '$.steps[0].response.id'}}}]}),
    ])
    intents = [
        ({'id': 'a', 'description': '创建成员', 'depends_on': []}, [{'command': 'POST /v2/members'}]),
        ({'id': 'b', 'description': '查询成员', 'depends_on': ['a']}, [{'command': 'GET /v2/members/{id}'}]),
    ]
    await engine._plan_each_intent(intents, 7, TaskRequest(goal='创建并查询'), None)
    assert 'sensitive-fixture' not in str(engine._generate_plan_response.await_args_list[1].kwargs['messages'])


@pytest.mark.asyncio
async def test_intent_cannot_reference_an_unrelated_prior_result():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'confidence': 1, 'plan': [{'description': 'read A', 'command': 'GET /a', 'params': {}}]}),
        json.dumps({'confidence': 1, 'plan': [{'description': 'read B', 'command': 'GET /b',
                                               'params': {'id': '$.steps[0].response.id'}}]}),
        json.dumps({'plan': [{'description': 'retry B', 'command': 'GET /b',
                              'params': {'id': '$.steps[0].response.id'}}]}),
    ])
    batches = [({'id': 'a', 'description': 'A', 'depends_on': []}, [{'command': 'GET /a'}]),
               ({'id': 'b', 'description': 'B', 'depends_on': []}, [{'command': 'GET /b'}])]
    with pytest.raises(ValueError, match='unrelated'):
        await engine._plan_each_intent(batches, 7, TaskRequest(goal='A and B'), None)
    assert engine._generate_plan_response.await_count == 3


@pytest.mark.asyncio
async def test_global_constraints_reach_each_intent_planning_call():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'global_constraints': ['do not set password', 'do not delete'], 'intents': [
            {'id': 'm', 'module': 'member', 'description': 'create member', 'depends_on': []},
            {'id': 'r', 'module': 'role', 'description': 'assign role', 'depends_on': ['m']}]}),
        json.dumps({'confidence': 1, 'plan': [{'description': 'create', 'command': 'POST /members', 'params': {}}]}),
        json.dumps({'confidence': 1, 'plan': [{'description': 'assign', 'command': 'POST /roles', 'params': {}}]}),
    ])
    request = TaskRequest(goal='Create member and assign role; no password and no deletion')
    intents = await engine._decompose_business_intents(request, None)
    await engine._plan_each_intent([(intents[0], [{'command': 'POST /members'}]),
                                    (intents[1], [{'command': 'POST /roles'}])], 7, request, None)
    for call in engine._generate_plan_response.await_args_list[1:]:
        content = str(call.kwargs['messages'])
        assert 'do not set password' in content and 'do not delete' in content


def test_required_parameters_types_and_reference_values_follow_contract():
    from src.models.models import PlanStep
    contract = {'parameters': [
        {'name': 'id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}},
        {'name': 'status', 'in': 'body', 'required': True, 'schema': {'type': 'string', 'enum': ['active']}},
    ]}
    def check(params):
        PlanningEngine._validate_intent_parameters(PlanStep(step=1, description='update', command='PATCH /x/{id}', params=params), contract)
    check({'path': {'id': '$.steps[0].response.id'}, 'body': {'status': 'active'}})
    with pytest.raises(ValueError, match='missing'):
        check({'body': {'status': 'active'}})
    with pytest.raises(ValueError, match='type'):
        check({'path': {'id': True}, 'body': {'status': 'active'}})
    with pytest.raises(ValueError, match='value'):
        check({'path': {'id': 2}, 'body': {'status': 'inactive'}})


@pytest.mark.asyncio
async def test_final_review_cannot_introduce_ungrounded_command():
    from types import SimpleNamespace
    from src.models.models import GoalCoverageReview, PlanStep
    row = {'command': 'GET /v2/resources'}
    engine = PlanningEngine(None, command_retriever=SimpleNamespace(retrieve=AsyncMock(return_value={
        'raw_candidates': [row], 'prompt_candidates': [row], 'diagnostics': {}})))
    engine._decompose_business_intents = AsyncMock(return_value=[
        {'id': 'r', 'module': 'resource', 'description': '查询资源', 'depends_on': []}])
    engine._command_search_queries = AsyncMock(return_value=['查询资源'])
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'confidence': 1, 'plan': [
        {'description': '查询', 'command': 'GET /v2/resources', 'params': {}}]}))
    engine._get_existing_orgs = AsyncMock(return_value=[])
    review = GoalCoverageReview(covered=True, requirements=[{'requirement': 'query', 'steps': [1]}])
    engine._review_intent_inventory = AsyncMock()
    engine._plan_each_intent = AsyncMock(return_value={'confidence': 1, 'question': None, 'plan': [
        {'step': 1, 'description': 'unrequested', 'command': 'DELETE /v2/resources/{id}', 'params': {}}],
        'intent_spans': [{'start': 0, 'end': 1}]})
    engine._review_intent_slices = AsyncMock(return_value=review)
    result = await engine._plan_task(TaskRequest(goal='只查询资源', context={'includeSystemState': False}),
                                     7, '19', 'fixture', skill={'text': 'membership', 'reference': {}})
    assert result.type == 'planning_failed'
    assert not result.plan


@pytest.mark.asyncio
@pytest.mark.parametrize(('module', 'command'), [
    ('member', 'GET /v2/members'), ('org', 'GET /v2/orgs'), ('role', 'GET /v2/roles'),
    ('resource', 'GET /v2/resources'), ('permission', 'GET /v2/permissions'),
])
async def test_each_membership_domain_can_generate_an_independent_plan(module, command):
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'confidence': 1, 'plan': [
        {'description': '查询', 'command': command, 'params': {}}]}))
    intent = {'id': module, 'module': module, 'description': '只查询 ' + module, 'depends_on': [],
              'global_constraints': ['只读，不修改']}
    result = await engine._plan_each_intent([(intent, [{'command': command}])], 7, TaskRequest(goal='只查询'), None)
    assert result['plan'][0]['command'] == command
    assert '只读，不修改' in str(engine._generate_plan_response.await_args.kwargs['messages'])


@pytest.mark.asyncio
async def test_decomposition_has_no_fixed_three_or_fifty_intent_limit():
    intents = [{'id': str(i), 'module': 'member', 'description': f'member {i}', 'depends_on': []}
               for i in range(60)]
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'intents': intents}))
    result = await engine._decompose_business_intents(TaskRequest(goal='Plan a company roster'), None)
    assert len(result) == 60


@pytest.mark.asyncio
async def test_member_setup_keeps_all_prechecks_before_any_write():
    from types import SimpleNamespace
    from src.models.models import GoalCoverageReview
    order = [
        ('member_check', 'member', '查重成员', [], 'GET /v2/members', {}),
        ('org_check', 'org', '核对已有部门16', [], 'GET /v2/orgs/{id}', {'path': {'id': 16}}),
        ('role_check', 'role', '核对已有角色20', [], 'GET /v2/roles/{id}', {'path': {'id': 20}}),
        ('create', 'member', '创建成员alice', ['member_check', 'org_check', 'role_check'], 'POST /v2/members',
         {'body': {'username': 'alice', 'email': 'alice@example.invalid'}}),
        ('activate', 'member', '激活成员', ['create'], 'POST /v2/members/{id}/activate',
         {'path': {'id': '$.steps[3].response.id'}}),
        ('affiliate', 'org', '设部门16主归属', ['activate', 'org_check'], 'POST /v2/members/{id}/orgs',
         {'path': {'id': '$.steps[3].response.id'}, 'body': {'org_id': 16, 'relation_type': 'primary'}}),
        ('assign', 'role', '分配角色20', ['affiliate', 'role_check'], 'POST /v2/roles/{id}/members',
         {'path': {'id': 20}, 'body': {'memberId': '$.steps[3].response.id'}}),
        ('read_member', 'member', '读回成员', ['create'], 'GET /v2/members/{id}',
         {'path': {'id': '$.steps[3].response.id'}}),
        ('read_org', 'org', '读回归属', ['affiliate'], 'GET /v2/members/{id}/orgs',
         {'path': {'id': '$.steps[3].response.id'}}),
        ('read_role', 'role', '读回角色', ['assign'], 'GET /v2/members/{id}/roles',
         {'path': {'id': '$.steps[3].response.id'}}),
    ]
    intents = [{'id': ident, 'module': module, 'description': description, 'depends_on': deps}
               for ident, module, description, deps, command, params in order]
    constraints = ['不设置密码', '不新增部门、角色或权限', '不删除任何对象']
    answers = [json.dumps({'global_constraints': constraints, 'intents': intents}, ensure_ascii=False)]
    answers.extend(json.dumps({'confidence': 1, 'plan': [{'description': desc, 'command': command, 'params': params}]},
                              ensure_ascii=False) for _, _, desc, _, command, params in order)
    commands = {desc: command for _, _, desc, _, command, _ in order}
    async def retrieve(**kwargs):
        row = {'command': commands[kwargs['goal']]}
        return {'prompt_candidates': [row], 'raw_candidates': [row], 'diagnostics': {}}
    engine = PlanningEngine(None, command_retriever=SimpleNamespace(retrieve=AsyncMock(side_effect=retrieve)))
    engine._review_intent_inventory = AsyncMock()
    engine._command_search_queries = AsyncMock(side_effect=lambda goal, *_: [goal])
    engine._generate_plan_response = AsyncMock(side_effect=answers)
    engine._get_existing_orgs = AsyncMock(return_value=[])
    review = GoalCoverageReview(covered=True, requirements=[{'requirement': '全部目标', 'steps': list(range(1, 11))}])
    async def coverage(request, steps, *_args, **_kwargs):
        return steps, review, None
    engine._review_intent_slices = AsyncMock(return_value=review)
    goal = '在已有部门16创建alice并分配已有角色20；先查重、核对部门角色；不设密码、不新增其他对象、不删除；最终读回。'
    result = await engine._plan_task(TaskRequest(goal=goal, context={'includeSystemState': False}),
                                     7, '19', 'fixture', skill={'text': 'membership', 'reference': {}})
    assert result.type == 'plan_ready'
    assert [step.command for step in result.plan] == [item[4] for item in order]
    assert all(call.kwargs['goal'] == order[i][2] for i, call in enumerate(engine.command_retriever.retrieve.await_args_list))
    for call in engine._generate_plan_response.await_args_list[1:]:
        assert all(item in str(call.kwargs['messages']) for item in constraints)


@pytest.mark.parametrize('bad', ['$.steps[x].response.id', 'prefix $.steps[0].response.id',
                                 '$.steps[0]x', '$.steps[0].response.$.steps[1]'])
def test_malformed_or_embedded_step_reference_is_rejected(bad):
    with pytest.raises(ValueError, match='Invalid step reference'):
        PlanningEngine._intent_references({'body': {'value': bad}})


def test_nested_valid_references_are_collected():
    assert PlanningEngine._intent_references({'body': [{'id': '$.steps[2].response.id'}]}) == [2]


@pytest.mark.asyncio
async def test_coverage_review_is_scoped_and_maps_to_global_step_numbers():
    from src.models.models import PlanStep
    engine = PlanningEngine(None)
    answers = [
        {'covered': True, 'requirements': [{'requirement': '查资源', 'verification_kind': 'query', 'steps': [1]}],
         'missing_requirements': [], 'unrequested_steps': [], 'question': None},
        {'covered': True, 'requirements': [{'requirement': '查权限', 'verification_kind': 'query', 'steps': [2]}],
         'missing_requirements': [], 'unrequested_steps': [], 'question': None},
    ]
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps(x, ensure_ascii=False) for x in answers])
    batches = [
        ({'id': 'r', 'description': '查资源', 'depends_on': []}, [{'command': 'GET /resources'}]),
        ({'id': 'p', 'description': '查权限', 'depends_on': ['r']}, [{'command': 'GET /permissions'}]),
    ]
    steps = [PlanStep(step=1, description='资源', command='GET /resources', params={}),
             PlanStep(step=2, description='权限', command='GET /permissions', params={})]
    review = await engine._review_intent_slices(batches, [{'start': 0, 'end': 1}, {'start': 1, 'end': 2}], steps, None)
    assert review.covered and [item.steps for item in review.requirements] == [[1], [2]]
    first, second = [str(call.kwargs['messages']) for call in engine._generate_plan_response.await_args_list]
    assert 'GET /permissions' not in first
    assert json.loads(engine._generate_plan_response.await_args_list[1].kwargs['messages'][-1]['content'])['dependency_steps'][0]['command'] == 'GET /resources'


@pytest.mark.asyncio
async def test_coverage_review_rejects_other_intents_step():
    from src.models.models import PlanStep
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'covered': True, 'requirements': [{'requirement': 'wrong', 'steps': [2]}],
        'missing_requirements': [], 'unrequested_steps': [], 'question': None}))
    with pytest.raises(ValueError):
        await engine._review_intent_slices(
            [({'id': 'r', 'description': '查资源', 'depends_on': []}, [{'command': 'GET /resources'}])],
            [{'start': 0, 'end': 1}], [PlanStep(step=1, description='资源', command='GET /resources', params={})], None)


@pytest.mark.asyncio
async def test_intent_inventory_review_uses_only_goal_and_intents_not_steps():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'covered': True, 'accounted_intents': ['m', 'o'], 'missing_requirements': [],
        'unrequested_intents': [], 'question': None}))
    engine._extract_intent_details = AsyncMock(return_value={'facts': [], 'missing': []})
    intents = [{'id': 'm', 'module': 'member', 'description': '创建成员', 'depends_on': []},
               {'id': 'o', 'module': 'org', 'description': '关联部门', 'depends_on': ['m']}]
    await engine._review_intent_inventory(TaskRequest(goal='创建成员并关联部门'), intents, None)
    payload = json.loads(engine._generate_plan_response.await_args.kwargs['messages'][-1]['content'])
    assert payload['goal'] == '创建成员并关联部门' and [x['id'] for x in payload['intents']] == ['m', 'o']
    assert 'plan' not in payload and 'contracts' not in payload


@pytest.mark.asyncio
async def test_intent_inventory_unaccounted_after_repair_needs_clarification():
    from src.services.planning_engine import IntentClarification
    engine = PlanningEngine(None)
    intents = [{'id': 'r', 'module': 'resource', 'description': '查资源', 'depends_on': []}]
    incomplete = {'covered': True, 'accounted_intents': [], 'missing_requirements': [],
                  'unrequested_intents': [], 'question': None}
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps(item) for item in (incomplete, {'intents': intents}, incomplete)])
    with pytest.raises(IntentClarification):
        await engine._review_intent_inventory(TaskRequest(goal='查资源'), intents, None)
    assert engine._generate_plan_response.await_count == 3


@pytest.mark.asyncio
async def test_full_planner_reviews_inventory_and_each_intent_without_full_plan_prompt():
    from types import SimpleNamespace
    intents = [
        {'id': 'r', 'module': 'resource', 'description': '查询资源R', 'depends_on': []},
        {'id': 'p', 'module': 'permission', 'description': '查询资源R权限', 'depends_on': ['r']},
    ]
    answers = [
        {'intents': intents, 'global_constraints': ['只读，不修改']},
        {'covered': True, 'accounted_intents': ['r', 'p'], 'missing_requirements': [], 'unrequested_intents': [], 'question': None},
        {'consistent': True, 'passages': [1], 'missing': []},
        {'conflicts': [], 'unsupported': []},
        {'consistent': True, 'passages': [2], 'missing': []},
        {'conflicts': [], 'unsupported': []},
        {'confidence': 1, 'plan': [{'description': '查资源', 'command': 'GET /resources', 'params': {}}]},
        {'confidence': 1, 'plan': [{'description': '查权限', 'command': 'GET /permissions', 'params': {}}]},
        {'covered': True, 'requirements': [{'requirement': '查资源', 'verification_kind': 'query', 'steps': [1]}],
         'missing_requirements': [], 'unrequested_steps': [], 'question': None},
        {'covered': True, 'requirements': [{'requirement': '查权限', 'verification_kind': 'query', 'steps': [2]}],
         'missing_requirements': [], 'unrequested_steps': [], 'question': None},
    ]
    async def retrieve(**kwargs):
        command = 'GET /resources' if kwargs['goal'] == '查询资源R' else 'GET /permissions'
        row = {'command': command, 'parameters': []}
        return {'raw_candidates': [row], 'prompt_candidates': [row], 'diagnostics': {}}
    engine = PlanningEngine(None, command_retriever=SimpleNamespace(retrieve=AsyncMock(side_effect=retrieve)))
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps(x, ensure_ascii=False) for x in answers])
    engine._command_search_queries = AsyncMock(side_effect=lambda goal, *_: [goal])
    engine._select_retrieved_commands = AsyncMock(wraps=engine._select_retrieved_commands)
    engine._get_existing_orgs = AsyncMock(return_value=[])
    engine._ensure_goal_coverage = AsyncMock(side_effect=AssertionError('whole-plan review must not run'))
    result = await engine._plan_task(TaskRequest(goal='查询资源R。查询资源R权限，不修改。', context={'includeSystemState': False}),
                                     7, '19', 'fixture', skill={'text': 'membership', 'reference': {}})
    assert engine._select_retrieved_commands.await_count == 2
    assert result.type == 'plan_ready' and result.goal_review.covered
    assert [item.steps for item in result.goal_review.requirements] == [[1], [2]]
    calls = engine._generate_plan_response.await_args_list
    inventory = json.loads(calls[1].kwargs['messages'][-1]['content'])
    assert 'goal' in inventory and 'intents' in inventory and 'plan' not in inventory
    assert inventory['global_constraints'] == ['只读，不修改']
    assert all('global_constraints' not in row for row in inventory['intents'])
    for call, source in zip(calls[6:8], ['查询资源R。', '查询资源R权限，不修改。']):
        payload = json.loads(next(m['content'] for m in call.kwargs['messages'] if m['role'] == 'user'))
        assert [fact['source'] for fact in payload['source_details']['facts']] == [source]
    first_review = json.loads(calls[-2].kwargs['messages'][-1]['content'])
    second_review = json.loads(calls[-1].kwargs['messages'][-1]['content'])
    assert [row['command'] for row in first_review['steps']] == ['GET /resources']
    assert [row['command'] for row in second_review['steps']] == ['GET /permissions']
    assert 'goal' not in first_review and 'goal' not in second_review
    engine._ensure_goal_coverage.assert_not_awaited()
    from src.services.membership_outcomes import evaluate_goal_requirements
    completed = [SimpleNamespace(step_number=step.step, status='success', command=step.command,
                                 request_data=step.params, execution_id='fixture') for step in result.plan]
    verified = evaluate_goal_requirements(result.goal_review.model_dump(), completed, [],
                                          lambda command, **_kwargs: command.startswith('GET '))
    assert verified['status'] == 'verified'
    assert [item['status'] for item in verified['requirements']] == ['query_completed', 'query_completed']


@pytest.mark.asyncio
async def test_missing_intent_stops_before_command_retrieval():
    from types import SimpleNamespace
    retriever = SimpleNamespace(retrieve=AsyncMock())
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'intents': [{'id': 'r', 'module': 'resource', 'description': '查资源', 'depends_on': []}]}),
        json.dumps({'covered': False, 'accounted_intents': ['r'], 'missing_requirements': ['查权限'],
                    'unrequested_intents': [], 'question': None}),
        json.dumps({'intents': [{'id': 'r', 'module': 'resource', 'description': '查资源', 'depends_on': []}]}),
        json.dumps({'covered': False, 'accounted_intents': ['r'], 'missing_requirements': ['查权限'],
                    'unrequested_intents': [], 'question': '还需要查询哪些权限？'}),
    ])
    result = await engine._plan_task(TaskRequest(goal='查资源和权限'), 7, '19', 'fixture',
                                     skill={'text': 'membership', 'reference': {}})
    assert result.type == 'clarification_needed' and result.question == '还需要查询哪些权限？' and not result.plan
    retriever.retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_split_state_readback_still_requires_linked_execution_evidence():
    from types import SimpleNamespace
    from src.models.models import PlanStep
    from src.services.membership_outcomes import evaluate_goal_requirements
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'covered': True, 'requirements': [{'requirement': '创建', 'verification_kind': 'state', 'steps': [1]}],
                    'missing_requirements': [], 'unrequested_steps': [], 'question': None}),
        json.dumps({'covered': True, 'requirements': [{'requirement': '读回状态', 'verification_kind': 'state', 'steps': [2]}],
                    'missing_requirements': [], 'unrequested_steps': [], 'question': None}),
    ])
    batches = [({'id': 'a', 'description': '创建', 'depends_on': []}, [{'command': 'POST /x'}]),
               ({'id': 'b', 'description': '读回状态', 'depends_on': ['a']}, [{'command': 'GET /x/{id}'}])]
    steps = [PlanStep(step=1, description='创建', command='POST /x', params={}),
             PlanStep(step=2, description='读回', command='GET /x/{id}', params={})]
    review = await engine._review_intent_slices(batches, [{'start': 0, 'end': 1}, {'start': 1, 'end': 2}], steps, None)
    completed = [SimpleNamespace(step_number=s.step, status='success', command=s.command,
                                 request_data=s.params, execution_id='fixture') for s in steps]
    readonly = lambda command, **_kwargs: command.startswith('GET ')
    missing = evaluate_goal_requirements(review.model_dump(), completed,
        [{'step': 1, 'status': 'verified'}, {'step': 2, 'status': 'verified'}], readonly)
    assert missing['status'] == 'pending'
    linked = evaluate_goal_requirements(review.model_dump(), completed,
        [{'step': 1, 'status': 'verified'}, {'step': 2, 'status': 'verified', 'evidence_steps': [1]}], readonly)
    assert linked['status'] == 'verified'


@pytest.mark.asyncio
async def test_more_than_fifty_outcomes_are_independently_verified():
    from src.models.models import PlanStep
    engine = PlanningEngine(None)
    answers = [json.dumps({'covered': True, 'requirements': [
        {'requirement': f'outcome {i}', 'verification_kind': 'query', 'steps': [i]}],
        'missing_requirements': [], 'unrequested_steps': [], 'question': None}) for i in range(1, 52)]
    engine._generate_plan_response = AsyncMock(side_effect=answers)
    batches = [({'id': str(i), 'description': f'query {i}', 'depends_on': []},
                [{'command': f'GET /item/{i}'}]) for i in range(1, 52)]
    spans = [{'start': i - 1, 'end': i} for i in range(1, 52)]
    steps = [PlanStep(step=i, description=f'query {i}', command=f'GET /item/{i}', params={})
             for i in range(1, 52)]
    review = await engine._review_intent_slices(batches, spans, steps, None)
    assert len(review.requirements) == 51
    from types import SimpleNamespace
    from src.services.membership_outcomes import evaluate_goal_requirements
    completed = [SimpleNamespace(step_number=i, status='success', command=f'GET /item/{i}') for i in range(1, 52)]
    outcome = evaluate_goal_requirements(review.model_dump(), completed, [], lambda command, params=None: True)
    assert outcome['status'] == 'verified'
    assert len(outcome['requirements']) == 51
    completed[-1].status = 'failed'
    outcome = evaluate_goal_requirements(review.model_dump(), completed, [], lambda command, params=None: True)
    assert outcome['status'] == 'pending'
    assert outcome['requirements'][-1]['status'] == 'pending'

@pytest.mark.asyncio
async def test_first_pass_accepts_whole_goal_without_asking_for_contract_fields():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'intents': [{'id':'member', 'module':'member', 'description':'创建张三', 'depends_on':[]}],
        'unsupported': []}, ensure_ascii=False))
    goal = '创建成员张三。'
    skill = {'text': '## 从自然语言得到业务目标\n\n业务意图指导\n\n## 选择和组合命令\n内部命令', 'reference': {}}
    await engine._decompose_business_intents(TaskRequest(goal=goal), skill)
    messages = engine._generate_plan_response.await_args.kwargs['messages']
    text = str(messages)
    assert goal in text
    assert '业务意图指导' in text and '内部命令' not in text
    assert 'unsupported' in text

@pytest.mark.asyncio
async def test_unsupported_requirement_stops_before_command_retrieval():
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'intents': [{'id':'member', 'module':'member', 'description':'创建张三', 'depends_on':[]}],
        'unsupported': ['订购披萨']}, ensure_ascii=False))
    with pytest.raises(IntentCoverageError):
        await engine._decompose_business_intents(TaskRequest(goal='创建张三并订购披萨'), None)

@pytest.mark.asyncio
async def test_per_intent_details_rejects_wrong_assignment_even_when_inventory_passed():
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'consistent': False, 'facts': [], 'missing': [],
        'reason': '原文将项目咨询实施岗位交给刘洋，而不是李四'}, ensure_ascii=False))
    intent = {'id':'i', 'module':'member', 'description':'李四担任项目咨询实施岗位', 'depends_on':[]}
    with pytest.raises(IntentCoverageError):
        await engine._extract_intent_details(TaskRequest(goal='刘洋担任项目咨询实施岗位。'), intent, None)

@pytest.mark.asyncio
async def test_per_intent_details_rejects_nonexistent_source():
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'consistent': True, 'passages': [2], 'missing': []}, ensure_ascii=False))
    intent = {'id':'i', 'module':'member', 'description':'刘洋担任项目咨询实施岗位', 'depends_on':[]}
    with pytest.raises(IntentCoverageError):
        await engine._extract_intent_details(TaskRequest(goal='刘洋担任项目咨询实施岗位。'), intent, None)

@pytest.mark.asyncio
async def test_per_intent_details_keeps_actual_evidence_and_unknown_fields():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [1], 'missing': ['邮箱未提供']}),
        json.dumps({'conflicts': [], 'unsupported': []}),
    ])
    intent = {'id':'i', 'module':'member', 'description':'创建成员张三', 'depends_on':[]}
    result = await engine._extract_intent_details(TaskRequest(goal='请创建成员张三。'), intent, None)
    assert result['facts'][0]['source'] == '请创建成员张三。'
    assert result['missing'] == ['邮箱未提供']

@pytest.mark.asyncio
async def test_false_positive_inventory_cannot_reach_command_retrieval():
    from types import SimpleNamespace
    retriever = SimpleNamespace(retrieve=AsyncMock())
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'intents':[{'id':'i','module':'member','description':'李四担任项目咨询实施岗位','depends_on':[]}]}),
        json.dumps({'covered':True,'accounted_intents':['i'],'missing_requirements':[],'unrequested_intents':[],'question':None}),
        json.dumps({'consistent':False,'facts':[],'missing':[]}),
        json.dumps({'consistent':False,'passages':[],'missing':[], 'question':'请确认岗位由谁担任？'}),
    ])
    result = await engine._plan_task(TaskRequest(goal='刘洋担任项目咨询实施岗位。'), 7, '19', 'fixture',
                                     skill={'text':'membership','reference':{}})
    assert result.type == 'clarification_needed' and not result.plan
    assert result.question == '请确认岗位由谁担任？'
    assert engine._generate_plan_response.await_count == 4
    retriever.retrieve.assert_not_awaited()

@pytest.mark.asyncio
async def test_per_intent_details_rejects_value_that_changes_quoted_person():
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [1], 'missing': []}),
        json.dumps({'conflicts': [], 'unsupported': ['李四任职缺少依据']}),
    ])
    goal = '刘洋还担任项目咨询实施岗位，这个岗位属于项目部。'
    intent = {'id':'i','module':'member','description':'李四担任项目咨询实施岗位','depends_on':[]}
    with pytest.raises(IntentCoverageError):
        await engine._extract_intent_details(TaskRequest(goal=goal), intent, None)

@pytest.mark.asyncio
async def test_per_intent_details_accepts_grounded_semantic_summary():
    engine = PlanningEngine(None)
    source = '系统开发团队负责人和系统测试团队负责人分别是本团队的主管。'
    intent = {'module': 'role', 'description': '系统开发团队负责人是系统开发团队的主管'}
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [1], 'missing': []}),
        json.dumps({'conflicts': [], 'unsupported': []}),
    ])
    result = await engine._extract_intent_details(TaskRequest(goal=source), intent, None)
    assert result['facts'] == [{'source': source, 'source_index': 0, 'start': 0}]
    assert engine._generate_plan_response.await_count == 2


@pytest.mark.asyncio
async def test_position_requirement_can_be_inferred_from_appointment():
    engine = PlanningEngine(None)
    source = '孙悦担任系统测试团队负责人和系统测试岗位'
    intent = {'module': 'role', 'description': '建立系统测试团队负责人岗位'}
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [1], 'missing': []}),
        json.dumps({'conflicts': [], 'unsupported': []}),
    ])
    result = await engine._extract_intent_details(TaskRequest(goal=source), intent, None)
    assert result['facts'][0]['source'] == source


@pytest.mark.asyncio
async def test_per_intent_details_rejects_wrong_person_despite_real_source():
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    source = '刘洋还担任项目咨询实施岗位，这个岗位属于项目部。'
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [1], 'missing': []}),
        json.dumps({'conflicts': ['任职人员不一致'], 'unsupported': []}),
    ])
    intent = {'id':'i','module':'member','description':'李四担任项目咨询实施岗位','depends_on':[]}
    with pytest.raises(IntentCoverageError):
        await engine._extract_intent_details(TaskRequest(goal=source),intent,None)


@pytest.mark.asyncio
async def test_evidence_preserves_disjoint_sentences_and_user_correction():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [3, 1, 3], 'missing': []}),
        json.dumps({'conflicts': [], 'unsupported': []}),
    ])
    request = TaskRequest(goal='设立小组。预算另议。', conversation_history=[
        {'role': 'assistant', 'content': '需要补充吗？'},
        {'role': 'user', 'content': '小组由小林负责。'},
    ])
    result = await engine._extract_intent_details(request, {'description': '小林负责小组'}, None)
    assert [f['source'] for f in result['facts']] == ['设立小组。', '小组由小林负责。']
    assert result['facts'][1]['source_index'] == 1
    assert '预算另议' not in str(engine._generate_plan_response.await_args.kwargs['messages'])


@pytest.mark.asyncio
async def test_intent_rerank_uses_titles_but_keeps_selected_contract(monkeypatch):
    from src.services.planning_engine import llm_client
    rows = [{'command': 'GET /items', 'summary': '列表', 'description': 'long notes'},
            {'command': 'GET /items/{id}', 'summary': '详情', 'parameters': [{'name': 'id'}]}]
    model = AsyncMock(return_value='{"command_ids":[2]}')
    monkeypatch.setattr(llm_client, 'generate_response', model)
    selected = await PlanningEngine(None)._select_retrieved_commands(
        '查看详情', ['详情'], {'raw_candidates': rows, 'prompt_candidates': rows[:1]}, intent=True)
    assert selected[0] is rows[1]
    payload = json.loads(model.await_args.kwargs['messages'][-1]['content'])
    assert payload['numbered_catalog'] == [[1, 'GET /items', '列表'], [2, 'GET /items/{id}', '详情']]
    assert 'retrieved_catalog' not in payload


@pytest.mark.asyncio
async def test_intent_keeps_matching_readback_within_retrieval_budget(monkeypatch):
    from src.services.planning_engine import llm_client
    rows = [{'command': 'PUT /v2/orgs/{id}/supervisor-role'}, {'command': 'GET /v2/orgs/{id}/supervisor-role'}]
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value='{"command_ids":[1]}'))
    result = await PlanningEngine(None)._select_retrieved_commands(
        '设置负责人', ['设置负责人'], {'raw_candidates': rows, 'prompt_candidates': rows}, intent=True)
    assert result == rows


@pytest.mark.asyncio
async def test_covered_update_without_its_available_readback_is_rejected():
    from src.models.models import PlanStep
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'covered': True, 'requirements': [{'requirement': '设置主管', 'verification_kind': 'state', 'steps': [1]}],
        'missing_requirements': [], 'unrequested_steps': [], 'question': None}))
    contracts = [{'command': 'PUT /v2/orgs/{id}/supervisor-role'}, {'command': 'GET /v2/orgs/{id}/supervisor-role'}]
    batch = [({'id': 'a', 'description': '设置主管', 'depends_on': []}, contracts)]
    steps = [PlanStep(step=1, description='设置主管', command=contracts[0]['command'], params={'path': {'id': 2}})]
    with pytest.raises(ValueError, match='readback'):
        await engine._review_intent_slices(batch, [{'start': 0, 'end': 1}], steps, None)


@pytest.mark.asyncio
async def test_full_selection_retries_instead_of_losing_supervisor_readback(monkeypatch):
    from src.services.planning_engine import llm_client, SUPERVISOR_READ, SUPERVISOR_WRITE
    rows = [{'command': name} for name in (SUPERVISOR_WRITE, 'GET /other', SUPERVISOR_READ)]
    model = AsyncMock(side_effect=['{"command_ids":[1,2]}', '{"command_ids":[1,3]}'])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    selected = await PlanningEngine(None)._select_retrieved_commands(
        '设置主管', ['设置主管'], {'raw_candidates': rows, 'prompt_candidates': rows[:2]}, intent=True)
    assert selected == [rows[0], rows[2]]
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_tree_page_cannot_replace_individual_org_readbacks():
    engine = PlanningEngine(None)
    create, read, tree = ('MCP.membership.' + name for name in ('create_org', 'get_org', 'get_org_hierarchy'))
    commands = [{'command': name} for name in (create, read, tree)]
    draft = [
        {'description': '建立部门', 'command': create, 'params': {'name': '研发部'}},
        {'description': '建立团队', 'command': create, 'params': {'name': '测试组', 'parent_id': '$.steps[0].response.id'}},
        {'description': '查看层级', 'command': tree, 'params': {'org_id': '$.steps[0].response.id'}},
        {'description': '读回部门', 'command': read, 'params': {'org_id': '$.steps[0].response.id'}},
    ]
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'plan': draft}))
    batch = [({'id': 'org', 'description': '设研发部和测试组', 'depends_on': []}, commands)]
    result = await engine._plan_each_intent(batch, 1, TaskRequest(goal='设研发部和测试组'), None)
    assert [s['params']['org_id'] for s in result['plan'] if s['command'] == read] == [
        '$.steps[0].response.id', '$.steps[1].response.id']
    assert result['intent_spans'] == [{'start': 0, 'end': 5}]


@pytest.mark.asyncio
async def test_membership_org_assignment_can_select_explicit_relation_and_read_it_back(monkeypatch):
    from src.services.planning_engine import llm_client
    rows = [{'command': name} for name in ('MCP.membership.assign_member_to_org',
            'POST /v2/members/{id}/orgs', 'GET /v2/members/{id}/orgs')]
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value='{"command_ids":[1]}'))
    selected = await PlanningEngine(None)._select_retrieved_commands(
        '设置主要部门', ['设置归属'], {'raw_candidates': rows, 'prompt_candidates': rows}, intent=True)
    assert {row['command'] for row in selected} == {row['command'] for row in rows}
    rows[0]['input_schema'] = {'properties': {'relation_type': {'enum': ['primary', 'secondary']}}}
    selected = await PlanningEngine(None)._select_retrieved_commands(
        '设置主要部门', ['设置归属'], {'raw_candidates': rows, 'prompt_candidates': rows}, intent=True)
    assert selected == [rows[0], rows[2]]


@pytest.mark.asyncio
async def test_next_result_index_counts_unrelated_steps_without_exposing_them():
    engine = PlanningEngine(None)
    batches = [({'id': name, 'description': name, 'depends_on': deps}, [{'command': 'GET /' + name}])
               for name, deps in [('member', []), ('hidden', []), ('role', ['member'])]]
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'plan': [{'description': row['description'], 'command': commands[0]['command'], 'params': {}}]})
        for row, commands in batches])
    await engine._plan_each_intent(batches, 1, TaskRequest(goal='查询'), None)
    messages = engine._generate_plan_response.await_args.kwargs['messages']
    assert 'GET /hidden' not in str(messages)
    assert 'GET /member' in str(messages)
    assert 'first result_index is 2' in str(messages)


@pytest.mark.asyncio
@pytest.mark.parametrize('empty', [False, True])
async def test_retry_only_invalid_intent_preserves_dependencies_and_step_numbers(empty):
    engine = PlanningEngine(None)

    def draft(*commands):
        return json.dumps({'plan': [{'description': 'step', 'command': cmd, 'params': {}}
                                    for cmd in commands]})

    engine._generate_plan_response = AsyncMock(side_effect=[
        draft('GET /a'), draft() if empty else draft('GET /b', 'GET /a'), draft('GET /b')])
    batches = [({'id': 'a', 'description': 'A', 'depends_on': []}, [{'command': 'GET /a'}]),
               ({'id': 'b', 'description': 'B', 'depends_on': ['a']}, [{'command': 'GET /b'}])]
    result = await engine._plan_each_intent(batches, 7, TaskRequest(goal='A and B'), None)
    assert [(s['step'], s['command']) for s in result['plan']] == [(1, 'GET /a'), (2, 'GET /b')]
    assert result['intent_spans'] == [{'start': 0, 'end': 1}, {'start': 1, 'end': 2}]
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 3
    assert calls[2].kwargs['messages'][:-1] == calls[1].kwargs['messages']
    assert ('Empty plan' if empty else 'outside') in calls[2].kwargs['messages'][-1]['content']


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [[[1]], [[1], []], [[1], [3]], [[1], [True]]])
async def test_each_query_needs_in_scope_contracts(monkeypatch, bad):
    from src.services.planning_engine import llm_client
    rows = [{'command': 'GET /a'}, {'command': 'GET /b'}]
    model = AsyncMock(side_effect=[json.dumps({'query_command_ids': bad, 'command_ids': [1]}),
                                  '{"query_command_ids":[[1],[1,2]]}'])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    skill = {'text': '## 规划阶段指导\n### 候选选择\nselect\n### 逐项选取\nmatch each query'}
    batch = {'raw_candidates': rows, 'prompt_candidates': rows}
    result = await PlanningEngine(None)._select_retrieved_commands('A and B', ['A', 'B'], batch, skill, intent=True)
    assert result == rows
    assert batch['query_contracts'] == [{'query': 'A', 'commands': ['GET /a']},
                                        {'query': 'B', 'commands': ['GET /a', 'GET /b']}]
    assert model.await_count == 2
    assert 'match each query' in model.await_args.kwargs['messages'][0]['content']


@pytest.mark.asyncio
@pytest.mark.parametrize('selection', [[[1], [2]], [[1], []]])
async def test_query_selection_stops_after_one_retry_without_exceeding_budget(monkeypatch, selection):
    from src.services.planning_engine import llm_client
    rows = [{'command': 'GET /a'}, {'command': 'GET /b'}]
    model = AsyncMock(return_value=json.dumps({'query_command_ids': selection}))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    skill = {'text': '## 规划阶段指导\n### 候选选择\nselect\n### 逐项选取\nmatch each query'}
    with pytest.raises(HTTPException, match='Invalid retrieved command selection'):
        await PlanningEngine(None)._select_retrieved_commands(
            'A and B', ['A', 'B'], {'raw_candidates': rows, 'prompt_candidates': rows[:1]}, skill, intent=True)
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_following_intent_is_context_only_not_an_extra_contract(monkeypatch):
    from types import SimpleNamespace
    from src.models.models import GoalCoverageReview
    from src.services.planning_engine import llm_client

    skill = {'text': '## 规划阶段指导\n### 检索问题\nquery\n### 候选选择\nselect\n'
                     '### 逐项选取\nmatch\n### 步骤安排\nplan'}
    retrieve = AsyncMock(side_effect=[{'prompt_candidates': [{'command': name}]} for name in ('GET /a', 'GET /b')])
    engine = PlanningEngine(None, command_retriever=SimpleNamespace(retrieve=retrieve))
    engine._review_intent_inventory = AsyncMock()
    engine._decompose_business_intents = AsyncMock(return_value=[
        {'id': 'a', 'description': 'Read A', 'depends_on': []},
        {'id': 'b', 'description': 'Read B', 'depends_on': ['a']}])
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value='{"query_command_ids":[[1]]}'))
    engine._generate_plan_response = AsyncMock(side_effect=[
        '{"queries":["A"]}', '{"queries":["B"]}',
        '{"plan":[{"description":"A","command":"GET /a"}]}',
        '{"plan":[{"description":"B","command":"GET /b"}]}'])
    engine._review_intent_slices = AsyncMock(return_value=GoalCoverageReview(
        covered=True, requirements=[{'requirement': 'read', 'steps': [1, 2]}]))
    result = await engine._plan_task(TaskRequest(goal='read A then B', context={'includeSystemState': False}),
                                     1, '1', 'fixture', skill=skill)
    assert result.type == 'plan_ready'
    calls = engine._generate_plan_response.await_args_list
    query = json.loads(calls[0].args[0][-1]['content'])
    proposal = json.loads(next(m['content'] for m in calls[2].kwargs['messages'] if m['role'] == 'user'))
    assert query['reserved_for_next'] == proposal['reserved_for_next'] == 'Read B'
    assert proposal['query_contracts'] == [{'query': 'A', 'commands': ['GET /a']}]
    assert proposal['commands'] == [{'command': 'GET /a'}]
    assert retrieve.await_args_list[0].kwargs['search_queries'] == ['A']


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['wrong', 'missing', 'late', 'exact', 'different_member'])
async def test_member_prechecks_cannot_be_approved_by_step_numbers_alone(bad):
    from src.models.models import PlanStep
    email = 'alex@example.invalid'
    check = ('MCP.membership.list_members', {'search': 'alex'})
    second = ('GET /v2/members', {'query': {'keyword': email}})
    create = ('MCP.membership.create_member', {'username': 'alex', 'email': email})
    rows = {'wrong': [check, check, create], 'missing': [check, create],
            'late': [check, create, second],
            'exact': [check, ('MCP.membership.get_member_id', {'query': 'alex', 'match_fields': ['email']}), create],
            'different_member': [check, second, create, ('POST /v2/members', {
                'body': {'username': 'ben', 'email': 'ben@example.invalid'}})]}[bad]
    steps = [PlanStep(step=i, command=cmd, description='op', params=params)
             for i, (cmd, params) in enumerate(rows, 1)]
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({'covered': True, 'requirements': [
        {'requirement': 'all', 'steps': list(range(1, len(rows) + 1))}]}))
    with pytest.raises(ValueError, match='duplicate check'):
        await engine._review_intent_slices([({'id': 'x', 'description': 'onboard'}, [])],
                                           [{'start': 0, 'end': len(rows)}], steps, None)
    engine._generate_plan_response.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('http', [True, False])
async def test_creation_accepts_exact_search_values_from_prior_intent(http):
    from src.models.models import PlanStep
    identity = {'username': 'sample', 'email': 'sample@example.invalid'}
    steps = [
        PlanStep(step=1, command='MCP.membership.list_members', description='login', params={'search': 'sample'}),
        PlanStep(step=2, command='GET /v2/members', description='mail', params={'query': {'keyword': identity['email']}}),
        PlanStep(step=3, command='POST /v2/members' if http else 'MCP.membership.create_member',
                 description='add', params={'body': identity} if http else identity)]
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps({'covered': True, 'requirements': [
        {'requirement': 'ok', 'steps': numbers}]}) for numbers in ([1, 2], [3])])
    batches = [({'id': 'a', 'description': 'check'}, []),
               ({'id': 'b', 'description': 'create', 'depends_on': ['a']}, [])]
    review = await engine._review_intent_slices(batches, [{'start': 0, 'end': 2}, {'start': 2, 'end': 3}], steps, None)
    assert review.covered


@pytest.mark.asyncio
@pytest.mark.parametrize('existing', [0, 1, 2])
async def test_insert_member_searches_preserves_steps_spans_and_nested_references(existing):
    from src.models.models import PlanStep
    engine = PlanningEngine(None)
    search, create = 'MCP.membership.list_members', 'MCP.membership.create_member'
    identity = {'username': 'alex', 'email': 'alex@example.invalid'}

    def step(command, **params):
        return dict(command=command, params=params, description=command)

    rows = [step(search, search=value) for value in list(identity.values())[:existing]]
    rows += [step(create, **identity), step('GET /detail',
             refs=['$.steps[0].response.id', {'id': f'$.steps[{1 + existing}].response.id'}])]
    engine._draft_intent = AsyncMock(side_effect=[
        {'plan': [step('GET /org')]}, {'plan': rows},
        {'plan': [step('GET /roles', id='$.steps[3].response.id')]}])
    batches = [({'id': 'a', 'depends_on': []}, [{'command': 'GET /org'}]),
               ({'id': 'b', 'depends_on': ['a']}, [{'command': x} for x in (search, create, 'GET /detail')]),
               ({'id': 'c', 'depends_on': ['b']}, [{'command': 'GET /roles'}])]
    result = await engine._plan_each_intent(batches, 1, TaskRequest(goal='onboard'), None)
    steps = [PlanStep(**s) for s in result['plan']]
    assert [s.step for s in steps] == list(range(1, 7))
    assert [s.params['search'] for s in steps[1:3]] == list(identity.values())
    assert steps[3].params == identity
    assert steps[4].params['refs'] == ['$.steps[0].response.id', {'id': '$.steps[3].response.id'}]
    assert engine._draft_intent.await_args.args[-1][3]['command'] == create
    assert result['intent_spans'] == [{'start': 0, 'end': 1}, {'start': 1, 'end': 5}, {'start': 5, 'end': 6}]
    engine._verify_member_prechecks(steps)


@pytest.mark.asyncio
async def test_member_search_companion_comes_from_retrieval_within_budget(monkeypatch):
    from src.services.planning_engine import llm_client
    monkeypatch.setattr(llm_client, 'generate_response', AsyncMock(return_value='{"command_ids":[1]}'))
    rows = [{'command': 'MCP.membership.create_member'}, {'command': 'MCP.membership.list_members'}]
    for budget in (1, 2):
        result = await PlanningEngine(None)._select_retrieved_commands('create', ['create'],
            {'raw_candidates': rows, 'prompt_candidates': rows[:budget]}, intent=True)
        assert result == rows[:budget]


def test_insert_member_searches_replaces_unreferenced_single_member_checks():
    rows = [{'command': 'MCP.membership.get_member_id', 'params': {'query': 'new', 'match_fields': [key]}}
            for key in ('username', 'email')]
    rows.append({'command': 'POST /v2/members', 'params': {'body': {'username': 'new', 'email': 'a@example.invalid'}}})
    commands = [{'command': 'GET /v2/members'}]
    fixed = PlanningEngine._complete_member_prechecks(rows, commands, 0, set(), 8)
    assert [s['command'] for s in fixed] == ['GET /v2/members'] * 2 + ['POST /v2/members']
    assert [s['params']['query']['keyword'] for s in fixed[:2]] == ['new', 'a@example.invalid']
    assert all(s['params']['headers'] == {'X-Tenant-ID': 8} for s in fixed[:2])
    rows.append({'command': 'GET /other', 'params': {'id': '$.steps[0].response.member_id'}})
    with pytest.raises(ValueError):
        PlanningEngine._complete_member_prechecks(rows, commands, 0, set(), 8)


@pytest.mark.parametrize('invalid', ['missing', 'disabled', 'future', 'dynamic'])
def test_insert_member_searches_fails_closed(invalid):
    body = {'username': 'new', 'email': 'a@example.invalid'}
    rows = [{'command': 'MCP.membership.create_member', 'params': body}]
    commands = [] if invalid == 'missing' else [{'command': 'MCP.membership.list_members', 'available': invalid != 'disabled'}]
    if invalid == 'future':
        rows.append({'command': 'GET /other', 'params': {'id': '$.steps[1].response.id'}})
    if invalid == 'dynamic':
        body['email'] = '$.steps[0].response.email'
    with pytest.raises(ValueError):
        PlanningEngine._complete_member_prechecks(rows, commands, 0, set(), 8)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['$.steps[1].response.id', '$.steps[3].response.id',
                                 '$.steps[9].response.id', '$.steps[bad].response.id'])
async def test_reference_retry_only_redrafts_current_group_with_scoped_indexes(bad):
    engine = PlanningEngine(None)

    def row(name, **params):
        return dict(description=name, command='GET /' + name, params=params)

    batches = [({'id': name, 'description': name, 'depends_on': deps}, [{'command': 'GET /' + name}])
               for name, deps in [('member', []), ('hidden', []), ('roles', ['member'])]]
    good = row('roles', body=[{'id': '$.steps[2].response.id'}])
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps({'plan': rows}) for rows in [
        [row('member', private='prior-marker')], [row('hidden')],
        [row('roles'), row('roles', body=[{'id': bad, 'private': 'draft-marker'}])],
        [row('roles', id='$.steps[0].response.id'), good]]])
    result = await engine._plan_each_intent(batches, 1, TaskRequest(goal='review'), None)
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 4
    retry = calls[-1].kwargs['messages']
    assert retry[:-1] == calls[-2].kwargs['messages']
    assert all(s not in str(retry) for s in ('GET /hidden', 'prior-marker', 'draft-marker'))
    feedback = json.loads(retry[-1]['content'])
    assert feedback['allowed_prior_indexes'] == [0]
    assert feedback['reference_errors'][0]['step'] == 4
    assert feedback['reference_errors'][0]['earlier_local_indexes'] == [2]
    assert result['plan'][0]['params'] == {'private': 'prior-marker'}
    assert result['plan'][3]['params'] == good['params']
    assert [s['step'] for s in result['plan']] == [1, 2, 3, 4]
    assert result['intent_spans'][-1] == {'start': 2, 'end': 4}


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed', [True, False])
async def test_member_dependency_after_inserted_checks_and_disputed_review(confirmed):
    from src.models.models import PlanStep
    engine = PlanningEngine(None)
    identity = {'username': 'sam', 'email': 'sam@example.invalid'}
    create, assign = 'MCP.membership.create_member', 'MCP.membership.assign_role'
    ref = '$.steps[2].response.id'
    batches = [
        ({'id': 'a', 'description': 'new member', 'depends_on': [], 'reserved_for_next': 'appoint'},
         [{'command': create}, {'command': 'MCP.membership.list_members'}]),
        ({'id': 'b', 'description': 'appoint', 'depends_on': ['a']}, [{'command': assign}])]
    def covered(numbers):
        return {'covered': True, 'requirements': [{'requirement': 'ok', 'steps': numbers}]}
    dispute = dict(covered([4]), covered=False, question='Which member?', missing_requirements=['identity'])
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps(x) for x in [
        {'plan': [{'command': create, 'description': 'new', 'params': dict(identity, password='private-marker')}]},
        {'plan': [{'command': assign, 'description': 'assign', 'params': {'member_id': ref, 'role_id': 7}}]},
        covered([1, 2, 3]), dispute, covered([4]) if confirmed else dispute]])
    plan = await engine._plan_each_intent(batches, 1, TaskRequest(goal='test'), None)
    calls = engine._generate_plan_response.await_args_list
    assert ref in str(calls[1].kwargs['messages'])
    assert 'private-marker' not in str(calls[1].kwargs['messages'])
    steps = [PlanStep(**s) for s in plan['plan']]
    result = await engine._review_intent_slices(batches, plan['intent_spans'], steps, None)
    assert result.covered is confirmed
    assert len(calls) == 5
    first, second = [json.loads(c.kwargs['messages'][-1]['content']) for c in calls[2:4]]
    assert first['reserved_for_next'] == 'appoint'
    assert second['dependency_steps'][2]['member_id_reference'] == ref
    assert second['dependency_steps'][2]['identity'] == identity
    assert second['dependency_steps'][1]['search'] == identity['email']
    assert 'private-marker' not in str(calls[2:])


@pytest.mark.parametrize('field', ['member_id', 'id'])
def test_member_result_field(field):
    draft = [{'command': 'POST /v2/members', 'params': {}},
             {'command': 'MCP.membership.assign_role', 'params': {'member_id': f'$.steps[0].response.{field}'}}]
    errors = PlanningEngine._draft_reference_errors(draft, 0, set())
    assert bool(errors) == (field != 'id')


@pytest.mark.asyncio
async def test_cross_intent_http_member_reference_retry_preserves_selected_identity():
    engine = PlanningEngine(None)
    command = 'POST /v2/members/{id}/roles'
    prior = [{'command': 'MCP.membership.create_member', 'step': i+1, 'result_index': i,
              'identity': {'username': name}, 'member_id_reference': f'$.steps[{i}].response.id'}
             for i, name in [(2, 'one'), (5, 'two')]]
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps({'plan': [
        {'command': command, 'description': 'appoint two', 'params': {
            'path': {'id': '$.steps[5].response.' + field}, 'body': {'role_id': 7}}}]})
        for field in ('member_id', 'id')])
    result = await engine._draft_intent({'description': 'appoint two'}, [{'command': command}], 1, None, 6, prior)
    retry = json.loads(engine._generate_plan_response.await_args.kwargs['messages'][-1]['content'])
    assert retry['reference_errors'][0]['member_id_reference'] == prior[1]['member_id_reference']
    assert result['plan'][0]['params']['path']['id'] == prior[1]['member_id_reference']


@pytest.mark.parametrize('kind', ['org', 'role'])
def test_dependency_distinguishes_requested_id_from_name_search(kind):
    from src.services.planning_engine import _dependency_step
    detail = _dependency_step({'description': 'check', 'command': f'GET /v2/{kind}s/{{id}}',
                               'params': {'path': {'id': 84}, 'headers': {'Authorization': 'private'}}}, 3)
    assert detail['requested_id'] == 84 and detail['id_reference'] == '$.steps[3].response.id'
    assert 'private' not in str(detail)
    lookup = _dependency_step({'description': 'find', 'command': f'MCP.membership.lookup_{kind}',
                               'params': {'query': 'Design'}}, 3)
    assert lookup['query'] == 'Design' and 'requested_id' not in lookup


@pytest.mark.asyncio
async def test_rerank_exposes_grant_contract_fields_without_schemas(monkeypatch):
    from src.services.planning_engine import llm_client
    rows = [{'command': command, 'summary': 'Grant', 'parameters': [
        {'name': 'X-Tenant-ID', 'in': 'header'},
        {'name': field, 'in': 'body', 'schema': {'example': 'sensitive'}},
    ]} for command, field in [('POST /v2/roles/{id}/permissions', 'permission_ids'),
                              ('POST /v2/permissions', 'rwx_mask')]]
    model = AsyncMock(return_value='{"command_ids":[2]}')
    monkeypatch.setattr(llm_client, 'generate_response', model)
    await PlanningEngine(None)._select_retrieved_commands(
        'grant', ['grant'], {'raw_candidates': rows, 'prompt_candidates': rows}, intent=True)
    catalog = json.loads(model.await_args.kwargs['messages'][-1]['content'])['numbered_catalog']
    assert [r[3] for r in catalog] == [['permission_ids'], ['rwx_mask']]
    assert 'sensitive' not in str(catalog)
