"""Per-app Jinja2 rendering helpers for Wintermute Mission Control."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from blacksheep import Request, Response
from blacksheep import html as html_response
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.adapters.inbound.web.http import request_path
from app.adapters.inbound.web.markup import diff_line_html, parse_unified_diff, render_markdown
from app.adapters.inbound.web.security import CSRF_COOKIE_NAME
from app.domain.models import WORK_UNIT_LEDGER_MARKER

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


def _status_badge_class(status: str) -> str:
    s = (status or "").upper()
    if s in {"COMPLETED", "PASSED", "BUILT", "CLEAN", "UP_TO_DATE", "UP-TO-DATE", "RESOLVED"}:
        return "wm-badge-ok"
    if s in {"RUNNING", "QUEUED", "PENDING", "SESSION_LAUNCHED"}:
        return "wm-badge-run"
    if s in {
        "WAITING_FOR_INPUT",
        "PAUSED",
        "PAUSED_BUDGET",
        "READY_FOR_REVIEW",
        "ESCALATED",
        "OUTDATED",
        "STALE",
        "DIRTY",
        "UPDATE_AVAILABLE",
        "HIGH",
        "OPEN",
    }:
        return "wm-badge-warn"
    if s in {"BLOCKED", "FAILED", "CANCELLED", "ERROR", "CRITICAL"}:
        return "wm-badge-err"
    return "wm-badge-muted"


def _fmt_usd(value: Any) -> str:
    try:
        return f"${float(value):.4f}"
    except (TypeError, ValueError):
        return "$0.0000"


def _fmt_tokens(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _fmt_ts(value: Any) -> str:
    if not value:
        return "-"
    return str(value).replace("T", " ")[:19]


def _compact_text(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return f"{text[: max(1, limit - 1)].rstrip()}…"


def _status_tone(status: str) -> str:
    """Map a status string to a semantic tone: ok, run, warn, err, muted."""
    return _status_badge_class(status).removeprefix("wm-badge-")


def _fmt_usd2(value: Any) -> str:
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def _fmt_usd0(value: Any) -> str:
    try:
        v = float(value)
        if abs(v - round(v)) < 1e-6:
            return f"${round(v):,}"
        return f"${v:,.2f}"
    except (TypeError, ValueError):
        return "$0"


def _fmt_bytes(value: Any) -> str:
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return "0 B"
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024.0 or unit == "TB":
            return f"{n:.1f} {unit}" if n < 100 else f"{n:.0f} {unit}"
    return "0 B"


def _fmt_tokens_short(value: Any) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 10_000:
        return f"{n / 1_000:.0f}k"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _fmt_ago(value: Any, now: datetime | None = None) -> str:
    """Humanized relative time ('just now', '4m ago', '3h ago', '2d ago')."""
    dt = _parse_ts(value)
    if dt is None:
        return "-"
    secs = int(((now or datetime.now(UTC)) - dt).total_seconds())
    if secs < 0:
        secs = 0
    if secs < 45:
        return "just now"
    if secs < 3600:
        return f"{max(1, secs // 60)}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 86400 * 30:
        return f"{secs // 86400}d ago"
    return str(value)[:10]


_NOISE_EVENTS = {"COST_TICK", "LIVE_USAGE_TICK", "SCHEDULER_UPDATE", "STARTUP_RECONCILED"}
_ERROR_MARKERS = ("FAIL", "ERROR", "ESCALAT", "REJECT", "BLOCKED")
_FLOW_PREFIXES = (
    "STAGE_", "GATE_", "WORK_UNIT_", "TASK_", "READY_", "REVIEW_", "BUDGET_", "PAUSED",
)


def _event_category(event_type: Any) -> str:
    """Classify an event type for stream filtering: error, network, noise, flow, tool, other.

    Must stay in sync with ``eventCategory`` in static/js/mission_control.js.
    """
    et = str(event_type or "").upper()
    if any(m in et for m in _ERROR_MARKERS):
        return "error"
    if et.startswith("NETWORK_"):
        return "network"
    if et in _NOISE_EVENTS:
        return "noise"
    if et.startswith(_FLOW_PREFIXES):
        return "flow"
    if et.startswith(("TOOL_", "AGENT_")):
        return "tool"
    return "other"


def _short_path(value: Any, keep: int = 2) -> str:
    """Keep the last ``keep`` path segments, prefixing with an ellipsis."""
    text = str(value or "")
    if not text:
        return "-"
    parts = [p for p in text.split("/") if p]
    if len(parts) <= keep:
        return text
    return "…/" + "/".join(parts[-keep:])


def _strip_ledger(value: Any) -> str:
    """Remove appended markdown WorkUnit Status Ledger tables from narrow chat bubbles."""
    text = str(value or "")
    if WORK_UNIT_LEDGER_MARKER in text:
        return text.split(WORK_UNIT_LEDGER_MARKER, 1)[0].strip()
    return text


def _asset_url(rel_path: str) -> str:
    clean = rel_path.lstrip("/")
    target = STATIC_DIR / clean
    try:
        v = target.stat().st_mtime_ns
        return f"/static/{clean}?v={v}"
    except OSError:
        return f"/static/{clean}"


def _pct(value: Any, total: Any) -> float:
    try:
        v, t = float(value), float(total)
    except (TypeError, ValueError):
        return 0.0
    if t <= 0:
        return 0.0
    return max(0.0, min(100.0, v / t * 100.0))


def build_jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        enable_async=False,
    )
    env.filters["status_badge"] = _status_badge_class
    env.filters["usd"] = _fmt_usd
    env.filters["tokens"] = _fmt_tokens
    env.filters["ts"] = _fmt_ts
    env.filters["compact"] = _compact_text
    env.filters["tone"] = _status_tone
    env.filters["usd2"] = _fmt_usd2
    env.filters["usd0"] = _fmt_usd0
    env.filters["bytes_fmt"] = _fmt_bytes
    env.filters["tokens_short"] = _fmt_tokens_short
    env.filters["ago"] = _fmt_ago
    env.filters["event_cat"] = _event_category
    env.filters["short_path"] = _short_path
    env.filters["strip_ledger"] = _strip_ledger
    env.filters["md"] = render_markdown
    env.filters["parse_diff"] = parse_unified_diff
    env.filters["diff_line"] = diff_line_html
    env.globals["pct"] = _pct
    env.globals["asset_url"] = _asset_url
    return env


def is_htmx(request: Request) -> bool:
    hdr = request.get_first_header(b"hx-request")
    return bool(hdr and hdr.decode("utf-8", errors="replace").strip().lower() == "true")


def render_template(
    env: Environment,
    request: Request,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    status: int = 200,
) -> Response:
    ctx = dict(context or {})
    ctx.setdefault("current_path", request_path(request))
    ctx.setdefault(
        "csrf_token",
        getattr(request, "_wm_csrf_token", None) or request.get_cookie(CSRF_COOKIE_NAME) or "",
    )
    rendered = env.get_template(template_name).render(**ctx)
    return html_response(rendered, status=status)
