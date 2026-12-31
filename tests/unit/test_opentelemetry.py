"""Unit tests for OpenTelemetry configuration, SDK hooks, and pipeline/KB/system instrumentation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from google.antigravity import types
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.adapters.outbound.antigravity_harness import (
    AntigravityHarnessAdapter,
    stream_chat_response,
)
from app.application.ports import StageTurnResult
from app.bootstrap.config import TelemetryConfig, load_config
from app.bootstrap.container import build_container
from app.bootstrap.telemetry import (
    TelemetryRuntime,
    initialize_telemetry,
    resolve_otlp_target,
)
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole


@pytest.fixture(scope="module")
def otel_test_env():
    span_exporter = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()
    runtime = initialize_telemetry(
        TelemetryConfig(
            enabled=True,
            service_name="wintermute-test",
            otlp_endpoint="otlp.duck-hamlet.ts.net",
            logging_enabled=False,
            sqlite_instrumentation_enabled=False,
            httpx_instrumentation_enabled=False,
            system_metrics_enabled=True,
        ),
        span_exporter=span_exporter,
        metric_reader=metric_reader,
        register_global=True,
        instrument_libraries=True,
    )
    yield runtime, span_exporter, metric_reader
    runtime.shutdown()


@pytest.fixture(autouse=True)
def _clear_spans(otel_test_env):
    _, span_exporter, _ = otel_test_env
    span_exporter.clear()


def test_telemetry_config_defaults_and_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(workspace_root=repo_root)
    assert cfg.telemetry.enabled is True
    assert cfg.telemetry.service_name == "wintermute"
    assert cfg.telemetry.otlp_endpoint == "groundcontrol.duck-hamlet.ts.net"
    assert cfg.telemetry.otlp_protocol == "grpc"
    assert cfg.telemetry.otlp_insecure is True

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example.com")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "wintermute-ci")
    default_toml = repo_root / "wintermute" / "wintermute.toml"
    (tmp_path / ".wintermute").mkdir(parents=True)
    env_cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    assert env_cfg.telemetry.otlp_endpoint == "https://collector.example.com"
    assert env_cfg.telemetry.otlp_protocol == "http/protobuf"
    assert env_cfg.telemetry.service_name == "wintermute-ci"

    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    disabled_cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    assert disabled_cfg.telemetry.enabled is False


def test_resolve_otlp_target_variants() -> None:
    grpc_bare = resolve_otlp_target(
        TelemetryConfig(otlp_endpoint="otlp.duck-hamlet.ts.net", otlp_protocol="grpc", otlp_insecure=True)
    )
    assert grpc_bare.protocol == "grpc"
    assert grpc_bare.traces_endpoint == "otlp.duck-hamlet.ts.net:4317"
    assert grpc_bare.insecure is True

    grpc_tls = resolve_otlp_target(
        TelemetryConfig(otlp_endpoint="https://otlp.duck-hamlet.ts.net", otlp_protocol="grpc")
    )
    assert grpc_tls.traces_endpoint == "https://otlp.duck-hamlet.ts.net"
    assert grpc_tls.insecure is False

    http_bare = resolve_otlp_target(
        TelemetryConfig(otlp_endpoint="otlp.duck-hamlet.ts.net", otlp_protocol="http/protobuf", otlp_insecure=True)
    )
    assert http_bare.protocol == "http/protobuf"
    assert http_bare.traces_endpoint == "http://otlp.duck-hamlet.ts.net:4318/v1/traces"
    assert http_bare.metrics_endpoint == "http://otlp.duck-hamlet.ts.net:4318/v1/metrics"
    assert http_bare.logs_endpoint == "http://otlp.duck-hamlet.ts.net:4318/v1/logs"


def test_sdk_config_attaches_antigravity_otel_hooks() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(workspace_root=repo_root)
    adapter = AntigravityHarnessAdapter(config=cfg)
    sdk_cfg = adapter.build_sdk_agent_config(
        role=AgentRole.SENIOR_CODER,
        tools=[],
        worktree_path=str(repo_root),
    )
    hook_names = [type(h).__name__ for h in getattr(sdk_cfg, "hooks", [])]
    assert "OTelSessionStartHook" in hook_names
    assert "OTelPreTurnHook" in hook_names
    assert "OTelPreToolCallHook" in hook_names
    assert "OTelPostToolCallHook" in hook_names
    assert "OTelOnToolErrorHook" in hook_names


def _collect_metric_names(metric_reader: InMemoryMetricReader) -> set[str]:
    data = metric_reader.get_metrics_data()
    names: set[str] = set()
    if data is None:
        return names
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                names.add(metric.name)
    return names


@pytest.mark.asyncio
async def test_pipeline_kb_just_and_system_metrics_emit_otel_telemetry(
    tmp_path: Path, otel_test_env: tuple[TelemetryRuntime, InMemorySpanExporter, InMemoryMetricReader]
) -> None:
    runtime, span_exporter, metric_reader = otel_test_env
    repo_root = Path(__file__).resolve().parents[3]
    default_toml = repo_root / "wintermute" / "wintermute.toml"
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    def _dump(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "verify": {
                            "name": "verify",
                            "doc": "Verify package",
                            "parameters": [{"name": "pkg_name", "default": None}],
                        },
                        "resolve": {
                            "name": "resolve",
                            "doc": "Resolve deps",
                            "parameters": [{"name": "pkg_name", "default": None}],
                        },
                        "build": {
                            "name": "build",
                            "doc": "Build package",
                            "parameters": [{"name": "pkg_name", "default": None}],
                        },
                    },
                    "modules": {},
                }
            },
        }

    async def _cmd(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    async def _feed(_url: str) -> dict[str, Any]:
        return {
            "google": {
                "models": {
                    "gemini-helium": {
                        "id": "gemini-helium",
                        "cost": {"input": 1.5, "output": 7.5, "cache_read": 0.075},
                    },
                    "gemini-4-hydrogen": {
                        "id": "gemini-4-hydrogen",
                        "cost": {"input": 0.6, "output": 4.0, "cache_read": 0.15},
                    },
                    "gemini-3.8-flash": {
                        "id": "gemini-3.8-flash",
                        "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.0375},
                    },
                }
            }
        }

    async def _turn(req: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="Updated manifest and verified.",
            usage=TokenUsage(
                prompt_tokens=100,
                cached_tokens=20,
                candidate_tokens=50,
                thoughts_tokens=10,
                total_tokens=180,
            ),
            files_modified=not bool(req.get("read_only")),
            stop_reason="STOP",
        )

    container = build_container(
        config=cfg,
        turn_runner=_turn,
        command_runner=_cmd,
        dump_provider=_dump,
        feed_fetcher=_feed,
    )
    container.telemetry = runtime
    await container.initialize(sync_pricing=True)
    await container.knowledge_service.record_note(
        domain="packages",
        target="zlib",
        issue="missing DESTDIR",
        resolution="pass DESTDIR=$DESTDIR",
    )

    result = await container.session_runner.execute_prompt(
        "Upgrade zlib package",
        domain="packages",
        target="zlib",
        fast_path=True,
    )
    assert result.completed is True

    span_names = {s.name for s in span_exporter.get_finished_spans()}
    assert {
        "wintermute.session.turn",
        "wintermute.work_unit",
        "wintermute.stage",
        "wintermute.harness.turn",
        "wintermute.rig.exec",
        "wintermute.build_lock.wait",
        "wintermute.kb.record",
        "wintermute.kb.prime",
        "wintermute.worktree.ensure",
        "wintermute.worktree.commit",
    }.issubset(span_names)

    metric_names = _collect_metric_names(metric_reader)
    assert {
        "wintermute.tasks",
        "wintermute.task.duration",
        "wintermute.work_units",
        "wintermute.stages",
        "wintermute.stage.duration",
        "wintermute.gates",
        "wintermute.agent.turns",
        "wintermute.agent.turn.duration",
        "gen_ai.client.token.usage",
        "wintermute.cost.usd",
        "wintermute.build_lock.wait",
        "wintermute.just.duration",
        "wintermute.kb.queries",
        "wintermute.kb.hits",
        "wintermute.kb.writes",
        "wintermute.worktree.ops",
        "process.memory.usage",
        "process.cpu.time",
        "system.cpu.time",
        "system.memory.usage",
    }.issubset(metric_names)


@pytest.mark.asyncio
async def test_stream_chat_response_emits_tool_and_ttft_metrics(
    otel_test_env: tuple[TelemetryRuntime, InMemorySpanExporter, InMemoryMetricReader]
) -> None:
    _, span_exporter, metric_reader = otel_test_env

    class _FakeResp:
        @property
        async def chunks(self):
            yield types.ToolCall(id="c1", name="view_file", args={"path": "foo.py"})
            yield types.ToolResult(id="c1", name="view_file", result="ok", error=None)
            yield types.Text(step_index=0, text="All done.")

    from app.bootstrap.telemetry import get_tracer

    with get_tracer().start_as_current_span("test.stream"):
        text = await stream_chat_response(
            _FakeResp(),
            event_callback=None,
            role="senior_coder",
            model_id="gemini-4-hydrogen",
        )
    assert text == "All done."
    stream_span = next(s for s in span_exporter.get_finished_spans() if s.name == "test.stream")
    assert "wintermute.ttft_ms" in stream_span.attributes

    metric_names = _collect_metric_names(metric_reader)
    assert "wintermute.tool.calls" in metric_names
    assert "wintermute.tool.call.duration" in metric_names
    assert "wintermute.agent.ttft" in metric_names


def test_telemetry_context_propagates_session_id_and_agent_to_signals(
    otel_test_env: tuple[TelemetryRuntime, InMemorySpanExporter, InMemoryMetricReader],
) -> None:
    import logging

    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import InMemoryLogExporter, SimpleLogRecordProcessor

    from app.bootstrap.telemetry import (
        _TelemetryContextLogFilter,
        get_tracer,
        telemetry_context,
        wintermute_metrics,
    )

    _, span_exporter, metric_reader = otel_test_env
    log_exporter = InMemoryLogExporter()
    log_provider = LoggerProvider()
    log_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    handler = LoggingHandler(level=logging.INFO, logger_provider=log_provider)
    handler.addFilter(_TelemetryContextLogFilter())
    test_logger = logging.getLogger("wintermute.test.ctx")
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.INFO)
    try:
        with telemetry_context(session_id="session_abc123", agent="senior_coder"):
            with get_tracer().start_as_current_span("wintermute.ctx.test"):
                test_logger.warning("inside session and agent context")
                wintermute_metrics.record_build_lock_wait(recipe="pkg::build", wait_ms=12.5)

        spans = [s for s in span_exporter.get_finished_spans() if s.name == "wintermute.ctx.test"]
        assert len(spans) == 1
        assert spans[0].attributes["wintermute.session_id"] == "session_abc123"
        assert spans[0].attributes["wintermute.agent"] == "senior_coder"

        logs = log_exporter.get_finished_logs()
        matched_logs = [
            rec for rec in logs
            if rec.log_record.body == "inside session and agent context"
        ]
        assert len(matched_logs) == 1
        assert matched_logs[0].log_record.attributes["wintermute.session_id"] == "session_abc123"
        assert matched_logs[0].log_record.attributes["wintermute.agent"] == "senior_coder"

        data = metric_reader.get_metrics_data()
        assert data is not None
        found_attrs: list[dict[str, Any]] = []
        for rm in data.resource_metrics:
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    if m.name == "wintermute.build_lock.wait":
                        for dp in m.data.data_points:
                            found_attrs.append(dict(dp.attributes))
        assert any(
            a.get("session_id") == "session_abc123" and a.get("agent") == "senior_coder"
            for a in found_attrs
        )
    finally:
        test_logger.removeHandler(handler)
        log_provider.shutdown()


@pytest.mark.asyncio
async def test_memory_tools_record_kb_metrics(
    otel_test_env: tuple[TelemetryRuntime, InMemorySpanExporter, InMemoryMetricReader],
    tmp_path: Path,
) -> None:
    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.application.knowledge_service import KnowledgeService
    from app.bootstrap.telemetry import telemetry_context

    _, _, metric_reader = otel_test_env
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(
        db_path=tmp_path / "wm.db",
        embedding_dimensions=cfg.memory.embedding_dimensions,
    )
    await storage.initialize()
    service = KnowledgeService(config=cfg, storage=storage)
    search_memory, save_memory_note = service.build_memory_tools(
        default_domain="wintermute",
        default_target="metrics-test",
    )

    with telemetry_context(session_id="session_mem_metrics", agent="junior_coder"):
        save_msg = await save_memory_note(
            issue="configure: missing openssl",
            resolution="add openssl to dependencies",
        )
        assert "Saved knowledge entry" in save_msg

        search_msg = await search_memory("missing openssl")
        assert "add openssl to dependencies" in search_msg

        miss_msg = await search_memory("nonexistent_xyz_token", domain="wintermute")
        assert "No matching knowledge entries found." in miss_msg

    # Explicit agent= on build_memory_tools overrides parent telemetry_context(agent=...)
    res_search, res_save = service.build_memory_tools(
        default_domain="wintermute",
        default_target="subagent-test",
        agent="researcher",
    )
    with telemetry_context(session_id="session_mem_metrics", agent="orchestrator"):
        await res_save(
            issue="subagent issue",
            resolution="subagent resolution",
        )
        await res_search("subagent issue")

    # Direct KnowledgeService calls should emit wintermute.kb.* only, not wintermute.memory.*
    with telemetry_context(session_id="session_mem_direct", agent="system"):
        await service.record_note(
            domain="wintermute",
            target="direct-test",
            issue="direct issue",
            resolution="direct resolution",
            outcome="success",
        )
        await service.search("direct issue", domain="wintermute")

    data = metric_reader.get_metrics_data()
    assert data is not None

    def _sum_counter(
        metric_name: str,
        *,
        session_id: str,
        **expected_attrs: str,
    ) -> int:
        total = 0
        for rm in data.resource_metrics:
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    if m.name == metric_name:
                        for dp in m.data.data_points:
                            if dp.attributes.get("session_id") != session_id:
                                continue
                            if all(
                                dp.attributes.get(k) == v
                                for k, v in expected_attrs.items()
                            ):
                                total += int(dp.value)
        return total

    assert _sum_counter("wintermute.kb.writes", session_id="session_mem_metrics") == 2
    assert _sum_counter("wintermute.kb.queries", session_id="session_mem_metrics") == 3
    assert _sum_counter("wintermute.kb.hits", session_id="session_mem_metrics") >= 2

    assert (
        _sum_counter(
            "wintermute.memory.saves",
            session_id="session_mem_metrics",
            agent="junior_coder",
            domain="wintermute",
            outcome="success",
        )
        == 1
    )
    assert (
        _sum_counter(
            "wintermute.memory.searches",
            session_id="session_mem_metrics",
            agent="junior_coder",
            domain="all",
            has_hits="true",
        )
        == 1
    )
    assert (
        _sum_counter(
            "wintermute.memory.searches",
            session_id="session_mem_metrics",
            agent="junior_coder",
            domain="wintermute",
            has_hits="false",
        )
        == 1
    )

    # Explicit agent="researcher" overrides telemetry_context(agent="orchestrator")
    assert (
        _sum_counter(
            "wintermute.memory.saves",
            session_id="session_mem_metrics",
            agent="researcher",
            domain="wintermute",
            outcome="success",
        )
        == 1
    )
    assert (
        _sum_counter(
            "wintermute.memory.searches",
            session_id="session_mem_metrics",
            agent="researcher",
            domain="all",
            has_hits="true",
        )
        == 1
    )
    assert (
        _sum_counter(
            "wintermute.memory.saves",
            session_id="session_mem_metrics",
            agent="orchestrator",
        )
        == 0
    )
    assert (
        _sum_counter(
            "wintermute.memory.searches",
            session_id="session_mem_metrics",
            agent="orchestrator",
        )
        == 0
    )

    # Direct KnowledgeService calls do not emit wintermute.memory.*
    assert _sum_counter("wintermute.kb.writes", session_id="session_mem_direct") == 1
    assert _sum_counter("wintermute.kb.queries", session_id="session_mem_direct") == 1
    assert _sum_counter("wintermute.memory.saves", session_id="session_mem_direct") == 0
    assert (
        _sum_counter("wintermute.memory.searches", session_id="session_mem_direct")
        == 0
    )


def test_rtk_metrics_record_availability_and_rewrite_outcomes(
    otel_test_env: tuple[TelemetryRuntime, InMemorySpanExporter, InMemoryMetricReader],
) -> None:
    from app.bootstrap.telemetry import telemetry_context, wintermute_metrics

    _, _, metric_reader = otel_test_env
    wintermute_metrics.record_rtk_status(
        enabled=True, found=False, sandbox_accessible=False
    )
    with telemetry_context(session_id="session_rtk_1", agent="senior_coder"):
        wintermute_metrics.record_rtk_rewrite(
            outcome="missing", command="git", role="senior_coder"
        )
        wintermute_metrics.record_rtk_rewrite(
            outcome="rewritten", command="rg", role="senior_coder"
        )

    data = metric_reader.get_metrics_data()
    metrics_by_name: dict[str, Any] = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                metrics_by_name[metric.name] = metric

    assert "wintermute.rtk.available" in metrics_by_name
    avail_points = metrics_by_name["wintermute.rtk.available"].data.data_points
    assert any(
        dp.value == 0
        and dp.attributes.get("enabled") == "true"
        and dp.attributes.get("found") == "false"
        and dp.attributes.get("sandbox_accessible") == "false"
        for dp in avail_points
    )

    assert "wintermute.rtk.rewrites" in metrics_by_name
    rw_points = metrics_by_name["wintermute.rtk.rewrites"].data.data_points
    assert any(
        dp.value == 1
        and dp.attributes.get("outcome") == "missing"
        and dp.attributes.get("command") == "git"
        and dp.attributes.get("role") == "senior_coder"
        and dp.attributes.get("session_id") == "session_rtk_1"
        for dp in rw_points
    )
    assert any(
        dp.value == 1
        and dp.attributes.get("outcome") == "rewritten"
        and dp.attributes.get("command") == "rg"
        and dp.attributes.get("role") == "senior_coder"
        for dp in rw_points
    )

