"""Web Workspace Console routes: git repo state, packages & build status, and direct `rig` runner."""

from __future__ import annotations

from typing import Any

from blacksheep import Application, Request, Response
from blacksheep import json as json_response
from jinja2 import Environment

from app.adapters.inbound.web.http import as_bool, htmx_trigger, parse_body, query_param
from app.adapters.inbound.web.rendering import is_htmx, render_template
from app.adapters.inbound.web.security import validate_safe_id
from app.bootstrap.container import AppContainer


def register_workspace_routes(
    app: Application,
    container: AppContainer,
    jinja_env: Environment,
) -> None:
    """Register `/workspace` UI and `/api/workspace/*` endpoints."""
    ws = container.workspace_service

    def _get_valid_job(job_id: str) -> tuple[Any | None, Response | None]:
        try:
            safe_id = validate_safe_id(job_id, label="job_id")
        except ValueError as exc:
            return None, json_response({"error": str(exc)}, status=400)
        job = ws.get_job(safe_id)
        if job is None:
            return None, json_response({"error": "Job not found"}, status=404)
        return job, None

    def _render_job_detail(
        request: Request,
        job: Any,
        *,
        trigger: str | None = None,
    ) -> Response:
        resp = render_template(
            jinja_env,
            request,
            "partials/workspace_job_detail.html",
            {"job": job.to_dict()},
        )
        return htmx_trigger(trigger, resp) if trigger else resp

    @app.router.get("/workspace")
    async def workspace_page(request: Request) -> Response:
        partial = query_param(request, "partial")
        q = query_param(request, "q")
        group = query_param(request, "group")
        pkg_status = query_param(request, "status")
        job_id = query_param(request, "job_id")

        if partial == "repos":
            repos = await ws.get_repo_statuses()
            return render_template(
                jinja_env,
                request,
                "partials/workspace_repos.html",
                {"repos": repos},
            )
        if partial == "packages":
            pkg_data = await ws.get_packages(q=q, group=group, status=pkg_status)
            return render_template(
                jinja_env,
                request,
                "partials/workspace_packages.html",
                {
                    "pkg_data": pkg_data,
                    "pkg_filters": {"q": q, "group": group, "status": pkg_status},
                },
            )
        if partial == "prs":
            pr_data = await ws.get_open_pull_requests()
            return render_template(
                jinja_env,
                request,
                "partials/workspace_prs.html",
                {"pr_data": pr_data},
            )
        if partial == "jobs":
            jobs = ws.list_jobs()
            return render_template(
                jinja_env,
                request,
                "partials/workspace_jobs.html",
                {"jobs": jobs, "active_job_id": job_id},
            )
        if partial == "job" and job_id:
            job, err_resp = _get_valid_job(job_id)
            if err_resp is not None:
                return err_resp
            return _render_job_detail(request, job)

        repos = await ws.get_repo_statuses()
        pkg_data = await ws.get_packages(q=q, group=group, status=pkg_status)
        recipe_data = ws.list_recipes()
        jobs = ws.list_jobs()
        active_job = None
        if job_id:
            try:
                safe_job_id = validate_safe_id(job_id, label="job_id")
                found = ws.get_job(safe_job_id)
                if found is not None:
                    active_job = found.to_dict()
            except ValueError:
                active_job = None
        elif jobs:
            latest = ws.get_job(jobs[0]["id"])
            if latest is not None:
                active_job = latest.to_dict()

        return render_template(
            jinja_env,
            request,
            "workspace/index.html",
            {
                "repos": repos,
                "pkg_data": pkg_data,
                "pkg_filters": {"q": q, "group": group, "status": pkg_status},
                "recipes": recipe_data["recipes"],
                "recipe_modules": recipe_data["modules"],
                "jobs": jobs,
                "active_job": active_job,
                "workspace_root": str(container.workspace_root),
            },
        )

    @app.router.get("/api/workspace")
    async def api_workspace_summary(request: Request) -> Response:
        repos = await ws.get_repo_statuses()
        pkg_data = await ws.get_packages()
        recipe_data = ws.list_recipes()
        jobs = ws.list_jobs()
        return json_response(
            {
                "workspace_root": str(container.workspace_root),
                "repos": repos,
                "packages": pkg_data["packages"],
                "packages_summary": pkg_data["summary"],
                "groups": pkg_data["groups"],
                "recipes": recipe_data["recipes"],
                "jobs": jobs,
            }
        )

    @app.router.get("/api/workspace/repos")
    async def api_workspace_repos(request: Request) -> Response:
        repos = await ws.get_repo_statuses()
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return render_template(
                jinja_env,
                request,
                "partials/workspace_repos.html",
                {"repos": repos},
            )
        return json_response({"repos": repos})

    @app.router.get("/api/workspace/packages")
    async def api_workspace_packages(request: Request) -> Response:
        q = query_param(request, "q")
        group = query_param(request, "group")
        status = query_param(request, "status")
        pkg_data = await ws.get_packages(q=q, group=group, status=status)
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return render_template(
                jinja_env,
                request,
                "partials/workspace_packages.html",
                {
                    "pkg_data": pkg_data,
                    "pkg_filters": {"q": q, "group": group, "status": status},
                },
            )
        return json_response(pkg_data)

    @app.router.get("/api/workspace/prs")
    async def api_workspace_prs(request: Request) -> Response:
        pr_data = await ws.get_open_pull_requests()
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return render_template(
                jinja_env,
                request,
                "partials/workspace_prs.html",
                {"pr_data": pr_data},
            )
        return json_response(pr_data)

    @app.router.get("/api/workspace/rig/recipes")
    @app.router.get("/api/workspace/just/recipes")
    async def api_workspace_recipes(request: Request) -> Response:
        reload = as_bool(query_param(request, "reload"))
        module = query_param(request, "module")
        return json_response(ws.list_recipes(reload=reload, module=module))

    @app.router.post("/api/workspace/rig/run")
    @app.router.post("/api/workspace/just/run")
    async def api_workspace_just_run(request: Request) -> Response:
        body = await parse_body(request)
        recipe = str(body.get("recipe") or "").strip()
        if not recipe:
            return json_response({"error": "Missing 'recipe' field"}, status=400)

        raw_args = body.get("args")
        args_list: list[str] | None = None
        if isinstance(raw_args, list):
            args_list = [str(a) for a in raw_args]

        params: dict[str, str] = {}
        raw_params = body.get("params")
        if isinstance(raw_params, dict):
            for k, v in raw_params.items():
                if v is not None:
                    params[str(k)] = str(v)
        for k, v in body.items():
            if isinstance(k, str) and k.startswith("param_") and v is not None:
                params[k[len("param_") :]] = str(v)

        try:
            job = ws.start_just_job(recipe, params=params or None, args=args_list)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        if is_htmx(request):
            return _render_job_detail(request, job, trigger="wm:workspace-jobs-refresh")
        return json_response({"job": job.to_dict()}, status=202)

    @app.router.get("/api/workspace/rig/jobs")
    @app.router.get("/api/workspace/just/jobs")
    async def api_workspace_jobs(request: Request) -> Response:
        jobs = ws.list_jobs()
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            return render_template(
                jinja_env,
                request,
                "partials/workspace_jobs.html",
                {"jobs": jobs, "active_job_id": query_param(request, "job_id")},
            )
        return json_response({"jobs": jobs})

    @app.router.get("/api/workspace/rig/jobs/{job_id}")
    @app.router.get("/api/workspace/just/jobs/{job_id}")
    async def api_workspace_job_detail(request: Request, job_id: str) -> Response:
        job, err_resp = _get_valid_job(job_id)
        if err_resp is not None:
            return err_resp
        if is_htmx(request) or as_bool(query_param(request, "partial")):
            trigger = "wm:workspace-jobs-refresh" if job.status != "running" else None
            return _render_job_detail(request, job, trigger=trigger)
        return json_response({"job": job.to_dict()})

    @app.router.post("/api/workspace/rig/jobs/{job_id}/cancel")
    @app.router.post("/api/workspace/just/jobs/{job_id}/cancel")
    async def api_workspace_job_cancel(request: Request, job_id: str) -> Response:
        try:
            safe_id = validate_safe_id(job_id, label="job_id")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        job = await ws.cancel_job(safe_id)
        if job is None:
            return json_response({"error": "Job not found"}, status=404)
        if is_htmx(request):
            return _render_job_detail(request, job, trigger="wm:workspace-jobs-refresh")
        return json_response({"job": job.to_dict()})
