"""Web Packages Console routes: upstream update tracking, periodic watch, and upgrade session triggers."""

from __future__ import annotations

from typing import Any

from blacksheep import Application, Request, Response
from blacksheep import json as json_response
from jinja2 import Environment

from app.adapters.inbound.web.http import (
    as_bool,
    htmx_trigger,
    parse_body,
    query_param,
)
from app.adapters.inbound.web.rendering import is_htmx, render_template
from app.adapters.inbound.web.security import validate_package_name
from app.bootstrap.container import AppContainer


def _validate_package_name(raw: str, *, label: str = "package_name") -> str:
    try:
        return validate_package_name(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {label}: {exc}") from exc


def register_packages_routes(
    app: Application,
    container: AppContainer,
    jinja_env: Environment,
) -> None:
    """Register `/packages` UI and `/api/packages/*` endpoints."""

    def _svc():
        if container.package_watch is None:
            raise RuntimeError("PackageWatchService is not initialized.")
        return container.package_watch

    def _extract_pkg_filters(request: Request) -> dict[str, str]:
        return {
            "view": query_param(request, "view"),
            "q": query_param(request, "q"),
            "group": query_param(request, "group"),
            "status": query_param(request, "status"),
            "build_status": query_param(request, "build_status"),
        }

    async def _render_packages_table(
        request: Request,
        svc: Any,
        *,
        filters: dict[str, str] | None = None,
        trigger: str | None = None,
    ) -> Response:
        f = filters if filters is not None else _extract_pkg_filters(request)
        data = await svc.get_dashboard_data(
            view=f["view"],
            status=f["status"],
            build_status=f["build_status"],
            group=f["group"],
            query=f["q"],
        )
        resp = render_template(
            jinja_env,
            request,
            "partials/packages_table.html",
            {"data": data, "filters": f},
        )
        return htmx_trigger(trigger, resp) if trigger else resp

    async def _render_packages_cves(
        request: Request,
        svc: Any,
        *,
        package_name: str | None = None,
        trigger: str | None = None,
    ) -> Response:
        data = await svc.get_dashboard_data()
        target_pkg = (package_name or query_param(request, "package") or "").strip()
        if target_pkg:
            pkg_row = next(
                (p for p in data["packages"] if p["package_name"] == target_pkg),
                None,
            )
            pkg_cves = [
                c for c in data["cves"] if c["package_name"] == target_pkg
            ]
            resp = render_template(
                jinja_env,
                request,
                "partials/package_cve_drawer.html",
                {
                    "data": data,
                    "package_name": target_pkg,
                    "pkg": pkg_row,
                    "cves": pkg_cves,
                },
            )
        else:
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_cves.html",
                {"data": data},
            )
        return htmx_trigger(trigger, resp) if trigger else resp

    def _task_created_json(task: Any) -> Response:
        return json_response(
            {
                "task_id": task.id,
                "status": str(task.status),
                "session_url": f"/sessions/{task.id}",
            },
            status=201,
        )

    @app.router.get("/packages")
    async def packages_page(request: Request) -> Response:
        svc = _svc()
        partial = query_param(request, "partial")
        filters = _extract_pkg_filters(request)

        if partial == "table":
            return await _render_packages_table(request, svc, filters=filters)
        if partial == "runs":
            data = await svc.get_dashboard_data()
            return render_template(
                jinja_env,
                request,
                "partials/packages_runs.html",
                {"data": data},
            )
        if partial == "cves":
            return await _render_packages_cves(request, svc)

        has_explicit_filter = any(
            filters[k] for k in ("view", "status", "build_status", "group", "q")
        )
        data = await svc.get_dashboard_data(
            view=filters["view"],
            status=filters["status"],
            build_status=filters["build_status"],
            group=filters["group"],
            query=filters["q"],
        )
        if not has_explicit_filter:
            if data["summary"]["attention"] > 0:
                filters["view"] = "attention"
                data["packages"] = [
                    r
                    for r in data["packages"]
                    if r["cve_count"] > 0
                    or r["status"] in {"update_available", "session_launched", "error"}
                ]
            else:
                filters["view"] = "all"
        return render_template(
            jinja_env,
            request,
            "packages/index.html",
            {"data": data, "filters": filters},
        )

    @app.router.get("/api/packages/updates")
    async def api_packages_updates(request: Request) -> Response:
        svc = _svc()
        filters = _extract_pkg_filters(request)
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return await _render_packages_table(request, svc, filters=filters)
        data = await svc.get_dashboard_data(
            view=filters["view"],
            status=filters["status"],
            build_status=filters["build_status"],
            group=filters["group"],
            query=filters["q"],
        )
        return json_response(data)

    @app.router.get("/api/packages/runs")
    async def api_packages_runs(request: Request) -> Response:
        svc = _svc()
        runs = await container.storage.list_package_watch_runs(limit=20)
        data = {
            "recent_runs": [r.to_dict() for r in runs],
            "is_running": svc.is_running,
            "active_run_id": svc.active_run_id,
        }
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return render_template(
                jinja_env,
                request,
                "partials/packages_runs.html",
                {"data": data},
            )
        return json_response(data)

    @app.router.post("/api/packages/check")
    async def api_packages_check(request: Request) -> Response:
        svc = _svc()
        body = await parse_body(request)
        pkg_raw = str(body.get("package") or query_param(request, "package") or "").strip()

        if pkg_raw:
            try:
                safe_pkg = _validate_package_name(pkg_raw)
            except ValueError as exc:
                return json_response({"error": str(exc)}, status=400)
            run = await svc.run_check(trigger="manual", packages=[safe_pkg])
            if is_htmx(request):
                return await _render_packages_table(
                    request, svc, trigger="wm:packages-refresh"
                )
            return json_response({"started": True, "run": run.to_dict()})

        started = svc.start_check_in_background(trigger="manual")
        if is_htmx(request):
            data = await svc.get_dashboard_data()
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_runs.html",
                {"data": data},
            )
            resp.add_header(b"HX-Trigger", b"wm:packages-refresh")
            return resp
        return json_response(
            {
                "started": started,
                "is_running": svc.is_running,
                "active_run_id": svc.active_run_id,
            },
            status=202 if started else 200,
        )

    @app.router.post("/api/packages/{package_name}/upgrade")
    async def api_package_upgrade(request: Request, package_name: str) -> Response:
        svc = _svc()
        try:
            safe_pkg = _validate_package_name(package_name)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        body = await parse_body(request)
        target_version = str(body.get("target_version") or "").strip() or None
        mode = str(body.get("mode") or "multi").strip().lower() or "multi"

        try:
            task = await svc.trigger_upgrade_session(
                safe_pkg,
                target_version=target_version,
                mode=mode,
            )
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            return await _render_packages_table(
                request, svc, trigger="wm:sessions-refresh, wm:packages-refresh"
            )

        return _task_created_json(task)

    @app.router.post("/api/packages/{package_name}/ignore")
    async def api_package_ignore(request: Request, package_name: str) -> Response:
        svc = _svc()
        try:
            safe_pkg = _validate_package_name(package_name)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        try:
            updated = await svc.toggle_ignore(safe_pkg)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            return await _render_packages_table(
                request, svc, trigger="wm:packages-refresh"
            )

        return json_response({"package": updated.to_dict()})

    @app.router.post("/api/packages/groups/{group_name}/upgrade")
    async def api_package_group_upgrade(request: Request, group_name: str) -> Response:
        svc = _svc()
        try:
            safe_group = _validate_package_name(group_name, label="group_name")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        body = await parse_body(request)
        mode = str(body.get("mode") or "multi").strip().lower() or "multi"
        task = await svc.trigger_group_upgrade_session(safe_group, mode=mode)
        return _task_created_json(task)

    @app.router.get("/api/packages/cves")
    async def api_packages_cves(request: Request) -> Response:
        svc = _svc()
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return await _render_packages_cves(request, svc)
        pkg = query_param(request, "package") or None
        sev = query_param(request, "severity") or None
        st = query_param(request, "status") or None
        cves = await container.storage.list_package_cves(
            package_name=pkg,
            severity=sev,
            status=st,
        )
        return json_response(
            {
                "cves": [c.to_dict() for c in cves],
                "is_cve_running": svc.is_cve_running,
            }
        )

    @app.router.post("/api/packages/cves/scan")
    async def api_packages_cves_scan(request: Request) -> Response:
        svc = _svc()
        sync = as_bool(query_param(request, "sync"))
        if sync:
            run = await svc.run_cve_scan(trigger="manual")
            return json_response({"started": True, "run": run.to_dict()})

        started = svc.start_cve_scan_in_background(trigger="manual")
        if is_htmx(request):
            return await _render_packages_cves(
                request, svc, trigger="wm:packages-refresh"
            )
        return json_response(
            {
                "started": started,
                "is_cve_running": svc.is_cve_running,
                "active_cve_run_id": svc.active_cve_run_id,
            },
            status=202 if started else 200,
        )

    @app.router.post("/api/packages/{package_name}/cves/{cve_id}/patch")
    async def api_package_cve_patch(
        request: Request, package_name: str, cve_id: str
    ) -> Response:
        svc = _svc()
        try:
            safe_pkg = _validate_package_name(package_name)
            safe_cve = _validate_package_name(cve_id, label="cve_id")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        body = await parse_body(request)
        mode = str(body.get("mode") or "multi").strip().lower() or "multi"
        task = await svc.trigger_patch_cve_session(safe_pkg, safe_cve, mode=mode)
        if is_htmx(request):
            return await _render_packages_cves(
                request, svc, package_name=safe_pkg, trigger="wm:sessions-refresh, wm:packages-refresh"
            )
        return _task_created_json(task)

    @app.router.post("/api/packages/{package_name}/cves/{cve_id}/ignore")
    async def api_package_cve_ignore(
        request: Request, package_name: str, cve_id: str
    ) -> Response:
        svc = _svc()
        try:
            safe_pkg = _validate_package_name(package_name)
            safe_cve = _validate_package_name(cve_id, label="cve_id")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        try:
            updated = await svc.toggle_cve_ignore(safe_pkg, safe_cve)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            return await _render_packages_cves(
                request, svc, package_name=safe_pkg, trigger="wm:packages-refresh"
            )
        return json_response({"cve": updated.to_dict()})
