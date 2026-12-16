"""Offline inventory, binding and coverage tests. No model or business calls."""
import json
from unittest.mock import AsyncMock

import pytest

from src.models.models import TaskRequest
from src.services.planning_engine import PlanningEngine, IntentCoverageError, IntentClarification
from src.services.membership_batch_planning import MissingBatchInput

SKILL = {'text': '## 规划阶段指导\n' + ''.join(f'### {name}\n{name}指导\n' for name in
         ['业务清单', '意图拆分', '资料提取', '清单复核', '清单修正', '归属核对', '争议回查', '步骤复核'])}
GOAL = TaskRequest(goal='公司设财务部，财务部下设结算组。公司需要总经理和运营总监两个岗位。')
TABLES = {'tables': ['岗位设置', '组织设置', '组织设置'], 'tasks': [], 'unsupported': [], 'global_constraints': []}
ORGS = {'rows': [['结算组', '财务部', '团队'], ['财务部', '公司', '部门'], ['财务部', '公司', '部门']], 'passages': [1]}
JOBS = {'rows': [['总经理', '公司', '未说明'], ['运营总监', '公司', '未说明']], 'passages': [2]}


def planner(*answers):
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[json.dumps(x) for x in answers])
    return engine


@pytest.mark.asyncio
async def test_registry_groups_by_action_before_extraction_and_orders_parents():
    engine = planner(TABLES, ORGS, JOBS)
    items = await engine._decompose_business_intents(GOAL, SKILL)
    assert [x['module'] for x in items] == ['org', 'role']
    assert items[0]['source_details']['batch']['rows'] == ORGS['rows'][1::-1]
    assert items[1]['depends_on'] == [items[0]['id']]
    assert engine._generate_plan_response.await_count == 3
    assert '业务清单指导' in str(engine._generate_plan_response.await_args_list[0])


@pytest.mark.asyncio
@pytest.mark.parametrize('rows', [
    [['结算组', '财务部', '团队'], ['财务部', '结算组', '部门']],
    [['结算组', '财务部', '团队'], ['结算组', '公司', '团队']],
])
async def test_conflicting_or_cyclic_ownership_stops(rows):
    engine = planner(TABLES, dict(ORGS, rows=rows))
    with pytest.raises((MissingBatchInput, IntentClarification)):
        await engine._decompose_business_intents(GOAL, SKILL)


@pytest.mark.asyncio
async def test_resource_result_is_bound_before_semantic_review():
    request = TaskRequest(goal='按系统代码查资源，用结果查权限。')
    tasks = [['资源', '按系统代码查资源', '资源编号', '', [1]],
             ['权限', '使用查得的资源编号查权限', '', '资源编号', [1]]]
    engine = planner(dict(TABLES, tables=[], tasks=tasks), {'covered': True, 'accounted_intents': ['i1','i2'],
                     'unrequested_intents': [], 'missing_requirements': [], 'question': None})
    intents = await engine._decompose_business_intents(request, SKILL)
    await engine._review_intent_inventory(request, intents, SKILL)
    assert intents[1]['depends_on'] == [intents[0]['id']]
    assert intents[1]['source_details']['facts'][0]['source'] == request.goal
    assert engine._generate_plan_response.await_count == 2


@pytest.mark.asyncio
async def test_unresolved_resource_dependency_stops():
    tasks = [['权限', '使用查得的资源编号查权限', '', '资源编号', [1]]]
    engine = planner(dict(TABLES, tables=[], tasks=tasks))
    with pytest.raises((IntentCoverageError, IntentClarification)):
        await engine._decompose_business_intents(GOAL, SKILL)


@pytest.mark.asyncio
async def test_member_evidence_can_be_distributed_but_not_invented():
    request = TaskRequest(goal='新成员张三。另有李四。')
    selected = dict(TABLES, tables=['成员建档'])
    names = {'rows': [['张三', '', ''], ['李四', '', '']], 'passages': [1]}
    items = await planner(selected, names)._decompose_business_intents(request, SKILL)
    assert len(items[0]['source_details']['facts']) == 2
    invented = dict(names, rows=[['张三', 'invented', '']])
    with pytest.raises(IntentClarification):
        await planner(selected, invented, invented)._decompose_business_intents(request, SKILL)


@pytest.mark.asyncio
async def test_position_name_uses_the_wording_in_the_original():
    request = TaskRequest(goal='公司需要工程师和测试岗位。')
    jobs = {'rows': [['工程师岗位', '公司', '未说明'], ['测试岗位', '公司', '未说明']], 'passages': [1]}
    items = await planner(dict(TABLES, tables=['岗位设置']), jobs)._decompose_business_intents(request, SKILL)
    assert [r[0] for r in items[0]['source_details']['batch']['rows']] == ['工程师', '测试岗位']


@pytest.mark.asyncio
async def test_retry_only_invalid_review_and_keep_global_numbering():
    from src.models.models import PlanStep
    def answer(n):
        return {'covered': True, 'requirements': [{'requirement': '核对', 'steps': [n]}]}
    engine = planner(answer(1), answer(1), answer(2))
    steps = [PlanStep(step=i, description='查询', command='GET /query', params={}) for i in (1, 2)]
    batches = [({'id': str(i), 'description': '查询', 'depends_on': []}, []) for i in (1, 2)]
    review = await engine._review_intent_slices(batches, [{'start': 0, 'end': 1}, {'start': 1, 'end': 2}], steps, SKILL)
    assert [r.steps for r in review.requirements] == [[1], [2]]
    assert '"steps":[2]' in engine._generate_plan_response.await_args.kwargs['messages'][0]['content']


def inventory_skill(*names):
    return {'text': SKILL['text'] + ''.join(f'### {name}\n{name}指导\n' for name in names)}


@pytest.mark.asyncio
async def test_context_root_is_not_created_but_explicit_children_remain():
    request = TaskRequest(goal='星河集团下设审计部。')
    engine = planner(dict(TABLES, tables=['组织设置']),
                     {'roots': [['星河集团', '公司', 1]], 'vacancies': []},
                     {'rows': [['星河集团', '', '部门'], ['审计部', '星河集团', '部门']], 'passages': [1]})
    items = await engine._decompose_business_intents(request, inventory_skill('原文边界'))
    assert items[0]['source_details']['batch']['rows'] == [['审计部', '公司', '部门']]


@pytest.mark.asyncio
async def test_missing_vacancy_is_reconciled_from_independent_source():
    request = TaskRequest(goal='甲部设主管和助理。周明担任主管。助理暂缺。')
    engine = planner(dict(TABLES, tables=['任职']),
                     {'roots': [], 'vacancies': [['助理', 3]]},
                     {'rows': [['周明', '主管']], 'passages': [2]})
    items = await engine._decompose_business_intents(request, inventory_skill('原文边界'))
    detail = items[0]['source_details']
    assert detail['batch']['rows'] == [['周明', '主管'], ['', '助理']]
    assert detail['facts'][-1]['source'] == '助理暂缺。'


@pytest.mark.asyncio
@pytest.mark.parametrize('initial', ['all', 'none'])
async def test_long_page_rechecks_original_and_keeps_source_offsets(initial):
    engine = PlanningEngine(None)
    async def respond(messages, **kw):
        page = json.loads(messages[1]['content'])
        keep = [int(k) for k, v in page.items() if '设立' in v]
        if '长文复筛' not in messages[0]['content']:
            keep = list(map(int, page)) if initial == 'all' else []
        return json.dumps({'complete': True, 'keep': keep})
    engine._generate_plan_response = AsyncMock(side_effect=respond)
    request = TaskRequest(goal='季度销量持平。' * 250 + '设立物流部。' + '库存充足。' * 200)
    result = await engine._prepare_planning_text(request, 8192, skill=inventory_skill('长文选句', '长文复筛'))
    assert result.goal == '设立物流部。'
    assert result._planning_sources[0]['start'] == request.goal.index('设立')


@pytest.mark.asyncio
async def test_occupied_vacancy_dispute_cannot_pass_review():
    request = TaskRequest(goal='乙部助理暂缺。')
    conflict = {'rows': [['王海', '乙部助理']], 'passages': [1]}
    engine = planner(dict(TABLES, tables=['任职']), {'roots': [], 'vacancies': [['乙部助理', 1]]},
                     conflict, conflict)
    with pytest.raises(IntentClarification):
        await engine._decompose_business_intents(request, inventory_skill('原文边界'))


@pytest.mark.asyncio
async def test_unverified_root_cannot_be_dropped():
    request = TaskRequest(goal='设立设计部。')
    wrong = {'roots': [['其他机构', '公司', 1]], 'vacancies': []}
    engine = planner(dict(TABLES, tables=['组织设置']), wrong, wrong)
    with pytest.raises(IntentCoverageError):
        await engine._decompose_business_intents(request, inventory_skill('原文边界'))


@pytest.mark.asyncio
@pytest.mark.parametrize('text', [
    'The Quality Lead heads Quality.', 'The Quality Lead supervises Quality.',
    'Quality Lead dirige Quality.', 'Quality 由 Quality Lead 负责。'])
async def test_position_semantics_are_checked_independently_of_verb(text):
    engine = planner(dict(TABLES, tables=['岗位设置']),
                     {'rows': [['Quality Lead', 'Quality', '主管']], 'passages': [1]},
                     {'checks': [[1, 'Quality', '主管', [1]]]})
    items = await engine._decompose_business_intents(TaskRequest(goal=text), inventory_skill('岗位核对'))
    assert items[0]['source_details']['batch']['rows'] == [['Quality Lead', 'Quality', '主管']]
    messages = engine._generate_plan_response.await_args.kwargs['messages']
    assert '岗位核对指导' in messages[0]['content']
    assert '主管' not in messages[1]['content']


@pytest.mark.asyncio
async def test_unconfirmed_leadership_never_reaches_planning():
    proposal = {'rows': [['Quality Lead', 'Quality', '主管']], 'passages': [1]}
    review = {'checks': [[1, 'Quality', '非主管', [1]]]}
    engine = planner(dict(TABLES, tables=['岗位设置']), proposal, review, proposal, review)
    with pytest.raises(IntentClarification):
        await engine._decompose_business_intents(TaskRequest(goal='Quality Lead is not the supervisor of Quality.'),
                                                inventory_skill('岗位核对'))


@pytest.mark.asyncio
async def test_reply_preserves_changes_and_checks_identity_against_source():
    reply = 'HQ has ID 730.\nAlex Kim, alex, alex@example.invalid\nMove Alex Kim to Operations.'
    data = {'orgs': [[1, 'HQ', '730']], 'members': [[2, 'Alex Kim', 'alex', 'alex@example.invalid']], 'owners': []}
    skill = inventory_skill('补充资料')
    question = '请补充“HQ”对应的唯一组织编号、新成员的用户名和邮箱（按姓名对应）。'
    fields, changes = await planner(data)._roster_values(question, reply, skill)
    assert fields == ({'HQ': '730'}, {'Alex Kim': ['alex', 'alex@example.invalid']}, {})
    assert changes == 'Move Alex Kim to Operations.'
    bad = dict(data, members=[[2, 'Alex Kim', 'other', 'alex@example.invalid']])
    with pytest.raises(IntentCoverageError):
        await planner(bad, bad)._roster_values(question, reply, skill)


@pytest.mark.asyncio
async def test_reply_uses_only_verified_root_aliases():
    from src.services.membership_batch_planning import fill_roster_reply
    question = '请补充“group”对应的唯一组织编号。'
    data = {'orgs': [[1, 'Northwind', '910']], 'owners': [], 'members': []}
    reply, _ = await planner(data)._roster_values(question, 'Northwind is number 910.', inventory_skill('补充资料'))
    items = [{'root_aliases': {'Northwind': 'group'}, 'source_details': {
        'batch': {'action': '组织设置', 'rows': [['Accounts', 'group', '部门']]}}}]
    with pytest.raises(MissingBatchInput):
        fill_roster_reply(items, question, ({'Wrong': '910'}, {}, {}))
    fill_roster_reply(items, question, reply)
    assert items[0]['source_details']['batch']['rows'][0][1] == '910'


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,ok', [('resource_id', True), ('system_code', False), ('unknown', False)])
async def test_numeric_identifier_requires_matching_meaning(kind, ok):
    from src.models.models import PlanStep
    engine = planner({'kind': kind, 'passage': 1})
    step = PlanStep(step=1, command='GET /v2/permissions/{id}', description='read', params={'path': {'id': 912}})
    intent = {'source_details': {'facts': [{'source': 'Consulte los permisos del recurso 912.'}]}}
    question = await engine._check_resource_identity(step, intent, [], inventory_skill('编号核对'))
    assert (question is None) == ok


@pytest.mark.asyncio
async def test_unconfirmed_position_owner_remains_missing_until_answered():
    request = TaskRequest(goal='Ana belongs to Sales and serves as Auditor.')
    engine = planner(dict(TABLES, tables=['岗位设置']),
                     {'rows': [['Auditor', 'Sales', '未说明']], 'passages': [1]},
                     {'checks': [[1, '', '未说明', []]]})
    items = await engine._decompose_business_intents(request, inventory_skill('岗位核对'))
    assert items[0]['source_details']['batch']['rows'] == [['Auditor', '', '未说明']]


@pytest.mark.asyncio
async def test_title_recovery_cannot_merge_or_invent_positions():
    skill = inventory_skill('岗位指代')
    skill['text'] += '### 岗位类别后缀\n[" position"]\n'
    original = {1: 'Finance needs an Analyst.'}
    rows = [['Analyst position', 'Finance', '未说明']]
    assert planner()._original_titles(rows, original, skill) == {'Analyst position': 'Analyst'}
    with pytest.raises(IntentClarification):
        planner()._original_titles(rows + [['Analyst', 'Finance', '未说明']], original, skill)
    with pytest.raises(IntentClarification):
        await planner({'matches': []})._resolve_vacancies({'Analyst': 1}, ['Analyst position'], original, skill)
    found = await planner({'matches': [['Analyst', 'Analyst position']]})._resolve_vacancies(
        {'Analyst': 1}, ['Analyst position'], original, skill)
    assert found == {'Analyst position': 1}


@pytest.mark.asyncio
async def test_two_matching_predictions_do_not_override_person_only_evidence():
    skill = inventory_skill('岗位核对', '岗位所属依据')
    request = TaskRequest(goal='Kim leads QA and also works as a Designer.')
    engine = planner(dict(TABLES, tables=['岗位设置']),
                     {'rows': [['Designer', 'QA', '未说明']], 'passages': [1]},
                     {'checks': [[1, 'QA', '未说明', [1]]]},
                     {'basis': [[1, 'person', '']]})
    items = await engine._decompose_business_intents(request, skill)
    assert items[0]['source_details']['batch']['rows'] == [['Designer', '', '未说明']]


@pytest.mark.asyncio
@pytest.mark.parametrize('text,expected', [('HQ needs an Analyst.', 'HQ'), ('An Analyst is needed.', '')])
async def test_unit_evidence_with_omitted_label_requires_literal_owner(text, expected):
    rows = [['Analyst', 'HQ', '未说明']]
    engine = planner({'basis': [[1, 'unit', '']]})
    await engine._check_owner_evidence(rows, {1: text}, {1: {1}}, inventory_skill('岗位所属依据'))
    assert rows[0][1] == expected


LINK_SKILL = {'text': SKILL['text'] + '### 依赖修正\nrepair links only\n'}
BROKEN = dict(TABLES, tables=[], tasks=[
    ['组织', '查甲', '部门', '', [1]],
    ['组织', '查乙', '部门', '', [1]],
    ['成员', '加入乙', '', '部门', [1]],
    ['角色', '为该成员任职', '', '人员', [1]],
], global_constraints=['不得删除'])


@pytest.mark.asyncio
async def test_inventory_repairs_only_broken_bindings_and_reviews_result():
    engine = planner(BROKEN, {'links': [[2, '乙', ''], [3, '人员', '乙']]},
                     {'covered': True, 'accounted_intents': ['i1', 'i2', 'i3', 'i4'],
                      'unrequested_intents': [], 'missing_requirements': [], 'question': None})
    items = await engine._decompose_business_intents(GOAL, LINK_SKILL)
    assert [i['depends_on'] for i in items] == [[], [], ['i2'], ['i3']]
    assert [i['description'] for i in items] == [row[1] for row in BROKEN['tasks']]
    assert all(i['global_constraints'] == ['不得删除'] for i in items)
    await engine._review_intent_inventory(GOAL, items, LINK_SKILL)
    assert engine._generate_plan_response.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('links', [[], [[2, '乙', ''], [3, '人员', '']], [[2, '乙', ''], [3, '人员', '人员']],
                                    [[True, '乙', '']], [[2, '乙', '', '改目标']]])
async def test_inventory_bad_binding_repair_stops_after_one_attempt(links):
    engine = planner(BROKEN, {'links': links})
    with pytest.raises(IntentCoverageError):
        await engine._decompose_business_intents(GOAL, LINK_SKILL)
    assert engine._generate_plan_response.await_count == 2


@pytest.mark.asyncio
async def test_dependency_repair_cannot_redirect_a_previously_unique_link():
    tasks = [['组织', '甲', '部门', '', [1]], ['组织', '乙', '另一部门', '', [1]],
             ['成员', '加入甲', '', '部门', [1]], ['组织', '丙', '部门', '', [1]]]
    engine = planner(dict(TABLES, tables=[], tasks=tasks), {'links': [[3, '', '另一部门'], [4, '丙', '']]})
    with pytest.raises(IntentCoverageError):
        await engine._decompose_business_intents(GOAL, LINK_SKILL)
