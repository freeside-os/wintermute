"""Unit tests for orchestrator live progress tools (`update_focus` & `update_steps`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from google.antigravity import types

from app.adapters.inbound.web.rendering import build_jinja_env
from app.adapters.inbound.web.routes_sessions import _load_session_detail_context
from app.adapters.outbound.antigravity_harness import stream_chat_response
from app.adapters.outbound.fsdev_synthesizer import JustToolSynthesizer
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, SubagentRun, Task, TaskEvent, TaskStatus
from tests.helpers import DEFAULT_TOML_PATH, fake_just_dump


@pytest.mark.asyncio
async def test_update_focus_and_update_steps_tool_validation_and_callbacks(tmp_path: Path) -> None:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    just = JustToolSynthesizer(config=cfg, dump_provider=fake_just_dump)

    seen_focus: list[str] = []
    seen_steps: list[list[dict[str, str]]] = []

    async def _on_focus(*, focus: str) -> str:
        seen_focus.append(focus)
        return f"Focus: {focus}"

    async def _on_steps(*, steps: list[dict[str, str]]) -> str:
        seen_steps.append(steps)
        return f"Steps: {len(steps)}"

    tools = {
        fn.__name__: fn
        for fn in just.get_tools_for(
            AgentRole.ORCHESTRATOR,
            focus_callback=_on_focus,
            steps_callback=_on_steps,
        )
    }
    assert "update_focus" in tools
    assert "update_steps" in tools

    # update_focus validation + truncation
    assert (await tools["update_focus"]("   ")).startswith("Error:")
    res = await tools["update_focus"]("  Inspecting   package   manifests  ")
    assert res == "Focus: Inspecting package manifests"
    assert seen_focus[-1] == "Inspecting package manifests"

    long_res = await tools["update_focus"]("x" * 150)
    assert long_res.startswith("Focus: ")
    assert len(seen_focus[-1]) == 120
    assert seen_focus[-1].endswith("…")

    # update_steps validation
    assert (await tools["update_steps"]("{not-json")).startswith("Error:")
    assert (await tools["update_steps"]("[]")).startswith("Error:")
    too_many = json.dumps([{"title": f"Step {i}", "status": "pending"} for i in range(13)])
    assert "at most 12" in await tools["update_steps"](too_many)
    bad_status = json.dumps([{"title": "Step 1", "status": "unknown"}])
    assert "invalid status" in await tools["update_steps"](bad_status)
    empty_title = json.dumps([{"title": "  ", "status": "pending"}])
    assert "title must be non-empty" in await tools["update_steps"](empty_title)

    valid = json.dumps(
        [
            {"title": "Inspect manifests", "status": "done"},
            {"title": "Run build gate", "status": "in_progress"},
            {"title": "Commit changes", "status": "PENDING"},
        ]
    )
    ok_res = await tools["update_steps"](valid)
    assert ok_res == "Steps: 3"
    assert seen_steps[-1] == [
        {"title": "Inspect manifests", "status": "done"},
        {"title": "Run build gate", "status": "in_progress"},
        {"title": "Commit changes", "status": "pending"},
    ]


@pytest.mark.asyncio
async def test_orchestrator_view_prefers_focus_and_exposes_steps(tmp_path: Path) -> None:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg, dump_provider=fake_just_dump)
    await container.initialize(sync_pricing=False)
    try:
        task = Task(
            id="tsk_prog",
            title="Progress test",
            prompt="Check progress",
            status=TaskStatus.RUNNING,
        )
        await container.storage.upsert_task(task)
        await container.storage.append_event(
            TaskEvent(
                id="evt_1",
                task_id=task.id,
                source="harness",
                event_type="AGENT_INTENT",
                content="Inferred intent",
            )
        )
        await container.storage.append_event(
            TaskEvent(
                id="evt_2",
                task_id=task.id,
                source="orchestrator",
                event_type="ORCHESTRATOR_FOCUS",
                content="Running package lifecycle",
            )
        )
        await container.storage.append_event(
            TaskEvent(
                id="evt_3",
                task_id=task.id,
                source="orchestrator",
                event_type="ORCHESTRATOR_STEPS",
                content="1/2 done — Build package",
                metadata={
                    "steps": [
                        {"title": "Inspect recipe", "status": "done"},
                        {"title": "Build package", "status": "in_progress"},
                    ]
                },
            )
        )
        ctx = await _load_session_detail_context(container, task.id)
        orch = ctx["orchestrator"]
        assert orch["phase"] == "Running package lifecycle"
        assert orch["steps"] == [
            {"title": "Inspect recipe", "status": "done"},
            {"title": "Build package", "status": "in_progress"},
        ]
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_wu_list_omits_model_and_thinking_while_wu_details_shows_them(tmp_path: Path) -> None:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg, dump_provider=fake_just_dump)
    await container.initialize(sync_pricing=False)
    try:
        task = Task(
            id="tsk_tpl",
            title="Template test",
            prompt="Check templates",
            status=TaskStatus.RUNNING,
        )
        await container.storage.upsert_task(task)
        ctx = await _load_session_detail_context(container, task.id)
        env = build_jinja_env()
        list_html = env.get_template("partials/wu_list.html").render(**ctx)
        details_html = env.get_template("partials/wu_details.html").render(**ctx)
        assert "gemini-4-neon" not in list_html
        assert "Model <strong class=\"wm-mono\">gemini-4-neon</strong>" in details_html
        assert "Thinking <strong class=\"wm-mono\">medium</strong>" in details_html
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_stream_chat_response_emits_live_usage_and_scheduler_tracks_mid_turn_metrics(
    tmp_path: Path,
) -> None:
    class _FakeResp:
        def __init__(self) -> None:
            self.usage_metadata: Any = None

        @property
        def chunks(self):
            async def _gen():
                self.usage_metadata = types.UsageMetadata(
                    prompt_token_count=1000,
                    cached_content_token_count=0,
                    candidates_token_count=100,
                    thoughts_token_count=50,
                    total_token_count=1150,
                )
                yield types.ToolCall(
                    id="c1",
                    name="view_file",
                    args={"Path": "README.md"},
                )
                self.usage_metadata = types.UsageMetadata(
                    prompt_token_count=2000,
                    cached_content_token_count=0,
                    candidates_token_count=250,
                    thoughts_token_count=100,
                    total_token_count=2350,
                )
                yield types.ToolResult(id="c1", name="view_file", result="ok")
                yield types.Text(step_index=1, text="Done.")

            return _gen()

    events: list[tuple[str, dict[str, Any]]] = []
    text = await stream_chat_response(
        _FakeResp(),
        event_callback=lambda et, payload: events.append((et, payload)),
        role="orchestrator",
        model_id="gemini-4-neon",
        model_alias="neon",
        turn_id="turn_1",
    )
    assert text == "Done."
    usage_ticks = [p for et, p in events if et == "LIVE_USAGE_TICK"]
    assert len(usage_ticks) == 2
    assert usage_ticks[0]["total_tokens"] == 1150
    assert usage_ticks[1]["total_tokens"] == 2350

    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg, dump_provider=fake_just_dump)
    await container.initialize(sync_pricing=False)
    try:
        task = Task(
            id="tsk_live",
            title="Live metrics",
            prompt="Check live metrics",
            status=TaskStatus.RUNNING,
        )
        await container.storage.upsert_task(task)
        cb = container.scheduler._make_event_callback(task.id)
        cb(
            "TOOL_CALL_STARTED",
            {"tool": "view_file", "args": "README.md", "role": "orchestrator", "work_unit_id": None},
        )
        cb("LIVE_USAGE_TICK", usage_ticks[1])
        await asyncio.sleep(0.05)

        ctx_mid = await _load_session_detail_context(container, task.id)
        assert ctx_mid["orchestrator"]["tool_calls"] == 1
        assert ctx_mid["orchestrator"]["total_tokens"] == 2350
        assert ctx_mid["orchestrator"]["usd_cost"] > 0.0
        assert ctx_mid["total_usd"] > 0.0

        # Once COST_TICK arrives (after record_turn_usage + SubagentRun), inflight_usage clears cleanly
        entry, _ = await container.cost_controller.record_turn_usage(
            task=task,
            role=AgentRole.ORCHESTRATOR,
            model_profile=cfg.models["neon"],
            usage=TokenUsage(prompt_tokens=2000, candidate_tokens=250, thoughts_tokens=100, total_tokens=2350),
            subagent_run_id="run_1",
        )
        await container.storage.upsert_subagent_run(
            SubagentRun(
                id="run_1",
                task_id=task.id,
                work_unit_id=None,
                role=AgentRole.ORCHESTRATOR,
                model_alias="neon",
                model_id="gemini-4-neon",
                status="COMPLETED",
                total_tokens=2350,
                usd_cost=entry.usd_cost,
            )
        )
        cb("COST_TICK", {"work_unit_id": None, "role": "orchestrator"})
        ctx_after = await _load_session_detail_context(container, task.id)
        assert ctx_after["orchestrator"]["tool_calls"] == 1
        assert ctx_after["orchestrator"]["total_tokens"] == 2350
    finally:
        container.shutdown()
