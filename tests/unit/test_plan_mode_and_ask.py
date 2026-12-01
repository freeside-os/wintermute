"""Unit tests for Plan Mode gating and Project/Codebase Q&A (`ask` mode)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.application.ports import StageTurnResult
from app.application.session_runner_service import _is_read_only_query
from app.bootstrap.config import load_config
from app.bootstrap.container import AppContainer, build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, TaskStatus


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {"recipes": {}, "modules": {"docs": {"recipes": {}}, "git": {"recipes": {}}}}


async def _build_container(tmp_path: Path, turn_runner: Any) -> AppContainer:
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(cfg, turn_runner=turn_runner, dump_provider=_fake_dump)
    await container.storage.initialize()
    return container


def test_read_only_query_detection_covers_project_questions() -> None:
    assert _is_read_only_query("how does straylightd mount overlayfs?")
    assert _is_read_only_query("where is create_pull_request defined?")
    assert _is_read_only_query("why does pkg::verify check dest_dir?")
    assert _is_read_only_query("does wintermute support session templates?")
    assert not _is_read_only_query("fix the overlayfs mount bug in straylightd")
    assert not _is_read_only_query("upgrade zlib to 1.3.1")


@pytest.mark.asyncio
async def test_plan_mode_blocks_dispatch_until_user_approves(tmp_path: Path) -> None:
    seen: dict[str, Any] = {"premature_err": "", "revise_err": "", "dispatched_msg": ""}

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        if role == AgentRole.ORCHESTRATOR and "PLAN MODE IS ACTIVE" in ctx.get("prompt", ""):
            tools = {t.__name__: t for t in ctx.get("tools", ())}
            dispatch = tools["dispatch_work_unit"]
            icb = ctx["interaction_callback"]

            # 1. Premature dispatch before approval must be blocked
            seen["premature_err"] = await dispatch(
                domain="docs", target="", prompt="Update docs"
            )
            assert "PLAN MODE" in seen["premature_err"]

            # 2. If user replies "Revise plan", dispatch remains blocked
            ans1 = await icb([{"question": "Plan: update docs. Approve?", "options": []}])
            assert ans1 == ["Revise plan: include examples"]
            seen["revise_err"] = await dispatch(
                domain="docs", target="", prompt="Update docs"
            )
            assert "PLAN MODE" in seen["revise_err"]

            # 3. Once user approves, dispatch succeeds
            ans2 = await icb([{"question": "Revised plan: update docs + examples. Approve?", "options": []}])
            assert ans2 == ["Approve plan and start implementation"]
            seen["dispatched_msg"] = await dispatch(
                domain="docs", target="", prompt="Update docs with examples"
            )
            assert seen["dispatched_msg"].startswith("Dispatched wu_")
            return StageTurnResult(response_text="Plan approved and dispatched.", usage=usage)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        return StageTurnResult(response_text="Done", usage=usage, files_modified=False)

    container = await _build_container(tmp_path, turn_runner)
    answers_iter = iter(
        [
            ["Revise plan: include examples"],
            ["Approve plan and start implementation"],
        ]
    )

    async def _interact(_questions: list[dict[str, Any]]) -> list[str]:
        return next(answers_iter)

    res = await container.session_runner.execute_prompt(
        "Update docs with examples",
        mode="multi",
        plan_mode=True,
        use_worktree=False,
        interaction_callback=_interact,
    )
    assert res.task.plan_mode is True
    assert len(res.work_units) == 1
    assert res.work_units[0].prompt == "Update docs with examples"


@pytest.mark.asyncio
async def test_ask_mode_runs_researcher_hydrogen_low_without_work_units(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        calls.append(
            {
                "role": ctx["role"],
                "model": ctx.get("model") or ctx.get("model_id"),
                "thinking_level": ctx.get("thinking_level"),
                "tool_names": [getattr(t, "__name__", "") for t in ctx.get("tools", ())],
            }
        )
        usage = TokenUsage(prompt_tokens=80, candidate_tokens=40, total_tokens=120)
        return StageTurnResult(
            response_text="OverlayFS lower/upper layers are documented in `docs/architecture.md`.",
            usage=usage,
        )

    container = await _build_container(tmp_path, turn_runner)
    res = await container.session_runner.execute_prompt(
        "How does Freeside configure /etc with OverlayFS?",
        mode="ask",
        use_worktree=False,
    )
    assert res.task.status == TaskStatus.IDLE, f"error={res.task.error_message} summary={res.summary}"
    assert res.task.mode == "ask"
    assert res.work_units == []
    assert len(calls) == 1
    assert container.config.agents["researcher"].model == "hydrogen"
    assert container.config.agents["researcher"].thinking_level == "low"
    assert calls[0]["role"] == AgentRole.RESEARCHER
    assert "dispatch_work_unit" not in calls[0]["tool_names"]
    assert "OverlayFS" in res.summary


@pytest.mark.asyncio
async def test_resume_session_sends_continue_prompt_when_prior_messages_exist(
    tmp_path: Path,
) -> None:
    from app.domain.models import Task, TaskMessage

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="ok",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    container = await _build_container(tmp_path, turn_runner)
    task = Task(
        id="session_resume_1",
        title="Paused session",
        prompt="Original initial prompt",
        status=TaskStatus.PAUSED,
        mode="multi",
    )
    await container.storage.upsert_task(task)
    await container.storage.append_task_message(
        TaskMessage(
            id="msg_1",
            task_id=task.id,
            sender="user",
            content="Original initial prompt",
        )
    )
    await container.scheduler.resume_session(task.id)
    job = container.scheduler._queued_jobs.get(task.id)
    assert job is not None
    assert job.prompt != "Original initial prompt"
    assert "Continue and resume" in job.prompt


@pytest.mark.asyncio
async def test_scheduled_plan_mode_initial_turn_activates_plan_gate(tmp_path: Path) -> None:
    from app.domain.models import Task

    seen_prompts: list[str] = []
    seen_err = ""

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal seen_err
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        if role == AgentRole.ORCHESTRATOR and "PLAN MODE IS ACTIVE" in ctx.get("prompt", ""):
            seen_prompts.append(ctx.get("prompt", ""))
            tools = {t.__name__: t for t in ctx.get("tools", ())}
            dispatch = tools["dispatch_work_unit"]
            icb = ctx["interaction_callback"]
            seen_err = await dispatch(domain="docs", target="", prompt="Update docs")
            assert "PLAN MODE" in seen_err
            ans = await icb([{"question": "Approve plan?", "options": []}])
            assert ans == ["Approve plan and start implementation"]
            msg = await dispatch(domain="docs", target="", prompt="Update docs")
            assert msg.startswith("Dispatched wu_")
            return StageTurnResult(response_text="Plan approved and dispatched.", usage=usage)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        return StageTurnResult(response_text="Done", usage=usage, files_modified=False)

    container = await _build_container(tmp_path, turn_runner)
    task = Task(
        id="session_sched_plan_1",
        title="Scheduled plan session",
        prompt="Update docs",
        status=TaskStatus.QUEUED,
        mode="multi",
        plan_mode=True,
    )
    await container.storage.upsert_task(task)

    async def _approve(_questions: list[dict[str, Any]]) -> list[str]:
        return ["Approve plan and start implementation"]

    res = await container.session_runner.execute_prompt(
        "Update docs",
        task_id=task.id,
        mode="multi",
        plan_mode=True,
        use_worktree=False,
        interaction_callback=_approve,
    )
    assert any("PLAN MODE IS ACTIVE" in p for p in seen_prompts)
    assert "PLAN MODE" in seen_err
    assert len(res.work_units) == 1


@pytest.mark.asyncio
async def test_plan_mode_without_ask_question_transitions_to_waiting_for_input(
    tmp_path: Path,
) -> None:
    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        return StageTurnResult(
            response_text="Proposed plan:\n1. Inspect fstools\n2. Update pkg.py",
            usage=usage,
        )

    container = await _build_container(tmp_path, turn_runner)
    res = await container.session_runner.execute_prompt(
        "Fix pkg staleness",
        mode="multi",
        plan_mode=True,
        use_worktree=False,
    )
    assert res.task.status == TaskStatus.WAITING_FOR_INPUT
    assert res.task.pending_question is not None
    assert "Approve" in res.task.pending_question
    events = await container.storage.list_events(res.task.id)
    assert any(ev.event_type == "TASK_WAITING_FOR_INPUT" for ev in events)


@pytest.mark.asyncio
async def test_escalation_resolved_noop_still_executes_recovery_units(tmp_path: Path) -> None:
    from app.domain.models import WorkUnit

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        usage = TokenUsage(prompt_tokens=50, candidate_tokens=25, total_tokens=75)
        tools = {t.__name__: t for t in ctx.get("tools", ())}
        if role == AgentRole.ORCHESTRATOR and wu is None and "dispatch_work_unit" in tools:
            await tools["dispatch_work_unit"](
                domain="packages",
                target="cryptsetup",
                pipeline_template="standard_change",
                prompt="Investigate cryptsetup",
            )
            return StageTurnResult(response_text="Dispatched.", usage=usage)
        if role == AgentRole.ORCHESTRATOR and wu is not None and "resolve_work_unit" in tools:
            await tools["resolve_work_unit"](
                summary="No changes needed in cryptsetup.",
                work_unit_id=wu.id,
            )
            await tools["dispatch_work_unit"](
                domain="docs",
                target="",
                prompt="Fix docs follow-up",
            )
            return StageTurnResult(response_text="Resolved and dispatched follow-up.", usage=usage)
        if wu is not None and wu.domain == "packages" and role == AgentRole.SENIOR_CODER:
            return StageTurnResult(
                response_text="Needs fstools change instead.",
                usage=usage,
                escalated=True,
                escalation_reason="Root cause is elsewhere",
            )
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        return StageTurnResult(response_text="Done", usage=usage, files_modified=False)

    container = await _build_container(tmp_path, turn_runner)
    res = await container.session_runner.execute_prompt(
        "Investigate cryptsetup",
        mode="multi",
        use_worktree=False,
    )
    assert len(res.work_units) == 2
    by_domain = {w.domain: w for w in res.work_units}
    assert by_domain["packages"].status == "COMPLETED"
    assert by_domain["docs"].status != "PENDING"


@pytest.mark.asyncio
async def test_plan_mode_requires_explicit_approval_for_freeform_feedback(tmp_path: Path) -> None:
    dispatched_during_feedback: list[bool] = []
    turn_count = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal turn_count
        turn_count += 1
        if ctx.get("role") == AgentRole.ORCHESTRATOR:
            tools = {t.__name__: t for t in ctx.get("tools", ())}
            icb = ctx["interaction_callback"]
            dispatch_fn = tools["dispatch_work_unit"]
            if turn_count == 1:
                await icb(
                    [
                        {
                            "question": "## Plan\n1. Do X",
                            "options": [
                                {"id": "approve", "text": "Approve plan and start implementation"},
                                {"id": "revise", "text": "Revise plan"},
                            ],
                        }
                    ]
                )
                # Attempt dispatch after freeform feedback (not explicit approval)
                res = await dispatch_fn(
                    prompt="Do X",
                    domain="docs",
                    target="docs",
                )
                dispatched_during_feedback.append("PLAN MODE" not in str(res))

                await icb(
                    [
                        {
                            "question": "## Revised Plan\n1. Split into two",
                            "options": [
                                {"id": "approve", "text": "Approve plan and start implementation"},
                                {"id": "revise", "text": "Revise plan"},
                            ],
                        }
                    ]
                )
                res2 = await dispatch_fn(
                    prompt="Do X",
                    domain="docs",
                    target="docs",
                )
                dispatched_during_feedback.append("PLAN MODE" not in str(res2))
                return StageTurnResult(
                    response_text="Dispatched.",
                    usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
                )
        return StageTurnResult(
            response_text="Stage done",
            usage=TokenUsage(prompt_tokens=5, candidate_tokens=2, total_tokens=7),
        )

    container = await _build_container(tmp_path, turn_runner)
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        task = await container.scheduler.create_and_enqueue_session(
            "Plan something", domain="docs", mode="multi", plan_mode=True, use_worktree=False
        )
        # Wait for first WAITING_FOR_INPUT
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.WAITING_FOR_INPUT:
                break
            await asyncio.sleep(0.02)
        # Answer with freeform feedback without the word "revise"
        await container.scheduler.answer_interaction(
            task.id, ["Please split this into two WorkUnits"]
        )
        # Wait for second WAITING_FOR_INPUT
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.WAITING_FOR_INPUT:
                break
            await asyncio.sleep(0.02)
        # Now explicitly approve
        await container.scheduler.answer_interaction(
            task.id, ["Approve plan and start implementation"]
        )
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.COMPLETED:
                break
            await asyncio.sleep(0.02)
        assert dispatched_during_feedback == [False, True]
    finally:
        await container.scheduler.shutdown()

