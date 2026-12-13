"""A local model may select catalog row IDs during bounded retrieval correction."""
import json
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.services.planning_engine import PlanningEngine, llm_client


def catalog():
    rows=[{'command':'POST /v2/orgs','summary':'create','description':'create department'},
          {'command':'GET /v2/orgs','summary':'list','description':'list department'},
          {'command':'GET /v2/orgs/{id}','summary':'read','description':'read department'}]
    return {'raw_candidates':rows,'prompt_candidates':rows,'diagnostics':{}}


@pytest.mark.asyncio
async def test_unknown_command_is_corrected_using_current_catalog_row_ids(monkeypatch):
    model=AsyncMock(side_effect=[json.dumps({'commands':['POST /v2/invented-org']}),json.dumps({'command_ids':[2,1,3]})])
    monkeypatch.setattr(llm_client,'generate_response',model)
    source=catalog();result=await PlanningEngine(None)._select_retrieved_commands('create isolated department',['create','read'],source)
    assert result==[source['raw_candidates'][1],source['raw_candidates'][0],source['raw_candidates'][2]]
    assert model.await_count==2
    first=model.await_args_list[0].kwargs['messages'];retry=model.await_args_list[1].kwargs['messages']
    assert retry[:-1]==first and 'command_ids' in retry[-1]['content']
    assert 'POST /v2/invented-org' not in retry[-1]['content']


@pytest.mark.asyncio
@pytest.mark.parametrize('ids',[[0],[4],[-1],[True],[],['1'],[1,2,3,4],None])
async def test_catalog_row_ids_never_broaden_scope_or_budget(monkeypatch,ids):
    model=AsyncMock(side_effect=[json.dumps({'commands':['invented']}),json.dumps({'command_ids':ids})])
    monkeypatch.setattr(llm_client,'generate_response',model)
    with pytest.raises(HTTPException) as error:
        await PlanningEngine(None)._select_retrieved_commands('goal',['goal'],catalog())
    assert error.value.status_code==502 and model.await_count==2

@pytest.mark.asyncio
async def test_initial_selection_can_use_numbered_catalog_without_copying_paths(monkeypatch):
    model=AsyncMock(return_value=json.dumps({'command_ids':[2,1,3]}))
    monkeypatch.setattr(llm_client,'generate_response',model)
    source=catalog();result=await PlanningEngine(None)._select_retrieved_commands('create isolated department',['create','read'],source)
    assert [r['command'] for r in result]==['GET /v2/orgs','POST /v2/orgs','GET /v2/orgs/{id}']
    assert model.await_count==1
    payload=json.loads(next(m['content'] for m in model.await_args.kwargs['messages'] if m['role']=='user'))
    assert payload['numbered_catalog']==[[1,'POST /v2/orgs'],[2,'GET /v2/orgs'],[3,'GET /v2/orgs/{id}']]

@pytest.mark.asyncio
@pytest.mark.parametrize('selection',[{'command_ids':[2,1,2,3,1]}, {'commands':['GET /v2/orgs','POST /v2/orgs','GET /v2/orgs','GET /v2/orgs/{id}']}])
async def test_repeated_catalog_candidates_are_losslessly_deduplicated_not_executed(monkeypatch,selection):
    model=AsyncMock(return_value=json.dumps(selection));monkeypatch.setattr(llm_client,'generate_response',model)
    result=await PlanningEngine(None)._select_retrieved_commands('create and read',['create','read'],catalog())
    assert [row['command'] for row in result]==['GET /v2/orgs','POST /v2/orgs','GET /v2/orgs/{id}']
    assert model.await_count==1
