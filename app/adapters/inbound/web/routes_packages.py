"""Web Packages Console routes: upstream update tracking, periodic watch, and upgrade session triggers."""

from __future__ import annotations

import re

from blacksheep import Application, Request, Response
from blacksheep import json as json_response
from jinja2 import Environment

from app.adapters.inbound.web.rendering import is_htmx, render_template
from app.adapters.inbound.web.routes_sessions import _as_bool, _parse_body, _query_param
from app.bootstrap.container import AppContainer

_SAFE_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$")


def _validate_package_name(raw: str, *, label: str = "package_name") -> str:
    cleaned = (raw or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid {label}: path traversal or separator rejected.")
    if not _SAFE_PACKAGE_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid {label}: must match ^[A-Za-z0-9][A-Za-z0-9_.+-]{{0,127}}$.")
    return cleaned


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

    @app.router.get("/packages")
    async def packages_page(request: Request) -> Response:
        svc = _svc()
        partial = _query_param(request, "partial")
        q = _query_param(request, "q")
        group = _query_param(request, "group")
        status = _query_param(request, "status")
        build_status = _query_param(request, "build_status")

        data = await svc.get_dashboard_data(
            status=status,
            build_status=build_status,
            group=group,
            query=q,
        )
        filters = {"q": q, "group": group, "status": status, "build_status": build_status}

        if partial == "table":
            return render_template(
                jinja_env,
                request,
                "partials/packages_table.html",
                {"data": data, "filters": filters},
            )
        if partial == "runs":
            return render_template(
                jinja_env,
                request,
                "partials/packages_runs.html",
                {"data": data},
            )
        if partial == "cves":
            return render_template(
                jinja_env,
                request,
                "partials/packages_cves.html",
                {"data": data},
            )

        return render_template(
            jinja_env,
            request,
            "packages/index.html",
            {"data": data, "filters": filters},
        )

    @app.router.get("/api/packages/updates")
    async def api_packages_updates(request: Request) -> Response:
        svc = _svc()
        q = _query_param(request, "q")
        group = _query_param(request, "group")
        status = _query_param(request, "status")
        build_status = _query_param(request, "build_status")
        data = await svc.get_dashboard_data(
            status=status,
            build_status=build_status,
            group=group,
            query=q,
        )
        filters = {"q": q, "group": group, "status": status, "build_status": build_status}

        if is_htmx(request) or _as_bool(_query_param(request, "partial")):
            return render_template(
                jinja_env,
                request,
                "partials/packages_table.html",
                {"data": data, "filters": filters},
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
        if is_htmx(request) or _as_bool(_query_param(request, "partial")):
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
        body = await _parse_body(request)
        pkg_raw = str(body.get("package") or _query_param(request, "package") or "").strip()

        if pkg_raw:
            try:
                safe_pkg = _validate_package_name(pkg_raw)
            except ValueError as exc:
                return json_response({"error": str(exc)}, status=400)
            run = await svc.run_check(trigger="manual", packages=[safe_pkg])
            if is_htmx(request):
                q = _query_param(request, "q")
                group = _query_param(request, "group")
                status = _query_param(request, "status")
                build_status = _query_param(request, "build_status")
                data = await svc.get_dashboard_data(
                    status=status,
                    build_status=build_status,
                    group=group,
                    query=q,
                )
                resp = render_template(
                    jinja_env,
                    request,
                    "partials/packages_table.html",
                    {
                        "data": data,
                        "filters": {
                            "q": q,
                            "group": group,
                            "status": status,
                            "build_status": build_status,
                        },
                    },
                )
                resp.add_header(b"HX-Trigger", b"wm:packages-refresh")
                return resp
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

        body = await _parse_body(request)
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
            q = _query_param(request, "q")
            group = _query_param(request, "group")
            status = _query_param(request, "status")
            build_status = _query_param(request, "build_status")
            data = await svc.get_dashboard_data(
                status=status,
                build_status=build_status,
                group=group,
                query=q,
            )
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_table.html",
                {
                    "data": data,
                    "filters": {
                        "q": q,
                        "group": group,
                        "status": status,
                        "build_status": build_status,
                    },
                },
            )
            resp.add_header(b"HX-Trigger", b"wm:sessions-refresh, wm:packages-refresh")
            return resp

        return json_response(
            {
                "task_id": task.id,
                "status": str(task.status),
                "session_url": f"/sessions/{task.id}",
            },
            status=201,
        )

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
            q = _query_param(request, "q")
            group = _query_param(request, "group")
            status = _query_param(request, "status")
            build_status = _query_param(request, "build_status")
            data = await svc.get_dashboard_data(
                status=status,
                build_status=build_status,
                group=group,
                query=q,
            )
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_table.html",
                {
                    "data": data,
                    "filters": {
                        "q": q,
                        "group": group,
                        "status": status,
                        "build_status": build_status,
                    },
                },
            )
            resp.add_header(b"HX-Trigger", b"wm:packages-refresh")
            return resp

        return json_response({"package": updated.to_dict()})

    @app.router.post("/api/packages/groups/{group_name}/upgrade")
    async def api_package_group_upgrade(request: Request, group_name: str) -> Response:
        svc = _svc()
        try:
            safe_group = _validate_package_name(group_name, label="group_name")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        body = await _parse_body(request)
        mode = str(body.get("mode") or "multi").strip().lower() or "multi"
        task = await svc.trigger_group_upgrade_session(safe_group, mode=mode)
        return json_response(
            {
                "task_id": task.id,
                "status": str(task.status),
                "session_url": f"/sessions/{task.id}",
            },
            status=201,
        )

    @app.router.get("/api/packages/cves")
    async def api_packages_cves(request: Request) -> Response:
        svc = _svc()
        pkg = _query_param(request, "package") or None
        sev = _query_param(request, "severity") or None
        st = _query_param(request, "status") or None
        cves = await container.storage.list_package_cves(
            package_name=pkg,
            severity=sev,
            status=st,
        )
        if is_htmx(request) or _as_bool(_query_param(request, "partial")):
            data = await svc.get_dashboard_data()
            return render_template(
                jinja_env,
                request,
                "partials/packages_cves.html",
                {"data": data},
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
        sync = _as_bool(_query_param(request, "sync"))
        if sync:
            run = await svc.run_cve_scan(trigger="manual")
            return json_response({"started": True, "run": run.to_dict()})

        started = svc.start_cve_scan_in_background(trigger="manual")
        if is_htmx(request):
            data = await svc.get_dashboard_data()
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_cves.html",
                {"data": data},
            )
            resp.add_header(b"HX-Trigger", b"wm:packages-refresh")
            return resp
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

        body = await _parse_body(request)
        mode = str(body.get("mode") or "multi").strip().lower() or "multi"
        task = await svc.trigger_patch_cve_session(safe_pkg, safe_cve, mode=mode)
        if is_htmx(request):
            data = await svc.get_dashboard_data()
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_cves.html",
                {"data": data},
            )
            resp.add_header(b"HX-Trigger", b"wm:sessions-refresh, wm:packages-refresh")
            return resp
        return json_response(
            {
                "task_id": task.id,
                "status": str(task.status),
                "session_url": f"/sessions/{task.id}",
            },
            status=201,
        )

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
            data = await svc.get_dashboard_data()
            resp = render_template(
                jinja_env,
                request,
                "partials/packages_cves.html",
                {"data": data},
            )
            resp.add_header(b"HX-Trigger", b"wm:packages-refresh")
            return resp
        return json_response({"cve": updated.to_dict()})
