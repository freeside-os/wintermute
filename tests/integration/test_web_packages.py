"""Integration tests for the `/packages` Mission Control page and `/api/packages/*` endpoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from blacksheep.contents import JSONContent
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.bootstrap.container import build_container


def _seed_packages_workspace(tmp_path: Path) -> None:
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wintermute.toml").write_text(
        """
[workspace]
sub_repos = ["packages"]

[pipeline]
default_template = "standard_change"

[pipeline.templates.standard_change]
description = "Standard change"
stages = [
    { name = "implement", kind = "agent", role = "coder" },
]

[package_watch]
enabled = false
interval_hours = 24
ignored_packages = ["base-files"]

[sessions.templates.upgrade_package]
title = "Upgrade {package_name} to {target_version}"
prompt = "Upgrade package {package_name} from {current_version} to {target_version} ({source_url})"
domain = "packages"
mode = "multi"
""",
        encoding="utf-8",
    )

    for name, ver, group, url in [
        ("curl", "8.23.0", "base", "https://github.com/curl/curl/archive/v8.23.0.tar.gz"),
        ("zlib", "1.3.1", "base", "https://github.com/madler/zlib/archive/v1.3.1.tar.gz"),
        ("base-files", "1.0", "base", ""),
    ]:
        pkg_dir = tmp_path / "packages" / name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            "[package]",
            f'name = "{name}"',
            f'version = "{ver}"',
            f'group = "{group}"',
            f'description = "{name} description"',
        ]
        if url:
            lines.extend(["", "[[sources]]", f'url = "{url}"'])
        (pkg_dir / "package.manifest").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_web_packages_page_check_ignore_and_upgrade(tmp_path: Path) -> None:
    _seed_packages_workspace(tmp_path)

    # Seed a built tarball for zlib so build status & artifact columns are populated
    out_dir = tmp_path / "build" / "packages"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "zlib-1.3.1-1.tar.gz").write_bytes(b"zlib-tar")

    async def fake_update_runner(_ws: Path, _pkgs: Any, _cfg: Any) -> dict[str, Any]:
        return {
            "packages": [
                {
                    "package": "curl",
                    "group": "base",
                    "current": "8.23.0",
                    "latest": "8.24.0",
                    "status": "outdated",
                    "provider": "github",
                    "source_url": "https://github.com/curl/curl/releases/tag/v8.24.0",
                    "note": "github:curl/curl",
                },
                {
                    "package": "zlib",
                    "group": "base",
                    "current": "1.3.1",
                    "latest": "1.3.1",
                    "status": "up_to_date",
                    "provider": "github",
                    "source_url": "https://github.com/madler/zlib/releases/tag/v1.3.1",
                    "note": "github:madler/zlib",
                },
            ]
        }

    async def fake_cve_audit_runner(_ws: Path, _cfg: Any) -> dict[str, Any]:
        return {
            "scanner": "grype",
            "feed_status": "ok",
            "total_components": 1,
            "scanned_count": 1,
            "packages": [
                {
                    "package": "curl",
                    "version": "8.23.0",
                    "vulnerabilities": ["CVE-2026-4242"],
                    "findings": [
                        {
                            "cve_id": "CVE-2026-4242",
                            "severity": "HIGH",
                            "installed_version": "8.23.0",
                            "fixed_version": "8.24.0",
                            "title": "Test curl vulnerability",
                            "url": "",
                        }
                    ],
                    "missing_checksum": False,
                }
            ],
        }

    async def fake_build_status(_ws: Path) -> None:
        return None

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        update_check_runner=fake_update_runner,
        cve_audit_runner=fake_cve_audit_runner,
        build_status_provider=fake_build_status,
    )
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
        start_package_watch=False,
    )
    await app.start()
    try:
        client = TestClient(app)

        # 1. GET /packages renders merged table, filter pills, and rig build action
        resp = await client.get("/packages")
        assert resp.status == 200
        html = await resp.text()
        assert "Packages" in html
        assert "<th>Build</th>" in html
        assert "<th>CVEs</th>" in html
        assert "Run rig build --pkg" in html
        assert "curl" in html
        assert "zlib" in html
        assert "/packages" in html

        # Obtain CSRF cookie
        csrf_token = resp.cookies["wintermute_csrf"].value
        headers = {
            "X-CSRF-Token": csrf_token,
            "Cookie": f"wintermute_csrf={csrf_token}",
        }

        # 2. POST /api/packages/check for single package
        check_resp = await client.post(
            "/api/packages/check",
            content=JSONContent({"package": "curl"}),
            headers=headers,
        )
        assert check_resp.status == 200
        check_json = await check_resp.json()
        assert check_json["started"] is True
        assert check_json["run"]["updates_available"] == 1

        # 3. GET /api/packages/updates filtering (upstream status + build_status)
        upd_resp = await client.get("/api/packages/updates?status=update_available&q=cur")
        assert upd_resp.status == 200
        upd_json = await upd_resp.json()
        assert len(upd_json["packages"]) == 1
        assert upd_json["packages"][0]["package_name"] == "curl"
        assert upd_json["packages"][0]["latest_version"] == "8.24.0"
        assert upd_json["packages"][0]["build_status"] == "not_built"

        built_resp = await client.get("/api/packages/updates?build_status=built")
        assert built_resp.status == 200
        built_json = await built_resp.json()
        assert [p["package_name"] for p in built_json["packages"]] == ["zlib"]
        assert built_json["packages"][0]["built_version"] == "1.3.1"
        assert built_json["summary"]["built"] == 1
        assert built_json["summary"]["not_built"] == 2

        # 4. POST /api/packages/curl/ignore toggles ignore on and off
        ign_resp = await client.post("/api/packages/curl/ignore", headers=headers)
        assert ign_resp.status == 200
        assert (await ign_resp.json())["package"]["status"] == "ignored"

        unign_resp = await client.post("/api/packages/curl/ignore", headers=headers)
        assert unign_resp.status == 200
        assert (await unign_resp.json())["package"]["status"] == "update_available"

        # 5. POST /api/packages/curl/upgrade creates a queued session and links it
        upg_resp = await client.post(
            "/api/packages/curl/upgrade",
            content=JSONContent({"target_version": "8.24.0"}),
            headers=headers,
        )
        assert upg_resp.status == 201
        upg_json = await upg_resp.json()
        task_id = upg_json["task_id"]
        assert task_id.startswith("session_")

        task = await container.storage.get_task(task_id)
        assert task is not None
        assert "curl" in task.prompt
        assert "8.24.0" in task.prompt

        # 6. GET /api/packages/runs returns recent run
        runs_resp = await client.get("/api/packages/runs")
        assert runs_resp.status == 200
        runs_json = await runs_resp.json()
        assert len(runs_json["recent_runs"]) >= 1

        # 7. Platform page & API expose package_watch configuration
        plat_resp = await client.get("/admin/platform")
        assert plat_resp.status == 200
        plat_html = await plat_resp.text()
        assert "Package watch" in plat_html
        assert "GITHUB_TOKEN" in plat_html
        assert "base-files" in plat_html

        plat_api = await client.get("/api/admin/platform")
        assert plat_api.status == 200
        plat_json = await plat_api.json()
        assert plat_json["package_watch"]["interval_hours"] == 24.0
        assert plat_json["package_watch"]["ignored_packages"] == ["base-files"]

        # 8. CVE scan, listing, ignore, and patch_cve trigger
        cve_scan = await client.post("/api/packages/cves/scan?sync=1", headers=headers)
        assert cve_scan.status == 200
        cve_scan_json = await cve_scan.json()
        assert cve_scan_json["run"]["cve_count"] == 1

        cves_r = await client.get("/api/packages/cves")
        assert cves_r.status == 200
        cves_json = await cves_r.json()
        assert len(cves_json["cves"]) == 1
        assert cves_json["cves"][0]["cve_id"] == "CVE-2026-4242"

        cve_ign = await client.post("/api/packages/curl/cves/CVE-2026-4242/ignore", headers=headers)
        assert cve_ign.status == 200
        assert (await cve_ign.json())["cve"]["status"] == "ignored"

        cve_unign = await client.post("/api/packages/curl/cves/CVE-2026-4242/ignore", headers=headers)
        assert cve_unign.status == 200
        assert (await cve_unign.json())["cve"]["status"] == "open"

        cve_patch = await client.post("/api/packages/curl/cves/CVE-2026-4242/patch", headers=headers)
        assert cve_patch.status == 201
        cve_patch_json = await cve_patch.json()
        assert cve_patch_json["task_id"].startswith("session_")

        # 9. Merged view=attention and per-package CVE drawer partial
        att_resp = await client.get("/api/packages/updates?view=attention")
        assert att_resp.status == 200
        att_json = await att_resp.json()
        assert [p["package_name"] for p in att_json["packages"]] == ["curl"]
        assert att_json["packages"][0]["cve_count"] == 1
        assert att_json["packages"][0]["cve_max_severity"] == "HIGH"

        drawer_resp = await client.get("/api/packages/cves?package=curl&partial=1")
        assert drawer_resp.status == 200
        drawer_html = await drawer_resp.text()
        assert "curl — CVEs (1)" in drawer_html
        assert "CVE-2026-4242" in drawer_html

        grp_up = await client.post("/api/packages/groups/core/upgrade", headers=headers)
        assert grp_up.status == 201
        assert (await grp_up.json())["task_id"].startswith("session_")
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_web_packages_stale_detection_and_artifacts(tmp_path: Path) -> None:
    _seed_packages_workspace(tmp_path)

    out_dir = tmp_path / "build" / "packages"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "zlib-1.3.1-1.tar.gz").write_bytes(b"zlib-tar")
    (out_dir / "curl-8.23.0-1.tar.gz").write_bytes(b"curl-tar")

    async def fake_build_status(_ws: Path) -> dict[str, Any]:
        return {
            "packages": {
                "fresh": ["curl"],
                "stale": [["zlib", "recipe modified"]],
                "missing": ["base-files"],
            },
            "sandbox": {
                "state": "STALE",
                "reasons": ["1 input package(s) stale"],
            },
            "live": {
                "state": "MISSING",
                "reasons": ["artifact does not exist"],
            },
        }

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        build_status_provider=fake_build_status,
    )
    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
        start_package_watch=False,
    )
    await app.start()
    try:
        client = TestClient(app)

        resp = await client.get("/packages")
        assert resp.status == 200
        html = await resp.text()
        assert "Run rig build --outdated" in html
        assert "Rebuild outdated (1)" in html
        assert "recipe modified" in html
        assert "Rebuild" in html
        assert "Run rig build sandbox" in html
        assert "Run rig build live-iso" in html
        assert "STALE" in html

        stale_resp = await client.get("/api/packages/updates?build_status=stale")
        assert stale_resp.status == 200
        stale_json = await stale_resp.json()
        assert [p["package_name"] for p in stale_json["packages"]] == ["zlib"]
        assert stale_json["packages"][0]["build_status"] == "stale"
        assert stale_json["packages"][0]["stale_reason"] == "recipe modified"
        assert stale_json["summary"]["build_stale"] == 1
        assert stale_json["summary"]["built"] == 1
        assert stale_json["summary"]["not_built"] == 1
        assert stale_json["build_artifacts"]["sandbox"]["state"] == "STALE"
        assert stale_json["build_artifacts"]["live"]["state"] == "MISSING"
    finally:
        await app.stop()
