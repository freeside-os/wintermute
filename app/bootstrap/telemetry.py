"""OpenTelemetry SDK bootstrap, auto-instrumentation, and Wintermute instruments."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import importlib.metadata
import logging
import os
import socket
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from opentelemetry import metrics, trace
from opentelemetry.trace import Status, StatusCode, Tracer

from app.bootstrap.config import DEFAULT_OTLP_ENDPOINT, TelemetryConfig

_logger = logging.getLogger(__name__)

try:
    _PACKAGE_VERSION = importlib.metadata.version("wintermute")
except importlib.metadata.PackageNotFoundError:
    _PACKAGE_VERSION = "0.2.0"

_DEFAULT_GRPC_PORT = 4317
_DEFAULT_HTTP_PORT = 4318

_ctx_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "wintermute_session_id", default=None
)
_ctx_agent: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "wintermute_agent", default=None
)


def get_telemetry_context() -> tuple[str | None, str | None]:
    """Return the active ``(session_id, agent)`` telemetry context."""
    return _ctx_session_id.get(), _ctx_agent.get()


@contextlib.contextmanager
def telemetry_context(
    *, session_id: str | None = None, agent: str | None = None
) -> Iterator[None]:
    """Bind ``session_id`` and/or ``agent`` to the active async/thread context."""
    sid_token = _ctx_session_id.set(session_id) if session_id is not None else None
    agent_token = _ctx_agent.set(agent) if agent is not None else None
    try:
        yield
    finally:
        if agent_token is not None:
            _ctx_agent.reset(agent_token)
        if sid_token is not None:
            _ctx_session_id.reset(sid_token)


class _TelemetryContextLogFilter(logging.Filter):
    """Inject active ``wintermute.session_id`` and ``wintermute.agent`` onto LogRecords."""

    def filter(self, record: logging.LogRecord) -> bool:
        session_id, agent = get_telemetry_context()
        if session_id and not hasattr(record, "wintermute.session_id"):
            setattr(record, "wintermute.session_id", session_id)
        if agent and not hasattr(record, "wintermute.agent"):
            setattr(record, "wintermute.agent", agent)
        return True


@dataclass(frozen=True, slots=True)
class OtlpTarget:
    """Resolved OTLP collector endpoints and transport security settings."""

    protocol: str
    traces_endpoint: str
    metrics_endpoint: str
    logs_endpoint: str
    insecure: bool


def _has_port(host_port: str) -> bool:
    if host_port.startswith("["):
        return "]:" in host_port
    return ":" in host_port


def resolve_otlp_target(config: TelemetryConfig) -> OtlpTarget:
    """Normalize a bare hostname, host:port, or URL into OTLP signal endpoints."""
    raw = (config.otlp_endpoint or DEFAULT_OTLP_ENDPOINT).strip()
    protocol = (config.otlp_protocol or "grpc").strip().lower()
    if protocol in {"http", "http/protobuf"}:
        protocol = "http/protobuf"
    else:
        protocol = "grpc"

    parsed = urlparse(raw) if "://" in raw else None

    if protocol == "grpc":
        if parsed is not None:
            scheme = parsed.scheme.lower()
            insecure = scheme == "http" if scheme in {"http", "https"} else config.otlp_insecure
            endpoint = raw.rstrip("/")
        else:
            endpoint = raw if _has_port(raw) else f"{raw}:{_DEFAULT_GRPC_PORT}"
            insecure = config.otlp_insecure
        return OtlpTarget(
            protocol="grpc",
            traces_endpoint=endpoint,
            metrics_endpoint=endpoint,
            logs_endpoint=endpoint,
            insecure=insecure,
        )

    if parsed is not None:
        base = raw.rstrip("/")
        insecure = parsed.scheme.lower() == "http"
    else:
        scheme = "http" if config.otlp_insecure else "https"
        host_part = raw if (_has_port(raw) or not config.otlp_insecure) else f"{raw}:{_DEFAULT_HTTP_PORT}"
        base = f"{scheme}://{host_part}".rstrip("/")
        insecure = config.otlp_insecure

    def _signal_url(signal: str) -> str:
        suffix = f"/v1/{signal}"
        return base if base.endswith(suffix) else f"{base}{suffix}"

    return OtlpTarget(
        protocol="http/protobuf",
        traces_endpoint=_signal_url("traces"),
        metrics_endpoint=_signal_url("metrics"),
        logs_endpoint=_signal_url("logs"),
        insecure=insecure,
    )


def get_tracer(name: str = "wintermute") -> Tracer:
    """Return an OpenTelemetry tracer backed by the active global TracerProvider."""
    return trace.get_tracer(name, _PACKAGE_VERSION)


def record_span_exception(span: Any, exc: BaseException) -> None:
    """Record an exception and set ERROR status on an active OTel span."""
    if span is None:
        return
    with contextlib.suppress(Exception):
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, str(exc)[:300]))


class WintermuteMetrics:
    """Lazy OTel metric instruments bound to the active MeterProvider."""

    def __init__(self, meter_name: str = "wintermute") -> None:
        self._meter_name = meter_name
        self._bound_provider: Any = None
        self._instruments: dict[str, Any] = {}

    def _ensure_instruments(self) -> dict[str, Any]:
        provider = metrics.get_meter_provider()
        if self._instruments and self._bound_provider is provider:
            return self._instruments
        meter = metrics.get_meter(self._meter_name, _PACKAGE_VERSION)
        self._instruments = {
            "tasks": meter.create_counter(
                "wintermute.tasks",
                unit="{task}",
                description="Completed, failed, or paused Wintermute task turns.",
            ),
            "task_duration": meter.create_histogram(
                "wintermute.task.duration",
                unit="ms",
                description="End-to-end duration of Wintermute task turns.",
            ),
            "work_units": meter.create_counter(
                "wintermute.work_units",
                unit="{work_unit}",
                description="WorkUnit pipeline executions by outcome and domain.",
            ),
            "stages": meter.create_counter(
                "wintermute.stages",
                unit="{stage}",
                description="Pipeline stage executions by stage, kind, and outcome.",
            ),
            "stage_duration": meter.create_histogram(
                "wintermute.stage.duration",
                unit="ms",
                description="Duration of individual pipeline stages.",
            ),
            "gates": meter.create_counter(
                "wintermute.gates",
                unit="{gate}",
                description="Validation gate evaluations by result and validator.",
            ),
            "agent_turns": meter.create_counter(
                "wintermute.agent.turns",
                unit="{turn}",
                description="Agent SDK turns executed by role and model.",
            ),
            "agent_turn_duration": meter.create_histogram(
                "wintermute.agent.turn.duration",
                unit="ms",
                description="Wall-clock duration of Agent SDK stage turns.",
            ),
            "agent_ttft": meter.create_histogram(
                "wintermute.agent.ttft",
                unit="ms",
                description="Time to first streamed chunk from the Agent SDK.",
            ),
            "token_usage": meter.create_counter(
                "gen_ai.client.token.usage",
                unit="{token}",
                description="LLM token consumption by token type, role, and model.",
            ),
            "cost_usd": meter.create_counter(
                "wintermute.cost.usd",
                unit="USD",
                description="Accumulated LLM spend in USD by role and model.",
            ),
            "budget_pauses": meter.create_counter(
                "wintermute.budget.pauses",
                unit="{pause}",
                description="Tasks paused due to session or daily USD budget limits.",
            ),
            "tool_calls": meter.create_counter(
                "wintermute.tool.calls",
                unit="{call}",
                description="Agent tool calls by tool name, role, and status.",
            ),
            "tool_call_duration": meter.create_histogram(
                "wintermute.tool.call.duration",
                unit="ms",
                description="Duration of tool calls observed in the harness.",
            ),
            "policy_denials": meter.create_counter(
                "wintermute.policy.denials",
                unit="{denial}",
                description="Tool calls blocked by Wintermute safety policies.",
            ),
            "compactions": meter.create_counter(
                "wintermute.agent.compactions",
                unit="{compaction}",
                description="Context compaction events triggered in the Antigravity SDK.",
            ),
            "rtk_available": meter.create_gauge(
                "wintermute.rtk.available",
                unit="1",
                description="Whether RTK command-output compaction is enabled and found on PATH (1=active, 0=inactive).",
            ),
            "rtk_rewrites": meter.create_counter(
                "wintermute.rtk.rewrites",
                unit="{call}",
                description="run_command tool calls evaluated by the RTK compaction hook.",
            ),
            "build_lock_wait": meter.create_histogram(
                "wintermute.build_lock.wait",
                unit="ms",
                description="Time spent waiting for recipe build semaphores.",
            ),
            "just_duration": meter.create_histogram(
                "wintermute.just.duration",
                unit="ms",
                description="Execution duration of synthesized `just` recipes.",
            ),
            "kb_queries": meter.create_counter(
                "wintermute.kb.queries",
                unit="{query}",
                description="Knowledge base search and context priming queries.",
            ),
            "kb_hits": meter.create_counter(
                "wintermute.kb.hits",
                unit="{entry}",
                description="Knowledge base entries matched and returned.",
            ),
            "kb_writes": meter.create_counter(
                "wintermute.kb.writes",
                unit="{entry}",
                description="Knowledge base notes recorded or consolidated.",
            ),
            "kb_duration": meter.create_histogram(
                "wintermute.kb.duration",
                unit="ms",
                description="Latency of knowledge base operations.",
            ),
            "memory_saves": meter.create_counter(
                "wintermute.memory.saves",
                unit="{save}",
                description="Memory entries saved by agents via save_memory_note.",
            ),
            "memory_searches": meter.create_counter(
                "wintermute.memory.searches",
                unit="{search}",
                description="Memory searches performed by agents via search_memory.",
            ),
            "worktree_ops": meter.create_counter(
                "wintermute.worktree.ops",
                unit="{operation}",
                description="Git worktree lifecycle operations.",
            ),
            "worktree_duration": meter.create_histogram(
                "wintermute.worktree.duration",
                unit="ms",
                description="Duration of git worktree operations.",
            ),
            "loop_lag": meter.create_histogram(
                "wintermute.asyncio.loop_lag",
                unit="ms",
                description="Asyncio event-loop scheduling drift.",
            ),
        }
        self._bound_provider = provider
        return self._instruments

    def _inst(self, key: str) -> Any:
        return self._ensure_instruments()[key]

    @staticmethod
    def _with_context(
        attrs: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        out = dict(attrs) if attrs else {}
        ctx_sid, ctx_agent = get_telemetry_context()
        sid = session_id or ctx_sid
        ag = agent or ctx_agent or out.get("role")
        if sid:
            out.setdefault("session_id", sid)
        if ag:
            out.setdefault("agent", ag)
        return out

    def record_task(
        self,
        *,
        status: str,
        mode: str,
        domain: str,
        duration_ms: float,
        session_id: str | None = None,
    ) -> None:
        attrs = self._with_context(
            {"status": status, "mode": mode, "domain": domain}, session_id=session_id
        )
        self._inst("tasks").add(1, attrs)
        self._inst("task_duration").record(max(0.0, duration_ms), attrs)

    def record_work_unit(
        self,
        *,
        status: str,
        domain: str,
        pipeline: str,
        session_id: str | None = None,
    ) -> None:
        self._inst("work_units").add(
            1,
            self._with_context(
                {"status": status, "domain": domain, "pipeline": pipeline},
                session_id=session_id,
            ),
        )

    def record_stage(
        self,
        *,
        stage: str,
        kind: str,
        domain: str,
        outcome: str,
        duration_ms: float,
        session_id: str | None = None,
        agent: str | None = None,
    ) -> None:
        attrs = self._with_context(
            {"stage": stage, "kind": kind, "domain": domain, "outcome": outcome},
            session_id=session_id,
            agent=agent,
        )
        self._inst("stages").add(1, attrs)
        self._inst("stage_duration").record(max(0.0, duration_ms), attrs)

    def record_gate(
        self,
        *,
        stage: str,
        validator: str,
        passed: bool,
        session_id: str | None = None,
    ) -> None:
        self._inst("gates").add(
            1,
            self._with_context(
                {"stage": stage, "validator": validator, "passed": str(passed).lower()},
                session_id=session_id,
            ),
        )

    def record_agent_turn(
        self,
        *,
        role: str,
        model_id: str,
        stop_reason: str,
        duration_ms: float,
        session_id: str | None = None,
    ) -> None:
        attrs = self._with_context(
            {"role": role, "model": model_id, "stop_reason": stop_reason},
            session_id=session_id,
            agent=role,
        )
        self._inst("agent_turns").add(1, attrs)
        self._inst("agent_turn_duration").record(max(0.0, duration_ms), attrs)

    def record_memory_save(
        self,
        *,
        domain: str,
        outcome: str,
        agent: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self._inst("memory_saves").add(
            1,
            self._with_context(
                {"domain": domain, "outcome": outcome},
                session_id=session_id,
                agent=agent,
            ),
        )

    def record_memory_search(
        self,
        *,
        domain: str,
        hit_count: int,
        agent: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self._inst("memory_searches").add(
            1,
            self._with_context(
                {"domain": domain, "has_hits": str(hit_count > 0).lower()},
                session_id=session_id,
                agent=agent,
            ),
        )

    def record_ttft(
        self,
        *,
        role: str,
        model_id: str,
        ttft_ms: float,
        session_id: str | None = None,
    ) -> None:
        self._inst("agent_ttft").record(
            max(0.0, ttft_ms),
            self._with_context(
                {"role": role, "model": model_id},
                session_id=session_id,
                agent=role,
            ),
        )

    def record_usage_and_cost(
        self,
        *,
        role: str,
        model_id: str,
        prompt_tokens: int,
        cached_tokens: int,
        candidate_tokens: int,
        thoughts_tokens: int,
        usd_cost: float,
        session_id: str | None = None,
    ) -> None:
        base = self._with_context(
            {"role": role, "gen_ai.request.model": model_id},
            session_id=session_id,
            agent=role,
        )
        tok_counter = self._inst("token_usage")
        if prompt_tokens > 0:
            tok_counter.add(prompt_tokens, {**base, "gen_ai.token.type": "input"})
        if cached_tokens > 0:
            tok_counter.add(cached_tokens, {**base, "gen_ai.token.type": "cached_input"})
        if candidate_tokens > 0:
            tok_counter.add(candidate_tokens, {**base, "gen_ai.token.type": "output"})
        if thoughts_tokens > 0:
            tok_counter.add(thoughts_tokens, {**base, "gen_ai.token.type": "thinking"})
        if usd_cost > 0:
            self._inst("cost_usd").add(
                usd_cost,
                self._with_context(
                    {"role": role, "model": model_id},
                    session_id=session_id,
                    agent=role,
                ),
            )

    def record_budget_pause(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        agent: str | None = None,
    ) -> None:
        self._inst("budget_pauses").add(
            1, self._with_context({"scope": scope}, session_id=session_id, agent=agent)
        )

    def record_tool_call(
        self,
        *,
        tool: str,
        role: str,
        status: str,
        duration_ms: float | None = None,
        session_id: str | None = None,
    ) -> None:
        attrs = self._with_context(
            {"tool": tool, "role": role, "status": status},
            session_id=session_id,
            agent=role,
        )
        self._inst("tool_calls").add(1, attrs)
        if duration_ms is not None:
            self._inst("tool_call_duration").record(max(0.0, duration_ms), attrs)

    def record_policy_denial(
        self,
        *,
        tool: str,
        policy_name: str,
        role: str,
        session_id: str | None = None,
    ) -> None:
        self._inst("policy_denials").add(
            1,
            self._with_context(
                {"tool": tool, "policy": policy_name, "role": role},
                session_id=session_id,
                agent=role,
            ),
        )

    def record_compaction(
        self, *, role: str, session_id: str | None = None
    ) -> None:
        self._inst("compactions").add(
            1, self._with_context({"role": role}, session_id=session_id, agent=role)
        )

    def record_rtk_status(
        self,
        *,
        enabled: bool,
        found: bool,
        sandbox_accessible: bool = False,
    ) -> None:
        value = 1 if (enabled and found) else 0
        self._inst("rtk_available").set(
            value,
            {
                "enabled": str(enabled).lower(),
                "found": str(found).lower(),
                "sandbox_accessible": str(sandbox_accessible).lower(),
            },
        )

    def record_rtk_rewrite(
        self,
        *,
        outcome: str,
        command: str,
        role: str,
        session_id: str | None = None,
    ) -> None:
        self._inst("rtk_rewrites").add(
            1,
            self._with_context(
                {"outcome": outcome, "command": command, "role": role},
                session_id=session_id,
                agent=role,
            ),
        )

    def record_build_lock_wait(self, *, recipe: str, wait_ms: float) -> None:
        self._inst("build_lock_wait").record(
            max(0.0, wait_ms), self._with_context({"recipe": recipe})
        )

    def record_just_exec(
        self, *, recipe: str, module: str, success: bool, duration_ms: float
    ) -> None:
        self._inst("just_duration").record(
            max(0.0, duration_ms),
            self._with_context(
                {"recipe": recipe, "module": module, "success": str(success).lower()}
            ),
        )

    def record_kb_query(
        self,
        *,
        operation: str,
        domain: str,
        backend: str,
        embedding_source: str,
        hit_count: int,
        duration_ms: float,
    ) -> None:
        attrs = self._with_context(
            {
                "operation": operation,
                "domain": domain,
                "backend": backend,
                "embedding_source": embedding_source,
            }
        )
        self._inst("kb_queries").add(1, attrs)
        self._inst("kb_hits").add(max(0, hit_count), attrs)
        self._inst("kb_duration").record(max(0.0, duration_ms), attrs)

    def record_kb_write(
        self,
        *,
        operation: str,
        domain: str,
        capture_type: str,
        embedding_source: str,
        duration_ms: float,
    ) -> None:
        attrs = self._with_context(
            {
                "operation": operation,
                "domain": domain,
                "capture_type": capture_type,
                "embedding_source": embedding_source,
            }
        )
        self._inst("kb_writes").add(1, attrs)
        self._inst("kb_duration").record(max(0.0, duration_ms), attrs)

    def record_worktree_op(
        self, *, operation: str, success: bool, duration_ms: float
    ) -> None:
        attrs = self._with_context(
            {"operation": operation, "success": str(success).lower()}
        )
        self._inst("worktree_ops").add(1, attrs)
        self._inst("worktree_duration").record(max(0.0, duration_ms), attrs)

    def record_loop_lag(self, *, lag_ms: float) -> None:
        self._inst("loop_lag").record(max(0.0, lag_ms))


wintermute_metrics = WintermuteMetrics()


@dataclass(slots=True)
class TelemetryRuntime:
    """Manages active OTel providers, auto-instrumentors, and clean shutdown."""

    enabled: bool
    target: OtlpTarget | None = None
    tracer_provider: Any = None
    meter_provider: Any = None
    logger_provider: Any = None
    _instrumentors: list[Any] = field(default_factory=list)
    _log_handler: logging.Handler | None = None
    _loop_lag_task: asyncio.Task[None] | None = None
    _shutdown_done: bool = False

    def start_loop_lag_monitor(self, interval_s: float = 5.0) -> None:
        """Start a lightweight asyncio loop-lag sampler on the active event loop."""
        if not self.enabled or self._loop_lag_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _probe() -> None:
            while True:
                t0 = time.perf_counter()
                await asyncio.sleep(interval_s)
                drift_ms = max(0.0, (time.perf_counter() - t0 - interval_s) * 1000.0)
                wintermute_metrics.record_loop_lag(lag_ms=drift_ms)

        self._loop_lag_task = loop.create_task(_probe(), name="wintermute-otel-loop-lag")

    def shutdown(self) -> None:
        """Flush and shut down OTel providers and uninstrument hooks cleanly."""
        if self._shutdown_done:
            return
        self._shutdown_done = True

        if self._loop_lag_task is not None:
            with contextlib.suppress(Exception):
                self._loop_lag_task.cancel()
            self._loop_lag_task = None

        if self._log_handler is not None:
            with contextlib.suppress(Exception):
                logging.getLogger().removeHandler(self._log_handler)
            self._log_handler = None

        for inst in reversed(self._instrumentors):
            with contextlib.suppress(Exception):
                inst.uninstrument()
        self._instrumentors.clear()

        for provider in (self.tracer_provider, self.meter_provider, self.logger_provider):
            if provider is not None and hasattr(provider, "shutdown"):
                with contextlib.suppress(Exception):
                    provider.shutdown()


def _create_otlp_exporters(
    target: OtlpTarget, *, timeout_s: float
) -> tuple[Any, Any, Any]:
    if target.protocol == "http/protobuf":
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        return (
            OTLPSpanExporter(endpoint=target.traces_endpoint, timeout=timeout_s),
            OTLPMetricExporter(endpoint=target.metrics_endpoint, timeout=timeout_s),
            OTLPLogExporter(endpoint=target.logs_endpoint, timeout=timeout_s),
        )

    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )

    return (
        OTLPSpanExporter(
            endpoint=target.traces_endpoint,
            insecure=target.insecure,
            timeout=timeout_s,
        ),
        OTLPMetricExporter(
            endpoint=target.metrics_endpoint,
            insecure=target.insecure,
            timeout=timeout_s,
        ),
        OTLPLogExporter(
            endpoint=target.logs_endpoint,
            insecure=target.insecure,
            timeout=timeout_s,
        ),
    )


def initialize_telemetry(
    config: TelemetryConfig,
    *,
    span_exporter: Any = None,
    metric_reader: Any = None,
    log_exporter: Any = None,
    register_global: bool = True,
    instrument_libraries: bool = True,
) -> TelemetryRuntime:
    """Initialize OpenTelemetry tracing, metrics, logs, and auto-instrumentors."""
    has_custom_sinks = any(
        x is not None for x in (span_exporter, metric_reader, log_exporter)
    )
    if not config.enabled:
        return TelemetryRuntime(enabled=False)

    # Avoid unintended network exports during unit/integration tests unless explicitly wired.
    if os.environ.get("PYTEST_CURRENT_TEST") and not has_custom_sinks:
        return TelemetryRuntime(enabled=False)

    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    class _ContextAttributesSpanProcessor(SpanProcessor):
        def on_start(self, span: Any, parent_context: Any = None) -> None:
            session_id, agent = get_telemetry_context()
            if session_id:
                span.set_attribute("wintermute.session_id", session_id)
            if agent:
                span.set_attribute("wintermute.agent", agent)

    target = resolve_otlp_target(config)
    timeout_s = max(0.5, config.export_timeout_ms / 1000.0)

    if not has_custom_sinks:
        span_exporter, otlp_metric_exporter, log_exporter = _create_otlp_exporters(
            target, timeout_s=timeout_s
        )
        metric_reader = PeriodicExportingMetricReader(
            otlp_metric_exporter,
            export_interval_millis=max(1000, config.export_interval_ms),
            export_timeout_millis=max(500, config.export_timeout_ms),
        )

    resource = Resource.create(
        {
            "service.name": config.service_name or "wintermute",
            "service.version": _PACKAGE_VERSION,
            "host.name": socket.gethostname(),
            "process.pid": os.getpid(),
        }
    )

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(_ContextAttributesSpanProcessor())
    if span_exporter is not None:
        processor = (
            SimpleSpanProcessor(span_exporter)
            if has_custom_sinks
            else BatchSpanProcessor(
                span_exporter,
                export_timeout_millis=max(500, config.export_timeout_ms),
            )
        )
        tracer_provider.add_span_processor(processor)

    meter_readers = [metric_reader] if metric_reader is not None else []
    meter_provider = MeterProvider(resource=resource, metric_readers=meter_readers)

    logger_provider: Any = None
    log_handler: logging.Handler | None = None
    if config.logging_enabled and log_exporter is not None:
        logger_provider = LoggerProvider(resource=resource)
        log_processor = (
            SimpleLogRecordProcessor(log_exporter)
            if has_custom_sinks
            else BatchLogRecordProcessor(
                log_exporter,
                export_timeout_millis=max(500, config.export_timeout_ms),
            )
        )
        logger_provider.add_log_record_processor(log_processor)
        log_handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
        log_handler.addFilter(_TelemetryContextLogFilter())
        logging.getLogger().addHandler(log_handler)

    if register_global:
        trace.set_tracer_provider(tracer_provider)
        metrics.set_meter_provider(meter_provider)
        if logger_provider is not None:
            with contextlib.suppress(Exception):
                from opentelemetry import _logs

                _logs.set_logger_provider(logger_provider)

    def _safe_instrument(name: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as exc:
            _logger.debug("Optional OTel instrumentor %s failed: %s", name, exc)

    instrumentors: list[Any] = []
    if instrument_libraries:
        if config.system_metrics_enabled:
            def _inst_sys() -> None:
                from opentelemetry.instrumentation.system_metrics import (
                    SystemMetricsInstrumentor,
                )

                sys_inst = SystemMetricsInstrumentor()
                sys_inst.instrument(meter_provider=meter_provider)
                instrumentors.append(sys_inst)

            _safe_instrument("system_metrics", _inst_sys)

        if config.sqlite_instrumentation_enabled:
            def _inst_sqlite() -> None:
                from opentelemetry.instrumentation.sqlite3 import SQLite3Instrumentor

                sql_inst = SQLite3Instrumentor()
                if not sql_inst.is_instrumented_by_opentelemetry:
                    sql_inst.instrument(tracer_provider=tracer_provider)
                    instrumentors.append(sql_inst)

            _safe_instrument("sqlite3", _inst_sqlite)

        if config.httpx_instrumentation_enabled:
            def _inst_httpx() -> None:
                from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

                httpx_inst = HTTPXClientInstrumentor()
                if not httpx_inst.is_instrumented_by_opentelemetry:
                    httpx_inst.instrument(tracer_provider=tracer_provider)
                    instrumentors.append(httpx_inst)

            _safe_instrument("httpx", _inst_httpx)

        if config.logging_enabled:
            def _inst_logging() -> None:
                from opentelemetry.instrumentation.logging import LoggingInstrumentor

                log_inst = LoggingInstrumentor()
                if not log_inst.is_instrumented_by_opentelemetry:
                    log_inst.instrument(set_logging_format=False)
                    instrumentors.append(log_inst)

            _safe_instrument("logging", _inst_logging)

    _logger.debug(
        "OpenTelemetry initialized (protocol=%s, endpoint=%s)",
        target.protocol,
        target.traces_endpoint,
    )
    return TelemetryRuntime(
        enabled=True,
        target=target,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        logger_provider=logger_provider,
        _instrumentors=instrumentors,
        _log_handler=log_handler,
    )


def instrument_asgi_app(app: Any, telemetry: TelemetryRuntime | None = None) -> Any:
    """Wrap an ASGI application (e.g. BlackSheep M2/M3 web server) with OTel middleware."""
    if telemetry is not None and not telemetry.enabled:
        return app
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

    kwargs: dict[str, Any] = {}
    if telemetry is not None:
        if telemetry.tracer_provider is not None:
            kwargs["tracer_provider"] = telemetry.tracer_provider
        if telemetry.meter_provider is not None:
            kwargs["meter_provider"] = telemetry.meter_provider
    return OpenTelemetryMiddleware(app, **kwargs)
