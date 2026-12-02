"""Unit tests for Mission Control Jinja filters and shared UI macros."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.adapters.inbound.web.rendering import (
    _event_category,
    _fmt_ago,
    _fmt_tokens_short,
    _fmt_usd2,
    _pct,
    _short_path,
    _status_tone,
    build_jinja_env,
)

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(seconds=10), "just now"),
        (timedelta(minutes=4), "4m ago"),
        (timedelta(hours=3), "3h ago"),
        (timedelta(days=2), "2d ago"),
        (timedelta(days=90), "2026-08-30"),
        (timedelta(seconds=-30), "just now"),  # clock skew never goes negative
    ],
)
def test_fmt_ago(delta: timedelta, expected: str) -> None:
    assert _fmt_ago((NOW - delta).isoformat(), now=NOW) == expected


def test_fmt_ago_handles_naive_and_bad_input() -> None:
    assert _fmt_ago("2026-11-28T11:00:00", now=NOW) == "1h ago"
    assert _fmt_ago("", now=NOW) == "-"
    assert _fmt_ago("not-a-date", now=NOW) == "-"


@pytest.mark.parametrize(
    ("event_type", "category"),
    [
        ("NETWORK_EGRESS", "network"),
        ("NETWORK_EGRESS_BLOCKED", "error"),
        ("GATE_FAILED", "error"),
        ("WORK_UNIT_ESCALATED", "error"),
        ("STAGE_STOP_GATE_REJECTED", "error"),
        ("STAGE_STARTED", "flow"),
        ("TASK_WAITING_FOR_INPUT", "flow"),
        ("WORK_UNIT_COMMITTED", "flow"),
        ("TOOL_CALL_STARTED", "tool"),
        ("AGENT_INTENT", "tool"),
        ("COST_TICK", "noise"),
        ("LIVE_TEST_EVENT", "other"),
        (None, "other"),
    ],
)
def test_event_category(event_type: str | None, category: str) -> None:
    assert _event_category(event_type) == category


def test_short_path_and_numbers() -> None:
    assert _short_path("/tmp/wintermute-test/.wintermute/builds/task_1", keep=2) == "…/builds/task_1"
    assert _short_path("a/b") == "a/b"
    assert _short_path(None) == "-"
    assert _fmt_tokens_short(1_460_197) == "1.46M"
    assert _fmt_tokens_short(38_275) == "38k"
    assert _fmt_tokens_short(1_234) == "1.2k"
    assert _fmt_tokens_short("x") == "0"
    assert _fmt_usd2(1.0226) == "$1.02"
    assert _pct(5, 50) == 10.0
    assert _pct(80, 50) == 100.0
    assert _pct(1, 0) == 0.0
    assert _status_tone("ESCALATED") == "warn"
    assert _status_tone("RUNNING") == "run"


def test_ui_macros_render() -> None:
    env = build_jinja_env()
    tpl = env.from_string(
        '{% import "partials/_ui.html" as ui %}'
        '{{ ui.status("PAUSED_BUDGET") }}|{{ ui.meter(45, 50) }}|{{ ui.icon("lock") }}|{{ ui.id_chip("wu_1") }}'
    )
    out = tpl.render()
    status, meter, icon, chip = out.split("|")
    assert "wm-tone-warn" in status and "paused budget" in status
    assert "wm-tone-err" in meter and "90.0%" in meter
    assert icon.startswith("<svg") and "<rect" in icon
    assert 'data-copy="wu_1"' in chip


def _make_task(
    *,
    task_id: str = "sess_ui_1",
    status: str = "WAITING_FOR_INPUT",
    plan_mode: bool = False,
    plan_approved: bool = False,
    plan_markdown: str = "",
    review_summary: str = "",
    worktree_path: str = "/tmp/wt",
):
    from types import SimpleNamespace

    from app.domain.models import TaskStatus

    st = TaskStatus(status)
    return SimpleNamespace(
        id=task_id,
        title="UX Test Session",
        prompt="Improve the UI",
        status=st,
        plan_mode=plan_mode,
        plan_approved=plan_approved,
        plan_markdown=plan_markdown,
        review_summary=review_summary,
        worktree_path=worktree_path,
        domain="wintermute",
        pipeline_template="standard",
        mode="multi",
        branch_name=f"wintermute/{task_id}",
        error_message=None,
        created_at="2026-12-01T12:00:00+00:00",
        updated_at="2026-12-01T12:05:00+00:00",
        attachments=[],
    )


def _sample_diff() -> list[dict]:
    return [
        {
            "repo": "wintermute",
            "branch": "wintermute/sess_ui_1",
            "has_changes": True,
            "commits": ["abc1234567 Add review drawer UX"],
            "status_lines": ["M ui.py"],
            "working_diff": (
                "diff --git a/ui.py b/ui.py\n"
                "--- a/ui.py\n"
                "+++ b/ui.py\n"
                "@@ -1,2 +1,2 @@\n"
                "-old\n"
                "+new\n"
            ),
            "branch_diff": "",
        }
    ]


def test_chat_log_plan_review_and_ready_for_review_ctas() -> None:
    env = build_jinja_env()
    tpl = env.get_template("partials/chat_log.html")

    # 1. Plan review renders compact CTA instead of inline plan/forms
    plan_task = _make_task(
        status="WAITING_FOR_INPUT",
        plan_mode=True,
        plan_markdown="## Step 1\nDo detailed work.",
    )
    html_plan = tpl.render(
        task=plan_task,
        messages=[],
        questions=[{"question": "## Step 1\nDo detailed work.", "options": [], "is_multi_select": False}],
        is_plan_review=True,
        is_plan_approval_prompt=True,
        completion_report=None,
        chat_fingerprint="fp1",
        csrf_token="tok",
    )
    assert "A plan is ready for your review" in html_plan
    assert "ask follow-up questions here in chat without modifying the plan" in html_plan
    assert "Review plan" in html_plan
    assert 'x-on:click="diffOpen = true"' in html_plan
    assert "Do detailed work." not in html_plan
    assert "/answer" not in html_plan

    # 2. Non-approval clarification question in plan mode keeps inline radio form
    html_clarify = tpl.render(
        task=plan_task,
        messages=[],
        questions=[
            {
                "question": "Pick target?",
                "options": [{"id": "a", "text": "Option A"}],
                "is_multi_select": False,
            }
        ],
        is_plan_review=False,
        is_plan_approval_prompt=False,
        completion_report=None,
        chat_fingerprint="fp2",
        csrf_token="tok",
    )
    assert 'type="radio"' in html_clarify
    assert "/api/sessions/sess_ui_1/answer" in html_clarify
    assert "A plan is ready for your review" not in html_clarify

    # 3. READY_FOR_REVIEW renders summary + approval error + drawer CTA
    review_task = _make_task(status="READY_FOR_REVIEW")
    html_review = tpl.render(
        task=review_task,
        messages=[],
        questions=[],
        is_plan_review=False,
        is_plan_approval_prompt=False,
        completion_report={
            "summary": "Implemented the new review drawer.",
            "approval_error": "Remote push rejected (non-fast-forward)",
        },
        chat_fingerprint="fp3",
        csrf_token="tok",
    )
    assert "Changes ready for review" in html_review
    assert "Implemented the new review drawer." in html_review
    assert "Remote push rejected (non-fast-forward)" in html_review
    assert "Review changes &amp; approve" in html_review
    assert 'x-on:click="diffOpen = true"' in html_review


def test_diff_panel_plan_review_mode_shows_only_plan_and_plan_actions() -> None:
    env = build_jinja_env()
    tpl = env.get_template("partials/diff_panel.html")
    task = _make_task(
        status="WAITING_FOR_INPUT",
        plan_mode=True,
        plan_markdown="## Architecture\n\n1. Update templates\n2. Add JS helper",
    )
    report = {
        "generated_at": "2026-12-01T12:05:00+00:00",
        "status": "WAITING_FOR_INPUT",
        "plan_mode": True,
        "awaiting_plan_approval": True,
        "summary": "Plan summary",
        "highlights": ["Should be hidden in plan review"],
        "work_units": [
            {"domain": "wintermute", "target": "ui", "status": "PENDING", "stage": "plan", "usd_cost": 0.0}
        ],
        "total_usd": 0.12,
        "total_tokens": 1200,
        "blockers": ["Plan approval required"],
    }
    html = tpl.render(
        task=task,
        is_plan_review=True,
        plan_markdown=task.plan_markdown,
        diffs=_sample_diff(),
        completion_report=report,
        csrf_token="tok",
    )
    assert 'data-drawer-title="Plan review"' in html
    assert 'data-plan-review="1"' in html
    assert 'id="wm-plan-review-content"' in html
    assert "Update templates" in html
    assert "Add JS helper" in html
    assert 'id="wm-plan-review-bar"' in html
    assert 'id="wm-pr-count"' in html
    assert 'action="/api/sessions/sess_ui_1/plan/approve"' in html
    assert "Approve Plan &amp; Start Implementation" in html
    assert 'action="/api/sessions/sess_ui_1/plan/request-changes"' in html
    assert "Request Plan Changes" in html
    assert 'data-plan-request-changes-form="sess_ui_1"' in html

    # Diffs, refresh button, WorkUnits table, and diff review bar are hidden in plan review mode
    assert 'class="wm-repo"' not in html
    assert "wm-report-repo-card" not in html
    assert "wm-diff-table" not in html
    assert 'id="wm-diff-review-bar"' not in html
    assert "wm-report-table" not in html
    assert 'hx-get="/api/sessions/sess_ui_1/diff"' not in html
    assert "Iterate in worktree" not in html
    assert "Should be hidden in plan review" not in html


def test_diff_panel_ready_for_review_mode_renders_report_diffs_approve_and_error() -> None:
    env = build_jinja_env()
    tpl = env.get_template("partials/diff_panel.html")
    task = _make_task(status="READY_FOR_REVIEW", plan_mode=True, plan_approved=True)
    report = {
        "generated_at": "2026-12-01T12:05:00+00:00",
        "status": "READY_FOR_REVIEW",
        "plan_mode": True,
        "awaiting_plan_approval": False,
        "approval_error": "GitHub API returned 422",
        "summary": "All UI templates updated.",
        "highlights": ["Unified review drawer", "Inline plan comments"],
        "follow_ups": ["Run smoke test in browser"],
        "branch": "wintermute/sess_ui_1",
        "git": {
            "ok": True,
            "has_changes": True,
            "repos": [
                {
                    "repo": "wintermute",
                    "branch": "wintermute/sess_ui_1",
                    "clean": True,
                    "pushed": False,
                    "unpushed_count": 1,
                    "commits": [{"sha": "abc1234567890", "short_sha": "abc1234", "message": "Add UX"}],
                    "dirty_files": [],
                }
            ],
        },
        "work_units": [
            {
                "domain": "wintermute",
                "target": "review-drawer-ui",
                "status": "COMPLETED",
                "stage": "implement",
                "commit_sha": "abc1234567890",
                "short_sha": "abc1234",
                "usd_cost": 0.42,
                "summary": "Implemented drawer",
            }
        ],
        "total_usd": 0.42,
        "total_tokens": 4200,
        "blockers": [],
    }
    html = tpl.render(
        task=task,
        is_plan_review=False,
        diffs=_sample_diff(),
        completion_report=report,
        csrf_token="tok",
    )
    assert 'data-drawer-title="Review changes"' in html
    assert 'data-plan-review="0"' in html
    assert "Approval &amp; PR creation failed" in html
    assert "GitHub API returned 422" in html
    assert "All UI templates updated." in html
    assert "Unified review drawer" in html
    assert "Run smoke test in browser" in html
    assert "Repositories &amp; Commits" in html
    assert "Work Units (1)" in html
    assert 'action="/api/sessions/sess_ui_1/approve"' in html
    assert "Approve, Push &amp; Create PR" in html
    assert 'hx-disabled-elt="find button[type=\'submit\']"' in html
    assert "wm-btn-spinner" in html
    assert "Pushing &amp; creating PR" in html
    assert 'action="/api/sessions/sess_ui_1/request-changes"' in html
    assert 'id="wm-diff-review-bar"' in html
    assert "data-add-diff-comment" in html


def test_diff_panel_completed_mode_renders_prs_and_readonly_diffs() -> None:
    env = build_jinja_env()
    tpl = env.get_template("partials/diff_panel.html")
    task = _make_task(status="COMPLETED")
    report = {
        "generated_at": "2026-12-01T12:10:00+00:00",
        "status": "COMPLETED",
        "summary": "Merged and complete.",
        "highlights": [],
        "follow_ups": [],
        "pull_requests": [{"url": "https://example.invalid/pr/42", "number": 42, "repo": "wintermute"}],
        "total_usd": 0.5,
        "total_tokens": 5000,
    }
    html = tpl.render(
        task=task,
        is_plan_review=False,
        diffs=_sample_diff(),
        completion_report=report,
        csrf_token="tok",
    )
    assert 'data-drawer-title="Review &amp; report"' in html
    assert "https://example.invalid/pr/42" in html
    assert "PR #42 (wintermute)" in html
    assert "wm-dl-add" in html
    assert "data-add-diff-comment" not in html
    assert 'id="wm-diff-review-bar"' not in html
    assert "/api/sessions/sess_ui_1/approve" not in html


def test_session_detail_drawer_titles_and_header_cta_across_modes() -> None:
    from types import SimpleNamespace

    env = build_jinja_env()
    tpl = env.get_template("sessions/detail.html")

    def render_detail(*, status: str, is_plan_review: bool, plan_md: str = "", diff_changes: int = 2) -> str:
        task = _make_task(status=status, plan_mode=is_plan_review, plan_markdown=plan_md)
        return tpl.render(
            current_path=f"/sessions/{task.id}",
            csrf_token="tok",
            task=task,
            work_units=[],
            orchestrator_wu=None,
            default_wu="orchestrator",
            events=[],
            last_seq=0,
            wu_labels={},
            messages=[],
            questions=[],
            is_plan_review=is_plan_review,
            is_plan_approval_prompt=is_plan_review,
            plan_markdown=plan_md,
            chat_fingerprint="fp",
            is_running=False,
            is_queued=False,
            queued_followups_count=0,
            diffs=_sample_diff(),
            diff_changes=diff_changes,
            completion_report={
                "generated_at": "2026-12-01T12:05:00+00:00",
                "status": status,
                "plan_mode": is_plan_review,
                "awaiting_plan_approval": is_plan_review,
                "summary": "Summary text",
                "total_usd": 0.1,
                "total_tokens": 100,
                "blockers": [],
            },
            has_completion_report=True,
            pull_requests=[],
            open_pr_count=0,
            merged_pr_count=0,
            closed_pr_count=0,
            total_usd=0.1,
            effective_limit=5.0,
            remaining_usd=4.9,
            usage=SimpleNamespace(total_tokens=100),
            per_role_usd={},
            orch_usd=0.0,
            orch_tokens=0,
        )

    plan_html = render_detail(status="WAITING_FOR_INPUT", is_plan_review=True, plan_md="## Plan")
    assert 'aria-label="Plan review"' in plan_html
    assert "<span data-drawer-title-text>Plan review</span>" in plan_html
    assert "Review plan" in plan_html
    assert "data-drawer-diff-badge" not in plan_html
    assert 'x-on:wm:close-review.window="diffOpen = false"' in plan_html

    review_html = render_detail(status="READY_FOR_REVIEW", is_plan_review=False)
    assert 'aria-label="Review changes"' in review_html
    assert "<span data-drawer-title-text>Review changes</span>" in review_html
    assert "defaultDiffOpen: true" in review_html
    assert "data-drawer-diff-badge" in review_html

    done_html = render_detail(status="COMPLETED", is_plan_review=False)
    assert 'aria-label="Review &amp; report"' in done_html
    assert "<span data-drawer-title-text>Review &amp; report</span>" in done_html
    assert "defaultDiffOpen: false" in done_html

