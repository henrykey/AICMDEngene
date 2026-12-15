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
