"""Shared HTTP request parsing and HTMX response helpers for web routes."""

from __future__ import annotations

from typing import Any

from blacksheep import Request, Response


def request_path(request: Request) -> str:
    """Return the decoded URL path string for a BlackSheep request."""
    raw = request.url.path
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)


async def parse_body(request: Request) -> dict[str, Any]:
    """Parse JSON or form-encoded request body into a flat dictionary."""
    if request.declares_json():
        data = await request.json()
        return data if isinstance(data, dict) else {}
    form = await request.form()
    if isinstance(form, dict):
        out: dict[str, Any] = {}
        for k, v in form.items():
            if isinstance(v, list) and len(v) == 1:
                out[k] = v[0]
            else:
                out[k] = v
        return out
    return {}


def as_bool(val: Any, default: bool = False) -> bool:
    """Coerce a request parameter or JSON value to bool."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def query_param(request: Request, name: str, default: str = "") -> str:
    """Return the first query parameter value for ``name``, or ``default``."""
    vals = request.query.get(name)
    if not vals:
        return default
    return str(vals[0]) if isinstance(vals, list) else str(vals)


def htmx_trigger(event_name: str, response: Response | None = None) -> Response:
    """Attach an ``HX-Trigger`` header to ``response`` (or a 204 No Content response)."""
    resp = response if response is not None else Response(204)
    resp.add_header(b"HX-Trigger", event_name.encode("utf-8"))
    return resp


def htmx_refresh() -> Response:
    """Return a 204 No Content response instructing HTMX to refresh the page."""
    resp = Response(204)
    resp.add_header(b"HX-Refresh", b"true")
    return resp


def htmx_redirect(url: str) -> Response:
    """Return a 204 No Content response instructing HTMX to redirect to ``url``."""
    resp = Response(204)
    resp.add_header(b"HX-Redirect", url.encode("utf-8"))
    return resp
