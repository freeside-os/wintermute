"""Integration tests for Web Mission Control session, WorkUnit, SSE, HITL, and diff review routes."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from blacksheep.contents import JSONContent
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.application.event_bus import EventBus
from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.bootstrap.container import AppContainer, build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, TaskEvent


def _init_git_repo(repo_dir: Path, filename: str, content: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@freeside.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Freeside Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {
        "recipes": {},
        "modules": {
            "pkg": {
                "recipes": {
                    "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name"}]},
                    "resolve": {"name": "resolve", "doc": "resolve", "parameters": [{"name": "pkg_name"}]},
                    "build": {"name": "build", "doc": "build", "parameters": [{"name": "pkg_name"}]},
                    "logs": {"name": "logs", "doc": "logs", "parameters": [{"name": "pkg_name"}]},
                }
            },
            "docs": {"recipes": {}},
            "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
        },
    }


def _make_web_container(tmp_path: Path) -> tuple[AppContainer, dict[str, Any]]:
    (tmp_path / "freeside.toml").write_text(
        '[workspace]\norg = "freeside-os"\n\n[repos.docs]\npath = "docs"\nkind = "docs"\n',
        encoding="utf-8",
    )
    _init_git_repo(tmp_path / "docs", "README.md", "# Docs\n")
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    state: dict[str, Any] = {"ask_hitl": False}

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=400, candidate_tokens=150, total_tokens=550)
        if state["ask_hitl"] and role == AgentRole.ORCHESTRATOR:
            state["ask_hitl"] = False
            icb = ctx.get("interaction_callback")
            assert icb is not None
            answers = await icb(
                [
                    {
                        "question": "Proceed with fast or thorough mode?",
                        "options": [
                            {"id": "fast", "text": "Fast"},
                            {"id": "thorough", "text": "Thorough"},
                        ],
                        "is_multi_select": False,
                    }
                ]
            )
            return StageTurnResult(response_text=f"User chose {answers[0]}.", usage=usage)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        if role in {AgentRole.JUNIOR_CODER, AgentRole.SENIOR_CODER, AgentRole.DOC_WRITER}:
            target_md = Path(ctx["worktree_path"]) / "docs" / "README.md"
            target_md.parent.mkdir(parents=True, exist_ok=True)
            target_md.write_text("# Docs Updated\n", encoding="utf-8")
            return StageTurnResult(response_text="Updated README.", usage=usage, files_modified=True)
        if role == AgentRole.ORCHESTRATOR:
            for tool in ctx["tools"]:
                if getattr(tool, "__name__", "") == "dispatch_work_unit":
                    msg = await tool(domain="docs", pipeline_template="standard_change", fast_path=True)
                    return StageTurnResult(response_text=f"Dispatched: {msg}", usage=usage)
        return StageTurnResult(response_text="Completed turn.", usage=usage)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        if "pkg" in cmd and "logs" in cmd:
            return 0, "build log line 1\nbuild log line 2", ""
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=_fake_dump,
    )
    return container, state


async def _get_csrf_headers(client: TestClient) -> dict[str, str]:
    resp = await client.get("/health")
    assert resp.status == 200
    csrf_cookie = resp.cookies.get("wintermute_csrf")
    assert csrf_cookie is not None
    return {
        "X-CSRF-Token": csrf_cookie.value,
        "Cookie": f"wintermute_csrf={csrf_cookie.value}",
    }


@pytest.mark.asyncio
async def test_web_session_lifecycle_hitl_diff_and_approve(tmp_path: Path) -> None:
    container, state = _make_web_container(tmp_path)
    app = create_app(container=container, sync_pricing=False, enable_telemetry_middleware=False)
    await app.start()
    try:
        client = TestClient(app)
        csrf_hdr = await _get_csrf_headers(client)

        # 1. Mission Control HTML index
        index_resp = await client.get("/")
        assert index_resp.status == 200
        index_html = await index_resp.text()
        assert "Wintermute Mission Control" in index_html

        # 2. Create a HITL session via API
        state["ask_hitl"] = True
        create_resp = await client.post(
            "/api/sessions",
            content=JSONContent({"prompt": "Update docs guide", "domain": "docs", "mode": "multi"}),
            headers=csrf_hdr,
        )
        assert create_resp.status == 201
        created = (await create_resp.json())["session"]
        task_id = created["id"]

        # Wait for WAITING_FOR_INPUT
        for _ in range(50):
            detail_r = await client.get(f"/api/sessions/{task_id}")
            detail_j = await detail_r.json()
            if detail_j["session"]["status"] == "WAITING_FOR_INPUT":
                break
            await asyncio.sleep(0.02)
        assert detail_j["session"]["status"] == "WAITING_FOR_INPUT"
        assert detail_j["pending_questions"]

        # Submit inline HITL answer
        ans_resp = await client.post(
            f"/api/sessions/{task_id}/answer",
            content=JSONContent({"answers": ["Fast"]}),
            headers=csrf_hdr,
        )
        assert ans_resp.status == 200

        for _ in range(50):
            detail_r = await client.get(f"/api/sessions/{task_id}")
            detail_j = await detail_r.json()
            if detail_j["session"]["status"] in {"COMPLETED", "READY_FOR_REVIEW"}:
                break
            await asyncio.sleep(0.02)

        # 3. Create a fast-path worktree session that completes with a worktree diff
        fp_resp = await client.post(
            "/api/sessions",
            content=JSONContent(
                {
                    "prompt": "Update docs README",
                    "domain": "docs",
                    "pipeline_template": "standard_change",
                    "fast_path": True,
                    "use_worktree": True,
                }
            ),
            headers=csrf_hdr,
        )
        assert fp_resp.status == 201
        fp_id = (await fp_resp.json())["session"]["id"]

        for _ in range(60):
            d_r = await client.get(f"/api/sessions/{fp_id}")
            d_j = await d_r.json()
            if d_j["session"]["status"] == "READY_FOR_REVIEW":
                break
            await asyncio.sleep(0.02)
        assert d_j["session"]["status"] == "READY_FOR_REVIEW"
        assert len(d_j["work_units"]) == 1
        wu_id = d_j["work_units"][0]["id"]
        assert d_j["cost"]["total_usd"] > 0.0

        # HTML detail page renders cleanly
        html_detail = await client.get(f"/sessions/{fp_id}")
        assert html_detail.status == 200
        detail_html = await html_detail.text()
        assert fp_id in detail_html
        assert 'id="wu-details"' in detail_html and wu_id in detail_html

        # Live-refresh fragments (HTMX only) + work-unit panel carries OOB details
        hx = {"HX-Request": "true"}
        for partial, marker in (
            ("header", 'id="session-header"'),
            ("work_units", 'hx-swap-oob="true"'),
            ("chat_log", 'id="chat-log"'),
        ):
            frag = await client.get(f"/sessions/{fp_id}?partial={partial}", headers=hx)
            assert frag.status == 200
            frag_html = await frag.text()
            assert marker in frag_html
            assert "<html" not in frag_html

        # Quick-filter groups on the sessions list (READY_FOR_REVIEW is in reviewable/actionable)
        review_grp = await client.get("/sessions?partial=rows&group=review", headers=hx)
        assert fp_id in await review_grp.text()

        # Rename session
        ren_r = await client.patch(
            f"/api/sessions/{fp_id}",
            content=JSONContent({"title": "Docs README Update"}),
            headers=csrf_hdr,
        )
        assert ren_r.status == 200
        assert (await ren_r.json())["session"]["title"] == "Docs README Update"

        # Inspect diff
        diff_r = await client.get(f"/api/sessions/{fp_id}/diff?repo=docs")
        assert diff_r.status == 200
        diffs = (await diff_r.json())["diffs"]
        assert diffs and diffs[0]["repo"] == "docs"
        assert diffs[0]["has_changes"] is True

        # Request Changes -> runs follow-up and returns to READY_FOR_REVIEW
        rc_r = await client.post(
            f"/api/sessions/{fp_id}/request-changes",
            content=JSONContent({"feedback": "Also polish heading"}),
            headers=csrf_hdr,
        )
        assert rc_r.status == 202
        for _ in range(60):
            d_r2 = await client.get(f"/api/sessions/{fp_id}")
            if (await d_r2.json())["session"]["status"] in {"READY_FOR_REVIEW", "COMPLETED"}:
                break
            await asyncio.sleep(0.02)

        # Retry WorkUnit + inspect logs
        logs_r = await client.get(f"/api/work-units/{wu_id}/logs")
        assert logs_r.status == 200
        retry_r = await client.post(
            f"/api/work-units/{wu_id}/retry",
            content=JSONContent({"hint": "Verify once more"}),
            headers=csrf_hdr,
        )
        assert retry_r.status == 202
        for _ in range(60):
            s_r = await client.get(f"/api/sessions/{fp_id}")
            if (await s_r.json())["session"]["status"] in {"COMPLETED", "READY_FOR_REVIEW"}:
                break
            await asyncio.sleep(0.02)

        # Search/filter sessions & delete session
        list_r = await client.get("/api/sessions?q=Docs+README&domain=docs")
        assert list_r.status == 200
        assert any(s["id"] == fp_id for s in (await list_r.json())["sessions"])

        del_r = await client.delete(
            f"/api/sessions/{fp_id}?cleanup_worktree=true",
            headers=csrf_hdr,
        )
        assert del_r.status == 200
        assert (await client.get(f"/api/sessions/{fp_id}")).status == 404
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_sse_replay_last_event_id_and_work_unit_resume(tmp_path: Path) -> None:
    container, _ = _make_web_container(tmp_path)
    app = create_app(container=container, sync_pricing=False, enable_telemetry_middleware=False, start_scheduler=False)
    await app.start()
    try:
        client = TestClient(app)
        t = await container.scheduler.create_and_enqueue_session(
            "SSE check", domain="docs", use_worktree=False
        )
        seq1 = await container.storage.append_event(
            TaskEvent(id="evt_1", task_id=t.id, source="test", event_type="STAGE_STARTED", content="stage 1")
        )
        seq2 = await container.storage.append_event(
            TaskEvent(id="evt_2", task_id=t.id, source="test", event_type="GATE_PASSED", content="gate 1")
        )

        # Replay from seq 0
        sse_all = await client.get(f"/api/sessions/{t.id}/events?replay_only=1")
        assert sse_all.status == 200
        text_all = await sse_all.text()
        assert "STAGE_STARTED" in text_all
        assert "GATE_PASSED" in text_all

        # Replay using Last-Event-ID = seq1 -> only seq2 returned
        sse_inc = await client.get(
            f"/api/sessions/{t.id}/events?replay_only=1",
            headers={"Last-Event-ID": str(seq1)},
        )
        assert sse_inc.status == 200
        text_inc = await sse_inc.text()
        assert "STAGE_STARTED" not in text_inc
        assert "GATE_PASSED" in text_inc
        assert f"id: {seq2}" in text_inc
        inc_frames = [
            json.loads(line[len("data: ") :])
            for line in text_inc.splitlines()
            if line.startswith("data: ")
        ]
        assert len(inc_frames) == 1
        assert isinstance(inc_frames[0], dict)
        assert inc_frames[0]["event_type"] == "GATE_PASSED"
        assert inc_frames[0]["content"] == "gate 1"

        # Global stream also supports replay
        sse_global = await client.get(f"/api/events?since={seq1}&replay_only=1")
        assert sse_global.status == 200
        assert "GATE_PASSED" in await sse_global.text()

        # Verify bounded EventBus backpressure (drops oldest when full)
        bus = EventBus(default_maxsize=2)
        async with bus.subscribe(t.id) as q:
            bus.publish(t.id, "E1", {"n": 1})
            bus.publish(t.id, "E2", {"n": 2})
            bus.publish(t.id, "E3", {"n": 3})
            ev_a = q.get_nowait()
            ev_b = q.get_nowait()
            assert [ev_a.event_type, ev_b.event_type] == ["STATE_RESYNC", "E3"]
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_live_sse_streaming_delivers_live_events(tmp_path: Path) -> None:
    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        t = await container.scheduler.create_and_enqueue_session(
            "Live SSE", domain="docs", use_worktree=False
        )
        chunks: list[bytes] = []
        done = asyncio.Event()

        async def _send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.body":
                body = msg.get("body", b"")
                if body:
                    chunks.append(body)
                if b"LIVE_TEST_EVENT" in b"".join(chunks):
                    done.set()

        async def _receive() -> dict[str, Any]:
            await done.wait()
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": f"/api/sessions/{t.id}/events",
            "raw_path": f"/api/sessions/{t.id}/events".encode(),
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("127.0.0.1", 8420),
        }

        async def _emit_after_connect() -> None:
            for _ in range(30):
                if container.event_bus.subscriber_count(t.id) > 0:
                    break
                await asyncio.sleep(0.01)
            await container.storage.append_event(
                TaskEvent(
                    id="evt_live",
                    task_id=t.id,
                    source="test",
                    event_type="LIVE_TEST_EVENT",
                    content="hello live sse",
                )
            )
            await asyncio.wait_for(done.wait(), timeout=2.0)

        asgi_task = asyncio.create_task(app(scope, _receive, _send))
        try:
            await _emit_after_connect()
            joined = b"".join(chunks).decode("utf-8", errors="replace")
            assert "LIVE_TEST_EVENT" in joined
            assert "hello live sse" in joined
            live_frames = [
                json.loads(line[len("data: ") :])
                for line in joined.splitlines()
                if line.startswith("data: ")
            ]
            assert any(
                isinstance(frame, dict)
                and frame.get("event_type") == "LIVE_TEST_EVENT"
                and frame.get("content") == "hello live sse"
                for frame in live_frames
            )
        finally:
            asgi_task.cancel()
            try:
                await asgi_task
            except asyncio.CancelledError:
                pass
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_sessions_list_pause_and_resume_actions(tmp_path: Path) -> None:
    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf = await _get_csrf_headers(client)
        hx_csrf = {**csrf, "HX-Request": "true"}

        t = await container.scheduler.create_and_enqueue_session(
            "List Controls", domain="docs", use_worktree=False
        )

        rows_r = await client.get("/sessions?partial=rows")
        assert rows_r.status == 200
        rows_html = await rows_r.text()
        assert f"/api/sessions/{t.id}/pause?from=list" in rows_html

        pause_r = await client.post(
            f"/api/sessions/{t.id}/pause?from=list",
            headers=hx_csrf,
        )
        assert pause_r.status == 204
        assert pause_r.headers.get_first(b"hx-trigger") == b"wm:sessions-refresh"

        rows_paused = await (await client.get("/sessions?partial=rows")).text()
        assert f"/api/sessions/{t.id}/resume?from=list" in rows_paused

        resume_r = await client.post(
            f"/api/sessions/{t.id}/resume?from=list",
            headers=hx_csrf,
        )
        assert resume_r.status == 204
        assert resume_r.headers.get_first(b"hx-trigger") == b"wm:sessions-refresh"
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_sse_stream_exits_cleanly_on_event_bus_close(tmp_path: Path) -> None:
    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        t = await container.scheduler.create_and_enqueue_session(
            "SSE Shutdown", domain="docs", use_worktree=False
        )
        ended = asyncio.Event()

        async def _send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.body" and not msg.get("more_body", False):
                ended.set()

        async def _receive() -> dict[str, Any]:
            await ended.wait()
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "path": f"/api/sessions/{t.id}/events",
            "raw_path": f"/api/sessions/{t.id}/events".encode(),
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("127.0.0.1", 8420),
        }

        asgi_task = asyncio.create_task(app(scope, _receive, _send))
        for _ in range(30):
            if container.event_bus.subscriber_count(t.id) > 0:
                break
            await asyncio.sleep(0.01)
        assert container.event_bus.subscriber_count(t.id) == 1

        container.event_bus.close()
        await asyncio.wait_for(asgi_task, timeout=2.0)
        assert container.event_bus.subscriber_count(t.id) == 0
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_event_wu_labels_distinct_logs_and_clear_report_on_resume(tmp_path: Path) -> None:
    from app.domain.models import Task, TaskStatus, WorkUnit

    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        t = Task(
            id="session_ui_checks",
            title="Multi WU checks",
            prompt="Multi WU checks",
            domain="packages",
            status=TaskStatus.BLOCKED,
            completion_report={
                "generated_at": "2026-11-29T12:00:00Z",
                "status": "BLOCKED",
                "summary": "Old blocked report",
                "blockers": ["uncommitted file"],
                "total_usd": 1.23,
                "total_tokens": 1000,
            },
        )
        await container.storage.upsert_task(t)

        wu1 = WorkUnit(
            id="wu_pkg_alpha",
            task_id=t.id,
            title="alpha",
            domain="packages",
            target="alpha",
            status="COMPLETED",
        )
        wu2 = WorkUnit(
            id="wu_pkg_beta",
            task_id=t.id,
            title="beta",
            domain="packages",
            target="beta",
            status="COMPLETED",
        )
        await container.storage.upsert_work_unit(wu1)
        await container.storage.upsert_work_unit(wu2)

        await container.storage.append_event(
            TaskEvent(
                id="evt_wu1",
                task_id=t.id,
                source="pipeline_engine",
                event_type="STAGE_STARTED",
                content="[wu_pkg_alpha] Entering stage 'static_verify'",
                metadata={"work_unit_id": wu1.id},
            )
        )
        await container.storage.append_event(
            TaskEvent(
                id="evt_wu2",
                task_id=t.id,
                source="pipeline_engine",
                event_type="STAGE_STARTED",
                content="[wu_pkg_beta] Entering stage 'sandbox_build'",
                metadata={"work_unit_id": wu2.id},
            )
        )
        await container.storage.append_event(
            TaskEvent(
                id="evt_orch",
                task_id=t.id,
                source="session_runner",
                event_type="TASK_BLOCKED",
                content="Blocked by gate",
                metadata={},
            )
        )

        # 1. Event stream shows clickable work unit labels & orchestrator
        detail_r = await client.get(f"/sessions/{t.id}")
        assert detail_r.status == 200
        html = await detail_r.text()
        assert 'data-wu-key="wu_pkg_alpha" data-wu-label="alpha"' in html
        assert 'data-wu-key="wu_pkg_beta" data-wu-label="beta"' in html
        assert 'data-wu-key="orchestrator" data-wu-label="orchestrator"' in html
        assert 'is-wu-filter' in html
        assert 'loadLogs(' not in html
        assert "Old blocked report" in html

        # 2. Work unit logs fall back to distinct WU events when pkg::logs fails
        async def _failing_pkg_logs(validator: str, **_kwargs: Any) -> tuple[bool, str]:
            return False, f"No build logs found for package '{_kwargs.get('target')}'"

        container.just_tools.run_validator = _failing_pkg_logs  # type: ignore[method-assign]
        logs1 = (await (await client.get(f"/api/work-units/{wu1.id}/logs")).json())["logs"]
        logs2 = (await (await client.get(f"/api/work-units/{wu2.id}/logs")).json())["logs"]
        assert "wu_pkg_alpha" in logs1 and "wu_pkg_beta" not in logs1
        assert "wu_pkg_beta" in logs2 and "wu_pkg_alpha" not in logs2
        assert "No build logs found" not in logs1

        # 3. Resuming clears the previous completion report
        resumed = await container.scheduler.resume_session(t.id)
        assert resumed.completion_report is None
        detail_after = await client.get(f"/sessions/{t.id}")
        assert detail_after.status == 200
        html_after = await detail_after.text()
        assert "Old blocked report" not in html_after
        assert "No completion report available yet." in html_after
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_collapsible_sidebar_plan_mode_and_ask_mode(tmp_path: Path) -> None:
    container, _state = _make_web_container(tmp_path)
    app = create_app(container)
    await app.start()
    try:
        client = TestClient(app)

        # 1. Sidebar toggle and new-session dialog options render on /sessions
        sessions_r = await client.get("/sessions")
        assert sessions_r.status == 200
        sessions_html = await sessions_r.text()
        assert "data-sidebar-toggle" in sessions_html
        assert 'name="plan_mode"' in sessions_html
        assert 'value="ask"' in sessions_html

        # 2. Collapsed notification badge highlights attention items in /ui/shell
        from app.domain.models import Task, TaskStatus

        waiting_task = Task(
            id="session_attn_1",
            title="Needs Approval",
            prompt="check something",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="multi",
            plan_mode=True,
        )
        await container.storage.upsert_task(waiting_task)
        shell_r = await client.get("/ui/shell")
        assert shell_r.status == 200
        shell_html = await shell_r.text()
        assert "wm-collapsed-status" in shell_html
        assert "wm-collapsed-badge is-alert" in shell_html
        assert "data-sidebar-expand" in shell_html

        # 3. Creating a session with plan_mode=True persists and renders plan chip
        hdrs = await _get_csrf_headers(client)
        create_plan_r = await client.post(
            "/api/sessions",
            content=JSONContent(
                {
                    "prompt": "Refactor straylightd config loader",
                    "mode": "multi",
                    "plan_mode": True,
                }
            ),
            headers=hdrs,
        )
        assert create_plan_r.status == 201
        plan_sess = (await create_plan_r.json())["session"]
        assert plan_sess["plan_mode"] is True
        plan_detail_html = await (await client.get(f"/sessions/{plan_sess['id']}")).text()
        assert '<span class="wm-chip">plan</span>' in plan_detail_html

        # 4. Creating a session with mode="ask" persists ask mode and disables plan_mode
        create_ask_r = await client.post(
            "/api/sessions",
            content=JSONContent(
                {
                    "prompt": "How does straylightd handle overlayfs?",
                    "mode": "ask",
                }
            ),
            headers=hdrs,
        )
        assert create_ask_r.status == 201
        ask_sess = (await create_ask_r.json())["session"]
        assert ask_sess["mode"] == "ask"
        assert ask_sess["plan_mode"] is False

        # 5. Session detail includes data-session-id and wu-count for live SSE refresh,
        #    and PR popover links render on both /sessions and /sessions/{id}
        pr_task = Task(
            id="session_with_prs",
            title="Multi-repo PRs",
            prompt="update repos",
            status=TaskStatus.COMPLETED,
            mode="multi",
            completion_report={
                "summary": "Opened PRs",
                "total_usd": 0.0,
                "total_tokens": 0,
                "pull_requests": [
                    {
                        "repo": "packages",
                        "number": 12,
                        "url": "https://github.com/freeside-os/packages/pull/12",
                        "title": "packages: bump zlib",
                    },
                    {
                        "repo": "docs",
                        "number": 4,
                        "url": "https://github.com/freeside-os/docs/pull/4",
                        "title": "docs: update guide",
                    },
                ],
            },
        )
        await container.storage.upsert_task(pr_task)

        list_html = await (await client.get("/sessions")).text()
        assert "wm-pr-popover" in list_html
        assert "https://github.com/freeside-os/packages/pull/12" in list_html
        assert "https://github.com/freeside-os/docs/pull/4" in list_html

        pr_detail_html = await (await client.get(f"/sessions/{pr_task.id}")).text()
        assert f'data-session-id="{pr_task.id}"' in pr_detail_html
        assert 'id="wu-count"' in pr_detail_html
        assert "wm-pr-popover" in pr_detail_html
        assert "https://github.com/freeside-os/packages/pull/12" in pr_detail_html
        assert "https://github.com/freeside-os/docs/pull/4" in pr_detail_html

        # 6. Sending a follow-up message immediately renders the user's message in session_chat
        idle_task = Task(
            id="session_idle_msg",
            title="Idle chat session",
            prompt="Initial prompt",
            status=TaskStatus.IDLE,
            mode="ask",
        )
        await container.storage.upsert_task(idle_task)
        msg_r = await client.post(
            f"/api/sessions/{idle_task.id}/messages",
            content=JSONContent({"content": "Show me my message immediately"}),
            headers={**hdrs, "HX-Request": "true"},
        )
        assert msg_r.status == 200
        msg_html = await msg_r.text()
        assert "Show me my message immediately" in msg_html

        # 7. Plan-mode WAITING_FOR_INPUT & BLOCKED sessions clearly surface plan approval in UI and report
        plan_wait_task = Task(
            id="session_plan_wait_report",
            title="Plan awaiting approval",
            prompt="Fix luks setup",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="multi",
            plan_mode=True,
            pending_question="Review the proposed plan above. Approve to start implementation, or reply with requested changes.",
            review_summary="Proposed plan:\n1. Inspect cryptsetup\n2. Rebuild against openssl 4",
        )
        await container.storage.upsert_task(plan_wait_task)
        wait_html = await (await client.get(f"/sessions/{plan_wait_task.id}")).text()
        assert "Plan mode: waiting for your approval or requested changes" in wait_html
        assert "Plan approval required" in wait_html
        assert "Waiting for your plan approval or requested changes" in wait_html

        # 7b. Plan-mode WAITING_FOR_INPUT while turn is still suspended in-flight (is_running=True)
        # still surfaces the full question-embedded plan in both chat and Review & report.
        long_plan = (
            "## Implementation Plan\n"
            + ("- Step detail " * 45)
            + "\nFINAL_PLAN_MARKER_VISIBLE"
        )
        assert len(long_plan) > 500
        plan_hitl_task = Task(
            id="session_plan_hitl_inflight",
            title="Plan suspended in ask_question",
            prompt="Add screenshot support",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="multi",
            plan_mode=True,
            pending_question=long_plan[:500],
            review_summary="",
        )
        await container.storage.upsert_task(plan_hitl_task)
        await container.storage.append_event(
            TaskEvent(
                id="evt_plan_hitl_inflight",
                task_id=plan_hitl_task.id,
                source="session_runner",
                event_type="TASK_WAITING_FOR_INPUT",
                content=long_plan[:500],
                metadata={
                    "questions": [
                        {
                            "question": long_plan,
                            "options": [
                                {"id": "approve", "text": "Approve plan and start implementation"},
                                {"id": "revise", "text": "Revise plan"},
                            ],
                            "is_multi_select": False,
                        }
                    ]
                },
            )
        )
        dummy_running = asyncio.create_task(asyncio.sleep(10))
        container.scheduler._running_tasks[plan_hitl_task.id] = dummy_running
        try:
            hitl_html = await (await client.get(f"/sessions/{plan_hitl_task.id}")).text()
            assert "FINAL_PLAN_MARKER_VISIBLE" in hitl_html
            assert "Waiting for your plan approval or requested changes" in hitl_html
            assert "No completion report available yet." not in hitl_html

            hitl_diff_r = await client.get(
                f"/api/sessions/{plan_hitl_task.id}/diff",
                headers={"HX-Request": "true"},
            )
            assert hitl_diff_r.status == 200
            hitl_diff_html = await hitl_diff_r.text()
            assert "FINAL_PLAN_MARKER_VISIBLE" in hitl_diff_html
            assert "No completion report available yet." not in hitl_diff_html
        finally:
            container.scheduler._running_tasks.pop(plan_hitl_task.id, None)
            dummy_running.cancel()
            try:
                await dummy_running
            except asyncio.CancelledError:
                pass

        plan_blocked_task = Task(
            id="session_plan_blocked_report",
            title="Plan blocked session",
            prompt="Fix luks setup",
            status=TaskStatus.BLOCKED,
            mode="multi",
            plan_mode=True,
            error_message="Completion blocked until plan is approved.",
            completion_report={
                "generated_at": "2026-11-30T19:33:12+00:00",
                "status": "BLOCKED",
                "summary": "Proposed plan ready.",
                "blockers": ["Waiting for plan approval"],
                "total_usd": 0.1,
                "total_tokens": 100,
            },
        )
        await container.storage.upsert_task(plan_blocked_task)
        blocked_html = await (await client.get(f"/sessions/{plan_blocked_task.id}")).text()
        assert "Plan mode: waiting for your approval or requested changes" in blocked_html
        assert "Waiting for your plan approval or requested changes" in blocked_html
        assert "Plan approval required before execution" in blocked_html
        assert 'id="completion-report-dialog"' not in blocked_html

        diff_r = await client.get(
            f"/api/sessions/{plan_blocked_task.id}/diff",
            headers={"HX-Request": "true"},
        )
        assert diff_r.status == 200
        diff_html = await diff_r.text()
        assert "Waiting for your plan approval or requested changes" in diff_html
        assert "Worktree changes" not in diff_html
        assert "Review &amp; report" in diff_html
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_screenshot_attachments_ui(tmp_path: Path) -> None:
    from blacksheep.contents import FormPart, MultiPartFormData

    from app.domain.models import Task, TaskStatus

    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf_hdr = await _get_csrf_headers(client)

        # 1. New-session modal includes multipart/form-data, attachments input, and dropzone
        sessions_html = await (await client.get("/sessions")).text()
        assert 'enctype="multipart/form-data"' in sessions_html
        assert 'hx-encoding="multipart/form-data"' in sessions_html
        assert 'name="attachments"' in sessions_html
        assert "data-attachment-dropzone" in sessions_html

        # 2. Multipart POST to /api/sessions with image-only prompt (no text) renders in initial prompt bubble
        create_form = MultiPartFormData(
            [
                FormPart(b"prompt", b""),
                FormPart(b"mode", b"ask"),
                FormPart(b"attachments", png_bytes, content_type=b"image/png", file_name=b"initial.png"),
            ]
        )
        create_r = await client.post("/api/sessions", content=create_form, headers=csrf_hdr)
        assert create_r.status == 201
        created = (await create_r.json())["session"]
        task_id = created["id"]
        assert len(created["attachments"]) == 1
        init_att_id = created["attachments"][0]["id"]

        detail_html = await (await client.get(f"/sessions/{task_id}")).text()
        assert f'/api/sessions/{task_id}/attachments/{init_att_id}' in detail_html
        assert 'enctype="multipart/form-data"' in detail_html
        assert 'name="attachments"' in detail_html
        assert "data-attachment-dropzone" in detail_html
        assert 'data-lightbox-src="/api/sessions/' in detail_html

        chat_log_html = await (
            await client.get(f"/sessions/{task_id}?partial=chat_log", headers={"HX-Request": "true"})
        ).text()
        assert f'<img src="/api/sessions/{task_id}/attachments/{init_att_id}"' in chat_log_html
        assert "initial.png" in chat_log_html

        # Download attachment endpoint: 200 bytes + Content-Type, 404 missing, 400 invalid ID
        dl_ok = await client.get(f"/api/sessions/{task_id}/attachments/{init_att_id}")
        assert dl_ok.status == 200
        assert dl_ok.headers.get_first(b"content-type") == b"image/png"
        assert await dl_ok.read() == png_bytes

        dl_missing = await client.get(f"/api/sessions/{task_id}/attachments/att_missing")
        assert dl_missing.status == 404

        dl_bad = await client.get(f"/api/sessions/{task_id}/attachments/..%2Fbad")
        assert dl_bad.status == 400

        # 3. End-to-end multipart POST to /api/sessions/{task_id}/messages with HX-Request: true
        #    and empty content (image-only message) returns rendered HTML containing the thumbnail
        await container.storage.upsert_task(
            Task(
                id="session_att_msg",
                title="Attachment msg test",
                prompt="Initial",
                status=TaskStatus.IDLE,
                mode="ask",
            )
        )
        msg_form = MultiPartFormData(
            [
                FormPart(b"content", b""),
                FormPart(b"attachments", png_bytes, content_type=b"image/png", file_name=b"shot.png"),
            ]
        )
        msg_r = await client.post(
            "/api/sessions/session_att_msg/messages",
            content=msg_form,
            headers={**csrf_hdr, "HX-Request": "true"},
        )
        assert msg_r.status == 200
        msg_html = await msg_r.text()
        assert 'id="session-chat"' in msg_html
        assert "shot.png" in msg_html
        assert '/api/sessions/session_att_msg/attachments/' in msg_html
        # Empty content should not render an empty .wm-msg-body div for the image-only message
        assert '<div class="wm-msg-body wm-md"></div>' not in msg_html
    finally:
        await app.stop()


def test_mission_control_refresh_panels_uses_distinct_per_panel_sources() -> None:
    """runAjaxPartial must pass source=targetEl so concurrent htmx.ajax calls do not evict each other."""
    import shutil

    node = shutil.which("node")
    assert node is not None, "node is required to execute mission_control.js"
    js_path = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "adapters"
        / "inbound"
        / "web"
        / "static"
        / "js"
        / "mission_control.js"
    )
    script = r"""
const fs = require("fs");
const vm = require("vm");

const listeners = {};
const body = { id: "body" };
function makeEl(id, extra = {}) {
  return {
    id,
    dataset: {},
    contains: () => false,
    matches: () => false,
    querySelector: () => null,
    getAttribute: (name) => (extra.attrs ? extra.attrs[name] || null : null),
    ...extra,
  };
}
const rootEl = makeEl("session-root", { attrs: { "data-session-id": "sess_123" } });
const headerEl = makeEl("session-header");
const workUnitsEl = makeEl("work-units-panel");
const chatLogEl = makeEl("chat-log", { dataset: { chatFp: "fp1" } });
const reportEl = makeEl("completion-report-body");

const byId = {
  "session-header": headerEl,
  "work-units-panel": workUnitsEl,
  "chat-log": chatLogEl,
  "completion-report-body": reportEl,
};
const bySel = {
  "[data-session-id]": rootEl,
  "#session-header": headerEl,
  "#work-units-panel": workUnitsEl,
  "#chat-log": chatLogEl,
  "#completion-report-body": reportEl,
};

const ajaxCalls = [];
const htmxStub = {
  ajax(verb, url, opts) {
    ajaxCalls.push({ verb, url, source: opts && opts.source, target: opts && opts.target, swap: opts && opts.swap });
    return Promise.resolve();
  },
  trigger() {},
};

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  Promise,
  URLSearchParams,
  CustomEvent: function (type, init) { this.type = type; this.detail = init && init.detail; },
  HTMLButtonElement: function () {},
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {} },
  location: { search: "", pathname: "/sessions/sess_123" },
  navigator: {},
  htmx: htmxStub,
  window: null,
  document: {
    hidden: false,
    activeElement: null,
    body,
    cookie: "",
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatchEvent(evt) {
      for (const fn of listeners[evt.type] || []) fn(evt);
    },
    querySelector(sel) { return bySel[sel] || null; },
    querySelectorAll() { return []; },
    getElementById(id) { return byId[id] || null; },
  },
};
sandbox.window = sandbox;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
sandbox.document.dispatchEvent({ type: "wm:refresh-panels" });

setTimeout(() => {
  const out = ajaxCalls.map((c) => ({
    url: c.url,
    sourceId: c.source && c.source.id,
    targetId: c.target && c.target.id,
    isBody: c.source === body,
    sameSourceAndTarget: c.source === c.target,
    swap: c.swap,
  }));
  console.log(JSON.stringify(out));
}, 10);
"""
    proc = subprocess.run(
        [node, "-e", script, str(js_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    calls = json.loads(proc.stdout.strip())
    assert len(calls) == 4
    expected_ids = ["session-header", "work-units-panel", "chat-log", "completion-report-body"]
    assert [c["sourceId"] for c in calls] == expected_ids
    assert [c["targetId"] for c in calls] == expected_ids
    assert all(not c["isBody"] for c in calls)
    assert all(c["sameSourceAndTarget"] for c in calls)
    assert all(c["swap"] == "outerHTML" for c in calls)


@pytest.mark.asyncio
async def test_work_units_partial_reflects_new_units_status_and_no_store(tmp_path: Path) -> None:
    from app.domain.models import Task, TaskStatus, WorkUnit

    container, _ = _make_web_container(tmp_path)
    app = create_app(container)
    await app.start()
    try:
        client = TestClient(app)
        task = Task(
            id="sess_wu_partial",
            title="Work units partial test",
            prompt="Run updates",
            status=TaskStatus.RUNNING,
            mode="auto",
        )
        await container.storage.upsert_task(task)
        hx = {"HX-Request": "true"}

        r0 = await client.get(f"/sessions/{task.id}?partial=work_units", headers=hx)
        assert r0.status == 200
        assert r0.headers.get_first(b"cache-control") == b"no-store"
        assert "No sub-tasks dispatched yet." in await r0.text()

        wu1 = WorkUnit(
            id="wu_part_1",
            task_id=task.id,
            title="docs: README.md",
            domain="docs",
            target="README.md",
            pipeline_template="standard_change",
            status="PENDING",
        )
        await container.storage.upsert_work_unit(wu1)
        r1 = await client.get(f"/sessions/{task.id}?partial=work_units", headers=hx)
        assert r1.status == 200
        assert r1.headers.get_first(b"cache-control") == b"no-store"
        html1 = await r1.text()
        assert "wu_part_1" in html1
        assert "pending" in html1

        wu1.status = "RUNNING"
        await container.storage.upsert_work_unit(wu1)
        r2 = await client.get(f"/sessions/{task.id}?partial=work_units", headers=hx)
        assert r2.status == 200
        assert "running" in await r2.text()

        wu1.status = "COMPLETED"
        await container.storage.upsert_work_unit(wu1)
        wu2 = WorkUnit(
            id="wu_part_2",
            task_id=task.id,
            title="packages: curl",
            domain="packages",
            target="curl",
            pipeline_template="standard_change",
            status="ESCALATED",
        )
        await container.storage.upsert_work_unit(wu2)
        r3 = await client.get(f"/sessions/{task.id}?partial=work_units", headers=hx)
        assert r3.status == 200
        assert r3.headers.get_first(b"cache-control") == b"no-store"
        html3 = await r3.text()
        assert "wu_part_1" in html3
        assert "completed" in html3
        assert "wu_part_2" in html3
        assert "escalated" in html3
        assert '<span id="wu-count" class="wm-count" hx-swap-oob="true">2</span>' in html3
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_dispatch_collector_emits_work_unit_dispatched_event(tmp_path: Path) -> None:
    from app.domain.models import Task, TaskStatus, WorkUnit

    container, _ = _make_web_container(tmp_path)
    await container.storage.initialize()
    task = Task(
        id="sess_dispatch_evt",
        title="Dispatch event test",
        prompt="Update docs",
        status=TaskStatus.RUNNING,
        mode="auto",
    )
    await container.storage.upsert_task(task)

    queued: list[WorkUnit] = []
    emitted: list[tuple[str, dict[str, Any]]] = []
    on_dispatch = container.session_runner._make_dispatch_collector(
        task,
        queued,
        event_callback=lambda et, payload: emitted.append((et, payload)),
    )

    msg = await on_dispatch(domain="docs", target="README.md", prompt="Update README")
    assert "Dispatched" in msg
    assert len(queued) == 1
    wu = queued[0]

    assert len(emitted) == 1
    ev_type, ev_payload = emitted[0]
    assert ev_type == "WORK_UNIT_DISPATCHED"
    assert ev_payload["work_unit_id"] == wu.id
    assert ev_payload["domain"] == "docs"
    assert ev_payload["target"] == "README.md"
    assert ev_payload["status"] == "PENDING"

    stored_events = await container.storage.list_events(task.id)
    dispatched_events = [e for e in stored_events if e.event_type == "WORK_UNIT_DISPATCHED"]
    assert len(dispatched_events) == 1
    assert dispatched_events[0].metadata["work_unit_id"] == wu.id


@pytest.mark.asyncio
async def test_web_answer_interaction_approve_revise_and_combined_choice(tmp_path: Path) -> None:
    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        headers = await _get_csrf_headers(client)

        recorded: list[list[str]] = []

        async def _fake_answer(_self: Any, task_id: str, answers: list[str]) -> Any:
            recorded.append(answers)
            t = await container.storage.get_task(task_id)
            assert t is not None
            return t

        from unittest.mock import patch

        t = await container.scheduler.create_and_enqueue_session(
            "Answer test", domain="docs", mode="plan", use_worktree=False
        )

        with patch.object(type(container.scheduler), "answer_interaction", _fake_answer):
            # 1. action=approve
            r_app = await client.post(
                f"/api/sessions/{t.id}/answer",
                content=JSONContent({"action": "approve", "approve_choice": "Approve plan and start implementation"}),
                headers=headers,
            )
            assert r_app.status == 200
            assert recorded[-1] == ["Approve plan and start implementation"]

            # 2. action=revise with empty answer -> 400
            r_empty = await client.post(
                f"/api/sessions/{t.id}/answer",
                content=JSONContent({"action": "revise", "answer": "   "}),
                headers=headers,
            )
            assert r_empty.status == 400

            # 3. action=revise with feedback
            r_rev = await client.post(
                f"/api/sessions/{t.id}/answer",
                content=JSONContent({"action": "revise", "answer": "Split into two WorkUnits"}),
                headers=headers,
            )
            assert r_rev.status == 200
            assert recorded[-1] == ["Revise plan: Split into two WorkUnits"]

            # 4. generic choice + answer combined
            r_combo = await client.post(
                f"/api/sessions/{t.id}/answer",
                content=JSONContent({"choice": "README.md", "answer": "also update changelog"}),
                headers=headers,
            )
            assert r_combo.status == 200
            assert recorded[-1] == ["README.md: also update changelog"]
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_session_pr_pending_merged_ui_and_delete_guard(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, patch

    from app.adapters.inbound.web.routes_sessions import _extract_task_prs
    from app.domain.models import SessionPullRequest, Task, TaskStatus

    container, _ = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        headers = await _get_csrf_headers(client)

        # Fallback pr_url dict normalizes state/checks_status
        fallback_task = Task(
            id="session_pr_fallback",
            title="Fallback PR",
            prompt="check",
            completion_report={"pr_url": "https://github.com/freeside-os/wintermute/pull/999"},
        )
        extracted = _extract_task_prs(fallback_task)
        assert len(extracted) == 1
        assert extracted[0]["state"] == "open"
        assert extracted[0]["checks_status"] == "unknown"

        t = Task(
            id="session_pr_guard",
            title="PR UI & delete guard",
            prompt="update repos",
            status=TaskStatus.COMPLETED,
            mode="multi",
        )
        await container.storage.upsert_task(t)
        open_pr = await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr-web-open",
                task_id=t.id,
                repo="packages",
                owner="freeside-os",
                gh_repo="packages",
                number=101,
                url="https://github.com/freeside-os/packages/pull/101",
                title="packages: pending fix",
                state="open",
                branch="packages/fix",
                base="main",
                head_sha="sha-101",
            )
        )
        await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr-web-merged",
                task_id=t.id,
                repo="docs",
                owner="freeside-os",
                gh_repo="docs",
                number=102,
                url="https://github.com/freeside-os/docs/pull/102",
                title="docs: merged update",
                state="merged",
                branch="docs/update",
                base="main",
                head_sha="sha-102",
            )
        )

        # 1. API exposes open/merged/closed PR counts
        detail_json = await (await client.get(f"/api/sessions/{t.id}")).json()
        assert detail_json["session"]["open_pr_count"] == 1
        assert detail_json["session"]["merged_pr_count"] == 1
        assert detail_json["session"]["closed_pr_count"] == 0

        # 2. List & detail HTML show pending vs merged badges and disabled delete controls
        list_html = await (await client.get("/sessions")).text()
        assert "wm-pr-trigger wm-tone-warn" in list_html
        assert "1 pending" in list_html
        assert "1 merged" in list_html
        assert '<span class="wm-pr-state-pill wm-tone-warn">pending</span>' in list_html
        assert '<span class="wm-pr-state-pill wm-tone-ok">merged</span>' in list_html
        assert 'title="Close or merge all open PRs before deleting this session"' in list_html

        detail_html = await (await client.get(f"/sessions/{t.id}")).text()
        assert "wm-pr-header-btn wm-tone-warn" in detail_html
        assert "1 pending" in detail_html
        assert "1 merged" in detail_html
        assert '<span class="wm-pr-state-pill wm-tone-warn">pending</span>' in detail_html
        assert '<span class="wm-pr-state-pill wm-tone-ok">merged</span>' in detail_html
        assert 'disabled aria-disabled="true"' in detail_html
        assert 'title="Close or merge all open PRs before deleting this session"' in detail_html
        assert 'commandfor="delete-session-dialog"' not in detail_html.split('id="session-header"')[1].split("</header>")[0]

        # 3. DELETE blocked with 409 for JSON and HTMX without cancelling running session
        mock_cancel = AsyncMock()
        fake_status = {
            "running_task_ids": [t.id],
            "queued_task_ids": [],
            "max_concurrent": 2,
        }
        with (
            patch.object(type(container.scheduler), "get_status", return_value=fake_status),
            patch.object(type(container.scheduler), "cancel_session", mock_cancel),
        ):
            del_json_r = await client.delete(f"/api/sessions/{t.id}", headers=headers)
            assert del_json_r.status == 409
            del_json_body = await del_json_r.json()
            assert "packages#101" in del_json_body["error"]
            assert mock_cancel.await_count == 0

            del_htmx_r = await client.delete(
                f"/api/sessions/{t.id}",
                headers={**headers, "HX-Request": "true"},
            )
            assert del_htmx_r.status == 409
            del_htmx_body = await del_htmx_r.json()
            assert "packages#101" in del_htmx_body["error"]
            assert mock_cancel.await_count == 0

        assert (await client.get(f"/api/sessions/{t.id}")).status == 200

        # 4. Once merged, UI updates to ok/merged, delete is enabled, and DELETE succeeds
        await container.storage.update_session_pull_request_state(open_pr.id, state="merged")

        list_merged_html = await (await client.get("/sessions")).text()
        assert "wm-pr-trigger wm-tone-ok" in list_merged_html
        assert "2 merged" in list_merged_html
        assert "Close or merge all open PRs before deleting this session" not in list_merged_html

        detail_merged_html = await (await client.get(f"/sessions/{t.id}")).text()
        assert "wm-pr-header-btn wm-tone-ok" in detail_merged_html
        assert "2 merged" in detail_merged_html
        assert 'commandfor="delete-session-dialog"' in detail_merged_html
        assert "Close or merge all open PRs before deleting this session" not in detail_merged_html

        del_ok_r = await client.delete(f"/api/sessions/{t.id}", headers=headers)
        assert del_ok_r.status == 200
        assert (await client.get(f"/api/sessions/{t.id}")).status == 404
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_cancelled_session_with_open_pr_can_be_deleted_and_keeps_remote_branch(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock, patch

    from app.domain.models import SessionPullRequest, Task, TaskStatus

    container, _state = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        headers = await _get_csrf_headers(client)

        t = Task(
            id="session_cancelled_open_pr",
            title="Cancelled session with pending PR",
            prompt="Add pkg",
            status=TaskStatus.CANCELLED,
            mode="multi",
            domain="packages",
            worktree_path=str(tmp_path / "wt_cancelled"),
            branch_name="wintermute/session_cancelled_open_pr",
        )
        await container.storage.upsert_task(t)
        await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr_cancelled_open",
                task_id=t.id,
                repo="packages",
                owner="freeside-os",
                gh_repo="packages",
                number=202,
                url="https://github.com/freeside-os/packages/pull/202",
                title="packages: pending PR",
                state="open",
                branch="wintermute/session_cancelled_open_pr",
                base="main",
                head_sha="sha-202",
            )
        )

        # 1. List and detail pages show pending PR badge AND enabled delete buttons
        list_html = await (await client.get("/sessions")).text()
        assert "1 pending" in list_html
        assert "Close or merge all open PRs before deleting this session" not in list_html

        detail_html = await (await client.get(f"/sessions/{t.id}")).text()
        assert "1 pending" in detail_html
        assert 'commandfor="delete-session-dialog"' in detail_html
        assert "Close or merge all open PRs before deleting this session" not in detail_html

        # 2. DELETE succeeds and calls cleanup_worktree(delete_remote_branch=False)
        mock_cleanup = AsyncMock()
        with patch.object(container.worktree_manager, "cleanup_worktree", mock_cleanup):
            del_r = await client.delete(f"/api/sessions/{t.id}", headers=headers)
            assert del_r.status == 200

        mock_cleanup.assert_awaited_once_with(t.id, delete_remote_branch=False)
        assert (await client.get(f"/api/sessions/{t.id}")).status == 404
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_plan_review_routes_and_context(tmp_path: Path) -> None:
    from app.adapters.inbound.web.routes_sessions import _load_session_detail_context
    from app.domain.models import Task, TaskMessage, TaskStatus

    _init_git_repo(tmp_path / "docs", "README.md", "# Docs\n")
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    orch_calls = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal orch_calls
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        if role == AgentRole.ORCHESTRATOR:
            orch_calls += 1
            if orch_calls == 1:
                return StageTurnResult(
                    response_text="## Plan v1\n1. Inspect docs",
                    usage=usage,
                )
            if orch_calls == 2:
                return StageTurnResult(
                    response_text="## Plan v2\n1. Inspect docs\n2. Add examples",
                    usage=usage,
                )
            for tool in ctx["tools"]:
                if getattr(tool, "__name__", "") == "dispatch_work_unit":
                    msg = await tool(
                        domain="docs",
                        pipeline_template="standard_change",
                        prompt="Execute Plan v2",
                    )
                    return StageTurnResult(response_text=f"Dispatched: {msg}", usage=usage)
        if role in {AgentRole.JUNIOR_CODER, AgentRole.SENIOR_CODER, AgentRole.DOC_WRITER}:
            target_md = Path(ctx["worktree_path"]) / "docs" / "README.md"
            target_md.parent.mkdir(parents=True, exist_ok=True)
            target_md.write_text("# Docs Updated\n", encoding="utf-8")
            return StageTurnResult(response_text="Updated README.", usage=usage, files_modified=True)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        return StageTurnResult(response_text="Done", usage=usage, files_modified=False)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=_fake_dump,
    )
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf_hdr = await _get_csrf_headers(client)

        # 1. Context & API flags with persisted plan_markdown + subsequent Q&A assistant reply
        qa_task = Task(
            id="session_plan_ctx_1",
            title="Plan context session",
            prompt="Add examples",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="multi",
            plan_mode=True,
            plan_markdown="## Active Plan\n1. Step One\n2. Step Two",
            plan_approved=False,
            pending_question="Review the proposed plan above.",
        )
        await container.storage.upsert_task(qa_task)
        await container.storage.append_task_message(
            TaskMessage(
                id="msg_qa_reply",
                task_id=qa_task.id,
                sender="assistant",
                content="Q&A chat reply that must not overwrite the active plan.",
            )
        )

        ctx = await _load_session_detail_context(container, qa_task.id)
        assert ctx["plan_markdown"] == "## Active Plan\n1. Step One\n2. Step Two"
        assert ctx["is_plan_review"] is True
        assert ctx["is_change_review"] is False
        assert ctx["awaiting_change_approval"] is False
        assert ctx["completion_report"]["summary"] == "## Active Plan\n1. Step One\n2. Step Two"

        api_qa = await (await client.get(f"/api/sessions/{qa_task.id}")).json()
        assert api_qa["session"]["plan_markdown"] == "## Active Plan\n1. Step One\n2. Step Two"
        assert api_qa["session"]["plan_approved"] is False
        assert api_qa["plan_markdown"] == "## Active Plan\n1. Step One\n2. Step Two"
        assert api_qa["is_plan_review"] is True
        assert api_qa["is_change_review"] is False
        assert api_qa["awaiting_change_approval"] is False

        # 2. READY_FOR_REVIEW context flags
        change_task = Task(
            id="session_change_review_1",
            title="Change review session",
            prompt="Review changes",
            status=TaskStatus.READY_FOR_REVIEW,
            mode="multi",
            plan_mode=True,
            plan_markdown="## Active Plan\n1. Done",
            plan_approved=True,
        )
        await container.storage.upsert_task(change_task)
        api_change = await (await client.get(f"/api/sessions/{change_task.id}")).json()
        assert api_change["is_plan_review"] is False
        assert api_change["is_change_review"] is True
        assert api_change["awaiting_change_approval"] is True

        # 3. End-to-end plan lifecycle via /plan/request-changes and /plan/approve
        create_r = await client.post(
            "/api/sessions",
            content=JSONContent(
                {
                    "prompt": "Update docs with examples",
                    "domain": "docs",
                    "mode": "multi",
                    "plan_mode": True,
                    "use_worktree": False,
                }
            ),
            headers=csrf_hdr,
        )
        assert create_r.status == 201
        task_id = (await create_r.json())["session"]["id"]

        for _ in range(100):
            r = await (await client.get(f"/api/sessions/{task_id}")).json()
            if r["session"]["status"] == "WAITING_FOR_INPUT":
                break
            await asyncio.sleep(0.02)
        assert r["session"]["status"] == "WAITING_FOR_INPUT"
        assert r["plan_markdown"] == "## Plan v1\n1. Inspect docs"
        assert r["session"]["plan_approved"] is False
        assert r["is_plan_review"] is True

        # Empty feedback -> 400
        bad_req = await client.post(
            f"/api/sessions/{task_id}/plan/request-changes",
            content=JSONContent({"feedback": "   "}),
            headers=csrf_hdr,
        )
        assert bad_req.status == 400

        # Valid request-changes -> revises plan and keeps plan_approved=False
        rev_req = await client.post(
            f"/api/sessions/{task_id}/plan/request-changes",
            content=JSONContent({"feedback": "Please add examples"}),
            headers=csrf_hdr,
        )
        assert rev_req.status == 200
        rev_body = await rev_req.json()
        assert rev_body["answered"] is True
        assert rev_body["session"]["plan_approved"] is False

        for _ in range(100):
            r2 = await (await client.get(f"/api/sessions/{task_id}")).json()
            if r2["session"]["status"] == "WAITING_FOR_INPUT" and orch_calls >= 2:
                break
            await asyncio.sleep(0.02)
        assert r2["session"]["status"] == "WAITING_FOR_INPUT"
        assert r2["plan_markdown"] == "## Plan v2\n1. Inspect docs\n2. Add examples"
        assert r2["session"]["plan_approved"] is False

        # Approve plan -> sets plan_approved=True and runs WorkUnit to completion
        app_req = await client.post(
            f"/api/sessions/{task_id}/plan/approve",
            content=JSONContent({}),
            headers=csrf_hdr,
        )
        assert app_req.status == 200
        app_body = await app_req.json()
        assert app_body["answered"] is True
        assert app_body["session"]["plan_approved"] is True

        for _ in range(100):
            r3 = await (await client.get(f"/api/sessions/{task_id}")).json()
            if r3["session"]["status"] == "COMPLETED":
                break
            await asyncio.sleep(0.02)
        assert r3["session"]["status"] == "COMPLETED"
        assert r3["session"]["plan_approved"] is True
        assert len(r3["work_units"]) == 1
        assert r3["work_units"][0]["status"] == "COMPLETED"
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_approve_session_and_diff_panel_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task, TaskStatus

    container, _state = _make_web_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf_hdr = await _get_csrf_headers(client)
        hx_headers = {**csrf_hdr, "HX-Request": "true"}

        # 1. Plan review mode on GET /diff (HTMX)
        plan_task = Task(
            id="session_diff_plan",
            title="Plan diff mode",
            prompt="Plan feature",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="multi",
            plan_mode=True,
            plan_markdown="## Proposed Plan\n1. Step A",
            plan_approved=False,
            pending_question="Review the proposed plan above.",
        )
        await container.storage.upsert_task(plan_task)
        r_plan_diff = await client.get(
            f"/api/sessions/{plan_task.id}/diff", headers={"HX-Request": "true"}
        )
        assert r_plan_diff.status == 200
        plan_diff_html = await r_plan_diff.text()
        assert 'data-plan-review="1"' in plan_diff_html
        assert "Proposed Plan" in plan_diff_html
        assert f'/api/sessions/{plan_task.id}/plan/approve' in plan_diff_html

        # 2. Wrong status for POST /approve -> 409
        r_409 = await client.post(
            f"/api/sessions/{plan_task.id}/approve",
            content=JSONContent({}),
            headers=csrf_hdr,
        )
        assert r_409.status == 409

        # 3. READY_FOR_REVIEW session: GET /diff (HTMX) + ApprovalError -> 502 JSON / HTMX banner
        rev_task = Task(
            id="session_approve_flow",
            title="Approve flow session",
            prompt="Implement feature",
            status=TaskStatus.READY_FOR_REVIEW,
            mode="multi",
            branch_name="wintermute/session_approve_flow",
            worktree_path=str(tmp_path / "wt_app"),
            completion_report={"summary": "Implemented feature", "awaiting_change_approval": True},
        )
        await container.storage.upsert_task(rev_task)

        r_rev_diff = await client.get(
            f"/api/sessions/{rev_task.id}/diff", headers={"HX-Request": "true"}
        )
        assert r_rev_diff.status == 200
        rev_diff_html = await r_rev_diff.text()
        assert 'data-task-status="READY_FOR_REVIEW"' in rev_diff_html
        assert "Approve, Push &amp; Create PR" in rev_diff_html

        async def _verify_ok(_task_id: str, *, auto_push: bool = True):
            return (
                {
                    "ok": True,
                    "has_changes": True,
                    "dirty_repos": [],
                    "unpushed_repos": [] if auto_push else ["docs"],
                    "repos": [
                        {
                            "repo": "docs",
                            "branch": "wintermute/session_approve_flow",
                            "commits": [{"sha": "abc1234", "subject": "docs: update"}],
                        }
                    ],
                    "blockers": [],
                },
                [{"repo": "docs", "ok": True}] if auto_push else [],
            )

        monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_ok)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_PAT", raising=False)

        # Missing token -> ApprovalError (502 JSON)
        r_err_json = await client.post(
            f"/api/sessions/{rev_task.id}/approve",
            content=JSONContent({}),
            headers=csrf_hdr,
        )
        assert r_err_json.status == 502
        assert "GITHUB_TOKEN" in (await r_err_json.json())["error"]

        # HTMX failure returns session_header with failure notice while keeping READY_FOR_REVIEW
        r_err_hx = await client.post(
            f"/api/sessions/{rev_task.id}/approve",
            content=JSONContent({}),
            headers=hx_headers,
        )
        assert r_err_hx.status == 200
        err_hx_html = await r_err_hx.text()
        assert 'data-task-status="READY_FOR_REVIEW"' in err_hx_html
        assert "Approval failed" in err_hx_html

        # 4. Successful approval with mocked token & PR creation -> COMPLETED
        async def _fake_create_pr(**kwargs: Any) -> dict[str, Any]:
            return {
                "url": "https://github.com/freeside-os/docs/pull/777",
                "number": 777,
                "title": kwargs["title"],
                "existing": False,
            }

        async def _fake_remote(*_args: Any, **_kwargs: Any) -> Any:
            class _Proc:
                returncode = 0

                async def communicate(self) -> tuple[bytes, bytes]:
                    return b"https://github.com/freeside-os/docs.git\n", b""

            return _Proc()

        monkeypatch.setenv("GITHUB_TOKEN", "ghp-test-token")
        monkeypatch.setattr("app.adapters.outbound.github_pr.create_github_pull_request", _fake_create_pr)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_remote)

        r_ok_hx = await client.post(
            f"/api/sessions/{rev_task.id}/approve",
            content=JSONContent({}),
            headers=hx_headers,
        )
        assert r_ok_hx.status == 200
        ok_hx_html = await r_ok_hx.text()
        assert 'data-task-status="COMPLETED"' in ok_hx_html

        # COMPLETED session GET /diff (HTMX) renders read-only diff panel
        r_done_diff = await client.get(
            f"/api/sessions/{rev_task.id}/diff", headers={"HX-Request": "true"}
        )
        assert r_done_diff.status == 200
        done_diff_html = await r_done_diff.text()
        assert 'data-task-status="COMPLETED"' in done_diff_html
        assert "Approve, Push &amp; Create PR" not in done_diff_html
        assert "https://github.com/freeside-os/docs/pull/777" in done_diff_html
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_approve_json_and_plan_review_htmx_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task, TaskStatus
    from tests.helpers import DEFAULT_TOML_PATH, fake_just_dump

    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(
        config=cfg,
        dump_provider=fake_just_dump,
    )
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=True,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf = await _get_csrf_headers(client)
        hx = {**csrf, "HX-Request": "true"}

        # Approve 400/404
        assert (await client.post("/api/sessions/..%2Fbad/approve", headers=csrf)).status == 400
        assert (await client.post("/api/sessions/session_missing/approve", headers=csrf)).status == 404

        # Approve JSON 200
        ready = Task(
            id="session_json_approve",
            title="JSON approve",
            prompt="edit",
            status=TaskStatus.READY_FOR_REVIEW,
            branch_name="wintermute/session_json_approve",
        )
        await container.storage.upsert_task(ready)

        async def _fake_approve(tid: str) -> Task:
            t = await container.storage.get_task(tid)
            assert t is not None
            t.status = TaskStatus.COMPLETED
            await container.storage.upsert_task(t)
            return t

        monkeypatch.setattr(container.session_runner, "approve_session", _fake_approve)
        r_ok = await client.post(
            f"/api/sessions/{ready.id}/approve",
            content=JSONContent({}),
            headers=csrf,
        )
        assert r_ok.status == 200
        assert (await r_ok.json())["session"]["status"] == "COMPLETED"

        # Plan review HTMX + 404/409
        assert (await client.post("/api/sessions/session_missing/plan/approve", headers=hx)).status == 404
        assert (
            await client.post(
                f"/api/sessions/{ready.id}/plan/request-changes",
                content=JSONContent({"feedback": "fix"}),
                headers=hx,
            )
        ).status == 409

        plan_task = Task(
            id="session_plan_hx",
            title="Plan HX",
            prompt="plan",
            status=TaskStatus.WAITING_FOR_INPUT,
            plan_mode=True,
            plan_markdown="## Plan\n- step 1",
        )
        await container.storage.upsert_task(plan_task)
        r_plan_ok = await client.post(
            f"/api/sessions/{plan_task.id}/plan/approve",
            content=JSONContent({"approve_choice": "Approve plan", "comments": "go"}),
            headers=hx,
        )
        assert r_plan_ok.status == 200
        assert 'id="session-chat"' in await r_plan_ok.text()
    finally:
        await app.stop()
