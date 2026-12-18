import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.models.models import TaskRequest
from src.services.planning_engine import PlanningEngine
from src.services.membership_batch_planning import MEMBER, CHECK_MEMBER, ASSIGN, SUPERVISOR_WRITE
from src.services.system_command_library import LIBRARY_NAME


def engine_with(*outputs):
    async def retrieve(search_queries, **kwargs):
        rows = [{"command": name, "sourceName": LIBRARY_NAME} for name in search_queries]
        return dict(raw_candidates=rows, prompt_candidates=rows, diagnostics={})

    state = dict(revision=3, source_hash="h", publication_id="p", sync_status="synced")
    ret = SimpleNamespace(
        system_library=SimpleNamespace(state=AsyncMock(return_value=state)),
        retrieve=AsyncMock(side_effect=retrieve),
    )
    engine = PlanningEngine(None, command_retriever=ret)
    engine._generate_plan_response = AsyncMock(
        side_effect=[x if isinstance(x, str) else json.dumps(x) for x in outputs]
    )
    engine._get_existing_orgs = AsyncMock(side_effect=AssertionError("no business reads"))
    async def directory(command, **kwargs):
        rows = [MANAGER, ROOT] if command == "GET /v2/orgs" else []
        return {"data": rows, "meta": {"total": len(rows)}}

    client = SimpleNamespace(execute=AsyncMock(side_effect=directory))
    engine.mcp_registry = SimpleNamespace(get_mcp=lambda name: SimpleNamespace(http_client=client))
    return engine


MANAGER = dict(id=1, tenantId=1, name="Association", type="container", isTenant=True, parentId=None, active=True)
ROOT = dict(id=504, isTenant=False, tenantId=1, name="Acme", type="company", parentId=None, active=True)


SKILL = {"text": "## 规划阶段指导\n### 业务事实\nextract\n### 资源写入核对\nverify\n### 关系回查\ncheck\n### 多轮资料\nunderstand reply\n### 指代核对\ncheck reference\n### 公司归属澄清\nselect company path"}


async def plan(engine, req):
    return await engine._plan_task(req, 1, "actor", "fixture", SKILL)


def publisher():
    return dict(
        kind="roster",
        language="en",
        company="Acme",
        units=[["Design", "Acme", "dept", "Lead"]],
        posts=[["Lead", "Design", "head", ["May"]], ["Editor", "Design", "other", ["Jo"]]],
        people=[["May", "", "", "Design", [], ["Lead"]], ["Jo", "", "", "Design", [], ["Editor"]]],
    )


SOURCE = "Set up Acme. Design is headed by Lead May. Jo is Editor in Design. Both belong to Design."


@pytest.mark.asyncio
async def test_first_turn_returns_individual_form_and_no_technical_plan():
    eng = engine_with(publisher())
    req = TaskRequest(goal=SOURCE)
    res = await plan(eng, req)
    assert res.type == "clarification_needed" and not res.plan
    assert all(x in res.question for x in ("May", "Jo", "may", "jo", "Email"))
    assert eng._generate_plan_response.await_count == 1
    eng._get_existing_orgs.assert_not_awaited()


@pytest.mark.asyncio
async def test_setup_binds_created_identity_and_returns_three_reads():
    goal = "租户1给新员工小明建档，登录名xm，邮箱xm@example.invalid，激活为普通User。主归属部门81（设计部），授予角色63（设计师）。不设密码。"
    facts = dict(
        kind="onboard",
        language="zh",
        name="小明",
        username="xm",
        email="xm@example.invalid",
        tenant="1",
        org=["81", "设计部"],
        role=["63", "设计师"],
        relation="primary",
        activate=True,
        user=True,
    )
    eng = engine_with(facts)
    res = await plan(eng, TaskRequest(goal=goal))
    assert res.type == "plan_ready" and res.goal_review.covered
    steps = res.plan
    assert [s.params["search"] for s in steps if s.command == CHECK_MEMBER] == ["xm", "xm@example.invalid"]
    i = next(i for i, s in enumerate(steps) if s.command == MEMBER)
    assert "password" not in steps[i].params
    assert [s.command for s in steps].count(ASSIGN) == 2
    assert [s.command for s in steps[-3:]] == [
        "MCP.membership.get_member",
        "GET /v2/members/{id}/orgs",
        "GET /v2/members/{id}/roles",
    ]
    for s in steps[i + 1 :]:
        assert f"$.steps[{i}].response.id" in str(s.params)
    assert eng._generate_plan_response.await_count == 1
    eng._get_existing_orgs.assert_not_awaited()


@pytest.mark.asyncio
async def test_revision_bound_reply_reuses_facts_after_restart():
    from tests.test_task_lifecycle import setup, ACTOR
    from src.services.task_lifecycle import TaskLifecycle
    from fastapi import HTTPException

    service, collection = setup()
    eng = engine_with(publisher(), delta(["May", "email", "set", "may@example.invalid", "may@example.invalid"],
                          ["Jo", "email", "set", "jo@example.invalid", "jo@example.invalid"]))

    async def planner(req):
        return await plan(eng, req)

    initial = await service.plan(TaskRequest(goal=SOURCE, requestId="a" * 32), ACTOR, planner)
    assert initial.task_state == "waiting_user"
    assert "planning_facts" not in initial.model_dump_json()
    service = TaskLifecycle({"assistant_tasks": collection})
    answer = json.dumps(
        dict(members=[[n, n.lower(), n.lower() + "@example.invalid"] for n in ["Jo", "May"]])
    )
    req = TaskRequest(
        goal=answer, taskId=initial.task_id, taskRevision=initial.task_revision, requestId="b" * 32
    )
    res = await service.plan(req, ACTOR, planner)
    assert res.task_state == "awaiting_confirmation" and res.task_revision == 2
    assert res.task_id == initial.task_id and res.goal_review.covered
    assert res.plan[0].params["path"]["id"] == 504
    assert next(s for s in res.plan if s.command.endswith(".create_org")).params["parent_id"] == 504
    assert sum(s.command == SUPERVISOR_WRITE for s in res.plan) == 1
    assert [s.params["full_name"] for s in res.plan if s.command == MEMBER] == ["May", "Jo"]
    assert eng._generate_plan_response.await_count == 2
    assert collection.rows[initial.task_id]["planning_facts"] is None
    with pytest.raises(HTTPException):
        await service.plan(req.model_copy(update={"request_id": "c" * 32}), ACTOR, planner)


@pytest.mark.asyncio
async def test_directories_share_one_extraction_and_scoped_review():
    domains = ["member", "org", "role", "resource", "permission"]
    eng = engine_with(dict(kind="list", language="zh", domains=domains))
    result = await plan(eng, TaskRequest(goal="列出成员、机构、角色、资源和权限"))
    assert result.type == "plan_ready"
    assert [s.command for s in result.plan] == ["GET /v2/" + d + "s" for d in domains]
    assert [q.steps for q in result.goal_review.requirements] == [[i] for i in range(1, 6)]
    assert eng._generate_plan_response.await_count == 1


@pytest.mark.asyncio
async def test_dispute_rechecks_only_heads_and_keeps_people():
    f = publisher()
    f["posts"][1][2] = "head"
    eng = engine_with(f, dict(heads=[["Design", "Lead"]]))
    req = TaskRequest(goal=SOURCE + " Unrelated details.")
    res = await plan(eng, req)
    assert res.type == "clarification_needed"
    assert req._planning_facts["people"] == f["people"]
    assert req._planning_facts["posts"][1][2] == "unknown"
    assert "Unrelated details" not in str(eng._generate_plan_response.await_args)


@pytest.mark.asyncio
async def test_wrong_appointment_and_ambiguous_names_block_drafts():
    f = publisher()
    f["people"][0][-1] = ["Editor"]
    res = await plan(engine_with(f), TaskRequest(goal=SOURCE))
    assert res.type == "planning_failed" and not res.plan
    f = publisher()
    f["people"][0][0] = "Jo"
    res = await plan(engine_with(f), TaskRequest(goal=SOURCE))
    assert res.type == "clarification_needed" and not res.plan


@pytest.mark.asyncio
async def test_parse_one_whole_document_or_bounded_retry():
    raw = json.dumps(publisher())
    for outputs, expected in [
        (["<think>...</think>\n```json\n" + raw + "\n```"], "clarification_needed"),
        ([raw + raw, raw[:-1]], "planning_failed"),
    ]:
        eng = engine_with(*outputs)
        res = await plan(eng, TaskRequest(goal=SOURCE))
        assert res.type == expected and eng._generate_plan_response.await_count == len(outputs)


@pytest.mark.asyncio
async def test_returned_lines_can_be_pasted_but_not_reassigned():
    from src.models.models import ConversationMessage

    eng = engine_with(publisher(), *[dict(updates=[], question="Which company or person?")] * 3,
                      delta(["May", "email", "set", "may@example.invalid", "may@example.invalid"],
                          ["Jo", "email", "set", "jo@example.invalid", "jo@example.invalid"]))
    req = TaskRequest(goal=SOURCE)
    res = await plan(eng, req)
    assert "company ID" not in res.question and res.question.count("____") == 2
    text = res.question
    for value in ("may@example.invalid", "jo@example.invalid"):
        text = text.replace("____", value, 1)
    for answer, expected in [
        (text.replace("Acme", "Other"), "clarification_needed"),
        (json.dumps(dict(company_id=999, members=[["May", "may", "may@example.invalid"],
                                                  ["Jo", "jo", "jo@example.invalid"]])), "clarification_needed"),
        (text.replace("Jo ", "Jay "), "clarification_needed"),
        (text, "plan_ready"),
    ]:
        req.conversation_history = [
            ConversationMessage(role="assistant", content=res.question),
            ConversationMessage(role="user", content=answer),
        ]
        result = await plan(eng, req)
        assert result.type == expected
    assert eng._generate_plan_response.await_count == 5


@pytest.mark.asyncio
async def test_over_window_uses_retained_evidence_and_cached_reply(monkeypatch):
    from src.services.planning_engine import llm_client

    monkeypatch.setattr(llm_client, "planning_context_window", AsyncMock(return_value=6000))
    eng = engine_with(publisher())

    async def keep(messages, **kwargs):
        page = json.loads(messages[1]["content"])
        return dict(complete=True, keep=[int(k) for k, v in page.items() if SOURCE in v])

    eng._intent_evidence_response = AsyncMock(side_effect=keep)
    req = TaskRequest(goal=("irrelevant." * 50 + "\n") * 13 + SOURCE)
    res = await eng._plan_task(req, 1, "actor", "fixture", {"text": SKILL["text"] + "\n### 长文选句\nselect"})
    assert res.type == "clarification_needed" and eng._intent_evidence_response.await_count > 1
    assert eng._generate_plan_response.await_args.kwargs["messages"][1]["content"] == SOURCE


@pytest.mark.asyncio
async def test_foreign_tenant_and_swapped_identifiers_stop_before_lookup():
    source = "租户1新增小明，xm，xm@example.invalid，激活为User。主归属部门81（设计部），角色63（设计师）。"
    for tenant, dept, role in [("2", "81", "63"), ("1", "63", "81")]:
        eng = engine_with(
            dict(
                kind="onboard",
                language="zh",
                name="小明",
                username="xm",
                email="xm@example.invalid",
                tenant=tenant,
                org=[dept, "设计部"],
                role=[role, "设计师"],
                relation="primary",
                activate=True,
                user=True,
            )
        )
        res = await plan(eng, TaskRequest(goal=source))
        assert res.type == "planning_failed" and not res.plan
        eng.command_retriever.retrieve.assert_not_awaited()


@pytest.mark.parametrize("mutation", ["wrong_identity", "extra_permission", "wrong_field", "lost_read"])
@pytest.mark.asyncio
async def test_review_rejects_changed_deterministic_draft(mutation):
    from src.models.models import PlanStep
    from src.services.membership_facts import fixed_plan

    engine = engine_with()
    facts = dict(
        name="Alex",
        username="alex",
        email="alex@example.invalid",
        tenant="1",
        org=["75", "Art"],
        role=["93", "Artist"],
        relation="primary",
    )
    batches = [({"id": "a", "source_details": {"fixed": facts}}, [])]
    rows, _ = fixed_plan(facts)
    steps = [PlanStep(step=i, **row) for i, row in enumerate(rows, 1)]

    async def review():
        return await engine._review_intent_slices(batches, [dict(start=0, end=len(steps))], steps, SKILL)

    assert (await review()).covered
    if mutation == "wrong_identity":
        next(s for s in steps if s.command == ASSIGN).params["member_id"] = "$.steps[0].response.id"
    elif mutation == "extra_permission":
        steps.append(PlanStep(step=len(steps) + 1, command="POST /v2/permissions", description="grant"))
    elif mutation == "wrong_field":
        params = next(s for s in steps if s.command == "MCP.membership.assign_member_to_org").params
        del params["relation_type"]
        params["is_primary"] = True
    else:
        steps.pop()
    with pytest.raises(ValueError):
        await review()
    engine._generate_plan_response.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("login,email", [("", ""), ("alex", ""), ("", "alex@example.invalid")])
async def test_onboard_asks_only_for_missing_fields_and_preserves_goal(login, email):
    from src.models.models import ConversationMessage

    source = "租户7给新员工小明建档，激活为普通User，主归属部门81（设计部），分配已有角色63（设计师）。"
    if login:
        source += "用户名" + login
    if email:
        source += "邮箱" + email
    f = dict(
        kind="onboard",
        language="zh",
        name="小明",
        username=login,
        email=email,
        tenant="7",
        org=["81", "设计部"],
        role=["63", "设计师"],
        relation="primary",
        activate=True,
        user=True,
    )
    changes = [["小明", "email", "set", "alex@example.invalid", "alex@example.invalid"]]
    if not login:
        changes.append(["小明", "username", "set", "alex", "alex"])
    eng = engine_with(f, dict(updates=[], question="是否要修改角色？"), delta(*changes))
    req = TaskRequest(goal=source)
    first = await eng._plan_task(req, 7, "actor", "fixture", SKILL)
    if email:
        assert first.type == "plan_ready"
        assert next(s.params for s in first.plan if s.command == MEMBER)["username"] == "xiaoming"
        return
    assert first.type == "clarification_needed" and not first.plan and "小明" in first.question
    if not login:
        assert "用户名：xiaoming" in first.question
    assert ("用户名" in first.question) == (not login)
    assert ("邮箱" in first.question) == (not email)
    supplied = {k: v for k, v in dict(username="alex", email="alex@example.invalid").items() if not f[k]}
    for payload in [dict(supplied, role=["89", "Other"]), supplied]:
        req.conversation_history = [
            ConversationMessage(role="assistant", content=first.question),
            ConversationMessage(role="user", content=json.dumps(payload)),
        ]
        result = await eng._plan_task(req, 7, "actor", "fixture", SKILL)
        if "role" in payload:
            assert not result.plan and result.type == "clarification_needed"
        else:
            assert result.type == "plan_ready"
            assert next(s.params for s in result.plan if s.command == MEMBER) == dict(
                full_name="小明", username="alex", email="alex@example.invalid"
            )
    assert eng._generate_plan_response.await_count == 3
    eng._get_existing_orgs.assert_not_awaited()


@pytest.mark.asyncio
async def test_onboard_email_reply_uses_generated_username_not_email_prefix():
    from tests.test_task_lifecycle import setup, ACTOR

    service, _ = setup()
    goal = "租户7新建小明，激活为普通User，主归属部门81（设计部），分配已有角色63（设计师）。"
    f = dict(
        kind="onboard",
        language="zh",
        name="小明",
        tenant="7",
        org=["81", "设计部"],
        role=["63", "设计师"],
        relation="primary",
        activate=True,
        user=True,
    )
    eng = engine_with(f, delta(["小明", "email", "set", "alex@example.invalid", "alex@example.invalid"]))
    skill = SKILL

    async def planner(req):
        return await eng._plan_task(req, 7, "actor", "fixture", skill)

    result = await service.plan(TaskRequest(goal=goal), ACTOR, planner)
    assert result.task_state == "waiting_user"
    tid = result.task_id
    result = await service.plan(
        TaskRequest(goal="邮箱是alex@example.invalid", taskId=tid, taskRevision=result.task_revision), ACTOR, planner
    )
    assert result.task_state == "awaiting_confirmation"
    assert next(s.params for s in result.plan if s.command == MEMBER) == dict(
        username="xiaoming", email="alex@example.invalid", full_name="小明"
    )
    assert eng._generate_plan_response.await_count == 2


CONFIRM_SKILL = {"text": SKILL["text"] + """
### 撤权编号确认
{"suffixes":["授权记录编号"],"question":"您是要撤销编号为 {id} 的授权吗？"}
### 撤权对象核对
check answer
"""}


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,expected", [("是", 817), ("不是，改为编号 912", 912)])
async def test_clarification_binds_same_task_without_execution(reply, expected):
    from tests.test_task_lifecycle import setup, ACTOR

    service, _ = setup()
    question = "您是要撤销编号为 817 的授权吗？"
    eng = engine_with(dict(kind="clarify", question=question),
                      dict(kind="revoke_record", language="zh", record_id=expected), {"confirmed": True})

    async def planner(req):
        return await eng._plan_task(req, 7, "actor", "fixture", CONFIRM_SKILL)

    initial = await service.plan(TaskRequest(goal="删除授权记录编号817"), ACTOR, planner)
    assert initial.task_state == "waiting_user" and initial.question == question and not initial.plan
    eng.command_retriever.retrieve.assert_not_awaited()
    result = await service.plan(TaskRequest(goal=reply, taskId=initial.task_id, taskRevision=1), ACTOR, planner)
    assert result.task_id == initial.task_id and result.task_revision == 2
    assert result.task_state == "awaiting_confirmation" and not result.execution_id
    assert [(s.command, s.params["path"]) for s in result.plan] == [
        ("DELETE /v2/permissions/{id}", {"id": expected})]
    messages = eng._generate_plan_response.await_args_list[1].kwargs["messages"]
    assert question in str(messages) and reply in str(messages)


@pytest.mark.asyncio
async def test_negative_answer_does_not_confirm_old_target():
    from tests.test_task_lifecycle import setup, ACTOR

    service, _ = setup()
    eng = engine_with(dict(kind="clarify", question="撤销编号为 817 的授权吗？"),
                      dict(kind="clarify", question="请提供正确的授权编号。"),
                      dict(kind="revoke_record", language="zh", record_id=912), {"confirmed": True})

    async def planner(req):
        return await eng._plan_task(req, 7, "actor", "fixture", CONFIRM_SKILL)

    result = await service.plan(TaskRequest(goal="删除授权记录编号817"), ACTOR, planner)
    for reply in ["不是", "编号 912"]:
        assert result.task_state == "waiting_user" and not result.plan
        result = await service.plan(TaskRequest(goal=reply, taskId=result.task_id,
            taskRevision=result.task_revision), ACTOR, planner)
    assert result.plan[0].params["path"]["id"] == 912 and not result.execution_id


@pytest.mark.asyncio
async def test_clear_record_id_must_have_exact_user_evidence():
    for number in (817, 81):
        eng = engine_with(dict(kind="revoke_record", language="en", record_id=number))
        result = await eng._plan_task(TaskRequest(goal="Delete permission grant number 817."), 7, "actor", "fixture", CONFIRM_SKILL)
        assert bool(result.plan) == (number == 817)
        if number == 81:
            eng.command_retriever.retrieve.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize("goal,waiting", [("删除授权记录编号 817。", True), ("删除编号为817的授权记录。", False)])
async def test_skill_distinguishes_record_word_order_before_retrieval(goal, waiting):
    eng = engine_with(dict(kind="revoke_record", language="zh", record_id=817))
    result = await eng._plan_task(TaskRequest(goal=goal), 7, "actor", "fixture", CONFIRM_SKILL)
    if waiting:
        assert result.question == "您是要撤销编号为 817 的授权吗？" and not result.plan
        eng.command_retriever.retrieve.assert_not_awaited()
    else:
        assert result.type == "plan_ready" and result.plan[0].params["path"] == {"id": 817}
        assert eng.command_retriever.retrieve.await_args.kwargs["source_names"] == [LIBRARY_NAME]


@pytest.mark.asyncio
async def test_declined_confirmation_overrides_mistaken_extraction():
    from tests.test_task_lifecycle import setup, ACTOR

    service, _ = setup()
    fact = dict(kind="revoke_record", language="zh", record_id=817)
    eng = engine_with(fact, fact, {"question": "您想处理哪一项授权？"})

    async def planner(req):
        return await eng._plan_task(req, 7, "actor", "fixture", CONFIRM_SKILL)

    first = await service.plan(TaskRequest(goal="删除授权记录编号817"), ACTOR, planner)
    result = await service.plan(TaskRequest(goal="不是", taskId=first.task_id, taskRevision=1), ACTOR, planner)
    assert result.task_state == "waiting_user" and not result.plan
    eng.command_retriever.retrieve.assert_not_awaited()


def complete_roster(**fields):
    roster = dict(publisher(), **fields)
    for person in roster["people"]:
        person[1:3] = [person[0].lower(), person[0].lower() + "@example.invalid"]
    return engine_with(roster), TaskRequest(goal=SOURCE + " may may@example.invalid jo jo@example.invalid")


@pytest.mark.asyncio
async def test_company_root_reads_all_pages_in_authenticated_scope():
    eng, req = complete_roster()
    execute = eng.mcp_registry.get_mcp("membership").http_client.execute
    execute.side_effect = [
        {"data": [MANAGER], "meta": {"total": 2}},
        {"data": [ROOT], "meta": {"total": 2}},
    ]
    result = await plan(eng, req)
    assert result.type == "plan_ready" and result.plan[0].params["path"]["id"] == 504
    assert execute.await_count == 2
    for page, call in enumerate(execute.await_args_list, 1):
        assert call.kwargs["tenant_id"] == 1 and call.kwargs["auth_token"] == "fixture"
        assert call.kwargs["command"] == "GET /v2/orgs" and call.kwargs["params"]["query"]["page"] == page


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    [MANAGER, ROOT, dict(ROOT, id=505)], [], [dict(ROOT, active=False)], [dict(ROOT, name="Acme West")], [dict(ROOT, parentId=2)],
    [dict(ROOT, type="dept")], [ROOT, dict(ROOT, id=505)], [dict(ROOT, tenantId=2)],
    [dict(ROOT, isTemporary=True)], [ROOT, dict(ROOT, tenantId=2, id=506)],
])
async def test_company_root_unverified_never_prompts_for_identifiers(rows):
    eng, req = complete_roster()
    eng.mcp_registry.get_mcp("membership").http_client.execute.side_effect = None
    eng.mcp_registry.get_mcp("membership").http_client.execute.return_value = {
        "data": rows, "meta": {"total": len(rows)}
    }
    result = await plan(eng, req)
    assert result.type == "clarification_needed" and not result.plan
    assert "Acme" in result.question and "____" not in result.question and "ID" not in result.question


@pytest.mark.asyncio
async def test_incomplete_directory_stops_before_proposal():
    eng, req = complete_roster()
    eng.mcp_registry.get_mcp("membership").http_client.execute.side_effect = None
    eng.mcp_registry.get_mcp("membership").http_client.execute.return_value = {
        "data": [ROOT], "meta": {"total": 2}
    }
    result = await plan(eng, req)
    assert not result.plan and "retry" in result.question


CHINESE_SOURCE = "请为 Acme 建立组织和人员编制。Design 部门由 May 担任 Lead，Jo 担任 Editor，两人都归属 Design 部门。"


@pytest.mark.asyncio
async def test_chinese_roster_only_requests_profile_fields():
    eng = engine_with(dict(publisher(), language="zh"))
    result = await plan(eng, TaskRequest(goal=CHINESE_SOURCE))
    assert "Acme" in result.question and "编号" not in result.question
    assert result.question.count("____") == 2
    assert "|" not in result.question and "邮箱：____" in result.question


@pytest.mark.asyncio
async def test_plain_reply_accounts_for_pinyin_collisions_and_manual_override():
    from src.models.models import ConversationMessage

    f = json.loads(json.dumps(publisher()).replace("May", "林峰").replace("Jo", "林枫"))
    eng = engine_with(dict(f, language="zh"),
        delta(["林峰", "email", "set", "a@example.invalid", "a@example.invalid"],
              ["林枫", "email", "set", "b@example.invalid", "b@example.invalid"],
              ["林枫", "username", "set", "maple", "maple"]))
    client = eng.mcp_registry.get_mcp("membership").http_client

    async def directory(command, **kwargs):
        assert kwargs["tenant_id"] == 1 and kwargs["auth_token"] == "fixture"
        rows = [MANAGER, ROOT] if command == "GET /v2/orgs" else [
            dict(id=1, username="linfeng"), dict(id=2, username="linfeng1")
        ]
        return dict(data=rows, meta=dict(total=len(rows)))

    client.execute.side_effect = directory
    req = TaskRequest(goal=CHINESE_SOURCE.replace("May", "林峰").replace("Jo", "林枫"))
    first = await plan(eng, req)
    assert "林峰 邮箱：____ 用户名：linfeng2" in first.question
    assert "林枫 邮箱：____ 用户名：linfeng3" in first.question
    text = first.question.replace("____", "a@example.invalid", 1).replace("____", "b@example.invalid")
    req.conversation_history = [
        ConversationMessage(role="assistant", content=first.question),
        ConversationMessage(role="user", content=text.replace("linfeng3", "maple")),
    ]
    result = await plan(eng, req)
    assert [s.params["username"] for s in result.plan if s.command == MEMBER] == ["linfeng2", "maple"]


@pytest.mark.asyncio
async def test_english_default_and_only_missing_contact_requested():
    from src.models.models import ConversationMessage

    f = json.loads(json.dumps(publisher()).replace("May", "Mary Ann Smith"))
    f["people"][1][2] = "jo@example.invalid"
    req = TaskRequest(goal=SOURCE.replace("May", "Mary Ann Smith") + " jo@example.invalid")
    eng = engine_with(f, delta(["Mary Ann Smith", "email", "set", "mary@example.invalid", "mary@example.invalid"]))
    first = await plan(eng, req)
    assert "Username: mary" in first.question and "mary.ann.smith" not in first.question and "Jo " not in first.question
    req.conversation_history = [
        ConversationMessage(role="assistant", content=first.question),
        ConversationMessage(role="user", content="Mary Ann Smith mary@example.invalid"),
    ]
    result = await plan(eng, req)
    assert [s.params["username"] for s in result.plan if s.command == MEMBER] == ["mary", "jo"]


@pytest.mark.asyncio
async def test_taken_edit_asks_only_for_replacement_and_retains_email_after_restart():
    from tests.test_task_lifecycle import setup, ACTOR
    from src.services.task_lifecycle import TaskLifecycle

    eng = engine_with(publisher(),
        delta(["May", "email", "set", "m@example.invalid", "m@example.invalid"],
              ["May", "username", "set", "used", "used"],
              ["Jo", "email", "set", "j@example.invalid", "j@example.invalid"]),
        delta(["May", "username", "set", "new.may", "new.may"]), dict(names=["May"], question=""))
    client = eng.mcp_registry.get_mcp("membership").http_client

    async def lookup(command, params, tenant_id, auth_token):
        assert tenant_id == 1 and auth_token == "fixture"
        if command == "GET /v2/orgs":
            return dict(data=[MANAGER, ROOT], meta=dict(total=2))
        rows = [dict(id=90, username="used", tenantId=1)] if params["query"]["keyword"] == "used" else []
        return dict(data=rows, meta=dict(total=len(rows)))

    client.execute.side_effect = lookup
    service, collection = setup()

    async def planner(request):
        return await plan(eng, request)

    first = await service.plan(TaskRequest(goal=SOURCE), ACTOR, planner)
    reply = first.question.replace("____", "m@example.invalid", 1).replace("____", "j@example.invalid")
    second = await service.plan(TaskRequest(goal=reply.replace("Username: may", "Username: used"),
                                           taskId=first.task_id, taskRevision=1), ACTOR, planner)
    assert second.task_state == "waiting_user" and not second.plan
    assert "used1" in second.question and "taken" in second.question and "Jo" not in second.question
    service = TaskLifecycle({"assistant_tasks": collection})
    final = await service.plan(TaskRequest(goal="new.may", taskId=first.task_id, taskRevision=2), ACTOR, planner)
    assert final.task_state == "awaiting_confirmation"
    assert [(s.params["username"], s.params["email"]) for s in final.plan if s.command == MEMBER] == [
        ("new.may", "m@example.invalid"), ("jo", "j@example.invalid")
    ]


@pytest.mark.asyncio
async def test_suggestions_are_scoped_to_the_current_tenant():
    eng = engine_with()

    async def directory(command, params, tenant_id, auth_token):
        assert command == "GET /v2/members" and params["query"]["keyword"] == "linfeng"
        rows = [dict(id=90, username="LinFeng", tenantId=1)] if tenant_id == 1 else []
        return dict(data=rows, meta=dict(total=len(rows)))

    client = eng.mcp_registry.get_mcp("membership").http_client
    client.execute.side_effect = directory
    for tenant, expected in [(1, "linfeng1"), (2, "linfeng")]:
        names = await eng._username_defaults([["林峰", "", ""]], tenant, "fixture", "zh")
        assert names == {"林峰": expected}


@pytest.mark.asyncio
async def test_incomplete_member_search_does_not_suggest_availability():
    eng = engine_with(publisher())
    client = eng.mcp_registry.get_mcp("membership").http_client
    client.execute.side_effect = None
    client.execute.return_value = {"data": [], "meta": {"total": 1}}
    result = await plan(eng, TaskRequest(goal=SOURCE))
    assert not result.plan and "retry" in result.question and "____" not in result.question


@pytest.mark.asyncio
async def test_conversational_updates_survive_restart_and_verify_spoken_address():
    from tests.test_task_lifecycle import setup, ACTOR
    from src.services.task_lifecycle import TaskLifecycle

    service, collection = setup()
    eng = engine_with(publisher(),
        delta(["May", "email", "set", "a@example.invalid", "a@example.invalid"]),
        delta(["May", "email", "set", "b@example.invalid", "b@example.invalid"],
              ["Jo", "email", "propose", "j@example.invalid", "j at example dot invalid"]),
        dict(names=["May"], question=""),
        delta(["Jo", "email", "confirm", "j@example.invalid", "right"]))

    async def planner(req):
        return await plan(eng, req)

    res = await service.plan(TaskRequest(goal=SOURCE), ACTOR, planner)
    for i, text in enumerate(("May uses a@example.invalid", "Actually b@example.invalid for her, Jo uses j at example dot invalid", "right"), 1):
        service = TaskLifecycle({"assistant_tasks": collection})
        res = await service.plan(TaskRequest(goal=text, taskId=res.task_id, taskRevision=i), ACTOR, planner)
        if i < 3:
            assert not res.plan and "Jo" in res.question and "May" not in res.question
        if i == 2:
            assert "j@example.invalid" in res.question
    assert [s.params["email"] for s in res.plan if s.command == MEMBER] == ["b@example.invalid", "j@example.invalid"]


def delta(*rows):
    return {"updates": list(rows), "question": ""}

@pytest.mark.parametrize("row", [
    ["Other", "email", "set", "a@example.invalid", "a@example.invalid"],
    ["May", "role", "set", "admin", "admin"],
    ["May", "email", "confirm", "a@example.invalid", "yes"],
    ["May", "email", "set", "invented@example.invalid", "yes"],
    ["May", "email", "set", "a@example.invalid", "fabricated"],
    ["May", "username", "set", "a", "a@example.invalid"],
    ["May", "email", "set", "a@example..invalid", "a@example..invalid"],
])
def test_unverified_updates_cannot_change_contacts(row):
    from src.services.membership_facts import apply_updates

    state = {"May": ["", ""]}
    with pytest.raises(ValueError):
        apply_updates(delta(row), "yes a@example.invalid a@example..invalid", state, [])
    assert state == {"May": ["", ""]}


def test_retract_and_reject_keep_unrelated_contacts():
    from src.services.membership_facts import apply_updates

    contacts = {"May": ["may", "m@example.invalid"], "Jo": ["jo", "j@example.invalid"]}
    result = delta(["May", "email", "clear", "", "withdraw"], ["Jo", "username", "reject", "jj", "no"])
    new, pending, _ = apply_updates(result, "withdraw, no", contacts, [["Jo", "username", "jj"]])
    assert new == {"May": ["may", ""], "Jo": ["", "j@example.invalid"]} and not pending

@pytest.mark.asyncio
async def test_indirect_reference_keeps_certain_fields_and_accepts_followup_without_repeating_email():
    from tests.test_task_lifecycle import setup, ACTOR

    service, _ = setup()
    engine = engine_with(publisher(),
        delta(["May", "email", "set", "may@example.invalid", "may@example.invalid"],
              ["Jo", "email", "set", "other@example.invalid", "other@example.invalid"]),
        dict(names=["May", "Jo"], question="Who uses that address?"),
        delta(["Jo", "email", "set", "other@example.invalid", "Jo"]))

    async def planner(req):
        return await plan(engine, req)

    first = await service.plan(TaskRequest(goal=SOURCE), ACTOR, planner)
    second = await service.plan(TaskRequest(goal="May uses may@example.invalid. Someone in Design also uses other@example.invalid.",
        taskId=first.task_id, taskRevision=1), ACTOR, planner)
    assert second.task_state == "waiting_user" and second.question == "Who uses that address?"
    final = await service.plan(TaskRequest(goal="That would be Jo.", taskId=first.task_id, taskRevision=2), ACTOR, planner)
    assert [s.params["email"] for s in final.plan if s.command == MEMBER] == ["may@example.invalid", "other@example.invalid"]


@pytest.mark.asyncio
async def test_invalid_extraction_does_not_erase_an_earlier_answer():
    from tests.test_task_lifecycle import setup, ACTOR

    service, _ = setup()
    engine = engine_with(publisher(),
        delta(["May", "email", "set", "may@example.invalid", "may@example.invalid"]),
        {}, {},
        delta(["Jo", "email", "set", "j@example.invalid", "j@example.invalid"]))

    async def planner(req):
        return await plan(engine, req)

    res = await service.plan(TaskRequest(goal=SOURCE), ACTOR, planner)
    for text in ("May uses may@example.invalid", "Wait", "Jo is j@example.invalid"):
        assert res.task_state == "waiting_user" and not res.plan
        res = await service.plan(TaskRequest(goal=text, taskId=res.task_id, taskRevision=res.task_revision), ACTOR, planner)
    assert [s.params["email"] for s in res.plan if s.command == MEMBER] == ["may@example.invalid", "j@example.invalid"]

def company_directory(eng, rows):
    client = eng.mcp_registry.get_mcp("membership").http_client
    async def lookup(command, **kwargs):
        assert command in ("GET /v2/orgs", "GET /v2/members")
        assert kwargs["tenant_id"] == 1 and kwargs["auth_token"] == "fixture"
        data = rows if command == "GET /v2/orgs" else []
        return dict(data=data, meta=dict(total=len(data)))
    client.execute.side_effect = lookup


@pytest.mark.asyncio
@pytest.mark.parametrize("manager, parent", [
    (dict(MANAGER, type="tenant"), 1), (MANAGER, 504),
])
async def test_subsidiary_binds_below_correct_business_tree(manager, parent):
    eng, req = complete_roster()
    rows = [manager, dict(ROOT, id=19, parentId=parent)]
    if parent != 1:
        rows.append(dict(ROOT, name="West"))
    company_directory(eng, rows)
    result = await plan(eng, req)
    assert result.type == "plan_ready" and result.plan[0].params["path"]["id"] == 19
    assert next(s for s in result.plan if s.command.endswith(".create_org")).params["parent_id"] == 19


@pytest.mark.asyncio
@pytest.mark.parametrize("root_type", ["tenant", "company"])
async def test_single_tree_publisher_with_team_and_readbacks(root_type):
    from pathlib import Path
    from src.models.models import ConversationMessage

    goal = json.loads((Path(__file__).parent / "fixtures/publisher_roster_clarification.json").read_text())[0]["goal"]
    f = dict(kind="roster", language="zh", company="青岚出版社",
             units=[["编辑部", "青岚出版社", "dept", "编辑部主任"], ["发行部", "青岚出版社", "dept", "发行部主任"],
                    ["版权部", "青岚出版社", "dept", "版权部主任"], ["童书团队", "编辑部", "team", "童书团队负责人"],
                    ["渠道团队", "发行部", "team", "渠道团队负责人"]],
             posts=[["编辑部主任", "编辑部", "head", ["林岚"]], ["发行部主任", "发行部", "head", ["顾遥"]],
                    ["版权部主任", "版权部", "head", []], ["童书团队负责人", "童书团队", "head", ["何青"]],
                    ["渠道团队负责人", "渠道团队", "head", ["顾遥"]], ["校对员", "编辑部", "other", ["沈乐", "许宁"]]],
             people=[["林岚", "", "", "编辑部", [], ["编辑部主任"]],
                     ["顾遥", "", "", "发行部", ["渠道团队"], ["发行部主任", "渠道团队负责人"]],
                     ["何青", "", "", "童书团队", [], ["童书团队负责人"]],
                     ["沈乐", "", "", "编辑部", [], ["校对员"]], ["许宁", "", "", "版权部", ["编辑部"], ["校对员"]]])
    contacts = {person[0]: f"staff{i}@example.invalid" for i, person in enumerate(f["people"])}
    eng = engine_with(f, delta(*[[name, "email", "set", email, email] for name, email in contacts.items()]))
    company_directory(eng, [dict(MANAGER, type=root_type, name="青岚出版社")])
    req = TaskRequest(goal=goal)
    first = await plan(eng, req)
    assert first.type == "clarification_needed" and all(name in first.question for name in contacts)
    req.conversation_history = [ConversationMessage(role="assistant", content=first.question),
                                ConversationMessage(role="user", content="，".join(k + "用" + v for k,v in contacts.items()))]
    result = await plan(eng, req)
    assert result.type == "plan_ready" and result.goal_review.covered
    assert result.plan[0].params["path"]["id"] == 1
    creations = [(i, s) for i, s in enumerate(result.plan) if s.command.endswith(".create_org")]
    assert len(creations) == 5
    for section in ("组织结构", "岗位与任职", "新成员与归属"):
        assert f"**{section}**\n\n-" in result.assistant_message
    assert "空缺" in result.assistant_message and "then" not in result.assistant_message
    refs = {"青岚出版社": 1}
    parents = {unit: parent for unit, parent, *_ in f["units"]}
    for i, step in creations:
        name = step.params["name"]
        assert step.params["parent_id"] == refs[parents[name]]
        assert result.plan[i+1].command == "GET /v2/orgs/{id}"
        refs[name] = f"$.steps[{i}].response.id"
        assert result.plan[i+1].params["path"]["id"] == refs[name]
    assert {s.params["full_name"]: s.params["email"] for s in result.plan if s.command == MEMBER} == contacts
    assert sum(s.command == SUPERVISOR_WRITE for s in result.plan) == 5
    assert sum(s.command == ASSIGN for s in result.plan) == 6


@pytest.mark.asyncio
async def test_path_clarification_keeps_confirmed_staff():
    from src.models.models import ConversationMessage
    eng = engine_with(publisher(), delta(["May", "email", "set", "m@example.invalid", "m@example.invalid"],
                                         ["Jo", "email", "set", "j@example.invalid", "j@example.invalid"]),
                      {"path": ["West", "Acme"]})
    company_directory(eng, [MANAGER, ROOT, dict(ROOT, name="West", id=5), dict(ROOT, id=6, parentId=5)])
    req = TaskRequest(goal=SOURCE)
    first = await plan(eng, req)
    for reply in ["May m@example.invalid and Jo j@example.invalid", "Use the one under West"]:
        req.conversation_history = [ConversationMessage(role="assistant", content=first.question),
                                    ConversationMessage(role="user", content=reply)]
        first = await plan(eng, req)
        if "May" in reply:
            assert "West" in first.question and "504" not in first.question
    assert first.type == "plan_ready" and first.plan[0].params["path"]["id"] == 6
    assert [s.params["email"] for s in first.plan if s.command == MEMBER] == ["m@example.invalid", "j@example.invalid"]


@pytest.mark.asyncio
@pytest.mark.parametrize("row, reason", [
    (dict(ROOT, active=False), "inactive"), (dict(ROOT, type="dept"), "type"),
    (dict(ROOT, parentId=1), "hierarchy"), (dict(ROOT, name="Other"), "No match"),
    (dict(ROOT, status="inactive"), "inactive"), (dict(ROOT, id=999999), "type"),
    (dict(ROOT, parentId=504), "hierarchy"), (dict(ROOT, tenantId=2), "retry"),
])
async def test_directory_differences_stop_planning(row, reason):
    eng, req = complete_roster()
    company_directory(eng, [MANAGER, row])
    result = await plan(eng, req)
    assert not result.plan and reason in result.question and "504" not in result.question


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,parent,expected", [("independent", "", 504), ("subsidiary", "West", 6),
                                                  ("subsidiary", "East", None)])
async def test_explicit_company_relationship(kind, parent, expected):
    eng, req = complete_roster(company_scope=dict(kind=kind, parent=parent))
    req.goal += f" Use the {kind} company" + (f" under {parent}." if parent else ".")
    company_directory(eng, [MANAGER, ROOT, dict(ROOT, name="West", id=5), dict(ROOT, id=6, parentId=5)])
    result = await plan(eng, req)
    if expected:
        assert result.plan[0].params["path"]["id"] == expected
    else:
        assert result.type == "clarification_needed" and not result.plan


@pytest.mark.asyncio
@pytest.mark.parametrize("status, diagnostic", [(403, "permission"), (503, "retry")])
async def test_directory_read_failure_is_not_absence(status, diagnostic):
    import httpx
    eng, req = complete_roster()
    eng.mcp_registry.get_mcp("membership").http_client.execute.side_effect = httpx.HTTPStatusError(
        "private", request=httpx.Request("GET", "https://example.invalid"), response=httpx.Response(status))
    result = await plan(eng, req)
    assert not result.plan and diagnostic in result.question and "private" not in result.question


@pytest.mark.asyncio
async def test_stale_choice_cannot_bind_to_replacement_company():
    from src.models.models import ConversationMessage
    eng, req = complete_roster()
    rows = [MANAGER, ROOT, dict(ROOT, name="West", id=5), dict(ROOT, id=6, parentId=5)]
    company_directory(eng, rows)
    first = await plan(eng, req)
    req.conversation_history = [ConversationMessage(role="assistant", content=first.question),
                                ConversationMessage(role="user", content="The subsidiary of West")]
    company_directory(eng, rows[:-1] + [dict(ROOT, id=7, parentId=5)])
    result = await plan(eng, req)
    assert not result.plan and "West" in result.question
    assert eng._generate_plan_response.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["North Press", "Other"])
async def test_corrected_company_must_be_in_reply_and_directory(replacement):
    from src.models.models import ConversationMessage
    eng, req = complete_roster()
    directory = [MANAGER, dict(ROOT, name="North Press"), dict(ROOT, name="Other", id=505)]
    company_directory(eng, directory)
    first = await plan(eng, req)
    assert "No match" in first.question
    eng._generate_plan_response.side_effect = [json.dumps({"company": replacement})]
    req.conversation_history = [ConversationMessage(role="assistant", content=first.question),
                                ConversationMessage(role="user", content="Sorry, I meant North Press.")]
    result = await plan(eng, req)
    if replacement == "North Press":
        assert result.type == "plan_ready" and result.plan[0].params["path"]["id"] == 504
        assert [s.params["email"] for s in result.plan if s.command == MEMBER] == ["may@example.invalid", "jo@example.invalid"]
    else:
        assert not result.plan


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [True, False])
async def test_g64_exact_resource(create):
    info = dict(kind="resource_lookup", language="zh", system_code="book.open")
    if create:
        info.update(kind="resource_create", name="图书", type="function", access_mode="whitelist")
    goal = ("新建白名单功能资源图书，" if create else "") + "按系统代码 book.open 查回"
    result = await plan(engine_with(info, {"confirmed": True}), TaskRequest(goal=goal))
    assert result.type == "plan_ready" and result.goal_review.covered
    assert [s.command for s in result.plan] == ["POST /v2/resources"] * create + ["GET /v2/resources"]
    assert result.plan[-1].params["query"] == {"system_code": "book.open"}
    assert all(s.params["headers"] == {"X-Tenant-ID": 1} for s in result.plan)


@pytest.mark.asyncio
async def test_g64_single_role_allow():
    info = dict(kind="role_read_grant", language="en", role_id=84, resource_id=19)
    result = await plan(engine_with(info, {"confirmed": True}), TaskRequest(goal="Allow role 84 read-only access to resource 19 and check the grant."))
    assert result.type == "plan_ready" and result.goal_review.covered
    assert [s.command for s in result.plan] == ["POST /v2/permissions", "GET /v2/permissions"]
    scope = dict(subject_type="role", subject_id=84, resource_id=19)
    assert result.plan[0].params["body"] == dict(scope, grant_type="allow", rwx_mask=1)
    assert result.plan[1].params["query"] == dict(scope, page=1, page_size=20)


@pytest.mark.asyncio
async def test_g64_unavailable_readback_blocks_grant():
    eng = engine_with(dict(kind="role_read_grant", language="zh", role_id=7, resource_id=11), {"confirmed": True})
    eng.command_retriever.retrieve.side_effect = None
    eng.command_retriever.retrieve.return_value = dict(raw_candidates=[dict(command="POST /v2/permissions", sourceName=LIBRARY_NAME)])
    result = await plan(eng, TaskRequest(goal="给角色7资源11只读授权并查回"))
    assert not result.plan


@pytest.mark.asyncio
async def test_g64_swapped_ids_require_clarification():
    eng = engine_with(dict(kind="role_read_grant", language="zh", role_id=11, resource_id=7),
                      {"question": "请确认授权对象。"})
    result = await plan(eng, TaskRequest(goal="给角色7资源11只读授权并查回"))
    assert result.type == "clarification_needed" and not result.plan
    eng.command_retriever.retrieve.assert_not_awaited()


@pytest.mark.parametrize("fields,goal", [
    (dict(kind="resource_lookup", system_code="book"), "查 book.open"),
    (dict(kind="role_read_grant", role_id=8, resource_id=12), "角色88 资源12"),
    (dict(kind="role_read_grant", role_id=8, resource_id=12), "角色8 资源code.12"),
    (dict(kind="role_read_grant", role_id=8, resource_id=12, until="tomorrow"), "角色8 资源12"),
])
def test_g64_does_not_expand_or_drop_scope(fields, goal):
    from src.services.membership_facts import resource_intent
    with pytest.raises(ValueError):
        resource_intent(dict(fields, language="zh"), goal, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["book.open", "other.code"])
async def test_g64_repair_uses_only_explicit_matching_reply(code):
    from src.models.models import GoalCoverageReview
    eng = engine_with(dict(kind="resource_lookup", language="zh", system_code=code))
    eng._load_skill = AsyncMock(return_value=dict(SKILL, reference=None))
    eng._review_goal_coverage = AsyncMock(return_value=GoalCoverageReview(
        covered=True, requirements=[dict(requirement="创建并核对", steps=[1, 2])]))
    req = TaskRequest(goal="新建资源并查回", conversationHistory=[dict(role="user", content="只按系统代码查回 " + code)])
    recovery = dict(resource_readback={"headers": {"X-Tenant-ID": 1}, "query": {"system_code": "book.open"}},
                    prefix=[dict(step=1, command="POST /v2/resources", description="创建")], completed_steps=[{}])
    result = await eng._scoped_repair_task(req, recovery, 1, "actor", "fixture")
    if code == "book.open":
        assert result.type == "plan_ready" and [s.command for s in result.plan] == ["GET /v2/resources"]
        assert result.goal_review.requirements[0].steps == [1, 2]
    else:
        assert result.type == "clarification_needed" and not result.plan


@pytest.mark.asyncio
async def test_g64_only_published_tenant_contract_replaces_legacy_read():
    from src.services.command_retriever import CommandRetriever
    legacy, current = [dict(command=name, sourceName=LIBRARY_NAME, sourceType="command")
                       for name in ("GET /api/v1/resources/{systemCode}", "GET /v2/resources")]
    candidates = CommandRetriever._grant_contracts([legacy], {current["command"]: current}, None)
    assert candidates == [legacy, current]
    retrieval = dict(raw_candidates=candidates, prompt_candidates=[legacy])
    assert await engine_with()._select_retrieved_commands("查资源", [], retrieval, SKILL) == [current]
    assert CommandRetriever._grant_contracts([legacy], {current["command"]: dict(current, available=False)}, None) == [legacy]


@pytest.mark.asyncio
async def test_company_management_node_binds_without_conversion():
    eng, req = complete_roster()
    company_directory(eng, [dict(MANAGER, type="company", name="Acme"),
                            dict(ROOT, id=1000000, parentId=1, type="system_inactive", name="inactive", active=False)])
    result = await plan(eng, req)
    assert result.type == "plan_ready"
    assert result.plan[0].params["path"]["id"] == 1
    assert next(s for s in result.plan if s.command.endswith(".create_org")).params["parent_id"] == 1


def check_company_creation(result, parent):
    assert result.type == "plan_ready"
    creates = [(i, s) for i, s in enumerate(result.plan) if s.command.endswith(".create_org")]
    assert len(creates) == 2
    i, company = creates[0]
    expected = {"name": "Acme", "type": "company"}
    if parent is not None:
        expected["parent_id"] = parent
    assert company.params == expected
    ref = f"$.steps[{i}].response.id"
    assert result.plan[i+1].params["path"]["id"] == ref
    assert creates[1][1].params["parent_id"] == ref


@pytest.mark.asyncio
async def test_empty_container_plans_first_company_and_children():
    eng, req = complete_roster()
    company_directory(eng, [MANAGER])
    check_company_creation(await plan(eng, req), None)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,parent", [([], None), (["North"], 504)])
async def test_new_company_can_be_independent_or_subsidiary(choice, parent):
    from src.models.models import ConversationMessage
    eng, req = complete_roster()
    company_directory(eng, [MANAGER, dict(ROOT, name="North")])
    first = await plan(eng, req)
    assert not first.plan and "North" in first.question and "independent" in first.question
    eng._generate_plan_response.side_effect = [json.dumps({"new_company_parent": choice})]
    req.conversation_history = [ConversationMessage(role="assistant", content=first.question),
                                ConversationMessage(role="user", content="Under North" if choice else "Independent")]
    check_company_creation(await plan(eng, req), parent)


@pytest.mark.asyncio
async def test_single_tree_new_company_must_be_a_subsidiary():
    eng, req = complete_roster()
    company_directory(eng, [dict(MANAGER, type="tenant", name="North")])
    check_company_creation(await plan(eng, req), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("multiple", [False, True])
async def test_unstated_company_uses_only_unambiguous_directory(multiple):
    eng, req = complete_roster(company="", units=[["Design", "", "dept", "Lead"]])
    req.goal = req.goal.replace("Acme", "")
    company_directory(eng, [MANAGER, ROOT] + ([dict(ROOT, name="North", id=505)] if multiple else []))
    result = await plan(eng, req)
    if multiple:
        assert not result.plan and "Acme" in result.question and "North" in result.question
    else:
        assert result.type == "plan_ready" and result.plan[0].params["path"]["id"] == 504


@pytest.mark.asyncio
async def test_changed_parent_choices_never_turn_subsidiary_into_independent():
    from src.models.models import ConversationMessage
    eng, req = complete_roster()
    company_directory(eng, [MANAGER, dict(ROOT, name="North")])
    first = await plan(eng, req)
    req.conversation_history = [ConversationMessage(role="assistant", content=first.question),
                                ConversationMessage(role="user", content="Under North")]
    company_directory(eng, [MANAGER])
    assert not (await plan(eng, req)).plan


@pytest.mark.asyncio
async def test_english_roster_after_configuration_failure_and_chinese_retry():
    from src.models.models import ConversationMessage
    f = json.loads(json.dumps(publisher()).replace("May", "Olivia Bennett"))
    goal = SOURCE.replace("May", "Olivia Bennett")
    req = TaskRequest(goal=goal, conversationHistory=[
        ConversationMessage(role="user", content=goal),
        ConversationMessage(role="user", content="重试一次")])
    eng = engine_with(dict(f, language="zh"), delta(
        ["Olivia Bennett", "email", "set", "o@example.invalid", "o@example.invalid"],
        ["Jo", "email", "set", "j@example.invalid", "j@example.invalid"]))
    first = await plan(eng, req)
    assert first.type == "clarification_needed"
    assert "Olivia Bennett Email: ____ Username: olivia" in first.question.splitlines()
    assert first.assistant_message == first.question and "用户名" not in first.question
    req.conversation_history.extend([ConversationMessage(role="assistant", content=first.question),
        ConversationMessage(role="user", content="Jo j@example.invalid and Olivia Bennett o@example.invalid")])
    result = await plan(eng, req)
    assert [s.params["username"] for s in result.plan if s.command == MEMBER] == ["olivia", "jo"]


@pytest.mark.asyncio
@pytest.mark.parametrize("taken,expected", [
    ([], "olivia"), (["Olivia"], "olivia.bennett"),
    (["OLIVIA", "olivia.bennett", "olivia.bennett1"], "olivia.bennett2")])
async def test_given_name_first_then_full_name_and_number_in_tenant(taken, expected):
    eng = engine_with()
    async def directory(command, params, tenant_id, auth_token):
        assert tenant_id == 1 and command == "GET /v2/members"
        rows = [dict(id=i+1, username=name, tenantId=1) for i, name in enumerate(taken)
                if name.lower().startswith(params["query"]["keyword"])]
        return dict(data=rows, meta=dict(total=len(rows)))
    eng.mcp_registry.get_mcp("membership").http_client.execute.side_effect = directory
    people = [["Olivia Bennett", "", ""], ["Olivia Reed", "", ""], ["Olivia Jones", "oj", ""]]
    assert await eng._username_defaults(people, 1, "fixture", "en") == {
        "Olivia Bennett": expected, "Olivia Reed": "olivia.reed", "Olivia Jones": "oj"}


@pytest.mark.asyncio
async def test_generic_english_batch_uses_same_contact_form():
    batch = {"action": "成员建档", "rows": [["Alex Jones", "", ""], ["Alex Brown", "", ""]]}
    items = [({"source_details": {"batch": batch}}, [])]
    result = await engine_with()._plan_each_intent(items, 1, TaskRequest(goal="Add two people"), SKILL, auth_token="fixture")
    assert "Alex Jones Email: ____ Username: alex" in result["question"].splitlines()
    assert "Alex Brown Email: ____ Username: alex.brown" in result["question"].splitlines()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_oakwood_contact_prompt_keeps_original_language_and_all_five_suggestions(retry):
    from pathlib import Path
    from src.models.models import ConversationMessage

    fixture = json.loads((Path(__file__).parent / "fixtures/publisher_roster_clarification.json").read_text())[1]
    company = "Oakwood Publishing"
    ed, sales, rights = "Editorial Department", "Sales and Distribution Department", "Rights and Licensing Department"
    books, channel = "Children’s Books Team", "Channel Sales Team"
    editor, seller, director = "Editorial Director", "Director of Sales and Distribution", "Director of Rights and Licensing"
    lead, manager, proof = "Children’s Books Team Leader", "Channel Sales Manager", "Proofreader"
    emily, james, olivia, daniel, sophia = fixture["members"]
    roster = dict(kind="roster", language="en", company=company,
        units=[[ed, company, "dept", editor], [sales, company, "dept", seller], [rights, company, "dept", director],
               [books, ed, "team", lead], [channel, sales, "team", manager]],
        posts=[[editor, ed, "head", [emily]], [seller, sales, "head", [james]], [director, rights, "head", []],
               [lead, books, "head", [olivia]], [manager, channel, "head", [james]], [proof, ed, "other", [daniel, sophia]]],
        people=[[emily, "", "", ed, [], [editor]], [james, "", "", sales, [channel], [seller, manager]],
                [olivia, "", "", books, [], [lead]], [daniel, "", "", ed, [], [proof]], [sophia, "", "", rights, [ed], [proof]]])
    req = TaskRequest(goal=fixture["goal"])
    if retry:
        req.conversation_history = [ConversationMessage(role="user", content=req.goal),
                                    ConversationMessage(role="user", content="重试一次")]
    eng = engine_with(roster)
    result = await plan(eng, req)
    assert not result.plan and result.type == "clarification_needed"
    assert result.assistant_message.splitlines() == [
        "Please fill in the missing email addresses for Oakwood Publishing. You may edit the suggested usernames.",
        "Emily Carter Email: ____ Username: emily",
        "James Mitchell Email: ____ Username: james",
        "Olivia Bennett Email: ____ Username: olivia",
        "Daniel Foster Email: ____ Username: daniel",
        "Sophia Parker Email: ____ Username: sophia",
    ]
    assert req._planning_facts["kind"] == "roster"
    eng.command_retriever.retrieve.assert_not_called()

    from src.models.models import ConversationMessage
    import re

    contacts = {name: f"person{i}@example.invalid" for i, name in enumerate(fixture["members"])}
    eng._generate_plan_response.side_effect = [json.dumps(delta(*[
        [name, "email", "set", email, email] for name, email in contacts.items()]))]
    company_directory(eng, [dict(MANAGER, type="company", name=company)])
    req.conversation_history = [*(req.conversation_history or []),
        ConversationMessage(role="assistant", content=result.question),
        ConversationMessage(role="user", content=", ".join(f"{k} {v}" for k, v in contacts.items()))]
    ready = await plan(eng, req)
    assert ready.type == "plan_ready" and len(ready.plan) == 91 and ready.goal_review.covered
    message = ready.assistant_message
    assert not re.search(r"[一-龥，。]", message + ready.user_plan.summary + "".join(ready.user_plan.steps)
                         + "".join(s.description for s in ready.plan)
                         + "".join(r.requirement for r in ready.goal_review.requirements))
    assert "\n\n" in message and "then" not in message and len(message) < 1800
    assert "Oakwood Publishing" in message and "vacant" in message.lower()
    for section in ("Organization", "Positions and appointments", "New staff and assignments"):
        assert f"**{section}**\n\n-" in message
    assert "Children’s Books Team reports to Editorial Department" in message
    assert "Sophia Parker — primary assignment to Rights and Licensing Department. Also assigned to Editorial Department" in message
    assert all(name in message for name in fixture["members"])
    assert len(ready.user_plan.steps) < len(ready.plan)
    assert ready.plan[2].params["parent_id"] == 1
    assert all("1" not in s.description for s in ready.plan)
