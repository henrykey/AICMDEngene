import json
from unittest.mock import AsyncMock

import pytest

from src.models.models import TaskRequest
from src.services.membership_llm_client import MembershipChatError
from src.services.planning_engine import IntentCoverageError, PlanningEngine, llm_client


pytestmark = pytest.mark.asyncio
REQUEST = TaskRequest(goal='先核对部门。再查员工。')
INTENT = {'description': '查员工', 'module': 'member'}
VALID = {'consistent': True, 'passages': [2], 'missing': []}
REVIEW = {'conflicts': [], 'unsupported': []}


def planner(*responses):
    engine = PlanningEngine(None)
    engine._generate_plan_response = AsyncMock(side_effect=[
        r if isinstance(r, str) else json.dumps(r) for r in responses])
    return engine


@pytest.mark.parametrize('indices', [['2'], 2, '2', '[2]', '1，2', ['再查员工。']])
async def test_uses_unambiguous_original_sources_without_an_extra_call(indices):
    engine = planner(dict(VALID, consistent='true', passages=indices, missing='邮箱'), REVIEW)
    data = await engine._extract_intent_details(REQUEST, INTENT, None)
    assert data['facts'][-1] == {'source': '再查员工。', 'source_index': 0, 'start': 6}
    assert len(data['facts']) == (2 if indices == '1，2' else 1)
    assert data['missing'] == ['邮箱']
    assert engine._generate_plan_response.await_count == 2


@pytest.mark.parametrize('invalid', ['not JSON', [], dict(VALID, passages=[False]),
                                     dict(VALID, passages=[1, 3]), dict(VALID, missing=None)])
async def test_only_retries_the_invalid_stage_once(invalid):
    engine = planner(invalid, VALID, REVIEW)
    result = await engine._extract_intent_details(REQUEST, INTENT, None)
    assert len(result['facts']) == 1
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 3 and calls[0].kwargs['messages'] == calls[1].kwargs['messages']


@pytest.mark.parametrize('value', [False, 'false'])
async def test_no_retry_when_model_reports_inconsistent_facts(value):
    engine = planner({'consistent': value, 'passages': [], 'missing': []})
    with pytest.raises(IntentCoverageError, match='inconsistent'):
        await engine._extract_intent_details(REQUEST, INTENT, None)
    assert engine._generate_plan_response.await_count == 1


async def test_ambiguous_quote_and_invalid_index_fail_closed_without_logging_text(caplog):
    request = TaskRequest(goal='私密模拟内容。私密模拟内容。')
    engine = planner(dict(VALID, passages=['私密模拟内容。']), dict(VALID, passages=[0]))
    with pytest.raises(IntentCoverageError, match='passages'):
        await engine._extract_intent_details(request, INTENT, None)
    assert engine._generate_plan_response.await_count == 2
    assert 'passages' in caplog.text and '私密模拟内容' not in caplog.text


async def test_revisions_are_atomic_and_do_not_rerun_decomposition():
    change = {'index': '1', 'description': '新归属'}
    engine = planner({'replan': False, 'changes': [change, dict(change, index=1)]},
                     {'replan': 'false', 'changes': change})
    engine._decompose_business_intents = AsyncMock(return_value=[INTENT])
    request = TaskRequest(goal='查员工', conversation_history=[{'role': 'user', 'content': '改归属'}])
    result = await engine._revise_roster_intents(request, {})
    assert result == [dict(INTENT, description='新归属')] and INTENT['description'] == '查员工'
    engine._decompose_business_intents.assert_awaited_once()
    assert engine._generate_plan_response.await_count == 2


async def test_http_output_rejection_shares_the_same_two_attempt_budget(monkeypatch):
    model = AsyncMock(side_effect=[MembershipChatError(422, 'LLM_OUTPUT_NOT_JSON'), '{}'])
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(IntentCoverageError):
        await PlanningEngine(None)._extract_intent_details(REQUEST, INTENT, None)
    assert model.await_count == 2


async def test_no_auth_retry(monkeypatch):
    model = AsyncMock(side_effect=MembershipChatError(403))
    monkeypatch.setattr(llm_client, 'generate_response', model)
    with pytest.raises(MembershipChatError):
        await PlanningEngine(None)._extract_intent_details(REQUEST, INTENT, None)
    model.assert_awaited_once()


async def test_incomplete_review_retries_review_only_without_changing_the_selected_evidence():
    engine = planner(VALID, {'conflicts': []}, REVIEW)
    data = await engine._extract_intent_details(REQUEST, INTENT, None)
    assert data['facts'][0]['start'] == 6
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 3 and calls[1].kwargs == calls[2].kwargs


@pytest.mark.parametrize('conflict', [{'conflicts': ['conflict']}, {'unsupported': ['outside scope']},
                                      dict(REVIEW, complete=False)])
async def test_negative_review_cannot_be_retried_away(conflict):
    engine = planner(VALID, conflict)
    with pytest.raises(IntentCoverageError):
        await engine._extract_intent_details(REQUEST, INTENT, None)
    assert engine._generate_plan_response.await_count == 2


async def test_exhaustion_identifies_stage_and_stops_before_retrieval():
    from types import SimpleNamespace
    engine = planner({'intents': [dict(INTENT, id='one', depends_on=[])]},
                     {'covered': True, 'accounted_intents': ['one'], 'missing_requirements': [],
                      'unrequested_intents': [], 'question': None}, {}, {})
    engine.command_retriever = SimpleNamespace(retrieve=AsyncMock())
    result = await engine._plan_task(REQUEST, 1, '1', 'test', {'text': 'skill'})
    assert result.type == 'planning_failed' and not result.plan
    assert '原文' in result.assistant_message and '重试' in result.assistant_message
    assert engine._generate_plan_response.await_count == 4
    engine.command_retriever.retrieve.assert_not_awaited()


ROLE = {'id': 'jobs', 'module': 'role', 'description': '财务部设置出纳和会计', 'depends_on': []}
INVENTORY = {'covered': True, 'accounted_intents': ['jobs'], 'missing_requirements': [],
             'unrequested_intents': [], 'question': None}
BATCH = {'batch': {'action': '岗位设置', 'rows': [['出纳', '财务部', '普通'], ['会计', '财务部', '普通']]}}
SOURCE = TaskRequest(goal='财务部设置出纳。预算另议。', conversation_history=[
    {'role': 'user', 'content': '还要在财务部设置会计。'}])
FIRST = dict(VALID, passages=[1])
SECOND = dict(VALID, passages=[1, 3])
DISPUTE = dict(REVIEW, unsupported=['缺少会计的归属依据'], complete=False)


async def test_recheck_reselects_original_sentences_and_rebuilds_only_disputed_intent(caplog):
    old = {'batch': {'action': '岗位设置', 'rows': [['出纳', '财务部', '普通']]}}
    first = dict(INTENT, id='one', depends_on=[])
    second = dict(ROLE)
    engine = planner(dict(INVENTORY, accounted_intents=['one', 'jobs']), FIRST, {'batch': None}, REVIEW,
                     FIRST, old, DISPUTE, SECOND, BATCH, dict(REVIEW, complete=True))
    await engine._review_intent_inventory(SOURCE, [first, second], {'text': ''})
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 10
    assert '预算另议' in str(calls[7].kwargs) and '还要在财务部设置会计' in str(calls[7].kwargs)
    assert '还要在财务部设置会计' in str(calls[8].kwargs)
    assert '缺少会计的归属依据' not in str(calls[9].kwargs) + caplog.text
    assert second['source_details']['batch'] == BATCH['batch']
    assert [f['source_index'] for f in second['source_details']['facts']] == [0, 1]


@pytest.mark.parametrize('negative', [DISPUTE, dict(REVIEW, conflicts=['归属矛盾']), dict(REVIEW, complete=False)])
async def test_repeat_dispute_asks_question_without_retrieval_or_partial_steps(negative):
    from types import SimpleNamespace
    engine = planner({'intents': [ROLE]}, INVENTORY, FIRST, BATCH, negative, SECOND, BATCH,
                     dict(negative, question='会计岗位应设在哪个部门？'))
    engine.command_retriever = SimpleNamespace(retrieve=AsyncMock())
    result = await engine._plan_task(SOURCE, 1, '1', 'test', {'text': ''})
    assert result.type == 'clarification_needed' and not result.plan
    assert '会计' in result.question
    assert engine._generate_plan_response.await_count == 8
    engine.command_retriever.retrieve.assert_not_awaited()


async def test_semantic_recheck_cannot_drop_the_disputed_batch():
    from src.services.planning_engine import IntentClarification
    engine = planner(INVENTORY, FIRST, BATCH, DISPUTE, SECOND, {'batch': None}, REVIEW)
    with pytest.raises(IntentClarification):
        await engine._review_intent_inventory(SOURCE, [dict(ROLE)], {'text': ''})


async def test_recheck_transport_failure_does_not_become_a_user_question():
    engine = planner(INVENTORY, FIRST, BATCH, DISPUTE)
    engine._generate_plan_response.side_effect = [
        *map(json.dumps, [INVENTORY, FIRST, BATCH, DISPUTE]), MembershipChatError(403)]
    with pytest.raises(MembershipChatError):
        await engine._review_intent_inventory(SOURCE, [dict(ROLE)], {'text': ''})
    assert engine._generate_plan_response.await_count == 5


async def test_recheck_reads_original_pages_even_when_initial_compression_omitted_a_correction():
    original = TaskRequest(goal='财务部设置出纳。' + '市场情况平稳。' * 1200 + '财务部还设置会计。')
    compact = TaskRequest(goal='财务部设置出纳。')
    compact._planning_sources = [{'source': compact.goal, 'start': 0, 'source_index': 0}]
    engine = planner(FIRST, BATCH, DISPUTE, dict(VALID, passages=[1, 2]), BATCH, dict(REVIEW, complete=True))
    real_response = engine._intent_evidence_response
    pages = []

    async def respond(messages, **kwargs):
        payload = json.loads(messages[-1]['content'])
        if '待查意图' not in payload:
            return await real_response(messages, **kwargs)
        pages.append(payload['待查意图'])
        return {'keep': [int(k) for k, v in payload['原文'].items() if '财务部' in v], 'complete': True}

    engine._intent_evidence_response = respond
    detail = await engine._verified_intent_details(compact, ROLE, {'text': ''}, (original, 8192))
    assert len(pages) > 1 and set(pages) == {ROLE['description']}
    assert detail['facts'][-1]['start'] == original.goal.index('财务部还设置会计')


async def test_format_failure_is_not_a_business_dispute():
    engine = planner(INVENTORY, {}, {})
    with pytest.raises(IntentCoverageError, match='consistent'):
        await engine._review_intent_inventory(SOURCE, [dict(ROLE)], {'text': ''})
    assert engine._generate_plan_response.await_count == 3


async def test_missing_batch_field_retries_only_extraction():
    engine = planner(SECOND, {}, BATCH, dict(REVIEW, complete=True))
    result = await engine._extract_intent_details(SOURCE, dict(ROLE), {'text': ''})
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 4 and calls[1] == calls[2]
    assert result['batch'] == BATCH['batch']


async def test_batch_field_missing_twice_stops_before_review():
    engine = planner(SECOND, {}, {})
    with pytest.raises(IntentCoverageError, match='batch') as caught:
        await engine._extract_intent_details(SOURCE, dict(ROLE), {'text': ''})
    assert caught.value.stage == '提取业务资料'
    assert engine._generate_plan_response.await_count == 3


async def test_explicit_null_batch_field_needs_no_retry():
    engine = planner(SECOND, {'batch': None}, REVIEW)
    result = await engine._extract_intent_details(SOURCE, dict(INTENT), {'text': ''})
    assert 'batch' not in result
    assert engine._generate_plan_response.await_count == 3


@pytest.mark.parametrize('issue', [
    {'covered': False, 'missing_requirements': ['待查缺项']},
    {'unrequested_intents': ['jobs']},
    {'accounted_intents': []},
    {'question': '是否漏了会计？'},
])
async def test_inventory_repair_rechecks_corrected_list_against_source(issue):
    old = [dict(ROLE, description='财务部设置出纳')]
    engine = planner(dict(INVENTORY, **issue), {'intents': [ROLE]}, INVENTORY,
                     SECOND, BATCH, dict(REVIEW, complete=True))
    await engine._review_intent_inventory(SOURCE, old, {'text': ''})
    calls = engine._generate_plan_response.await_args_list
    assert len(calls) == 6
    repair, review = [json.loads(c.kwargs['messages'][-1]['content']) for c in calls[1:3]]
    for body in (repair, review):
        assert body['goal'] == SOURCE.goal and body['clarifications'] == [SOURCE.conversation_history[0].content]
    assert '待查缺项' not in str(review) and review['intents'] == [ROLE]
    assert old[0]['source_details']['batch'] == BATCH['batch']


async def test_inventory_repair_revisits_long_source_and_keeps_dependencies():
    second = dict(ROLE, id='more', depends_on=['jobs'], description='增加会计')
    engine = planner(dict(INVENTORY, covered=False), {'intents': [ROLE, second]},
                     dict(INVENTORY, accounted_intents=['jobs', 'more']))
    engine._prepare_planning_text = AsyncMock(return_value=SOURCE)
    engine._extract_intent_details = AsyncMock(return_value={'facts': [], 'missing': []})
    entries = [dict(ROLE)]
    await engine._review_intent_inventory(REQUEST, entries, None, (SOURCE, 8192))
    engine._prepare_planning_text.assert_awaited_once_with(SOURCE, 8192, skill=None)
    assert entries[1]['depends_on'] == ['jobs']
    assert engine._extract_intent_details.await_args.args[0] is SOURCE


async def test_inventory_invalid_format_does_not_trigger_semantic_repair():
    engine = planner({}, {})
    with pytest.raises(IntentCoverageError):
        await engine._review_intent_inventory(SOURCE, [dict(ROLE)], None)
    assert engine._generate_plan_response.await_count == 2
