"""Integration tests for Web Admin Console (budget, pricing, ops, platform, memory) and security boundaries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from blacksheep.contents import FormContent, JSONContent
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.adapters.inbound.web.security import validate_bind_security
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import CostLedgerEntry, TokenUsage
from app.domain.models import Task, TaskStatus


async def _fake_feed(_url: str) -> dict[str, Any]:
    return {
        "google": {
            "models": {
                "gemini-4-neon": {"id": "gemini-4-neon", "cost": {"input": 1.25, "output": 10.0}},
                "gemini-4-hydrogen": {"id": "gemini-4-hydrogen", "cost": {"input": 0.60, "output": 4.0}},
            }
        }
    }


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {
        "recipes": {},
        "modules": {
            "pkg": {
                "recipes": {
                    "verify": {"name": "verify", "doc": "Verify pkg", "parameters": [{"name": "pkg_name"}]},
                }
            },
            "git": {
                "recipes": {
                    "status": {"name": "status", "doc": "Git status", "parameters": []},
                }
            },
        },
    }


def _make_admin_container(tmp_path: Path):
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    return build_container(config=cfg, dump_provider=_fake_dump, feed_fetcher=_fake_feed)


async def _csrf_header(client: TestClient) -> dict[str, str]:
    r = await client.get("/health")
    val = r.cookies["wintermute_csrf"].value
    return {"X-CSRF-Token": val, "Cookie": f"wintermute_csrf={val}"}


@pytest.mark.asyncio
async def test_web_admin_budget_pricing_ops_platform_and_memory(tmp_path: Path) -> None:
    container = _make_admin_container(tmp_path)
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)
        csrf = await _csrf_header(client)

        # Seed a paused-budget task and ledger entry
        t_paused = Task(
            id="session_b1",
            title="Paused Budget",
            prompt="Work",
            status=TaskStatus.PAUSED_BUDGET,
            max_usd=1.0,
        )
        await container.storage.upsert_task(t_paused)
        await container.storage.record_cost_entry(
            CostLedgerEntry(
                id="cost_1",
                task_id=t_paused.id,
                subagent_run_id=None,
                role="senior_coder",
                model_id="gemini-4-hydrogen",
                usage=TokenUsage(prompt_tokens=1000, candidate_tokens=500, total_tokens=1500),
                usd_cost=1.20,
            )
        )

        # 1. Budget & Pricing Admin (including AI Studio-style daily cost chart in America/Los_Angeles)
        budget_page = await client.get("/admin/budget")
        assert budget_page.status == 200
        budget_html = await budget_page.text()
        assert "Your Total Cost" in budget_html
        assert "wm-daily-bars" in budget_html
        assert "America/Los_Angeles" in budget_html
        b_data = await (await client.get("/api/admin/budget")).json()
        assert b_data["billing_timezone"] == "America/Los_Angeles"
        assert b_data["monthly_usd_spent"] == pytest.approx(1.20)
        assert b_data["selected_month_gross_usd"] - b_data["selected_month_cache_savings_usd"] == pytest.approx(
            b_data["selected_month_usd"]
        )
        assert len(b_data["daily_chart"]["days"]) >= 28
        assert sum(d["usd"] for d in b_data["daily_chart"]["days"]) == pytest.approx(1.20)
        assert b_data["breakdowns"]["by_role"][0]["role"] == "senior_coder"

        # Top-up session budget
        topup_r = await client.post(
            f"/api/sessions/{t_paused.id}/budget",
            content=JSONContent({"amount": 4.0, "auto_resume": False}),
            headers=csrf,
        )
        assert topup_r.status == 200
        assert (await topup_r.json())["extra_usd_granted"] == pytest.approx(4.0)

        # Update persistent daily limit
        daily_r = await client.post(
            "/api/admin/budget/daily",
            content=JSONContent({"amount": 250.0, "auto_resume": False}),
            headers=csrf,
        )
        assert daily_r.status == 200
        assert (await daily_r.json())["max_daily_usd"] == pytest.approx(250.0)
        assert await container.storage.get_setting("max_daily_usd") == "250.000000"

        # Refresh & list pricing cache
        ref_r = await client.post("/api/admin/pricing/refresh", headers=csrf)
        assert ref_r.status == 200
        pricing_r = await client.get("/api/admin/pricing")
        assert pricing_r.status == 200
        assert any(p["model_id"] == "gemini-4-neon" for p in (await pricing_r.json())["pricing"])

        # Monthly reset
        reset_r = await client.post(
            "/api/admin/budget/reset",
            content=JSONContent({}),
            headers=csrf,
        )
        assert reset_r.status == 200
        assert (await reset_r.json())["deleted_ledger_entries"] == 1

        # 2. Operations & Worktree Pruning
        wt_done = container.config.workspace.worktrees_dir / "session_done_wt"
        wt_done.mkdir(parents=True)
        await container.storage.upsert_task(
            Task(id="session_done_wt", title="Done", prompt="Done", status=TaskStatus.COMPLETED, worktree_path=str(wt_done))
        )
        wt_run = container.config.workspace.worktrees_dir / "session_run_wt"
        wt_run.mkdir(parents=True)
        await container.storage.upsert_task(
            Task(id="session_run_wt", title="Run", prompt="Run", status=TaskStatus.RUNNING, worktree_path=str(wt_run))
        )

        ops_page = await client.get("/admin/operations")
        assert ops_page.status == 200
        ops_html = await ops_page.text()
        assert 'hx-get="/admin/operations?partial=body"' in ops_html
        assert 'hx-trigger="every 3s[!document.hidden]"' in ops_html
        ops_partial = await client.get("/admin/operations?partial=body")
        assert ops_partial.status == 200
        assert 'id="operations-body"' in await ops_partial.text()
        ops_j = await (await client.get("/api/admin/operations")).json()
        assert any(lk["recipe"] == "pkg" for lk in ops_j["build_locks"])
        assert len(ops_j["worktrees"]) >= 2
        assert "disk_usage" in ops_j
        assert ops_j["disk_usage"]["total_bytes"] >= 0
        assert isinstance(ops_j["subprocesses"], list)
        assert all("total_bytes" in w and "worktree_bytes" in w for w in ops_j["worktrees"])

        # Pruning running worktree is refused (409)
        prune_busy = await client.post("/api/admin/worktrees/session_run_wt/prune", headers=csrf)
        assert prune_busy.status == 409
        assert wt_run.exists()

        # Pruning completed worktree succeeds
        prune_ok = await client.post("/api/admin/worktrees/session_done_wt/prune", headers=csrf)
        assert prune_ok.status == 200
        assert not wt_done.exists()

        # 3. Platform Introspection
        plat_page = await client.get("/admin/platform?role=senior_coder&domain=packages")
        assert plat_page.status == 200
        plat_html = await plat_page.text()
        assert "RTK Command Output Compaction" in plat_html
        assert "wintermute.rtk.available" in plat_html
        assert "wintermute.rtk.rewrites" in plat_html
        plat_j = await (await client.get("/api/admin/platform?role=senior_coder&domain=packages")).json()
        assert any(m["alias"] == "neon" for m in plat_j["models"])
        assert any(a["role"] == "orchestrator" for a in plat_j["agents"])
        assert any(p["name"] == "package_lifecycle" for p in plat_j["pipelines"])
        assert any(t["name"] == "rig_pkg_verify" for t in plat_j["tools"])
        assert any(s["name"] == "packages-authoring" for s in plat_j["skills"])
        assert plat_j["rtk"]["enabled"] is True
        assert plat_j["rtk"]["status"] in {"active", "missing"}
        assert "git" in plat_j["rtk"]["supported_commands"]

        # 4. Hybrid Knowledge Memory Admin
        assert (await client.get("/admin/memory")).status == 200
        add_m = await client.post(
            "/api/admin/memory",
            content=JSONContent(
                {
                    "domain": "packages",
                    "target": "zlib",
                    "issue": "musl static link failure",
                    "resolution": "set LDFLAGS=-static",
                    "outcome": "success",
                }
            ),
            headers=csrf,
        )
        assert add_m.status == 201
        entry_id = (await add_m.json())["entry"]["id"]

        search_m = await client.get("/api/admin/memory/search?q=musl+static&domain=packages")
        assert search_m.status == 200
        assert any(e["id"] == entry_id for e in (await search_m.json())["entries"])

        await client.post(
            "/api/admin/memory",
            content=JSONContent({"domain": "packages", "target": "zlib", "issue": "second issue", "resolution": "second fix"}),
            headers=csrf,
        )
        cons_m = await client.post(
            "/api/admin/memory/consolidate",
            content=JSONContent({"domain": "packages", "target": "zlib"}),
            headers=csrf,
        )
        assert cons_m.status == 200
        cons_id = (await cons_m.json())["consolidated"]["id"]

        del_m = await client.delete(f"/api/admin/memory/{cons_id}", headers=csrf)
        assert del_m.status == 200
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_security_auth_csrf_traversal_and_non_loopback_guard(tmp_path: Path) -> None:
    # Non-loopback bind without token must fail startup guard
    with pytest.raises(RuntimeError, match="WINTERMUTE_WEB_TOKEN"):
        validate_bind_security("0.0.0.0", None)
    validate_bind_security("0.0.0.0", "super-secret-token")
    validate_bind_security("127.0.0.1", None)

    container = _make_admin_container(tmp_path)
    app = create_app(
        container=container,
        host="0.0.0.0",
        web_token="secret-123",
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)

        # Unauthenticated health is public; API returns 401; HTML redirects to /login
        assert (await client.get("/health")).status == 200
        assert (await client.get("/api/sessions")).status == 401
        html_r = await client.get("/sessions")
        assert html_r.status in {302, 303, 307}

        # Wrong bearer rejected; valid bearer accepted
        assert (await client.get("/api/sessions", headers={"Authorization": "Bearer wrong"})).status == 401
        ok_api = await client.get("/api/sessions", headers={"Authorization": "Bearer secret-123"})
        assert ok_api.status == 200

        # Browser login flow + CSRF enforcement
        login_get = await client.get("/login")
        assert login_get.status == 200
        csrf_val = login_get.cookies["wintermute_csrf"].value

        # Missing CSRF token on login POST -> 403
        no_csrf_login = await client.post(
            "/login",
            content=FormContent({"token": "secret-123"}),
            headers={"Cookie": f"wintermute_csrf={csrf_val}"},
        )
        assert no_csrf_login.status == 403

        # Login with valid token + CSRF cookie
        login_post = await client.post(
            "/login",
            content=FormContent({"token": "secret-123", "_csrf": csrf_val}),
            headers={"Cookie": f"wintermute_csrf={csrf_val}"},
        )
        assert login_post.status in {302, 303}
        auth_cookie = login_post.cookies["wintermute_auth"].value

        # Path traversal rejection on worktree prune and diff endpoints
        trav_prune = await client.post(
            "/api/admin/worktrees/..%2Fetc/prune",
            headers={"Authorization": "Bearer secret-123"},
        )
        assert trav_prune.status in {400, 404}

        trav_diff = await client.get(
            "/api/sessions/session_abc/diff?repo=../../etc",
            headers={"Authorization": "Bearer secret-123"},
        )
        assert trav_diff.status == 400

        # Cookie-authenticated browser POST without X-CSRF-Token still fails CSRF
        bad_browser = await client.post(
            "/api/admin/memory",
            content=JSONContent({"issue": "x"}),
            headers={"Cookie": f"wintermute_auth={auth_cookie}; wintermute_csrf={csrf_val}"},
        )
        assert bad_browser.status == 403

        # With valid X-CSRF-Token it succeeds
        good_browser = await client.post(
            "/api/admin/memory",
            content=JSONContent({"issue": "valid note", "resolution": "ok"}),
            headers={
                "X-CSRF-Token": csrf_val,
                "Cookie": f"wintermute_auth={auth_cookie}; wintermute_csrf={csrf_val}",
            },
        )
        assert good_browser.status == 201

        # POST /logout clears auth cookie and redirects to /login
        logout_resp = await client.post(
            "/logout",
            headers={
                "X-CSRF-Token": csrf_val,
                "Cookie": f"wintermute_auth={auth_cookie}; wintermute_csrf={csrf_val}",
            },
        )
        assert logout_resp.status in {302, 303}
        assert logout_resp.cookies["wintermute_auth"].value == ""
    finally:
        await app.stop()
