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
    return engine


SKILL = {"text": "## 规划阶段指导\n### 业务事实\nextract\n### 关系回查\ncheck"}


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
    assert all(x in res.question for x in ("May", "Jo", "Editor", "Lead", "Design", "Username", "Email"))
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
async def test_revision_bound_table_reuses_facts_after_restart():
    from tests.test_task_lifecycle import setup, ACTOR
    from src.services.task_lifecycle import TaskLifecycle
    from fastapi import HTTPException

    service, collection = setup()
    eng = engine_with(publisher())

    async def planner(req):
        return await plan(eng, req)

    initial = await service.plan(TaskRequest(goal=SOURCE, requestId="a" * 32), ACTOR, planner)
    assert initial.task_state == "waiting_user"
    assert "planning_facts" not in initial.model_dump_json()
    service = TaskLifecycle({"assistant_tasks": collection})
    answer = json.dumps(
        dict(company_id=504, members=[[n, n.lower(), n.lower() + "@example.invalid"] for n in ["Jo", "May"]])
    )
    req = TaskRequest(
        goal=answer, taskId=initial.task_id, taskRevision=initial.task_revision, requestId="b" * 32
    )
    res = await service.plan(req, ACTOR, planner)
    assert res.task_state == "awaiting_confirmation" and res.task_revision == 2
    assert res.task_id == initial.task_id and res.goal_review.covered
    assert sum(s.command == SUPERVISOR_WRITE for s in res.plan) == 1
    assert [s.params["full_name"] for s in res.plan if s.command == MEMBER] == ["May", "Jo"]
    assert eng._generate_plan_response.await_count == 1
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
async def test_returned_table_can_be_pasted_but_not_reassigned():
    from src.models.models import ConversationMessage

    eng = engine_with(publisher())
    req = TaskRequest(goal=SOURCE)
    res = await plan(eng, req)
    text = res.question.replace("____", "510", 1)
    for value in ("may", "may@example.invalid", "jo", "jo@example.invalid"):
        text = text.replace("____", value, 1)
    for answer, expected in [
        (text.replace("Jo | Design", "Jo | Sales"), "clarification_needed"),
        (text, "plan_ready"),
    ]:
        req.conversation_history = [
            ConversationMessage(role="assistant", content=res.question),
            ConversationMessage(role="user", content=answer),
        ]
        result = await plan(eng, req)
        assert result.type == expected
    assert eng._generate_plan_response.await_count == 1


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
    eng = engine_with(f)
    req = TaskRequest(goal=source)
    first = await eng._plan_task(req, 7, "actor", "fixture", SKILL)
    assert first.type == "clarification_needed" and not first.plan and "小明" in first.question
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
    assert eng._generate_plan_response.await_count == 1
    eng._get_existing_orgs.assert_not_awaited()


@pytest.mark.asyncio
async def test_onboard_partial_replies_cannot_reuse_email_prefix_or_replace_known_values():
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
    eng = engine_with(f, {"email": "alex@example.invalid", "username": "alex"}, {"username": "staff_b"})
    skill = {"text": SKILL["text"] + "\n### 单人补录\nextract missing fields"}

    async def planner(req):
        return await eng._plan_task(req, 7, "actor", "fixture", skill)

    result = await service.plan(TaskRequest(goal=goal), ACTOR, planner)
    assert result.task_state == "waiting_user"
    tid = result.task_id
    for reply in ("邮箱是alex@example.invalid", '{"email":"replacement@example.invalid"}', "用户名是staff_b"):
        result = await service.plan(
            TaskRequest(goal=reply, taskId=tid, taskRevision=result.task_revision), ACTOR, planner
        )
        if reply != "用户名是staff_b":
            assert not result.plan and "用户名" in result.question and "邮箱" not in result.question
    assert result.task_state == "awaiting_confirmation"
    assert next(s.params for s in result.plan if s.command == MEMBER) == dict(
        username="staff_b", email="alex@example.invalid", full_name="小明"
    )
    assert eng._generate_plan_response.await_count == 3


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
