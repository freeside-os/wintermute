"""Unit tests for conversation UI live refresh, answer_interaction race fixes, and busy message queuing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from blacksheep.contents import JSONContent
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.application.ports import StageTurnResult
from app.bootstrap.config import WintermuteConfig, load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import Task, TaskStatus


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {
        "recipes": {},
        "modules": {
            "docs": {"recipes": {}},
            "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
        },
    }


def _make_cfg(tmp_path: Path, *, max_concurrent_tasks: int = 2) -> WintermuteConfig:
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".wintermute" / "config.toml").write_text(
        f"[concurrency]\nmax_concurrent_tasks = {max_concurrent_tasks}\n",
        encoding="utf-8",
    )
    return load_config(workspace_root=tmp_path, default_toml_path=default_toml)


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
async def test_answer_interaction_live_and_plan_approval_persist_without_duplicates(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    hitl_entered = asyncio.Event()
    resume_gate = asyncio.Event()

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        icb = ctx.get("interaction_callback")
        if icb is not None and not hitl_entered.is_set():
            hitl_entered.set()
            answers = await icb(
                [
                    {
                        "question": "Approve this plan?",
                        "options": [{"id": "approve", "text": "Approve"}],
                        "is_multi_select": False,
                    }
                ]
            )
            await resume_gate.wait()
            return StageTurnResult(
                response_text=f"Proceeded with: {answers[0]}",
                usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
            )
        return StageTurnResult(
            response_text="Continuation complete.",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    container = build_container(config=cfg, turn_runner=turn_runner, dump_provider=_fake_dump)
    await container.initialize(sync_pricing=False)
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        # 1. Live pending interaction path: status immediately flips to RUNNING & message persisted once
        t = await container.scheduler.create_and_enqueue_session(
            "Plan a change", domain="docs", mode="multi", plan_mode=True, use_worktree=False
        )
        await asyncio.wait_for(hitl_entered.wait(), timeout=2.0)
        for _ in range(50):
            if container.scheduler.get_pending_interaction(t.id) is not None:
                break
            await asyncio.sleep(0.01)
        assert container.scheduler.get_pending_interaction(t.id) is not None

        answered = await container.scheduler.answer_interaction(t.id, ["Approve"])
        # Immediately after answer_interaction returns (before awaiting runner resumption):
        assert answered.status == TaskStatus.RUNNING
        assert answered.pending_question is None
        assert container.scheduler.get_pending_interaction(t.id) is None
        persisted_task = await container.storage.get_task(t.id)
        assert persisted_task is not None and persisted_task.status == TaskStatus.RUNNING

        resume_gate.set()
        for _ in range(50):
            s = container.scheduler.get_status()
            if t.id not in s["running_task_ids"] and t.id not in s["queued_task_ids"]:
                break
            await asyncio.sleep(0.01)

        msgs = await container.storage.list_task_messages(t.id)
        answer_msgs = [m for m in msgs if m.sender == "user" and "Approve" in m.content]
        assert len(answer_msgs) == 1

        # 2. Plan-approval / post-restart path (no _pending_interactions entry):
        #    persists user approval message immediately and does not duplicate when turn runs.
        plan_task = Task(
            id="session_plan_restart",
            title="Plan restart test",
            prompt="Initial plan prompt",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="multi",
            plan_mode=True,
            pending_question="Review the proposed plan above.",
        )
        await container.storage.upsert_task(plan_task)

        ans2 = await container.scheduler.answer_interaction(plan_task.id, ["Approve and execute"])
        assert ans2.status == TaskStatus.QUEUED
        assert ans2.pending_question is None

        # User approval message is immediately persisted before turn executes
        msgs_before = await container.storage.list_task_messages(plan_task.id)
        assert any(m.sender == "user" and "Approve and execute" in m.content for m in msgs_before)

        for _ in range(50):
            s = container.scheduler.get_status()
            row = await container.storage.get_task(plan_task.id)
            if (
                plan_task.id not in s["running_task_ids"]
                and plan_task.id not in s["queued_task_ids"]
                and row
                and row.status != TaskStatus.QUEUED
            ):
                break
            await asyncio.sleep(0.01)

        msgs_after = await container.storage.list_task_messages(plan_task.id)
        user_msgs = [m for m in msgs_after if m.sender == "user"]
        assert len(user_msgs) == 1
        assert "Approve and execute" in user_msgs[0].content
    finally:
        await container.scheduler.shutdown()


@pytest.mark.asyncio
async def test_send_message_queues_while_busy_drains_fifo_without_duplicates(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, max_concurrent_tasks=1)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    seen_prompts: list[str] = []

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        prompt = str(ctx.get("prompt") or "")
        seen_prompts.append(prompt)
        if not first_started.is_set():
            first_started.set()
            await release_first.wait()
        return StageTurnResult(
            response_text=f"Ack: {len(seen_prompts)}",
            usage=TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30),
        )

    container = build_container(config=cfg, turn_runner=turn_runner, dump_provider=_fake_dump)
    await container.initialize(sync_pricing=False)
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        t = await container.scheduler.create_and_enqueue_session(
            "Initial turn", domain="docs", mode="ask", use_worktree=False
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # Send two follow-up messages while the first turn is running
        r1 = await container.scheduler.send_message(t.id, "Follow-up one")
        r2 = await container.scheduler.send_message(t.id, "Follow-up two")
        assert r1.id == t.id and r2.id == t.id
        assert container.scheduler.queued_followups_count(t.id) == 2

        # Messages are persisted immediately
        msgs_mid = await container.storage.list_task_messages(t.id)
        user_mid = [m.content for m in msgs_mid if m.sender == "user"]
        assert "Follow-up one" in user_mid
        assert "Follow-up two" in user_mid

        # Release the first turn -> both queued follow-ups drain in FIFO order
        release_first.set()
        for _ in range(100):
            s = container.scheduler.get_status()
            if (
                t.id not in s["running_task_ids"]
                and t.id not in s["queued_task_ids"]
                and container.scheduler.queued_followups_count(t.id) == 0
                and len(seen_prompts) >= 3
            ):
                break
            await asyncio.sleep(0.01)

        assert container.scheduler.queued_followups_count(t.id) == 0
        assert len(seen_prompts) == 3
        assert "Follow-up one" in seen_prompts[1]
        assert "Follow-up two" in seen_prompts[2]

        # No duplicate user TaskMessages persisted
        msgs_final = await container.storage.list_task_messages(t.id)
        user_final = [m.content for m in msgs_final if m.sender == "user"]
        assert user_final.count("Follow-up one") == 1
        assert user_final.count("Follow-up two") == 1

        # Events include TASK_MESSAGE_QUEUED
        events = await container.storage.list_events_since(t.id, after_seq=0, limit=100)
        assert any(ev.event_type == "TASK_MESSAGE_QUEUED" for _, ev in events)
    finally:
        await container.scheduler.shutdown()


@pytest.mark.asyncio
async def test_pending_followups_guardrails_on_cancel_pause_and_waiting_for_input(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, max_concurrent_tasks=2)
    started = asyncio.Event()
    hold = asyncio.Event()
    turns_run = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal turns_run
        turns_run += 1
        started.set()
        await hold.wait()
        return StageTurnResult(
            response_text="Done",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    container = build_container(config=cfg, turn_runner=turn_runner, dump_provider=_fake_dump)
    await container.initialize(sync_pricing=False)
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        # 1. Cancel clears pending followups and does not drain them
        t_cancel = await container.scheduler.create_and_enqueue_session(
            "Will cancel", domain="docs", mode="ask", use_worktree=False
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await container.scheduler.send_message(t_cancel.id, "Should be dropped on cancel")
        assert container.scheduler.queued_followups_count(t_cancel.id) == 1

        await container.scheduler.cancel_session(t_cancel.id)
        assert container.scheduler.queued_followups_count(t_cancel.id) == 0
        await asyncio.sleep(0.05)
        assert turns_run == 1

        # 2. Pause does not drain pending followups
        started.clear()
        t_pause = await container.scheduler.create_and_enqueue_session(
            "Will pause", domain="docs", mode="ask", use_worktree=False
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await container.scheduler.send_message(t_pause.id, "Held while paused")
        assert container.scheduler.queued_followups_count(t_pause.id) == 1

        paused = await container.scheduler.pause_session(t_pause.id)
        assert paused.status == TaskStatus.PAUSED
        await asyncio.sleep(0.05)
        # Follow-up stays queued and was not drained into a new turn
        assert container.scheduler.queued_followups_count(t_pause.id) == 1
        assert turns_run == 2

        # 3. WAITING_FOR_INPUT routes send_message to answer_interaction (does not queue as busy followup)
        waiting = Task(
            id="session_waiting_route",
            title="Waiting",
            prompt="Ask me",
            status=TaskStatus.WAITING_FOR_INPUT,
            mode="ask",
            pending_question="Which option?",
        )
        await container.storage.upsert_task(waiting)
        res_wait = await container.scheduler.send_message(waiting.id, "Option A")
        assert res_wait.status == TaskStatus.QUEUED
        assert container.scheduler.queued_followups_count(waiting.id) == 0
    finally:
        hold.set()
        await container.scheduler.shutdown()


@pytest.mark.asyncio
async def test_web_routes_busy_message_queue_hitl_answer_and_chat_fingerprint(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, max_concurrent_tasks=2)
    started = asyncio.Event()
    release = asyncio.Event()
    hitl_entered = asyncio.Event()
    hitl_release = asyncio.Event()

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        prompt = str(ctx.get("prompt") or "")
        if "ASK_HITL" in prompt and not hitl_entered.is_set():
            icb = ctx.get("interaction_callback")
            assert icb is not None
            hitl_entered.set()
            ans = await icb([{"question": "Confirm plan?", "options": [{"id": "yes", "text": "Yes"}], "is_multi_select": False}])
            await hitl_release.wait()
            return StageTurnResult(response_text=f"Confirmed: {ans[0]}", usage=TokenUsage(total_tokens=10))
        if "HOLD_BUSY" in prompt and not started.is_set():
            started.set()
            await release.wait()
        return StageTurnResult(response_text="OK", usage=TokenUsage(total_tokens=10))

    container = build_container(config=cfg, turn_runner=turn_runner, dump_provider=_fake_dump)
    app = create_app(container=container, sync_pricing=False, enable_telemetry_middleware=False)
    await app.start()
    try:
        client = TestClient(app)
        csrf = await _get_csrf_headers(client)
        hx = {"HX-Request": "true"}
        hx_csrf = {**csrf, **hx}

        # 1. Busy session: detail page has data-session-id, resizer, enabled composer, and busy hint
        t_busy = await container.scheduler.create_and_enqueue_session(
            "HOLD_BUSY initial", domain="docs", mode="ask", use_worktree=False
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        detail_html = await (await client.get(f"/sessions/{t_busy.id}")).text()
        assert f'data-session-id="{t_busy.id}"' in detail_html
        assert "wm-pane-resizer" in detail_html
        assert "Agent busy — messages will be queued" in detail_html
        assert 'hx-disabled-elt="find button[type=\'submit\']"' in detail_html

        # Capture chat_fingerprint before queuing a follow-up
        fp_before_resp = await client.get(f"/sessions/{t_busy.id}?partial=chat_log", headers=hx)
        assert fp_before_resp.status == 200
        fp_before_html = await fp_before_resp.text()
        fp_marker = 'data-chat-fp="'
        fp_start = fp_before_html.index(fp_marker) + len(fp_marker)
        fp_before = fp_before_html[fp_start : fp_before_html.index('"', fp_start)]

        # Same fingerprint returns 204
        assert (
            await client.get(f"/sessions/{t_busy.id}?partial=chat_log&fp={fp_before}", headers=hx)
        ).status == 204

        # POST /api/sessions/{id}/messages while busy returns 200 (not 409) + HX-Trigger + Queued (1)
        msg_resp = await client.post(
            f"/api/sessions/{t_busy.id}/messages",
            content=JSONContent({"content": "Queued while busy"}),
            headers=hx_csrf,
        )
        assert msg_resp.status == 200
        assert msg_resp.headers.get_first(b"hx-trigger") == b"wm:refresh-panels"
        msg_html = await msg_resp.text()
        assert "Queued while busy" in msg_html
        assert "Queued (1)" in msg_html

        # chat_fingerprint invalidated by queued_followups_count change
        fp_after_resp = await client.get(
            f"/sessions/{t_busy.id}?partial=chat_log&fp={fp_before}", headers=hx
        )
        assert fp_after_resp.status == 200
        fp_after_html = await fp_after_resp.text()
        assert ":q1" in fp_after_html
        assert "Queued (1)" in fp_after_html

        release.set()

        # 2. Live HITL answer returns updated non-WAITING_FOR_INPUT HTML + HX-Trigger
        t_hitl = await container.scheduler.create_and_enqueue_session(
            "ASK_HITL plan", domain="docs", mode="multi", plan_mode=True, use_worktree=False
        )
        await asyncio.wait_for(hitl_entered.wait(), timeout=2.0)
        for _ in range(50):
            if container.scheduler.get_pending_interaction(t_hitl.id) is not None:
                break
            await asyncio.sleep(0.01)

        ans_resp = await client.post(
            f"/api/sessions/{t_hitl.id}/answer",
            content=JSONContent({"choice": "Yes"}),
            headers=hx_csrf,
        )
        assert ans_resp.status == 200
        assert ans_resp.headers.get_first(b"hx-trigger") == b"wm:refresh-panels"
        ans_html = await ans_resp.text()
        assert "wm-hitl-box" not in ans_html
        assert "[Answer] Yes" in ans_html

        hitl_release.set()
    finally:
        release.set()
        hitl_release.set()
        await app.stop()


@pytest.mark.asyncio
async def test_plan_review_ui_renders_dedicated_approve_and_revise_actions(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    container = build_container(config=cfg, dump_provider=_fake_dump)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        from app.adapters.inbound.web.rendering import build_jinja_env
        from app.adapters.inbound.web.routes_sessions import (
            _load_session_detail_context,
        )
        from app.domain.models import Task, TaskEvent

        t = Task(
            id="session_plan_ui_test",
            title="Plan UI",
            prompt="Plan UI",
            domain="docs",
            plan_mode=True,
            status=TaskStatus.WAITING_FOR_INPUT,
        )
        await container.storage.upsert_task(t)

        env = build_jinja_env()
        env.filters["ago"] = lambda v: "now"

        await container.storage.append_event(
            TaskEvent(
                id="evt_plan_q",
                task_id=t.id,
                source="test",
                event_type="TASK_WAITING_FOR_INPUT",
                content="Approve plan?",
                metadata={
                    "questions": [
                        {
                            "question": "## Proposed Plan\n1. Step A",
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
        ctx = await _load_session_detail_context(container, t.id)
        assert ctx["is_plan_approval_prompt"] is True
        html = env.get_template("partials/chat_log.html").render(
            **ctx, csrf_token="tok", chat_log_partial=True
        )
        assert "A plan is ready for your review" in html
        assert "Review plan" in html
        assert 'x-on:click="diffOpen = true"' in html
        assert "<textarea" not in html
        assert 'type="radio"' not in html

        drawer_html = env.get_template("partials/diff_panel.html").render(
            **ctx, csrf_token="tok"
        )
        assert 'id="wm-plan-review-content"' in drawer_html
        assert "Step A" in drawer_html
        assert f"/api/sessions/{t.id}/plan/approve" in drawer_html
        assert "Approve Plan &amp; Start Implementation" in drawer_html
        assert f"/api/sessions/{t.id}/plan/request-changes" in drawer_html
        assert "Request Plan Changes" in drawer_html
        assert "<textarea" in drawer_html

        # Non-approval clarification question in Plan Mode still renders radio buttons
        await container.storage.append_event(
            TaskEvent(
                id="evt_clarify_q",
                task_id=t.id,
                source="test",
                event_type="TASK_WAITING_FOR_INPUT",
                content="Which target?",
                metadata={
                    "questions": [
                        {
                            "question": "Which target should we update?",
                            "options": [
                                {"id": "a", "text": "README.md"},
                                {"id": "b", "text": "docs/index.md"},
                            ],
                            "is_multi_select": False,
                        }
                    ]
                },
            )
        )
        ctx2 = await _load_session_detail_context(container, t.id)
        assert ctx2["is_plan_approval_prompt"] is False
        html2 = env.get_template("partials/chat_log.html").render(
            **ctx2, csrf_token="tok", chat_log_partial=True
        )
        assert 'type="radio"' in html2
        assert "A plan is ready for your review" not in html2
    finally:
        await app.stop()

