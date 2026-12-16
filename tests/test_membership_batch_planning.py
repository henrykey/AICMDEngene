import json
from unittest.mock import AsyncMock

import pytest

from src.models.models import PlanStep, TaskRequest
from src.services.planning_engine import PlanningEngine


def group(key, action, rows, parents=()):
    return {'id': key, 'description': action, 'depends_on': list(parents),
            'source_details': {'batch': {'action': action, 'rows': rows}}}


@pytest.mark.asyncio
async def test_position_batch_does_not_assign_members_and_reads_every_result():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=AssertionError('unexpected generation'))
    intent = group('p', '岗位设置', [['经理', '17', '主管'], ['工程师', '17', '普通']])
    commands = [{'command': name} for name in (
        'MCP.membership.create_role', 'GET /v2/roles/{id}', 'PUT /v2/orgs/{id}/supervisor-role',
        'GET /v2/orgs/{id}/supervisor-role', 'MCP.membership.assign_role')]
    result = await engine._plan_each_intent([(intent, commands)], 1, TaskRequest(goal='在组织17设置岗位'), None)
    steps = [PlanStep(**row) for row in result['plan']]
    assert [s.command for s in steps] == [commands[i]['command'] for i in [0, 1, 2, 3, 0, 1]]
    assert steps[1].params['path']['id'] == steps[2].params['body']['supervisor_role_id'] == '$.steps[0].response.id'
    assert steps[5].params['path']['id'] == '$.steps[4].response.id'
    review = await engine._review_intent_slices([(intent, commands)], result['intent_spans'], steps, None)
    assert [r.steps for r in review.requirements] == [[1, 2], [3, 4], [5, 6]]
    steps[-1].params['path']['id'] = '$.steps[0].response.id'
    with pytest.raises(ValueError):
        await engine._review_intent_slices([(intent, commands)], result['intent_spans'], steps, None)


@pytest.mark.asyncio
async def test_evidence_retains_rows_without_converting_appointments_into_position_definitions():
    engine = PlanningEngine(None)
    batch = {'action': '任职', 'rows': [['周宁', '工程师'], ['孙悦', '负责人']]}
    engine._generate_plan_response = AsyncMock(side_effect=[
        json.dumps({'consistent': True, 'passages': [1], 'missing': []}),
        json.dumps({'batch': batch}),
        json.dumps({'conflicts': [], 'unsupported': [], 'complete': True}),
    ])
    goal = '周宁担任工程师，孙悦担任负责人。'
    result = await engine._extract_intent_details(TaskRequest(goal=goal), {'description': goal, 'module': 'member'}, {'text': 'skill'})
    assert result['batch'] == batch


@pytest.mark.asyncio
async def test_one_request_reuses_contracts_but_not_business_results():
    from types import SimpleNamespace
    from src.services.system_command_library import LIBRARY_NAME
    state = {'sync_status': 'synced', 'publication_id': 'one', 'revision': 1, 'source_hash': 'checked'}
    async def search(**kwargs):
        assert kwargs['tenant_id'] == 7 and kwargs['user_id'] == '19'
        rows = [{'command': name, 'sourceName': LIBRARY_NAME} for name in kwargs['search_queries']]
        return {'raw_candidates': rows, 'prompt_candidates': rows}
    retriever = SimpleNamespace(system_library=SimpleNamespace(state=AsyncMock(return_value=state)),
                                retrieve=AsyncMock(side_effect=search))
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._get_existing_orgs = AsyncMock(return_value=[])
    engine._decompose_business_intents = AsyncMock(return_value=[
        group('a', '岗位设置', [['主管助理', '17', '普通'], ['财务主管', '17', '主管']]),
        group('b', '岗位设置', [['会计', '17', '普通'], ['出纳', '17', '普通']])])
    engine._review_intent_inventory = AsyncMock()
    engine._generate_plan_response = AsyncMock(side_effect=AssertionError('unexpected model call'))
    result = await engine._plan_task(TaskRequest(goal='设置组织17的岗位', context={'includeSystemState': False}),
                                     7, '19', 'test', skill={'text': 'membership', 'reference': {}})
    assert result.type == 'plan_ready' and len(result.plan) == 10
    assert retriever.retrieve.await_count == 1
    assert len(result.goal_review.requirements) == 5


def test_job_title_does_not_designate_an_organization_supervisor():
    from src.services.membership_batch_planning import valid_batch
    batch = {'action': '岗位设置', 'rows': [['技术总监', '公司', '主管']]}
    assert not valid_batch(batch, ['公司需要技术总监岗位。'])


@pytest.mark.asyncio
async def test_same_appointment_cannot_be_emitted_by_two_groups():
    engine = PlanningEngine(None)
    create_person = group('people', '成员建档', [['小杨', 'yang', 'yang@example.invalid']])
    create_job = group('jobs', '岗位设置', [['采购员', '12', '普通']])
    from src.services.membership_batch_planning import batch_commands
    intents = [create_person, create_job] + [
        group(key, '任职', [['小杨', '采购员']], ('people', 'jobs')) for key in ('a', 'b')]
    batches = [(i, [{'command': k} for k in batch_commands(i['source_details']['batch'])]) for i in intents]
    with pytest.raises(ValueError, match='Duplicate'):
        await engine._plan_each_intent(batches, 1, TaskRequest(goal='小杨担任采购员'), None)


@pytest.mark.asyncio
async def test_unique_position_reference_only_within_declared_dependencies():
    from src.services.membership_batch_planning import batch_commands
    people = group('members', '成员建档', [['李明', 'liming', 'li@example.invalid']])
    jobs = group('jobs', '岗位设置', [['采购经理岗位', '12', '普通']])
    relation = group('assignment', '任职', [['李明', '采购经理']], ['members', 'jobs'])
    engine = PlanningEngine(None)

    async def compile_groups():
        batches = [(i, [{'command': k} for k in batch_commands(i['source_details']['batch'])])
                   for i in (people, jobs, relation)]
        return await engine._plan_each_intent(batches, 1, TaskRequest(goal='安排采购经理'), None)

    result = await compile_groups()
    assert result['plan'][-2]['params']['role_id'] == '$.steps[4].response.id'
    relation['depends_on'] = ['members']
    with pytest.raises(ValueError, match='dependency'):
        await compile_groups()
    relation['depends_on'] = ['members', 'jobs']
    jobs['source_details']['batch']['rows'].append(['采购经理', '12', '普通'])
    assert (await compile_groups())['question']


@pytest.mark.asyncio
async def test_incomplete_roster_asks_once_and_never_returns_partial_writes():
    from src.services.membership_batch_planning import batch_commands
    groups = [
        group('dept', '组织设置', [['研发部', '公司', '部门'], ['应用组', '研发部', '团队']]),
        group('people', '成员建档', [['张明', '', ''], ['刘青', '', '']]),
    ]
    batches = [(i, [{'command': k} for k in batch_commands(i['source_details']['batch'])]) for i in groups]
    result = await PlanningEngine(None)._plan_each_intent(batches, 1, TaskRequest(goal='公司人员安排'), None)
    assert not result['plan']
    assert all(k in result['question'] for k in ('公司', '用户名', '邮箱'))


@pytest.mark.asyncio
async def test_missing_contract_stops_without_model_fallback():
    from types import SimpleNamespace
    retriever = SimpleNamespace(system_library=SimpleNamespace(state=AsyncMock(return_value={'sync_status': 'synced'})),
                                retrieve=AsyncMock(return_value={'raw_candidates': [], 'prompt_candidates': []}))
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._decompose_business_intents = AsyncMock(return_value=[
        group('org', '组织设置', [['甲部', '17', '部门'], ['乙部', '17', '部门']])])
    engine._review_intent_inventory = AsyncMock()
    engine._generate_plan_response = AsyncMock()
    response = await engine._plan_task(TaskRequest(goal='设置组织'), 1, '7', 'test', skill={'text': 'skill'})
    assert response.type == 'planning_failed' and not response.plan
    engine._generate_plan_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_mixed_roster_uses_independent_targets_and_never_assigns_vacancy():
    from src.services.membership_batch_planning import batch_commands
    groups = [
        group('orgs', '组织设置', [['产品部', '17', '部门'], ['设计组', '产品部', '团队']]),
        group('positions', '岗位设置', [['经理', '产品部', '主管'], ['设计师', '设计组', '普通']], ['orgs']),
        group('members', '成员建档', [['李青', 'qing', 'qing@example.invalid']]),
        group('appointments', '任职', [['', '经理'], ['李青', '设计师']], ['members', 'positions']),
        group('main', '主要归属', [['李青', '设计组']], ['members', 'orgs']),
        group('extra', '附加归属', [['李青', '产品部']], ['members', 'orgs']),
    ]
    batches = [(g, [{'command': k} for k in batch_commands(g['source_details']['batch'])]) for g in groups]
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=AssertionError('unexpected generation'))
    result = await engine._plan_each_intent(batches, 7, TaskRequest(goal='组织17的人员编制'), None)
    steps = [PlanStep(**s) for s in result['plan']]
    assert len(steps) == 21
    assert steps[2].params['parent_id'] == '$.steps[0].response.id'
    assert steps[14].command == 'GET /v2/roles/{id}/members'
    assert steps[14].params['path']['id'] == '$.steps[4].response.id'
    assert steps[15].params == {'member_id': '$.steps[12].response.id', 'role_id': '$.steps[8].response.id'}
    assert steps[17].params['body'] == {'org_id': '$.steps[2].response.id', 'relation_type': 'primary'}
    assert steps[19].params['body'] == {'org_id': '$.steps[0].response.id', 'relation_type': 'secondary'}
    assert all(steps[i].params['path']['id'] == '$.steps[12].response.id' for i in (16, 18, 20))
    review = await engine._review_intent_slices(batches, result['intent_spans'], steps, None)
    assert sorted(n for item in review.requirements for n in item.steps) == list(range(1, 22))


@pytest.mark.asyncio
async def test_clarification_facts_belong_to_their_intent_not_global_rules():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(return_value=json.dumps({
        'intents': [{'id': 'm', 'module': 'member', 'description': '建档', 'depends_on': []}]}))
    request = TaskRequest(goal='建立成员', conversation_history=[{'role': 'user', 'content': '姓名是小梁'}])
    skill = {'text': '## 规划阶段指导\n### 意图拆分\n具体资料不写入global_constraints'}
    await engine._decompose_business_intents(request, skill)
    messages = engine._generate_plan_response.await_args.kwargs['messages']
    assert '具体资料不写入global_constraints' in messages[0]['content']
    assert json.loads(messages[-1]['content'])['clarifications'] == ['姓名是小梁']


def test_only_plain_requested_roster_values_are_bound_to_missing_fields():
    from src.services.membership_batch_planning import parse_roster_reply, fill_roster_reply, missing_roster_inputs
    intents = [group('o', '组织设置', [['甲部', '总公司', '部门']]),
               group('p', '成员建档', [['小林', '', ''], ['小胡', '', '']])]
    question = missing_roster_inputs([(item, []) for item in intents])
    answer = '总公司组织编号801。小林，lin，lin@example.invalid。小胡，hu，hu@example.invalid'
    assert parse_roster_reply(question, answer + '。把小胡调到乙部') is None
    assert parse_roster_reply(question, answer + '。小胡，other，other@example.invalid') is None
    reply = parse_roster_reply(question, answer)
    fill_roster_reply(intents, question, reply)
    assert intents[0]['source_details']['batch']['rows'][0][1] == '801'
    assert intents[1]['source_details']['batch']['rows'][1] == ['小胡', 'hu', 'hu@example.invalid']
    assert not missing_roster_inputs([(item, []) for item in intents])


@pytest.mark.asyncio
async def test_followup_values_fill_only_requested_fields_after_inventory_review():
    from types import SimpleNamespace
    from src.services.system_command_library import LIBRARY_NAME

    async def retrieve(**kwargs):
        rows = [{'command': name, 'sourceName': LIBRARY_NAME} for name in kwargs['search_queries']]
        return {'raw_candidates': rows, 'prompt_candidates': rows}

    state = AsyncMock(return_value={'sync_status': 'synced', 'revision': 17})
    retriever = SimpleNamespace(system_library=SimpleNamespace(state=state), retrieve=retrieve)
    engine = PlanningEngine(None, command_retriever=retriever)
    engine._get_existing_orgs = AsyncMock(return_value=[])
    engine._decompose_business_intents = AsyncMock(side_effect=lambda *_: [
        group('dept', '组织设置', [['采购部', '总部', '部门']]),
        group('people', '成员建档', [['小田', '', ''], ['小周', '', '']])])
    engine._review_intent_inventory = AsyncMock()
    engine._generate_plan_response = AsyncMock(side_effect=AssertionError('unexpected generation'))
    goal = '在总部设置采购部，给小田和小周建档。'
    history = [{'role': 'user', 'content': goal}]

    async def plan():
        request = TaskRequest(goal=goal, context={'includeSystemState': False}, conversation_history=history)
        return await engine._plan_task(request, 7, '19', 'test', skill={'text': 'membership', 'reference': {}})

    first = await plan()
    assert first.type == 'clarification_needed' and not first.plan
    history.extend([{'role': 'assistant', 'content': first.question},
                    {'role': 'user', 'content': '总部编号901。小周，zhou，zhou@example.invalid。小田，tian，tian@example.invalid'}])
    second = await plan()
    assert second.type == 'plan_ready'
    assert not engine._decompose_business_intents.await_args.args[0].conversation_history
    assert engine._review_intent_inventory.await_count == 2
    assert second.plan[0].params['parent_id'] == 901
    assert [s.params['username'] for s in second.plan if s.command == 'MCP.membership.create_member'] == ['tian', 'zhou']
    history[-1]['content'] += '。另外把小田调到市场部。'
    def revised(req, skill):
        assert req.conversation_history[-1].content == '另外把小田调到市场部'
        return [group('dept', '组织设置', [['采购部', '总部', '部门'], ['市场部', '总部', '部门']]),
                group('people', '成员建档', [['小田', '', ''], ['小周', '', '']]),
                group('move', '主要归属', [['小田', '市场部']], ['dept', 'people'])]
    engine._intent_evidence_response = AsyncMock(return_value={'replan': True})
    engine._decompose_business_intents.side_effect = lambda req, skill: revised(req, skill) if req.conversation_history else [
        group('dept', '组织设置', [['采购部', '总部', '部门']])]
    third = await plan()
    assert third.type == 'plan_ready'
    assert third.plan[-2].params['body']['org_id'] == '$.steps[2].response.id'
    assert third.plan[-2].params['path']['id'] == '$.steps[6].response.id'


@pytest.mark.asyncio
async def test_position_owner_needs_a_source_other_than_person_affiliation():
    engine = PlanningEngine(None)
    goal = '方明是算法组负责人兼架构师。算法组负责人是主管，方明属于算法组。'
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        {'consistent': True, 'passages': [1, 2], 'missing': []},
        {'batch': {'action': '岗位设置', 'rows': [['算法组负责人', '算法组', '主管'], ['架构师', '算法组', '普通']]}},
        {'conflicts': [], 'unsupported': [], 'complete': True}]))
    result = await engine._extract_intent_details(TaskRequest(goal=goal),
        {'description': '设置岗位', 'module': 'role'}, {'text': 'skill'})
    assert result['batch']['rows'][1][1] == ''


def test_mixed_reply_keeps_changes_and_position_answers_separate():
    from src.services.membership_batch_planning import split_roster_reply, fill_roster_reply, missing_roster_inputs
    intents = [group('r', '岗位设置', [['架构师', '', '普通']]),
               group('m', '成员建档', [['小刘', '', '']])]
    question = missing_roster_inputs([(i, []) for i in intents])
    reply, change = split_roster_reply(question, '架构师属于产品部。小刘，liu，liu@example.invalid。把小刘的主要部门改为开发部。')
    assert '改为开发部' in change and 'liu@' not in change
    fill_roster_reply(intents, question, reply)
    assert intents[0]['source_details']['batch']['rows'][0][1] == '产品部'


@pytest.mark.asyncio
async def test_overflow_retains_source_offsets_and_late_correction():
    engine = PlanningEngine(None)
    source = '查询编号101的成员。' + ('年报涉及销售额和现金流。' * 3200) + '更正，改查编号102。'
    req = TaskRequest(goal=source)
    async def select(messages):
        records = json.loads(messages[-1]['content'])
        return {'keep': [int(k) for k,v in records.items() if '编号' in v], 'complete': True}
    engine._intent_evidence_response = AsyncMock(side_effect=select)
    compact = await engine._prepare_planning_text(req, 8192)
    assert compact.goal == '查询编号101的成员。\n更正，改查编号102。'
    assert engine._intent_evidence_response.await_count > 1
    del engine._intent_evidence_response
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        {'consistent': True, 'passages': [1, 2], 'missing': []},
        {'conflicts': [], 'unsupported': []}]))
    data = await engine._extract_intent_details(compact, {'description': '查成员102'}, None)
    assert data['facts'][-1]['start'] == source.index('更正')


@pytest.mark.asyncio
async def test_planning_window_uses_only_resolved_actor_providers(monkeypatch):
    from src.services.membership_llm_client import MembershipLLMClient
    from fastapi import HTTPException
    client = MembershipLLMClient()
    providers = AsyncMock(return_value=[{'contextWindow': 32768}, {'contextWindow': 8192}])
    monkeypatch.setattr(client, '_resolved_providers', providers)
    assert await client.planning_context_window(7, '19', 'test') == 8192
    providers.assert_awaited_once_with(7, '19', 'test')
    providers.return_value = [{'contextWindow': 32768}, {}]
    with pytest.raises(HTTPException) as exc:
        await client.planning_context_window(7, '19', 'test')
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_context_fit_preserves_full_goal_and_history():
    engine = PlanningEngine(None)
    request = TaskRequest(goal='经营背景资料。' * 1000, conversation_history=[
        {'role': 'user', 'content': '更正，查询角色详情。'}])
    engine._intent_evidence_response = AsyncMock(side_effect=AssertionError('unnecessary segmentation'))
    assert await engine._prepare_planning_text(request, 32768) is request


@pytest.mark.asyncio
@pytest.mark.parametrize('selection', [
    {'keep': [0], 'complete': True}, {'keep': [1], 'complete': False}, {'keep': [True], 'complete': True}])
async def test_bad_source_selection_never_generates_a_partial_plan(selection):
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    engine._intent_evidence_response = AsyncMock(return_value=selection)
    with pytest.raises(IntentCoverageError):
        await engine._prepare_planning_text(TaskRequest(goal='背景。' * 3000), 8192)


def test_mixed_update_cannot_bind_stale_or_ambiguous_answers():
    from src.services.membership_batch_planning import split_roster_reply, fill_roster_reply, MissingBatchInput
    question = '请补充“主管”的所属组织。'
    with pytest.raises(MissingBatchInput):
        split_roster_reply(question, '主管属于采购部。主管属于销售部。')
    reply, _ = split_roster_reply(question, '主管属于采购部。删去主管岗位。')
    with pytest.raises(MissingBatchInput):
        fill_roster_reply([], question, reply)


@pytest.mark.parametrize('job,org,quote,proven', [
    ('策划师', '产品组', '林林担任产品组负责人和策划师。', False),
    ('策划师', '产品组', '林林的主要部门为产品组。', False),
    ('产品组负责人', '产品组', '林林担任产品组负责人和策划师。', True),
    ('测试岗', '质检组', '林林兼任测试岗，这个岗位属于质检组。', True),
    ('采购部经理岗位', '采购部', '财务部、采购部各设一个经理岗位。', True),
    ('采购部经理岗位', '采购部', '采购部负责核价。', False),
    ('总监', '公司', '公司需要总经理和总监。', True),
])
def test_position_owner_requires_a_relationship_not_just_both_names(job, org, quote, proven):
    from src.services.membership_batch_planning import position_owner_supported
    assert position_owner_supported(job, org, quote) is proven


@pytest.mark.asyncio
@pytest.mark.parametrize('command,params', [
    ('GET /api/v1/resources/{systemCode}', {'path': {'systemCode': '9521'}}),
    ('MCP.membership.lookup_resource', {'query': '9521'}),
    ('GET /v2/resources', {'query': {'system_code': '9521'}})])
async def test_record_identifier_is_not_a_resource_system_code(command, params):
    engine = PlanningEngine(None)
    request = TaskRequest(goal='查询编号为9521的资源详情')
    intent = {'id': 'one', 'module': 'resource', 'description': request.goal, 'depends_on': [],
              'source_details': {'facts': [{'source': request.goal}]}}
    engine._draft_intent = AsyncMock(return_value={'plan': [
        {'command': command, 'params': params, 'description': '查询资源'}]})
    batch = [(intent, [{'command': command}])]
    result = await engine._plan_each_intent(batch, 1, request, None)
    assert not result['plan'] and '系统代码' in result['question']
    intent['source_details']['facts'][0]['source'] = '查询系统代码为9521的资源详情'
    result = await engine._plan_each_intent(batch, 1, request, None)
    assert len(result['plan']) == 1


def test_followup_matches_missing_fields_independent_of_planner_order():
    from src.services.membership_batch_planning import split_roster_reply, fill_roster_reply, missing_roster_inputs
    intents = [group('dept', '组织设置', [['采购部', '总部', '部门']]),
               group('job', '岗位设置', [['采购员', '', '普通']]),
               group('person', '成员建档', [['小王', '', '']])]
    question = missing_roster_inputs([(i, []) for i in intents])
    reply, _ = split_roster_reply(question, '总部编号901。采购员属于采购部。小王，wang，wang@example.invalid。')
    fill_roster_reply([intents[0], intents[2], intents[1]], question, reply)
    assert intents[1]['source_details']['batch']['rows'][0][1] == '采购部'
    assert intents[2]['source_details']['batch']['rows'][0][1] == 'wang'


@pytest.mark.asyncio
async def test_relationship_inventory_rejects_omitted_secondary_or_stale_correction():
    from src.services.planning_engine import IntentCoverageError
    engine = PlanningEngine(None)
    request = TaskRequest(goal='晓明主要在策划部，另外还在采购部。', conversation_history=[
        {'role': 'user', 'content': '附加归属改为销售部。'}])
    engine._intent_evidence_response = AsyncMock(return_value={
        'primary': [['晓明', '策划部']], 'secondary': [['晓明', '销售部']]})
    details = [group('primary', '主要归属', [['晓明', '策划部']])['source_details']]
    with pytest.raises(IntentCoverageError):
        await engine._review_affiliations(request, details)
    details.append(group('other', '附加归属', [['晓明', '采购部']])['source_details'])
    with pytest.raises(IntentCoverageError):
        await engine._review_affiliations(request, details)
    details[1]['batch']['rows'][0][1] = '销售部'
    await engine._review_affiliations(request, details)


@pytest.mark.asyncio
async def test_permission_detail_needs_resource_identity_not_grant_identity():
    engine = PlanningEngine(None)
    command = 'GET /v2/permissions/{id}'
    request = TaskRequest(goal='查询编号为932的权限记录。')
    intent = {'id': 'p', 'module': 'permission', 'description': request.goal, 'depends_on': [],
              'source_details': {'facts': [{'source': request.goal}]}}
    batch = [(intent, [{'command': command}])]
    engine._draft_intent = AsyncMock(return_value={'plan': [
        {'command': command, 'params': {'path': {'id': 932}}, 'description': '查权限详情'}]})
    result = await engine._plan_each_intent(batch, 1, request, None)
    assert not result['plan'] and '资源编号' in result['question']
    intent['source_details']['facts'][0]['source'] = '查询资源编号为932的权限详情。'
    assert len((await engine._plan_each_intent(batch, 1, request, None))['plan']) == 1


@pytest.mark.asyncio
async def test_revision_changes_only_the_named_intent_and_falls_back_for_new_scope():
    engine = PlanningEngine(None)
    original = [group('people', '成员建档', [['小杨', '', '']]),
                group('link', '附加归属', [['小杨', '甲组']], ['people'])]
    for item in original:
        item['module'] = 'member'
        item.pop('source_details')
    engine._decompose_business_intents = AsyncMock(side_effect=[original, original, ['new scope']])
    engine._intent_evidence_response = AsyncMock(side_effect=[
        {'replan': False, 'changes': [{'index': 2, 'description': '小杨还属于乙组'}]},
        {'replan': True, 'changes': []}])
    request = TaskRequest(goal='成员和归属', conversation_history=[{'role': 'user', 'content': '小杨改为附加乙组'}])
    revised = await engine._revise_roster_intents(request, {})
    assert revised[0] == original[0]
    assert revised[1] == dict(original[1], description='小杨还属于乙组')
    assert original[1]['description'] == '附加归属'
    assert await engine._revise_roster_intents(request, {}) == ['new scope']
    assert engine._decompose_business_intents.await_args.args[0] is request


@pytest.mark.asyncio
async def test_permission_draft_receives_typed_resource_result_reference():
    engine = PlanningEngine(None)
    request = TaskRequest(goal='查找指定资源再查询它的权限详情。')
    items = [({'id': 'r', 'description': '查询资源', 'module': 'resource', 'depends_on': []},
              [{'command': 'MCP.membership.lookup_resource'}]),
             ({'id': 'p', 'description': '查询该资源权限', 'module': 'permission', 'depends_on': ['r']},
              [{'command': 'GET /v2/permissions/{id}'}])]
    reference = '$.steps[0].response.resource_id'
    engine._draft_intent = AsyncMock(side_effect=[
        {'plan': [{'command': 'MCP.membership.lookup_resource', 'description': '查资源', 'params': {'query': 'ABC'}}]},
        {'plan': [{'command': 'GET /v2/permissions/{id}', 'description': '查权限', 'params': {'path': {'id': reference}}}]}])
    result = await engine._plan_each_intent(items, 1, request, None)
    assert len(result['plan']) == 2
    assert engine._draft_intent.await_args.args[-1][0]['resource_id_reference'] == reference


def test_supervisor_evidence_must_apply_to_the_specific_position():
    from src.services.membership_batch_planning import valid_batch
    evidence = ['公司设置运营总监。', '所有部门的经理岗位都是主管岗位。']
    batch = {'action': '岗位设置', 'rows': [['运营总监', '公司', '主管'], ['采购部经理岗位', '采购部', '主管']]}
    assert not valid_batch(batch, evidence)
    batch['rows'][0][2] = '普通'
    assert valid_batch(batch, evidence)


@pytest.mark.asyncio
async def test_position_ownership_is_checked_against_original_sentences_without_requoting():
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        {'consistent': True, 'passages': [1], 'missing': []},
        {'batch': {'action': '岗位设置', 'rows': [['出纳', '财务部', '普通'], ['会计', '财务部', '普通']]}},
        {'conflicts': [], 'unsupported': [], 'complete': True}]))
    details = await engine._extract_intent_details(TaskRequest(goal='财务部设置出纳和会计。'),
        {'module': 'role', 'description': '在财务部设两个岗位'}, {'text': 'skill'})
    assert all(r[1] == '财务部' for r in details['batch']['rows'])


@pytest.mark.parametrize('title,org,text', [
    ('出纳', '财务部', '出纳不属于财务部。'),
    ('出纳', '财务部', '财务部设置会计，行政部设置出纳。'),
    ('出纳', '财务部', '财务部不设置出纳。'),
    ('出纳', '财务部', '财务部设置会计，出纳属于行政部。'),
])
def test_owner_cannot_cross_negative_or_unrelated_clauses(title, org, text):
    from src.services.membership_batch_planning import position_owner_supported
    assert not position_owner_supported(title, org, text)


@pytest.mark.parametrize('text', [
    '财务部设出纳，出纳不是主管岗位。',
    '财务部设出纳和会计，只有会计是主管岗位。',
    '财务部设出纳，未指定主管。',
])
def test_reject_supervisor_without_positive_relation(text):
    from src.services.membership_batch_planning import valid_batch
    assert not valid_batch({'action': '岗位设置', 'rows': [['出纳', '财务部', '主管']]}, [text])


@pytest.mark.parametrize('state', ['未说明', '非主管'])
def test_non_positive_status_never_sets_or_removes_supervisor(state):
    from src.services.membership_batch_planning import valid_batch, RosterPlan, POSITION, READ
    item = group('r', '岗位设置', [['出纳', '17', state]])
    assert valid_batch(item['source_details']['batch'], ['组织17设置出纳。'])
    steps, _ = RosterPlan().expand(item, 0, set())
    assert [s['command'] for s in steps] == [POSITION, READ[POSITION]]


@pytest.mark.asyncio
async def test_stage_guidance_combines_sources_and_rows_and_isolates_review():
    engine = PlanningEngine(None)
    skill = {'text': '## 规划阶段指导\n### 资料提取\n仅用于提取\n\n第二段规则\n### 事实复核\n仅用于复核'}
    answer = {'consistent': True, 'passages': [1], 'missing': [],
              'batch': {'action': '岗位设置', 'rows': [['会计', '财务部', '未说明'], ['出纳', '财务部', '非主管']]}}
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        answer, {'conflicts': [], 'unsupported': [], 'complete': True}]))
    request = TaskRequest(goal='财务部设会计和出纳，出纳不是主管。')
    result = await engine._extract_intent_details(request, {'module': 'role', 'description': request.goal}, skill)
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 2
    assert result['batch'] == answer['batch']
    assert '第二段规则' in str(calls[0]) and '仅用于复核' not in str(calls[0])
    assert '仅用于复核' in str(calls[1]) and '仅用于提取' not in str(calls[1])


@pytest.mark.asyncio
async def test_exact_position_list_needs_no_second_model_verdict():
    engine = PlanningEngine(None)
    goal = '公司需要总经理、技术总监和运营总监三个岗位。'
    answer = {'consistent': True, 'passages': [1], 'missing': [],
              'batch': {'action': '岗位设置', 'rows': [[n, '公司', '未说明'] for n in ('总经理', '技术总监', '运营总监')]}}
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps(answer)])
    result = await engine._extract_intent_details(TaskRequest(goal=goal), {'module': 'role', 'description': goal},
        {'text': '## 规划阶段指导\n### 资料提取\n按原文提取'})
    assert result['batch'] == answer['batch']
    assert engine._generate_plan_response.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('names', [('出纳',), ('会计', '出纳', '主管'), ('出纳', '出纳')])
async def test_incomplete_or_extra_positions_cannot_pass_by_self_review(names):
    from src.services.planning_engine import FactDispute
    engine = PlanningEngine(None)
    goal = '财务部设置会计、出纳两个岗位。'
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        {'consistent': True, 'passages': [1], 'missing': [],
         'batch': {'action': '岗位设置', 'rows': [[n, '财务部', '未说明'] for n in names]}},
        {'conflicts': [], 'unsupported': [], 'complete': True}]))
    with pytest.raises(FactDispute):
        await engine._extract_intent_details(TaskRequest(goal=goal), {'module': 'role', 'description': goal},
            {'text': '## 规划阶段指导\n### 资料提取\n按原文提取\n### 事实复核\n核对原文'})


@pytest.mark.asyncio
async def test_swapped_appointments_stay_subject_to_review_and_correction():
    engine = PlanningEngine(None)
    goal = '小何任会计，小文任出纳。'
    def answer(people):
        return {'consistent': True, 'passages': [1], 'missing': [],
                'batch': {'action': '任职', 'rows': [[people[0], '会计'], [people[1], '出纳']]}}
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        answer(['小文', '小何']), {'conflicts': ['对应关系错误'], 'unsupported': [], 'complete': False},
        answer(['小何', '小文']), {'conflicts': [], 'unsupported': [], 'complete': True}]))
    skill = {'text': '## 规划阶段指导\n### 资料提取\n提取\n### 事实复核\n核对\n### 争议回查\n回查'}
    result = await engine._verified_intent_details(TaskRequest(goal=goal),
        {'module': 'member', 'description': goal}, skill, None)
    assert result['batch'] == answer(['小何', '小文'])['batch']
    assert engine._generate_plan_response.await_count == 4


@pytest.mark.parametrize('text', ['### 资料提取\n缺复核', '### 事实复核\nA\n### 事实复核\nB'])
def test_malformed_stage_skill_cannot_fall_back_to_unrelated_guidance(text):
    from src.services.planning_engine import _guide, IntentFormatError
    with pytest.raises(IntentFormatError):
        _guide({'text': '## 规划阶段指导\n' + text}, '事实复核', '{}')


@pytest.mark.asyncio
async def test_new_skill_does_not_let_an_org_table_replace_a_role_request():
    from src.services.planning_engine import FactDispute
    engine = PlanningEngine(None)
    goal = '公司设出纳和会计。'
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [
        {'consistent': True, 'passages': [1], 'missing': [],
         'batch': {'action': '组织设置', 'rows': [['出纳', '公司', '部门']]}},
        {'conflicts': [], 'unsupported': [], 'complete': True}]))
    with pytest.raises(FactDispute):
        await engine._extract_intent_details(TaskRequest(goal=goal), {'module': 'role', 'description': goal},
            {'text': '## 规划阶段指导\n### 资料提取\n按原文提取\n### 事实复核\n核对原文'})


@pytest.mark.asyncio
async def test_staged_review_cannot_ignore_an_explicit_question():
    from src.services.planning_engine import IntentClarification
    engine = PlanningEngine(None)
    goal = '把小何分配到研发部。'
    answer = {'consistent': True, 'passages': [1], 'missing': [], 'batch': None}
    review = {'conflicts': [], 'unsupported': [], 'complete': True, 'question': '是主要还是附加归属？'}
    engine._generate_plan_response = AsyncMock(side_effect=map(json.dumps, [answer, review, answer, review]))
    with pytest.raises(IntentClarification) as err:
        await engine._verified_intent_details(TaskRequest(goal=goal), {'module': 'member', 'description': goal},
            {'text': '## 规划阶段指导\n### 资料提取\n提取\n### 事实复核\n核对\n### 争议回查\n回查'}, None)
    assert err.value.question == review['question']


@pytest.mark.asyncio
async def test_broken_combined_rows_use_format_retry_without_business_question():
    from src.services.planning_engine import IntentFormatError
    engine = PlanningEngine(None)
    broken = {'consistent': True, 'passages': [1], 'missing': [],
              'batch': {'action': '岗位设置', 'rows': [['会计']]}}
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps(broken)] * 2)
    with pytest.raises(IntentFormatError):
        await engine._verified_intent_details(TaskRequest(goal='设置会计、出纳。'),
            {'module': 'role', 'description': '设置岗位'}, {'text': '## 规划阶段指导\n### 资料提取\n提取'}, None)
    assert engine._generate_plan_response.await_count == 2


def test_missing_members_have_individual_fill_in_rows_and_only_missing_fields():
    from src.services.membership_batch_planning import missing_roster_inputs
    rows = [['林岚', '', ''], ['Pat Lee', 'pat', ''], ['Lee', '', 'a@example.invalid'],
            ['Complete', 'ok', 'ok@example.invalid']]
    question = missing_roster_inputs([(group('m', '成员建档', rows), [])])
    assert question.splitlines()[1:] == ['- 林岚　用户名 ____　邮箱 ____', '- Pat Lee　邮箱 ____', '- Lee　用户名 ____']
    assert 'Complete' not in question and '@' not in question


def test_checklist_binds_to_same_members_even_if_order_changes():
    from src.services.membership_batch_planning import missing_roster_inputs, fill_roster_reply, MissingBatchInput
    roster = group('m', '成员建档', [['One', '', ''], ['Two', '', '']])
    question = missing_roster_inputs([(roster, [])])
    reply = ({}, {'One': ['one', 'one@example.invalid'], 'Two': ['two', 'two@example.invalid']})
    stale = group('m', '成员建档', [['One', '', ''], ['Three', '', '']])
    with pytest.raises(MissingBatchInput):
        fill_roster_reply([stale], question, ({}, {'One': reply[1]['One'], 'Three': reply[1]['Two']}))
    roster['source_details']['batch']['rows'].reverse()
    fill_roster_reply([roster], question, reply)
    assert not missing_roster_inputs([(roster, [])])


def test_publisher_roster_first_turn_checklists():
    from pathlib import Path
    from src.services.membership_batch_planning import missing_roster_inputs
    fixtures = Path(__file__).parent / 'fixtures' / 'publisher_roster_clarification.json'
    for case in json.loads(fixtures.read_text(encoding='utf-8')):
        names = case['members']
        assert len(set(names)) == 5 and all(name in case['goal'] for name in names)
        roster = group('members', '成员建档', [[name, '', ''] for name in names])
        question = missing_roster_inputs([(roster, [])])
        assert question.splitlines()[1:] == [f'- {name}　用户名 ____　邮箱 ____' for name in names]
