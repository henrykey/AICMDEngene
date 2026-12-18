"""Offline task-language regressions. No live models, tools or database."""

import asyncio
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from src.services.membership_llm_client import MembershipChatError
from src.services.task_language import task_language, reply_language
from src.models.models import TaskRequest
from src.models.execution import ExecutionRecord
from src.services.execution_engine import ExecutionEngine
from src.services.execution_replanning import automatic_recovery_decision
from src.services import membership_facts as facts
from tests.test_task_lifecycle import setup, ACTOR
from tests.test_planning_facts import (
    engine_with,
    SKILL,
    publisher,
    delta,
    SOURCE,
    CHINESE_SOURCE,
)
from tests.test_direct_goal_coverage import environment

GOALS = {"en": "List members", "zh": "查询成员"}
DOMAINS = ["member", "org", "role", "resource", "permission"]
LABELS = {
    "en": [
        "List members",
        "List organizations",
        "List roles",
        "List resources",
        "List permissions",
    ],
    "zh": ["查询成员", "查询组织", "查询角色", "查询资源", "查询权限"],
}


def check_text(text, lang):
    assert text and bool(re.search(r"[一-龥]", text)) == (lang == "zh"), text


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", DOMAINS)
async def test_directory_descriptions_reviews_and_history(domain):
    async def run(lang):
        index = DOMAINS.index(domain)
        label = LABELS[lang][index]
        engine = engine_with(
            dict(kind="list", language="zh" if lang == "en" else "en", domains=[domain])
        )
        service, _ = setup()
        result = await service.plan(
            TaskRequest(goal=label),
            ACTOR,
            lambda req: engine._plan_task(
                req,
                1,
                "actor",
                "fixture",
                {"text": SKILL["text"] + "\n### 岗位核对\ncheck positions"},
            ),
        )
        assert (
            result.plan[0].description
            == result.goal_review.requirements[0].requirement
            == label
        )
        assert result.assistant_message == label
        saved = service.view(await service.get(result.task_id, ACTOR))["planResponse"]
        assert saved["replyLanguage"] == result.reply_language == lang
        return [(step.command, step.params) for step in result.plan]

    en, zh = await asyncio.gather(run("en"), run("zh"))
    assert en == zh


@pytest.mark.parametrize("lang", GOALS)
@pytest.mark.asyncio
async def test_direct_read_and_clarification(lang):
    for question in ["", "Which member?" if lang == "en" else "哪位成员？"]:
        direct, registry = environment(
            dict(confidence=1, covers_goal=True, params={}, question=question)
        )
        result = await direct.try_execute(GOALS[lang], 7, "caller", "19")
        for text in [
            result.assistant_message,
            result.user_plan.headline,
            result.user_plan.summary,
        ]:
            check_text(text, lang)
        registry.execute_command.assert_not_awaited()


@pytest.mark.parametrize(
    "status",
    [
        "queued",
        "timeout",
        "rollback",
        "running",
        "completed",
        "cancelled",
        "needs_review",
        "failed",
        "partial_failed",
    ],
)
@pytest.mark.parametrize("lang", GOALS)
def test_execution_and_recovery(lang, status):
    execution = ExecutionRecord(
        _id="a" * 24,
        tenant_id=7,
        plan_id="p",
        total_steps=1,
        global_timeout=60,
        task_id="b" * 32,
        task_revision=1,
        created_by="19",
        status=status,
        original_goal=GOALS[lang],
        verification={
            "status": "verified",
            "goal": {
                "status": "verified",
                "requirements": [{"status": "query_completed"}],
            },
        },
    )
    engine = ExecutionEngine(None)
    summary = engine._build_execution_user_summary(execution, [])
    for text in [
        summary.headline,
        summary.summary,
        summary.next_action,
        *summary.detail_lines,
    ]:
        if text:
            check_text(text, lang)
    for changes in [
        dict(cancel_requested=True),
        dict(unknown_steps=1),
        dict(attempts=3),
    ]:
        decision = automatic_recovery_decision(
            execution.model_copy(update=changes), [], {}
        )
        assert decision["action"] == "stopped"
        check_text(decision["message"], lang)


@pytest.mark.parametrize("lang", GOALS)
@pytest.mark.asyncio
async def test_interrupted_planning_recovery(lang):
    service, tasks = setup()
    task = await service.plan(
        TaskRequest(goal=GOALS[lang]),
        ACTOR,
        AsyncMock(
            return_value=dict(type="clarification_needed", confidence=1, question="?")
        ),
    )
    row = tasks.rows[task.task_id]
    row.update(
        status="created",
        response=None,
        created_at=row["created_at"] - timedelta(minutes=5),
    )
    updated = await service.continue_task(
        task.task_id, task.task_revision, ACTOR, None, None
    )
    check_text(updated["response"]["assistantMessage"], lang)


@pytest.mark.parametrize(
    "kind", ["resource_create", "resource_lookup", "role_read_grant", "onboard"]
)
def test_write_plans_keep_parameters_and_verification(kind):
    def build(lang):
        if kind == "onboard":
            fixed = dict(
                language=lang,
                tenant=7,
                org=["2", "Sales"],
                role=["3", "Editor"],
                relation="primary",
                name="Alex",
                username="alex",
                email="alex@example.invalid",
            )
        else:
            data = dict(kind=kind, language=lang, system_code="draft")
            if kind == "resource_create":
                data.update(name="Draft", type="data", access_mode="whitelist")
            if kind == "role_read_grant":
                data = dict(kind=kind, language=lang, resource_id=2, role_id=3)
            fixed = facts.resource_intent(data, "Draft draft 2 3", 7)[0][
                "source_details"
            ]["fixed"]
        steps, requirements = facts.fixed_plan(fixed)
        for row in steps:
            check_text(row["description"], lang)
        for requirement in requirements:
            check_text(requirement["requirement"], lang)
        return (
            [(s["command"], s["params"]) for s in steps],
            [(r["verification_kind"], r["steps"]) for r in requirements],
        )

    assert build("en") == build("zh")


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", GOALS)
async def test_reply_after_reopening_uses_saved_goal_through_confirmation(lang):
    service, tasks = setup()
    goal = CHINESE_SOURCE if lang == "zh" else SOURCE
    engine = engine_with(
        publisher(),
        delta(
            ["May", "email", "set", "may@example.invalid", "may@example.invalid"],
            ["Jo", "email", "set", "jo@example.invalid", "jo@example.invalid"],
        ),
    )

    async def planner(req):
        assert req.goal == goal
        return await engine._plan_task(req, 1, "actor", "fixture", SKILL)

    first = await service.plan(TaskRequest(goal=goal), ACTOR, planner)
    assert first.task_state == "waiting_user"
    check_text(first.question, lang)
    service = type(service)({"assistant_tasks": tasks})
    answer = (
        "Please use these addresses"
        if lang == "zh"
        else "请使用这两个邮箱，分别对应这两位新员工，请继续规划并等待确认"
    )
    result = await service.plan(
        TaskRequest(
            goal=answer + " May may@example.invalid Jo jo@example.invalid",
            taskId=first.task_id,
            taskRevision=first.task_revision,
        ),
        ACTOR,
        planner,
    )
    assert result.reply_language == lang
    assert result.task_state == "awaiting_confirmation"
    check_text(result.assistant_message, lang)
    for item in result.plan:
        check_text(item.description, lang)
    executor = SimpleNamespace(execute_plan=AsyncMock(return_value="fixture"))
    await service.execute(result.task_id, result.task_revision, ACTOR, executor)
    request = executor.execute_plan.await_args.args[0]
    assert request.goal == goal
    assert request.plan == [step.model_dump() for step in result.plan]


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", GOALS)
async def test_language_stays_with_outer_task_during_readback(lang):
    other = "zh" if lang == "en" else "en"
    engine = engine_with(dict(kind="list", language=other, domains=["resource"]))
    with task_language(GOALS[lang]):
        result = await engine._plan_task(
            TaskRequest(goal=LABELS[other][3]),
            1,
            "actor",
            "fixture",
            {"text": SKILL["text"] + "\n### 岗位核对\ncheck positions"},
        )
        assert result.assistant_message == LABELS[lang][3]
        check_text(result.user_plan.headline, lang)
    assert reply_language.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", GOALS)
@pytest.mark.parametrize(
    "error", [MembershipChatError(503, "LLM_NOT_CONFIGURED"), asyncio.TimeoutError()]
)
async def test_failure_message_survives_reopening(lang, error):
    service, tasks = setup()
    planner = AsyncMock(side_effect=error)
    if isinstance(error, HTTPException):
        with pytest.raises(HTTPException):
            await service.plan(TaskRequest(goal=GOALS[lang]), ACTOR, planner)
    else:
        await service.plan(TaskRequest(goal=GOALS[lang]), ACTOR, planner)
    card = service.view(next(iter(tasks.rows.values())))["planResponse"]
    assert card["replyLanguage"] == lang
    check_text(card["assistantMessage"], lang)
    if isinstance(error, MembershipChatError):
        assert ("No LLM" if lang == "en" else "未配置") in card["assistantMessage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", GOALS)
@pytest.mark.parametrize("outcome", ["partial_failed", "completed", "cancelled"])
async def test_saved_recovery_and_reverification_messages(lang, outcome):
    service, tasks = setup()
    tasks.update_one = AsyncMock(return_value=SimpleNamespace(matched_count=1))
    execution = ExecutionRecord(
        _id="a" * 24,
        tenant_id=7,
        plan_id="p",
        total_steps=1,
        global_timeout=60,
        task_id="b" * 32,
        task_revision=1,
        created_by="19",
        status=outcome,
        original_goal=GOALS[lang],
        verification={
            "reverification": outcome == "completed",
            "status": "verified",
            "goal": {"status": "verified"},
        },
    )
    if outcome == "cancelled":
        tasks.update_one.side_effect = [
            SimpleNamespace(matched_count=0),
            SimpleNamespace(matched_count=1),
        ]
        service.repository = SimpleNamespace(update_execution=AsyncMock())
    await service.finish_execution(execution, recovery_pending=True)
    changes = tasks.update_one.await_args.args[1]["$set"]
    assert changes["status"] == (
        "recovering" if outcome == "partial_failed" else outcome
    )
    check_text(changes["recovery"]["message"], lang)
