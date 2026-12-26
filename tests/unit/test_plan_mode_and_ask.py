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


async def _build_container(
    tmp_path: Path, turn_runner: Any, *, in_turn_orchestration: bool = True
) -> AppContainer:
    import dataclasses

    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    if not in_turn_orchestration:
        cfg = dataclasses.replace(
            cfg,
            pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
        )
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

    container = await _build_container(tmp_path, turn_runner, in_turn_orchestration=False)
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


@pytest.mark.asyncio
async def test_plan_fields_sqlite_persistence_and_migration(tmp_path: Path) -> None:
    import aiosqlite

    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.domain.models import Task

    db_path = tmp_path / "fresh.db"
    storage = SQLiteStorageAdapter(db_path)
    await storage.initialize()
    default_task = Task(
        id="session_plan_defaults",
        title="Defaults",
        prompt="Check defaults",
        plan_mode=True,
    )
    await storage.upsert_task(default_task)
    loaded_default = await storage.get_task(default_task.id)
    assert loaded_default is not None
    assert loaded_default.plan_markdown is None
    assert loaded_default.plan_approved is False

    saved_task = Task(
        id="session_plan_saved",
        title="Saved plan",
        prompt="Implement feature",
        plan_mode=True,
        plan_markdown="## Plan\n1. Step A\n2. Step B",
        plan_approved=True,
    )
    await storage.upsert_task(saved_task)
    loaded_saved = await storage.get_task(saved_task.id)
    assert loaded_saved is not None
    assert loaded_saved.plan_markdown == "## Plan\n1. Step A\n2. Step B"
    assert loaded_saved.plan_approved is True

    # Legacy DB without plan_markdown / plan_approved columns migrates cleanly
    legacy_db = tmp_path / "legacy.db"
    async with aiosqlite.connect(legacy_db) as conn:
        await conn.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                mode TEXT NOT NULL,
                domain TEXT,
                target TEXT,
                pipeline_template TEXT,
                conversation_id TEXT,
                worktree_path TEXT,
                branch_name TEXT,
                touched_repos_json TEXT NOT NULL DEFAULT '[]',
                max_usd REAL,
                extra_usd_granted REAL NOT NULL DEFAULT 0.0,
                review_gate INTEGER NOT NULL DEFAULT 0,
                plan_mode INTEGER NOT NULL DEFAULT 0,
                pending_question TEXT,
                review_summary TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO tasks (
                id, title, prompt, status, mode, plan_mode, created_at, updated_at
            ) VALUES (
                'session_legacy_1', 'Legacy', 'Do work', 'WAITING_FOR_INPUT', 'multi', 1,
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            );
            """
        )
        await conn.commit()

    migrated = SQLiteStorageAdapter(legacy_db)
    await migrated.initialize()
    async with aiosqlite.connect(legacy_db) as conn:
        cur = await conn.execute("PRAGMA table_info(tasks)")
        cols = {row[1] for row in await cur.fetchall()}
    assert "plan_markdown" in cols
    assert "plan_approved" in cols

    legacy_task = await migrated.get_task("session_legacy_1")
    assert legacy_task is not None
    assert legacy_task.plan_mode is True
    assert legacy_task.plan_markdown is None
    assert legacy_task.plan_approved is False


@pytest.mark.asyncio
async def test_plan_review_chat_qa_preserves_plan_and_stays_in_review(tmp_path: Path) -> None:
    # Path A: fallback WAITING_FOR_INPUT (no live PendingInteraction future)
    seen_prompts: list[str] = []
    qa_dispatch_err: list[str] = []
    turn_idx = 0

    async def turn_runner_fallback(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal turn_idx
        usage = TokenUsage(prompt_tokens=40, candidate_tokens=20, total_tokens=60)
        if ctx.get("role") == AgentRole.ORCHESTRATOR:
            turn_idx += 1
            seen_prompts.append(ctx.get("prompt", ""))
            if turn_idx == 1:
                return StageTurnResult(
                    response_text="## Proposed Plan\n1. Inspect module\n2. Patch logic",
                    usage=usage,
                )
            tools = {t.__name__: t for t in ctx.get("tools", ())}
            err = await tools["dispatch_work_unit"](
                domain="docs", target="", prompt="Should be blocked during Q&A"
            )
            qa_dispatch_err.append(str(err))
            return StageTurnResult(
                response_text="Step 2 only updates the validation branch without changing callers.",
                usage=usage,
            )
        return StageTurnResult(response_text="Done", usage=usage)

    container = await _build_container(tmp_path / "fallback", turn_runner_fallback)
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        task = await container.scheduler.create_and_enqueue_session(
            "Plan a safe change", domain="docs", mode="multi", plan_mode=True, use_worktree=False
        )
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.WAITING_FOR_INPUT:
                break
            await asyncio.sleep(0.02)
        t1 = await container.storage.get_task(task.id)
        assert t1 is not None
        assert t1.status == TaskStatus.WAITING_FOR_INPUT
        assert t1.plan_markdown == "## Proposed Plan\n1. Inspect module\n2. Patch logic"
        assert t1.plan_approved is False

        await container.scheduler.send_message(task.id, "Does step 2 break callers?")
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            msgs = await container.storage.list_task_messages(task.id)
            if (
                t
                and t.status == TaskStatus.WAITING_FOR_INPUT
                and any("validation branch" in m.content for m in msgs)
            ):
                break
            await asyncio.sleep(0.02)

        t2 = await container.storage.get_task(task.id)
        assert t2 is not None
        assert t2.status == TaskStatus.WAITING_FOR_INPUT
        assert t2.plan_markdown == "## Proposed Plan\n1. Inspect module\n2. Patch logic"
        assert t2.plan_approved is False
        assert len(seen_prompts) == 2
        assert "[PLAN Q&A" in seen_prompts[1]
        assert qa_dispatch_err and "PLAN MODE" in qa_dispatch_err[0]
        msgs = await container.storage.list_task_messages(task.id)
        user_msgs = [m.content for m in msgs if m.sender == "user"]
        assert "Does step 2 break callers?" in user_msgs
        assert not any(m.startswith("[Answer]") or m.startswith("[PLAN Q&A") for m in user_msgs)
    finally:
        await container.scheduler.shutdown()

    # Path B: live PendingInteraction future while suspended in ask_question
    live_answers: list[str] = []

    async def turn_runner_live(ctx: dict[str, Any]) -> StageTurnResult:
        usage = TokenUsage(prompt_tokens=40, candidate_tokens=20, total_tokens=60)
        if ctx.get("role") == AgentRole.ORCHESTRATOR:
            icb = ctx["interaction_callback"]
            ans = await icb(
                [
                    {
                        "question": "## Live Plan\n1. Add helper\n2. Add test",
                        "options": [
                            {"id": "approve", "text": "Approve plan and start implementation"},
                            {"id": "revise", "text": "Revise plan"},
                        ],
                    }
                ]
            )
            live_answers.extend(ans)
            return StageTurnResult(
                response_text="The helper only lives in utils.py.",
                usage=usage,
            )
        return StageTurnResult(response_text="Done", usage=usage)

    container_live = await _build_container(tmp_path / "live", turn_runner_live)
    await container_live.scheduler.start(enqueue_existing_queued=False)
    try:
        task_live = await container_live.scheduler.create_and_enqueue_session(
            "Plan helper", domain="docs", mode="multi", plan_mode=True, use_worktree=False
        )
        for _ in range(100):
            t = await container_live.storage.get_task(task_live.id)
            if t and t.status == TaskStatus.WAITING_FOR_INPUT:
                break
            await asyncio.sleep(0.02)
        t_wait = await container_live.storage.get_task(task_live.id)
        assert t_wait is not None
        assert t_wait.plan_markdown == "## Live Plan\n1. Add helper\n2. Add test"

        await container_live.scheduler.send_message(task_live.id, "Where does the helper live?")
        for _ in range(100):
            t = await container_live.storage.get_task(task_live.id)
            msgs = await container_live.storage.list_task_messages(task_live.id)
            if (
                t
                and t.status == TaskStatus.WAITING_FOR_INPUT
                and any("utils.py" in m.content for m in msgs)
            ):
                break
            await asyncio.sleep(0.02)

        t_after = await container_live.storage.get_task(task_live.id)
        assert t_after is not None
        assert t_after.status == TaskStatus.WAITING_FOR_INPUT
        assert t_after.plan_markdown == "## Live Plan\n1. Add helper\n2. Add test"
        assert t_after.plan_approved is False
        assert live_answers and live_answers[0].startswith("[PLAN Q&A")
    finally:
        await container_live.scheduler.shutdown()


@pytest.mark.asyncio
async def test_plan_revision_updates_plan_and_approval_dispatches_work_unit(tmp_path: Path) -> None:
    orch_turn = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal orch_turn
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=40, candidate_tokens=20, total_tokens=60)
        if role == AgentRole.ORCHESTRATOR:
            orch_turn += 1
            tools = {t.__name__: t for t in ctx.get("tools", ())}
            if orch_turn == 1:
                return StageTurnResult(
                    response_text="## Plan v1\n1. Initial step",
                    usage=usage,
                )
            if orch_turn == 2:
                return StageTurnResult(
                    response_text="## Plan v2\n1. Initial step\n2. Add unit tests",
                    usage=usage,
                )
            msg = await tools["dispatch_work_unit"](
                domain="docs",
                target="",
                pipeline_template="standard_change",
                prompt="Execute Plan v2",
            )
            assert "wu_" in str(msg) and "completed=True" in str(msg)
            return StageTurnResult(response_text="Dispatched WorkUnit.", usage=usage)
        if role in {AgentRole.JUNIOR_CODER, AgentRole.SENIOR_CODER, AgentRole.DOC_WRITER}:
            target_md = Path(ctx["worktree_path"]) / "docs" / "README.md"
            target_md.parent.mkdir(parents=True, exist_ok=True)
            target_md.write_text("# Updated\n", encoding="utf-8")
            return StageTurnResult(response_text="Updated README.", usage=usage, files_modified=True)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        return StageTurnResult(response_text="Done", usage=usage, files_modified=False)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(
        cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _ws: {
            "recipes": {},
            "modules": {
                "docs": {"recipes": {}},
                "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
            },
        },
    )
    await container.storage.initialize()
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        task = await container.scheduler.create_and_enqueue_session(
            "Build feature with tests",
            domain="docs",
            mode="multi",
            plan_mode=True,
            use_worktree=False,
        )
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.WAITING_FOR_INPUT:
                break
            await asyncio.sleep(0.02)

        t1 = await container.storage.get_task(task.id)
        assert t1 is not None
        assert t1.plan_markdown == "## Plan v1\n1. Initial step"
        assert t1.plan_approved is False

        await container.scheduler.answer_interaction(task.id, ["Revise plan: add unit tests"])
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.WAITING_FOR_INPUT and orch_turn >= 2:
                break
            await asyncio.sleep(0.02)

        t2 = await container.storage.get_task(task.id)
        assert t2 is not None
        assert t2.status == TaskStatus.WAITING_FOR_INPUT
        assert t2.plan_approved is False
        assert t2.plan_markdown == "## Plan v2\n1. Initial step\n2. Add unit tests"

        await container.scheduler.answer_interaction(
            task.id, ["Approve plan and start implementation"]
        )
        for _ in range(100):
            t = await container.storage.get_task(task.id)
            if t and t.status == TaskStatus.COMPLETED:
                break
            await asyncio.sleep(0.02)

        t3 = await container.storage.get_task(task.id)
        assert t3 is not None
        assert t3.status == TaskStatus.COMPLETED
        assert t3.plan_approved is True
        wus = await container.storage.list_work_units(task.id)
        assert len(wus) == 1
        assert wus[0].status == "COMPLETED"
    finally:
        await container.scheduler.shutdown()


@pytest.mark.asyncio
async def test_plan_approval_accepts_recommended_prefix_and_survives_connection_drop(
    tmp_path: Path,
) -> None:
    """'(Recommended) Approve ...' unlocks Plan Mode, and WS drop during ask_question keeps WAITING_FOR_INPUT."""
    from app.application.session_runner_service import _is_explicit_plan_approval

    assert _is_explicit_plan_approval(
        "(Recommended) Approve plan and start implementation (move zsh to extra)"
    )
    assert not _is_explicit_plan_approval("(Recommended) Revise plan")

    class ConnectionClosedError(RuntimeError):
        pass

    turn_num = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal turn_num
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30)
        if role == AgentRole.ORCHESTRATOR:
            turn_num += 1
            tools = {t.__name__: t for t in ctx.get("tools", ())}
            icb = ctx["interaction_callback"]
            if turn_num == 1:
                await icb(
                    [
                        {
                            "question": "## Plan\n1. Update docs\n\nApprove?",
                            "options": [
                                {"id": "approve", "text": "(Recommended) Approve plan and start implementation"},
                                {"id": "revise", "text": "Revise plan"},
                            ],
                        }
                    ]
                )
            msg = await tools["dispatch_work_unit"](
                domain="docs", target="", prompt="Update docs"
            )
            assert not msg.startswith("PLAN MODE:"), msg
            return StageTurnResult(response_text="Dispatched.", usage=usage)
        if role in {AgentRole.JUNIOR_CODER, AgentRole.SENIOR_CODER, AgentRole.DOC_WRITER}:
            target_md = Path(ctx["worktree_path"]) / "docs" / "README.md"
            target_md.parent.mkdir(parents=True, exist_ok=True)
            target_md.write_text("# Updated\n", encoding="utf-8")
            return StageTurnResult(response_text="Updated README.", usage=usage, files_modified=True)
        return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(
        cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _ws: {
            "recipes": {"lint": {"name": "lint", "doc": "lint", "parameters": []}},
            "modules": {"docs": {"recipes": {}}},
        },
    )
    await container.storage.initialize()
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        # Simulate idle WebSocket drop while ask_question is suspended
        async def _drop_interact(_questions: list[dict[str, Any]]) -> list[str]:
            raise ConnectionClosedError("no close frame received or sent")

        res1 = await container.session_runner.execute_prompt(
            "Update docs",
            domain="docs",
            mode="multi",
            plan_mode=True,
            use_worktree=False,
            interaction_callback=_drop_interact,
        )
        assert res1.task.status == TaskStatus.WAITING_FOR_INPUT
        assert res1.task.pending_question is not None
        assert res1.task.error_message is None

        # User clicks "(Recommended) Approve ..." after the connection drop -> resumes & dispatches cleanly
        await container.scheduler.answer_interaction(
            res1.task.id,
            ["(Recommended) Approve plan and start implementation"],
        )
        for _ in range(100):
            t = await container.storage.get_task(res1.task.id)
            if t and t.status == TaskStatus.COMPLETED:
                break
            await asyncio.sleep(0.02)

        final_task = await container.storage.get_task(res1.task.id)
        assert final_task is not None
        assert final_task.status == TaskStatus.COMPLETED
        assert final_task.plan_approved is True
    finally:
        await container.scheduler.shutdown()


