"""Unit tests for OTel tool span cleanup workaround and create_pull_request error recording."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.adapters.outbound.antigravity_harness import _build_otel_hooks
from app.adapters.outbound.just_synthesizer import JustToolSynthesizer
from app.bootstrap.config import load_config


@pytest.mark.asyncio
async def test_build_otel_hooks_ends_leaked_tool_span_without_warning_and_sets_error_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from google.antigravity import hooks, types  # type: ignore[import-not-found]
    from google.antigravity.hooks import hooks as hooks_base  # type: ignore[import-not-found]
    from google.antigravity.utils.otel import OTelPostStepHook  # type: ignore[import-not-found]

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test.otel")

    otel_hooks = _build_otel_hooks("orchestrator")
    post_step_hooks = [h for h in otel_hooks if isinstance(h, hooks_base._PostStepHook)]
    assert len(post_step_hooks) == 2
    assert isinstance(post_step_hooks[-1], OTelPostStepHook)

    # 1. Success / non-error step with unclosed active_tool_span
    turn_ctx_ok = hooks_base.TurnContext(hooks_base.SessionContext())
    span_ok = tracer.start_span("execute_tool create_pull_request")
    turn_ctx_ok.set_state("active_tool_span", span_ok)
    step_ok = types.Step(
        step_index=1,
        type=types.StepType.TOOL_CALL,
        status=types.StepStatus.DONE,
    )
    with caplog.at_level(logging.WARNING):
        for h in post_step_hooks:
            await h.run(turn_ctx_ok, step_ok)

    assert not span_ok.is_recording()
    assert "ending leaked tool span" not in caplog.text

    # 2. Error step with unclosed active_tool_span -> span must end with StatusCode.ERROR
    turn_ctx_err = hooks_base.TurnContext(hooks_base.SessionContext())
    span_err = tracer.start_span("execute_tool create_pull_request")
    turn_ctx_err.set_state("active_tool_span", span_err)
    step_err = types.Step(
        step_index=2,
        type=types.StepType.TOOL_CALL,
        status=types.StepStatus.ERROR,
        error="PR creation failed",
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        for h in post_step_hooks:
            await h.run(turn_ctx_err, step_err)

    assert not span_err.is_recording()
    assert "ending leaked tool span" not in caplog.text

    finished = exporter.get_finished_spans()
    err_spans = [s for s in finished if s.context.span_id == span_err.get_span_context().span_id]
    assert len(err_spans) == 1
    assert err_spans[0].status.status_code == StatusCode.ERROR
    assert "PR creation failed" in (err_spans[0].status.description or "")


@pytest.mark.asyncio
async def test_create_pull_request_records_exception_and_error_status_on_failure(
    tmp_path: Path,
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test.create_pr")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    synth = JustToolSynthesizer(cfg)

    async def _failing_pr(**_kwargs: Any) -> str:
        raise RuntimeError("GitHub API 502 Bad Gateway")

    tool = synth._build_create_pr_tool(create_pr_callback=_failing_pr)

    with tracer.start_as_current_span("execute_tool create_pull_request") as span:
        with pytest.raises(RuntimeError, match="502 Bad Gateway"):
            await tool(title="Fix bug", body="Details")
        assert span.is_recording()

    finished = exporter.get_finished_spans()
    assert len(finished) == 1
    recorded = finished[0]
    assert recorded.status.status_code == StatusCode.ERROR
    assert any(ev.name == "exception" for ev in recorded.events)
