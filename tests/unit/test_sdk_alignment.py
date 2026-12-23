"""Unit tests for Antigravity SDK alignment fixes across harness, pipeline, and scheduler."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
from google.antigravity import Agent, types
from google.antigravity.hooks import policy

from app.adapters.outbound.antigravity_harness import (
    AntigravityHarnessAdapter,
    build_question_hook_result,
    validate_run_workflow_args,
)
from app.adapters.outbound.fsdev_synthesizer import JustToolSynthesizer
from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.adapters.outbound.worktree_manager import WorktreeManagerAdapter
from app.application.cost_service import CostController
from app.application.pipeline import WorkUnitPipelineEngine
from app.application.ports import BudgetScope, StageTurnResult
from app.bootstrap.config import ModelProfile, load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, Task, TaskStatus, WorkUnit


def _repo_cfg(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[3]
    default_toml = repo_root / "wintermute" / "wintermute.toml"
    return load_config(workspace_root=tmp_path, default_toml_path=default_toml), repo_root


def test_build_sdk_config_upfront_model_target_templated_instructions_retry_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _repo_root = _repo_cfg(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-xyz")
    cfg.models["neon_prio"] = ModelProfile(
        alias="neon_prio",
        provider="gemini",
        model="gemini-4-neon",
        service_tier="priority",
    )
    harness = AntigravityHarnessAdapter(config=cfg)

    sdk_cfg = harness.build_sdk_agent_config(
        role=AgentRole.SENIOR_CODER,
        tools=[],
        worktree_path=str(tmp_path),
        model_override="neon_prio",
        env_overrides={"STRAYLIGHT_PACKAGES_ROOT": str(tmp_path / "packages")},
    )

    assert sdk_cfg.api_key == "test-key-xyz"
    assert Path(sdk_cfg.app_data_dir) == (tmp_path / ".wintermute" / "appdata").resolve()
    assert Path(sdk_cfg.app_data_dir).is_dir()
    assert sdk_cfg.env == {"STRAYLIGHT_PACKAGES_ROOT": str(tmp_path / "packages")}

    # Upfront ModelTarget with thinking_level + service_tier
    target = sdk_cfg.models[0]
    assert target.name == "gemini-4-neon"
    assert target.endpoint.options.thinking_level == types.ThinkingLevel.HIGH
    assert target.endpoint.options.service_tier == types.ServiceTier.PRIORITY

    # TemplatedSystemInstructions preserves identity + role_guidelines section
    assert isinstance(sdk_cfg.system_instructions, types.TemplatedSystemInstructions)
    assert sdk_cfg.system_instructions.identity == cfg.agents["senior_coder"].description
    assert sdk_cfg.system_instructions.sections[0].title == "role_guidelines"

    # RetryConfig + ToolOutputTruncationConfig
    assert sdk_cfg.retry_config.api_retry.max_retries == 6
    assert sdk_cfg.retry_config.model_output_retry.max_retries == 4
    assert sdk_cfg.capabilities.tool_output_truncation_config.max_tokens == 16_000

    # Excluded skills and empty role skills do not leak all skills_dirs
    no_skills_cfg = harness.build_sdk_agent_config(
        role=AgentRole.SENIOR_CODER,
        tools=[],
        worktree_path=str(tmp_path),
        exclude_skills=cfg.agents["senior_coder"].skills,
    )
    assert no_skills_cfg.skills_paths == []

    # Explicit-only builtins (generate_image, schedule, run_workflow) stay off unless allowed
    enabled = set(sdk_cfg.capabilities.enabled_tools or ())
    assert types.BuiltinTools.GENERATE_IMAGE not in enabled
    assert types.BuiltinTools.SCHEDULE not in enabled
    assert types.BuiltinTools.RUN_WORKFLOW not in enabled


def test_coordinator_subagent_config_wires_researcher_tools_skills_and_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(workspace_root=repo_root)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-xyz")
    harness = AntigravityHarnessAdapter(config=cfg)
    just = JustToolSynthesizer(config=cfg, dump_provider=lambda _ws: {"recipes": {}})

    def search_memory(query: str) -> str:
        """Search memory."""
        return query

    coord_tools = [*just.get_tools_for(AgentRole.ORCHESTRATOR, domain="packages"), search_memory]
    res_tools = [*just.get_tools_for(AgentRole.RESEARCHER, domain="packages"), search_memory]

    sdk_cfg = harness.build_sdk_agent_config(
        role=AgentRole.ORCHESTRATOR,
        tools=coord_tools,
        worktree_path=str(repo_root),
        subagent_tools={"researcher": res_tools},
    )

    assert len(sdk_cfg.subagents) == 1
    res_sub = sdk_cfg.subagents[0]
    assert res_sub.name == "researcher"
    assert res_sub.capabilities is not None
    sub_enabled = set(res_sub.capabilities.enabled_tools or ())
    assert {
        types.BuiltinTools.SEARCH_WEB,
        types.BuiltinTools.READ_URL_CONTENT,
        types.BuiltinTools.LIST_DIR,
        types.BuiltinTools.SEARCH_DIR,
        types.BuiltinTools.FIND_FILE,
        types.BuiltinTools.RUN_COMMAND,
    }.issubset(sub_enabled)

    # Skills override uses researcher's packages-audit, not coordinator's release-and-git
    assert isinstance(res_sub.skills_config, types.SubagentSkillsConfig)
    assert res_sub.skills_config.override_config is not None
    assert any(p.endswith("/packages-audit") for p in res_sub.skills_config.override_config.skills_paths)

    # Shared tool names (search_memory) are passed as str to avoid duplicate callable error;
    # researcher-only callables (http_fetch, escalate_to_orchestrator) are passed as callables.
    assert "search_memory" in res_sub.tools
    assert any(
        callable(t) and getattr(t, "__name__", "") == "http_fetch"
        for t in res_sub.tools
    )
    assert any(
        callable(t) and getattr(t, "__name__", "") == "escalate_to_orchestrator"
        for t in res_sub.tools
    )
    # Must not raise ValueError("Duplicate custom tool name...")
    agent = Agent(config=sdk_cfg)
    assert len(agent._config._get_all_custom_tools()) >= 2

    # Session policies must NOT deny researcher's search_web / http_fetch
    deny_tools = {
        p.tool for p in sdk_cfg.policies if p.decision == policy.Decision.DENY and p.tool != "*"
    }
    assert "search_web" not in deny_tools
    assert "http_fetch" not in deny_tools
    assert any(
        p.tool == "run_command" and p.decision == policy.Decision.ASK_USER
        for p in sdk_cfg.policies
    )

    # Orchestrator enables read-only run_workflow while keeping write/exec tools denied
    orch_enabled = set(sdk_cfg.capabilities.enabled_tools or ())
    assert types.BuiltinTools.RUN_WORKFLOW in orch_enabled
    assert types.BuiltinTools.EDIT_FILE not in orch_enabled
    assert types.BuiltinTools.CREATE_FILE not in orch_enabled
    assert {"edit_file", "create_file", "run_command"}.issubset(deny_tools)


@pytest.mark.asyncio
async def test_orchestrator_run_workflow_guard_rejects_worktree_isolation_and_budget_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _ = _repo_cfg(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-xyz")
    harness = AntigravityHarnessAdapter(config=cfg)
    budget_paused = False

    sdk_cfg = harness.build_sdk_agent_config(
        role=AgentRole.ORCHESTRATOR,
        tools=[],
        worktree_path=str(tmp_path),
        is_budget_paused=lambda: budget_paused,
    )
    assert validate_run_workflow_args({"Script": "await agent('x', workspace='inherit')"}) is None
    assert validate_run_workflow_args({"Script": "await agent('x', workspace='branch')"}) is not None
    assert validate_run_workflow_args({"Script": 'await agent("x", workspace="share")'}) is not None

    script_file = tmp_path / "wf.py"
    script_file.write_text("await agent('x', workspace='branch')\n", encoding="utf-8")
    assert validate_run_workflow_args({"ScriptPath": "wf.py"}, worktree_path=str(tmp_path)) is not None

    # Exercise the registered _guard_run_workflow hook directly
    guard_hook = next(
        h
        for h in sdk_cfg.hooks
        if getattr(getattr(h, "fn", h), "__name__", "") == "_guard_run_workflow"
    )

    class _Call:
        def __init__(self, name: str, args: dict[str, Any]) -> None:
            self.name = name
            self.args = args

    ok_res = await guard_hook.run(None, _Call("run_workflow", {"Script": "await agent('x', workspace='inherit')"}))
    assert ok_res.allow is True

    bad_res = await guard_hook.run(None, _Call("run_workflow", {"Script": "await agent('x', workspace='branch')"}))
    assert bad_res.allow is False
    assert "WorktreeManager" in bad_res.message

    budget_paused = True
    paused_res = await guard_hook.run(None, _Call("run_workflow", {"Script": "await agent('x')"}))
    assert paused_res.allow is False
    assert "PAUSED_BUDGET" in paused_res.message


def test_build_question_hook_result_handles_choice_multiselect_freeform_skip_cancel() -> None:
    q1 = types.AskQuestionEntry(
        question="Pick mode",
        options=[
            types.AskQuestionOption(id="1", text="Fast"),
            types.AskQuestionOption(id="2", text="Thorough"),
        ],
        is_multi_select=False,
    )
    q2 = types.AskQuestionEntry(
        question="Pick targets",
        options=[
            types.AskQuestionOption(id="1", text="zlib"),
            types.AskQuestionOption(id="2", text="openssl"),
        ],
        is_multi_select=True,
    )

    res = build_question_hook_result([q1, q2], ["Thorough", "1, openssl"], types)
    assert res.cancelled is False
    assert res.responses[0].selected_option_ids == ["2"]
    assert res.responses[1].selected_option_ids == ["1", "2"]

    free = build_question_hook_result([q1], ["custom answer"], types)
    assert free.responses[0].freeform_response == "custom answer"
    assert free.responses[0].selected_option_ids is None

    skipped = build_question_hook_result([q1], ["   "], types)
    assert skipped.responses[0].skipped is True

    cancelled = build_question_hook_result([q1], [], types)
    assert cancelled.cancelled is True
    assert cancelled.responses == []


@pytest.mark.asyncio
async def test_per_turn_usage_stop_reason_sandbox_check_post_tool_hook_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _ = _repo_cfg(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-xyz")
    harness = AntigravityHarnessAdapter(config=cfg)
    events: list[tuple[str, dict[str, Any]]] = []

    class _FakeConversation:
        total_usage = types.UsageMetadata(
            prompt_token_count=9000,
            cached_content_token_count=1000,
            candidates_token_count=900,
            thoughts_token_count=100,
            total_token_count=10000,
        )
        compaction_indices = ()
        turn_count = 3
        trajectory_usages: ClassVar[dict[str, Any]] = {}

    class _FakeResponse:
        def __init__(self) -> None:
            self.cancelled = False
            self.usage_metadata = types.UsageMetadata(
                prompt_token_count=120,
                cached_content_token_count=20,
                candidates_token_count=30,
                thoughts_token_count=10,
                total_token_count=160,
            )
            self.stop_reason = types.StopReason.MAX_TOOL_CALLS_EXCEEDED

        @property
        async def chunks(self):
            yield types.ToolCall(id="tc-1", name="view_file", args={"path": "a.py"})
            yield types.Text(step_index=0, text="Partial output.")

        async def cancel(self) -> None:
            self.cancelled = True

    fake_resp = _FakeResponse()

    class _FakeAgent:
        def __init__(self, config: Any) -> None:
            self._config = config
            self.conversation = _FakeConversation()
            self.conversation_id = "z" * 32
            self.sandbox_status = types.SandboxStatus(
                available=False, unavailable_reason="bubblewrap missing"
            )

        async def __aenter__(self) -> _FakeAgent:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def chat(self, _prompt: str) -> _FakeResponse:
            # Fire post_tool_call hook directly as localharness does
            for hk in self._config.hooks:
                if type(hk).__name__ == "_FunctionHookWithData" and getattr(
                    hk, "__name__", ""
                ) == "_on_post_tool_call":
                    await hk.run(
                        None,
                        types.ToolResult(
                            id="tc-1", name="view_file", error="permission denied"
                        ),
                    )
            return fake_resp

    with patch("google.antigravity.Agent", _FakeAgent):
        task = Task(id="session_1", title="Test", prompt="Check")
        res = await harness.run_stage_turn(
            task=task,
            work_unit=None,
            role=AgentRole.JUNIOR_CODER,
            prompt="Check",
            tools=[],
            worktree_path=str(tmp_path),
            event_callback=lambda kind, payload: events.append((kind, payload)),
        )

    # Uses per-turn response.usage_metadata (160) instead of cumulative total_usage (10000)
    assert res.usage.total_tokens == 160
    assert res.usage.prompt_tokens == 120
    # Enum normalized to bare value string
    assert res.stop_reason == "MAX_TOOL_CALLS_EXCEEDED"
    # Sandbox unavailable + post_tool_call failure surfaced
    event_kinds = [e[0] for e in events]
    assert "SANDBOX_UNAVAILABLE" in event_kinds
    assert "TOOL_CALL_FAILED" in event_kinds
    # Ephemeral save_dir was cleaned up
    ephemeral_root = cfg.workspace.sessions_dir / "ephemeral"
    assert not ephemeral_root.exists() or list(ephemeral_root.iterdir()) == []

    # cancel_task() calls await response.cancel()
    harness._active_responses["session_cancel"] = {fake_resp}
    await harness.cancel_task("session_cancel")
    assert fake_resp.cancelled is True


@pytest.mark.asyncio
async def test_pipeline_blocks_halted_reviewer_and_resumed_coordinator_uses_forward_looking_budget(
    tmp_path: Path,
) -> None:
    cfg, _ = _repo_cfg(tmp_path)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()

    async def _turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        if ctx["role"] == AgentRole.REVIEWER:
            return StageTurnResult(
                response_text="",
                usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
                stop_reason="StopReason.MAX_MODEL_CALLS_EXCEEDED",
                files_modified=False,
            )
        wt_file = Path(ctx["worktree_path"]) / "docs" / "guide.md"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text("updated\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Updated",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
            files_modified=True,
        )

    async def _cmd(_c: list[str], _w: Path, _e: dict[str, str]):
        return 0, "ok", ""

    harness = AntigravityHarnessAdapter(config=cfg, turn_runner=_turn_runner)
    pricing = PricingCatalogAdapter(config=cfg, storage=storage, feed_fetcher=lambda _u: {})
    cost = CostController(config=cfg, storage=storage, pricing_catalog=pricing)
    worktree = WorktreeManagerAdapter(config=cfg)
    just = JustToolSynthesizer(
        config=cfg,
        worktree=worktree,
        dump_provider=lambda _w: {"recipes": {"git::status": {"doc": "Status", "parameters": []}}},
        command_runner=_cmd,
    )
    engine = WorkUnitPipelineEngine(
        config=cfg,
        storage=storage,
        harness=harness,
        worktree=worktree,
        just_tools=just,
        cost_controller=cost,
    )

    task = Task(id="t_halt", title="Docs", prompt="Update docs", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_halt",
        task_id=task.id,
        title="Docs",
        domain="docs",
        target="guide",
        pipeline_template="standard_change",
    )
    await storage.upsert_work_unit(wu)

    outcome = await engine.execute_work_unit(task, wu, use_worktree=False)
    assert outcome.completed is False
    assert outcome.escalated_to_tech_lead is True
    assert "MAX_MODEL_CALLS_EXCEEDED" in outcome.escalation_reason

    # Resumed coordinator turn uses BudgetScope.FORWARD_LOOKING
    seen_scopes: list[BudgetScope] = []

    async def _coord_runner(ctx: dict[str, Any]) -> StageTurnResult:
        seen_scopes.append(ctx["budget_scope"])
        return StageTurnResult(
            response_text="Answered follow-up.",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    container = build_container(
        config=cfg,
        turn_runner=_coord_runner,
        command_runner=_cmd,
        dump_provider=lambda _w: {"recipes": {}},
        feed_fetcher=lambda _u: {},
    )
    await container.initialize(sync_pricing=False)
    res1 = await container.session_runner.execute_prompt("Hello", use_worktree=False)
    assert seen_scopes[0] == BudgetScope.LIFETIME

    await container.session_runner.execute_prompt(
        "Follow up", task_id=res1.task.id, use_worktree=False
    )
    assert seen_scopes[1] == BudgetScope.FORWARD_LOOKING


@pytest.mark.asyncio
async def test_scheduler_pause_calls_harness_cancel_task(tmp_path: Path) -> None:
    cfg, _ = _repo_cfg(tmp_path)
    container = build_container(
        config=cfg,
        dump_provider=lambda _w: {"recipes": {}},
        feed_fetcher=lambda _u: {},
    )
    await container.initialize(sync_pricing=False)

    cancelled: list[str] = []

    async def _fake_cancel(task_id: str) -> None:
        cancelled.append(task_id)

    container.harness.cancel_task = _fake_cancel  # type: ignore[method-assign]
    task = Task(id="session_pause1", title="Pause", prompt="Run", status=TaskStatus.RUNNING)
    await container.storage.upsert_task(task)
    bg = asyncio.create_task(asyncio.sleep(10))
    container.scheduler._running_tasks[task.id] = bg
    try:
        await container.scheduler.pause_session(task.id)
        assert cancelled == [task.id]
    finally:
        if not bg.done():
            bg.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bg
