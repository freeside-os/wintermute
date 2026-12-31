"""Unit tests for Antigravity harness telemetry, formatting, and chunk streaming."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest
from google.antigravity import types

from app.adapters.outbound.antigravity_harness import (
    extract_intent_summary,
    format_tool_args,
    stream_chat_response,
)
from app.application.pipeline import _summarize_gate_failure


class _FakeResponse:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    @property
    async def chunks(self):
        for item in self._items:
            yield item


def test_format_tool_args_handles_files_commands_searches_and_custom_tools() -> None:
    wt = "/tmp/wt/task-1"
    assert (
        format_tool_args(
            "view_file",
            {"AbsolutePath": f"{wt}/packages/zlib/package.manifest", "StartLine": 1, "EndLine": 40},
            worktree_path=wt,
        )
        == "packages/zlib/package.manifest:1-40"
    )
    assert (
        format_tool_args(
            "run_command",
            {"CommandLine": "git   status\n  --short", "SafeToAutoRun": True},
        )
        == "git status --short"
    )
    assert (
        format_tool_args(
            "search_directory",
            {"Query": "PKG_VERSION", "SearchPath": f"{wt}/packages"},
            worktree_path=wt,
        )
        == '"PKG_VERSION" in packages'
    )
    assert (
        format_tool_args(
            "just_pkg_audit",
            {"package": "zlib", "strict": True},
        )
        == "package=zlib, strict=True"
    )
    assert format_tool_args("just_pkg_list", {}) == ""


def test_extract_intent_summary_prefers_clean_heading_or_first_sentence() -> None:
    assert (
        extract_intent_summary("**Inspecting zlib package manifest**\n\nLet me check lines 1-20.")
        == "Inspecting zlib package manifest"
    )
    assert (
        extract_intent_summary(
            "Checking which package versions lag upstream. Next I will check patches and build logs."
        )
        == "Checking which package versions lag upstream."
    )
    assert extract_intent_summary("   \n\n  ") == ""


@pytest.mark.asyncio
async def test_stream_chat_response_emits_intent_tool_args_and_failures() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    fake_resp = _FakeResponse(
        [
            types.Thought(step_index=0, text="**Checking zlib "),
            types.Thought(step_index=0, text="manifest version**\nExtra verbose chain of thought..."),
            types.ToolCall(
                id="call-1",
                name="view_file",
                args={"path": "/repo/.wintermute/wt/packages/zlib/package.manifest"},
            ),
            types.ToolResult(id="call-1", name="view_file", result="ok", error=None),
            types.Text(step_index=1, text="Running package audit now to check updates."),
            types.ToolCall(
                id="call-2",
                name="run_command",
                args={"CommandLine": "just pkg::audit zlib"},
            ),
            types.ToolResult(
                id="call-2",
                name="run_command",
                result=None,
                error="Command exited with code 2: recipe not found",
            ),
            types.Text(step_index=2, text="Done! "),
            types.Text(step_index=2, text="zlib can be updated to 1.3.1."),
        ]
    )

    full_text = await stream_chat_response(
        fake_resp,
        event_callback=lambda kind, payload: events.append((kind, payload)),
        role="coder",
        worktree_path="/repo/.wintermute/wt",
    )

    assert full_text == "Running package audit now to check updates.Done! zlib can be updated to 1.3.1."
    assert [e[0] for e in events] == [
        "AGENT_INTENT",
        "TOOL_CALL_STARTED",
        "AGENT_INTENT",
        "TOOL_CALL_STARTED",
        "TOOL_CALL_FAILED",
    ]
    assert events[0][1]["kind"] == "thought"
    assert events[0][1]["summary"] == "Checking zlib manifest version"
    assert events[1][1]["tool"] == "view_file"
    assert events[1][1]["args"] == "packages/zlib/package.manifest"
    assert events[2][1]["kind"] == "plan"
    assert events[2][1]["summary"] == "Running package audit now to check updates."
    assert events[3][1]["tool"] == "run_command"
    assert events[3][1]["args"] == "just pkg::audit zlib"
    assert events[4][1]["tool"] == "run_command"
    assert events[4][1]["args"] == "just pkg::audit zlib"
    assert "recipe not found" in events[4][1]["error"]


def test_summarize_gate_failure_extracts_meaningful_error_lines() -> None:
    report = (
        "$ just pkg::verify\n"
        "Checking repository tree...\n"
        "Validating package manifests...\n"
        "error: packages/zlib/package.manifest: missing field 'source'\n"
        "error: pkg::verify exited with status 1"
    )
    summary = _summarize_gate_failure(report)
    assert "$ just pkg::verify" not in summary
    assert "missing field 'source'" in summary
    assert "status 1" in summary


def test_tool_loop_detector_allows_fanout_and_blocks_identical_or_failing_loops() -> None:
    from app.adapters.outbound.antigravity_harness import ToolLoopDetector

    det = ToolLoopDetector(max_identical_calls=3, max_consecutive_failures=4)

    # 1. Legitimate multi-item fan-out (26 distinct targets) is never blocked
    for i in range(26):
        assert det.check_before_call("view_file", {"path": f"packages/pkg-{i}/package.manifest"}) is None
        det.record_outcome("view_file", failed=False)

    # 2. Identical (tool, args) called 3 times -> blocked on 3rd attempt
    assert det.check_before_call("http_fetch", {"url": "https://example.com/a"}) is None
    assert det.check_before_call("http_fetch", {"url": "https://example.com/a"}) is None
    reason = det.check_before_call("http_fetch", {"url": "https://example.com/a"})
    assert reason is not None and "identical arguments" in reason

    # 3. Consecutive failures on a tool -> blocked after 4 failures, reset on success
    det2 = ToolLoopDetector(max_identical_calls=5, max_consecutive_failures=4)
    for i in range(4):
        assert det2.check_before_call("just_pkg_build", {"pkg_name": f"p{i}"}) is None
        det2.record_outcome("just_pkg_build", failed=True)
    fail_reason = det2.check_before_call("just_pkg_build", {"pkg_name": "p4"})
    assert fail_reason is not None and "failed 4 times consecutively" in fail_reason

    # Reset on success unblocks
    det2.record_outcome("just_pkg_build", failed=False)
    assert det2.check_before_call("just_pkg_build", {"pkg_name": "p5"}) is None


def test_maybe_wrap_command_with_rtk_rewrites_simple_dev_commands_only() -> None:
    from app.adapters.outbound.antigravity_harness import (
        RtkRuntimeStats,
        extract_rtk_command_exe,
        inspect_rtk_status,
        maybe_wrap_command_with_rtk,
    )

    assert maybe_wrap_command_with_rtk({"CommandLine": "git status --short"}, rtk_bin="rtk") == {
        "CommandLine": "rtk git status --short"
    }
    assert maybe_wrap_command_with_rtk(
        {"CommandLine": "GIT_PAGER=cat git diff HEAD~1"}, rtk_bin="rtk"
    ) == {"CommandLine": "GIT_PAGER=cat rtk git diff HEAD~1"}
    # Already wrapped, piped, chained, redirected, or unsupported binaries are untouched
    assert maybe_wrap_command_with_rtk({"CommandLine": "rtk git status"}, rtk_bin="rtk") is None
    assert maybe_wrap_command_with_rtk({"CommandLine": "git log | head -n 5"}, rtk_bin="rtk") is None
    assert maybe_wrap_command_with_rtk({"CommandLine": "git status && git diff"}, rtk_bin="rtk") is None
    assert maybe_wrap_command_with_rtk({"CommandLine": "python3 -c 'print(1)'"}, rtk_bin="rtk") is None

    assert extract_rtk_command_exe({"CommandLine": "GIT_PAGER=cat /usr/bin/git diff"}) == "git"
    assert extract_rtk_command_exe({"CommandLine": ""}) == ""

    stats = RtkRuntimeStats()
    stats.record("rewritten", "git")
    stats.record("rewritten", "git")
    stats.record("rewritten", "rg")
    stats.record("skipped", "other")
    stats.record("missing", "git")

    missing = inspect_rtk_status(use_rtk=True, stats=stats, which_fn=lambda _: None)
    assert missing["status"] == "missing"
    assert missing["active"] is False
    assert missing["found"] is False
    assert missing["rewritten_calls"] == 3
    assert missing["skipped_calls"] == 1
    assert missing["missing_calls"] == 1
    assert missing["by_command"] == {"git": 2, "rg": 1}
    assert missing["last_rewritten_at"] is not None

    active = inspect_rtk_status(use_rtk=True, which_fn=lambda _: "/usr/local/bin/rtk")
    assert active["status"] == "active"
    assert active["active"] is True
    assert active["sandbox_accessible"] is True

    outside_bwrap = inspect_rtk_status(use_rtk=True, which_fn=lambda _: "/home/user/.cargo/bin/rtk")
    assert outside_bwrap["status"] == "active"
    assert outside_bwrap["sandbox_accessible"] is False

    disabled = inspect_rtk_status(use_rtk=False, which_fn=lambda _: "/usr/local/bin/rtk")
    assert disabled["status"] == "disabled"
    assert disabled["active"] is False
    assert disabled["found"] is True


@pytest.mark.asyncio
async def test_harness_flushes_partial_usage_on_disconnect_and_accumulates_across_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import google.antigravity as agy_mod

    from app.adapters.outbound.antigravity_harness import AntigravityHarnessAdapter
    from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.application.cost_service import CostController
    from app.bootstrap.config import load_config
    from app.domain.cost import ModelPricing
    from app.domain.models import AgentRole, Task, TaskStatus

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm_flush.db")
    await storage.initialize()
    await storage.upsert_cached_pricing(
        ModelPricing(
            model_id="gemini-4-neon",
            input_cost_per_1m=3.0,
            cached_input_cost_per_1m=0.15,
            output_cost_per_1m=15.0,
            thinking_cost_per_1m=15.0,
            source="models.dev:google",
        )
    )
    pricing = PricingCatalogAdapter(config=cfg, storage=storage)
    cost_controller = CostController(config=cfg, storage=storage, pricing_catalog=pricing)
    harness = AntigravityHarnessAdapter(
        config=cfg, cost_controller=cost_controller, storage=storage
    )

    # Scenario 1: Stream drops while WAITING_FOR_INPUT after consuming 200k tokens -> must flush!
    t_wait = Task(
        id="session_wait_drop",
        title="Waiting drop",
        prompt="Upgrade base",
        status=TaskStatus.WAITING_FOR_INPUT,
        conversation_id="a" * 36,
    )
    await storage.upsert_task(t_wait)

    class _DroppingStreamResp:
        usage_metadata = types.UsageMetadata(
            prompt_token_count=200_000,
            cached_content_token_count=150_000,
            candidates_token_count=2_000,
            thoughts_token_count=1_000,
            total_token_count=203_000,
        )
        stop_reason = types.StopReason.UNSPECIFIED

        @property
        async def chunks(self):
            yield types.Text(step_index=0, text="Asking user...")
            raise ConnectionResetError("websocket connection closed: no close frame received or sent")

    class _DroppingConv:
        total_usage = _DroppingStreamResp.usage_metadata
        compaction_indices: tuple[int, ...] = ()
        turn_count = 1
        trajectory_usages: ClassVar[dict[str, Any]] = {}

    class _DroppingAgent:
        def __init__(self, config: Any) -> None:
            self.conversation_id = "a" * 36
            self.sandbox_status = None
            self.conversation = _DroppingConv()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info: Any):
            return False

        async def chat(self, _payload: Any):
            return _DroppingStreamResp()

    monkeypatch.setattr(agy_mod, "Agent", _DroppingAgent)
    with pytest.raises(ConnectionResetError):
        await harness.run_stage_turn(
            task=t_wait,
            work_unit=None,
            role=AgentRole.ORCHESTRATOR,
            prompt="Upgrade base",
            tools=[],
            worktree_path=str(tmp_path),
            conversation_id="a" * 36,
        )

    flushed_usage = await storage.get_task_token_usage(t_wait.id)
    assert flushed_usage.prompt_tokens == 200_000
    assert flushed_usage.total_tokens == 203_000
    assert await storage.get_task_usd_spent(t_wait.id) > 0.0
    runs = await storage.list_subagent_runs(t_wait.id)
    assert len(runs) == 1 and runs[0].status == "INTERRUPTED"

    # Scenario 2: Transient drop mid-turn (RUNNING) retries on attempt 1 and sums attempt 0 + attempt 1!
    t_retry = Task(
        id="session_retry_sum",
        title="Retry sum",
        prompt="Upgrade builder",
        status=TaskStatus.RUNNING,
        conversation_id="b" * 36,
    )
    await storage.upsert_task(t_retry)
    attempt_counter = {"n": 0}

    class _RetryAgent:
        def __init__(self, config: Any) -> None:
            self.conversation_id = "b" * 36
            self.sandbox_status = None
            idx = attempt_counter["n"]
            # Attempt 1 opens conversation DB that already accumulated attempt 0's full usage
            self._base = (
                types.UsageMetadata(
                    prompt_token_count=0,
                    cached_content_token_count=0,
                    candidates_token_count=0,
                    thoughts_token_count=0,
                    total_token_count=0,
                )
                if idx == 0
                else types.UsageMetadata(
                    prompt_token_count=100_000,
                    cached_content_token_count=50_000,
                    candidates_token_count=1_000,
                    thoughts_token_count=500,
                    total_token_count=101_500,
                )
            )
            self._after = types.UsageMetadata(
                prompt_token_count=100_000 if idx == 0 else 160_000,
                cached_content_token_count=50_000 if idx == 0 else 90_000,
                candidates_token_count=1_000 if idx == 0 else 2_500,
                thoughts_token_count=500 if idx == 0 else 1_200,
                total_token_count=101_500 if idx == 0 else 163_700,
            )
            self._started = False
            parent = self

            class _Conv:
                compaction_indices: tuple[int, ...] = ()
                turn_count = 1
                trajectory_usages: ClassVar[dict[str, Any]] = {}

                @property
                def total_usage(self):
                    return parent._after if parent._started else parent._base

            self.conversation = _Conv()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info: Any):
            return False

        async def chat(self, _payload: Any):
            idx = attempt_counter["n"]
            attempt_counter["n"] += 1
            self._started = True
            delta = self._after - self._base

            class _Resp:
                usage_metadata = delta
                stop_reason = types.StopReason.UNSPECIFIED

                @property
                async def chunks(self):
                    if idx == 0:
                        yield types.Text(step_index=0, text="Partial...")
                        raise ConnectionResetError("unexpected eof")
                    yield types.Text(step_index=0, text="Completed after retry.")

            return _Resp()

    monkeypatch.setattr(agy_mod, "Agent", _RetryAgent)
    res = await harness.run_stage_turn(
        task=t_retry,
        work_unit=None,
        role=AgentRole.ORCHESTRATOR,
        prompt="Upgrade builder",
        tools=[],
        worktree_path=str(tmp_path),
        conversation_id="b" * 36,
    )
    assert res.response_text == "Completed after retry."
    # Must include BOTH attempt 0 (100k prompt) AND attempt 1 (60k prompt) = 160k prompt!
    assert res.usage.prompt_tokens == 160_000
    assert res.usage.cached_tokens == 90_000
    assert res.usage.candidate_tokens == 2_500
    assert res.usage.thoughts_tokens == 1_200
    assert res.usage.total_tokens == 163_700
    # Normal return must NOT pre-flush to DB (caller records once)
    assert await storage.get_task_usd_spent(t_retry.id) == 0.0



