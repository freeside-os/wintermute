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
    assert _short_path("/home/dq/x/.wintermute/builds/task_1", keep=2) == "…/builds/task_1"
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
