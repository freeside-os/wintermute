"""BlackSheep ASGI Web Mission Control & Admin Console adapter."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
from typing import Any

from blacksheep import Application
from blacksheep.server.routing import Router

from app.adapters.inbound.web.rendering import STATIC_DIR, build_jinja_env
from app.adapters.inbound.web.routes_admin import register_admin_routes
from app.adapters.inbound.web.routes_packages import register_packages_routes
from app.adapters.inbound.web.routes_sessions import register_session_routes
from app.adapters.inbound.web.routes_workspace import register_workspace_routes
from app.adapters.inbound.web.security import (
    make_auth_middleware,
    make_csrf_middleware,
    validate_bind_security,
)
from app.bootstrap.container import AppContainer, build_container
from app.bootstrap.telemetry import instrument_asgi_app

logger = logging.getLogger(__name__)


def create_app(
    container: AppContainer | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    web_token: str | None = None,
    sync_pricing: bool = True,
    enable_telemetry_middleware: bool = True,
    start_scheduler: bool = True,
    start_package_watch: bool = True,
    start_pr_watch: bool = True,
) -> Any:
    """Create and wire the BlackSheep Web Mission Control & Admin ASGI application."""
    resolved_container = container or build_container()
    cfg_server = resolved_container.config.server
    effective_host = host or cfg_server.host
    effective_port = port or cfg_server.port
    effective_token = (
        web_token
        if web_token is not None
        else (os.environ.get("WINTERMUTE_WEB_TOKEN") or cfg_server.web_token)
    )
    validate_bind_security(effective_host, effective_token)
    resolved_container.scheduler.set_server_endpoint(effective_host, effective_port)

    bs_app = Application(router=Router())
    jinja_env = build_jinja_env()
    cookie_secret = secrets.token_hex(32)

    bs_app.middlewares.append(make_auth_middleware(effective_token, cookie_secret))
    bs_app.middlewares.append(make_csrf_middleware())

    if STATIC_DIR.is_dir():
        bs_app.serve_files(STATIC_DIR, root_path="/static")

    register_session_routes(
        bs_app,
        resolved_container,
        jinja_env,
        web_token=effective_token,
        cookie_secret=cookie_secret,
    )
    register_admin_routes(bs_app, resolved_container, jinja_env)
    register_workspace_routes(bs_app, resolved_container, jinja_env)
    register_packages_routes(bs_app, resolved_container, jinja_env)

    pricing_sync_task: asyncio.Task[Any] | None = None

    async def _background_pricing_sync() -> None:
        try:
            await resolved_container.pricing_catalog.sync_catalog(force=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background pricing catalog sync failed: %s", exc)

    @bs_app.on_start
    async def _on_start(_app: Application) -> None:
        nonlocal pricing_sync_task
        await resolved_container.initialize(sync_pricing=False)
        if start_scheduler:
            await resolved_container.scheduler.start()
        if (
            start_package_watch
            and resolved_container.package_watch is not None
            and resolved_container.config.package_watch.enabled
        ):
            await resolved_container.package_watch.start_periodic_loop()
        if (
            start_pr_watch
            and resolved_container.pr_watch is not None
            and resolved_container.config.pr_watch.enabled
        ):
            await resolved_container.pr_watch.start_periodic_loop()
        if sync_pricing:
            pricing_sync_task = asyncio.create_task(
                _background_pricing_sync(),
                name="wintermute-pricing-sync",
            )

    @bs_app.on_stop
    async def _on_stop(_app: Application) -> None:
        resolved_container.event_bus.close()
        if pricing_sync_task is not None and not pricing_sync_task.done():
            pricing_sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pricing_sync_task
        if resolved_container.package_watch is not None:
            await resolved_container.package_watch.stop_periodic_loop()
        if resolved_container.pr_watch is not None:
            await resolved_container.pr_watch.stop_periodic_loop()
        if start_scheduler:
            await resolved_container.scheduler.shutdown()
        resolved_container.shutdown()

    bs_app.wintermute_container = resolved_container  # type: ignore[attr-defined]

    if (
        enable_telemetry_middleware
        and resolved_container.config.telemetry.enabled
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        return instrument_asgi_app(bs_app, resolved_container.telemetry)
    return bs_app


app = create_app()
