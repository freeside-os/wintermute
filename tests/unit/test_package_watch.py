"""Unit tests for deterministic package upstream watch, version comparator, and service."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.adapters.outbound.fstools_cve_scanner import _default_cve_audit_runner
from app.adapters.outbound.fstools_update_checker import _default_update_check_runner
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.package_watch import (
    CveStatus,
    PackageCheckStatus,
)


@pytest.mark.asyncio
async def test_fstools_update_check_runner_invokes_cli_with_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "wintermute.toml").write_text(
        """
[workspace]
sub_repos = ["packages"]

[package_watch]
ignored_packages = ["base-files", "fstools"]

[package_watch.upgrade]
max_concurrency = 4
request_timeout_seconds = 9.0
include_prereleases = true
""",
        encoding="utf-8",
    )
    fstools_bin = tmp_path / "build" / "fstools"
    fstools_bin.parent.mkdir(parents=True)
    fstools_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fstools_bin.chmod(0o755)

    captured: dict[str, Any] = {}

    async def fake_subprocess(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float = 0.0) -> tuple[int, str, str]:
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["env"] = env or {}
        captured["timeout"] = timeout
        return (
            0,
            json.dumps(
                {
                    "counts": {"outdated": 1},
                    "packages": [
                        {
                            "package": "curl",
                            "group": "net",
                            "current": "8.23.0",
                            "latest": "8.24.0",
                            "status": "outdated",
                            "provider": "github",
                            "source_url": "https://github.com/curl/curl/releases/tag/curl-8_24_0",
                            "note": "github:curl/curl",
                        }
                    ],
                }
            ),
            "",
        )

    monkeypatch.setattr(
        "app.adapters.outbound.fstools_update_checker._run_subprocess",
        fake_subprocess,
    )
    cfg = load_config(workspace_root=tmp_path, default_toml_path=tmp_path / "wintermute.toml")
    payload = await _default_update_check_runner(tmp_path, ["curl", "zlib"], cfg.package_watch)
    assert payload["packages"][0]["latest"] == "8.24.0"
    cmd = captured["cmd"]
    assert cmd[0] == str(fstools_bin)
    assert cmd[1:4] == ["pkg", "check-updates", "--json"]
    assert "--timeout" in cmd and "9" in cmd
    assert "--workers" in cmd and "4" in cmd
    assert "--include-prereleases" in cmd
    assert cmd.count("--ignore") == 2
    assert cmd[-2:] == ["curl", "zlib"]
    assert captured["env"]["FSTOOLS_PACKAGES_DIR"] == str(tmp_path / "packages")


@pytest.mark.asyncio
async def test_fstools_cve_audit_runner_invokes_cli_with_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "wintermute.toml").write_text(
        """
[workspace]
sub_repos = ["packages"]

[package_watch]
ignored_packages = ["base-files"]

[package_watch.cve]
min_severity = "critical"
""",
        encoding="utf-8",
    )
    fstools_bin = tmp_path / "build" / "fstools"
    fstools_bin.parent.mkdir(parents=True)
    fstools_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fstools_bin.chmod(0o755)

    captured: dict[str, Any] = {}

    async def fake_subprocess(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float = 0.0) -> tuple[int, str, str]:
        captured["cmd"] = cmd
        captured["env"] = env or {}
        return 0, json.dumps({"scanner": "grype", "total_components": 1, "scanned_count": 1, "packages": []}), ""

    monkeypatch.setattr(
        "app.adapters.outbound.fstools_cve_scanner._run_subprocess",
        fake_subprocess,
    )
    cfg = load_config(workspace_root=tmp_path, default_toml_path=tmp_path / "wintermute.toml")
    payload = await _default_cve_audit_runner(tmp_path, cfg.package_watch)
    assert payload["scanner"] == "grype"
    cmd = captured["cmd"]
    assert cmd[:5] == [str(fstools_bin), "pkg", "audit", "--all", "--json"]
    assert "--min-severity" in cmd and "critical" in cmd
    assert "--engine" not in cmd
    assert "--trivy-bin" not in cmd
    assert "--ignore" in cmd and "base-files" in cmd
    assert captured["env"]["FSTOOLS_PACKAGES_DIR"] == str(tmp_path / "packages")


def test_package_watch_config_parsing(tmp_path: Path) -> None:
    toml_path = tmp_path / "wintermute.toml"
    toml_path.write_text(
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
interval_hours = 12
ignored_packages = ["base-files", "custom-pkg"]

[package_watch.upgrade]
enabled = false
max_concurrency = 4
include_prereleases = true
auto_trigger = true

[package_watch.cve]
enabled = true
min_severity = "critical"
auto_trigger_critical = true
""",
        encoding="utf-8",
    )
    cfg = load_config(workspace_root=tmp_path, default_toml_path=toml_path)
    assert cfg.package_watch.enabled is False
    assert cfg.package_watch.interval_hours == 12.0
    assert cfg.package_watch.cve_interval_hours == 12.0
    assert cfg.package_watch.ignored_packages == ("base-files", "custom-pkg")
    assert cfg.package_watch.upgrade.enabled is False
    assert cfg.package_watch.upgrade.max_concurrency == 4
    assert cfg.package_watch.upgrade.include_prereleases is True
    assert cfg.package_watch.upgrade.auto_trigger is True
    assert cfg.package_watch.cve.enabled is True
    assert cfg.package_watch.cve.min_severity == "critical"
    assert cfg.package_watch.cve.auto_trigger_critical is True


def _write_manifest(
    root: Path,
    name: str,
    version: str,
    *,
    group: str = "base",
    url: str = "",
    upstream_toml: str = "",
) -> None:
    pkg_dir = root / "packages" / name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "[package]",
        f'name = "{name}"',
        f'version = "{version}"',
        f'group = "{group}"',
        f'description = "{name} package"',
    ]
    if url:
        lines.extend(["", "[[sources]]", f'url = "{url}"'])
    if upstream_toml:
        lines.extend(["", upstream_toml])
    (pkg_dir / "package.manifest").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_update_checker_maps_fstools_statuses(tmp_path: Path) -> None:
    (tmp_path / "wintermute.toml").write_text("[workspace]\nsub_repos = ['packages']\n", encoding="utf-8")

    async def fake_runner(_ws: Path, _pkgs: Any, _cfg: Any) -> dict[str, Any]:
        return {
            "packages": [
                {"package": "ghpkg", "current": "2.0.0", "latest": "2.1.0", "status": "outdated", "provider": "github", "source_url": "https://github.com/owner/ghpkg/releases/tag/v2.1.0", "note": "github:owner/ghpkg"},
                {"package": "samepkg", "current": "1.0.0", "latest": "1.0.0", "status": "up_to_date", "provider": "dir_index", "source_url": "https://ftp.gnu.org/gnu/samepkg/", "note": ""},
                {"package": "localpkg", "current": "1.0.0", "latest": None, "status": "local", "provider": "local", "source_url": "", "note": "local-only sources"},
                {"package": "brokenpkg", "current": "1.0.0", "latest": None, "status": "error", "provider": "error", "source_url": "", "note": "network timeout"},
                {"package": "unknownpkg", "current": "1.0.0", "latest": None, "status": "unknown", "provider": "", "source_url": "", "note": "no match"},
            ]
        }

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        update_check_runner=fake_runner,
    )
    checker = container.update_checker
    assert checker is not None
    res = await checker.check_packages()
    assert res["ghpkg"].status == "outdated"
    assert res["ghpkg"].latest_version == "2.1.0"
    assert res["ghpkg"].provider == "github"
    assert res["samepkg"].status == "up_to_date"
    assert res["localpkg"].status == "local"
    assert res["brokenpkg"].status == "error"
    assert "network timeout" in res["brokenpkg"].error_message
    assert res["unknownpkg"].status == "unknown"


@pytest.mark.asyncio
async def test_package_watch_service_lifecycle_ignore_resurface_and_auto_trigger(tmp_path: Path) -> None:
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
enabled = true
interval_hours = 24
auto_trigger_upgrades = false
ignored_packages = ["base-files"]

[sessions.templates.upgrade_package]
title = "Upgrade {package_name} to {target_version}"
prompt = "Upgrade package {package_name} from {current_version} to {target_version} ({source_url})"
domain = "packages"
mode = "multi"
""",
        encoding="utf-8",
    )
    _write_manifest(tmp_path, "curl", "8.23.0", url="https://github.com/curl/curl/releases/download/curl-8_23_0/curl-8.23.0.tar.xz")
    _write_manifest(tmp_path, "zlib", "1.3.1", url="https://github.com/madler/zlib/archive/v1.3.1.tar.gz")
    _write_manifest(tmp_path, "base-files", "1.0")

    upstream_curl_ver = "8.24.0"
    curl_manifest_ver = "8.23.0"

    async def fake_runner(_ws: Path, _pkgs: Any, _cfg: Any) -> dict[str, Any]:
        curl_status = "outdated" if upstream_curl_ver != curl_manifest_ver else "up_to_date"
        return {
            "packages": [
                {
                    "package": "curl",
                    "group": "base",
                    "current": curl_manifest_ver,
                    "latest": upstream_curl_ver,
                    "status": curl_status,
                    "provider": "github",
                    "source_url": "https://github.com/curl/curl/releases/latest",
                    "note": "github:curl/curl",
                },
                {
                    "package": "zlib",
                    "group": "base",
                    "current": "1.3.1",
                    "latest": "1.3.1",
                    "status": "up_to_date",
                    "provider": "github",
                    "source_url": "https://github.com/madler/zlib/releases/latest",
                    "note": "github:madler/zlib",
                },
            ]
        }

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        update_check_runner=fake_runner,
    )
    await container.initialize(sync_pricing=False)
    pw = container.package_watch
    assert pw is not None

    run1 = await pw.run_check(trigger="manual")
    assert run1.status == "completed"
    assert run1.total_packages == 3
    assert run1.updates_available == 1
    assert run1.error_count == 0

    curl_rec = await container.storage.get_package_update("curl")
    assert curl_rec is not None
    assert curl_rec.status == PackageCheckStatus.UPDATE_AVAILABLE
    assert curl_rec.latest_version == "8.24.0"

    zlib_rec = await container.storage.get_package_update("zlib")
    assert zlib_rec is not None
    assert zlib_rec.status == PackageCheckStatus.UP_TO_DATE

    base_rec = await container.storage.get_package_update("base-files")
    assert base_rec is not None
    assert base_rec.status == PackageCheckStatus.IGNORED

    # Ignore curl 8.24.0
    ignored_rec = await pw.toggle_ignore("curl")
    assert ignored_rec.status == PackageCheckStatus.IGNORED
    assert ignored_rec.ignored_version == "8.24.0"

    # Re-running with same upstream keeps it ignored
    run2 = await pw.run_check(trigger="periodic")
    assert run2.updates_available == 0

    # New upstream 8.25.0 resurfaces it
    upstream_curl_ver = "8.25.0"
    run3 = await pw.run_check(trigger="periodic")
    assert run3.updates_available == 1
    resurfaced = await container.storage.get_package_update("curl")
    assert resurfaced is not None
    assert resurfaced.status == PackageCheckStatus.UPDATE_AVAILABLE
    assert resurfaced.ignored_version is None

    # Trigger upgrade without a valid version must fail
    with pytest.raises(ValueError, match="no valid target version"):
        await pw.trigger_upgrade_session("zlib", target_version="master")
    with pytest.raises(ValueError, match="no valid target version"):
        await pw.trigger_upgrade_session("base-files", target_version="")

    # Trigger upgrade session
    task = await pw.trigger_upgrade_session("curl")
    assert "Upgrade package curl from 8.23.0 to 8.25.0" in task.prompt
    linked = await container.storage.get_package_update("curl")
    assert linked is not None
    assert linked.status == PackageCheckStatus.SESSION_LAUNCHED
    assert linked.session_id == task.id

    # If the linked session is cancelled or deleted, dashboard reconciles it back to UPDATE_AVAILABLE
    await container.scheduler.cancel_session(task.id)
    dash_after_cancel = await pw.get_dashboard_data()
    curl_dash = next(p for p in dash_after_cancel["packages"] if p["package_name"] == "curl")
    assert curl_dash["status"] == PackageCheckStatus.UPDATE_AVAILABLE.value
    assert curl_dash["session_id"] is None

    # Once manifest catches up to 8.25.0, next check clears session_id and marks UP_TO_DATE
    curl_manifest_ver = "8.25.0"
    _write_manifest(tmp_path, "curl", "8.25.0", url="https://github.com/curl/curl/releases/download/curl-8_25_0/curl-8.25.0.tar.xz")
    await pw.run_check(trigger="manual")
    caught_up = await container.storage.get_package_update("curl")
    assert caught_up is not None
    assert caught_up.status == PackageCheckStatus.UP_TO_DATE
    assert caught_up.session_id is None

    # Periodic loop start/stop cleanly
    await pw.start_periodic_loop()
    await asyncio.sleep(0.05)
    await pw.stop_periodic_loop()
    container.shutdown()


@pytest.mark.asyncio
async def test_cve_scan_ignore_patch_and_resolve(tmp_path: Path) -> None:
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
enabled = true
cve_enabled = true
cve_min_severity = "high"
ignored_packages = ["base-files"]

[sessions.templates.patch_cve]
title = "Patch {cve_id} in {package_name}"
prompt = "Investigate and patch {cve_id} in package {package_name} (notes: {notes})"
domain = "packages"
mode = "multi"
""",
        encoding="utf-8",
    )

    curl_findings: list[dict[str, Any]] = [
        {
            "cve_id": "CVE-2026-9999",
            "severity": "CRITICAL",
            "installed_version": "8.23.0",
            "fixed_version": "8.24.0",
            "title": "Heap overflow in curl",
            "url": "https://avd.aquasec.com/nvd/cve-2026-9999",
        }
    ]

    async def fake_cve_audit_runner(_ws: Path, _cfg: Any) -> dict[str, Any]:
        return {
            "scanner": "grype",
            "feed_status": "ok",
            "total_components": 2,
            "scanned_count": 2,
            "packages": [
                {
                    "package": "curl",
                    "version": "8.23.0",
                    "vulnerabilities": [f["cve_id"] for f in curl_findings],
                    "findings": list(curl_findings),
                    "missing_checksum": False,
                },
                {
                    "package": "openssl",
                    "version": "3.4.0",
                    "vulnerabilities": [],
                    "findings": [],
                    "missing_checksum": False,
                },
            ],
        }

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        cve_audit_runner=fake_cve_audit_runner,
    )
    await container.initialize(sync_pricing=False)
    pw = container.package_watch
    assert pw is not None

    run1 = await pw.run_cve_scan(trigger="manual")
    assert run1.status == "completed"
    assert run1.total_packages == 2
    assert run1.cve_count == 1
    assert run1.critical_count == 1

    cve = await container.storage.get_package_cve("curl", "CVE-2026-9999")
    assert cve is not None
    assert cve.status == CveStatus.OPEN
    assert cve.fixed_version == "8.24.0"

    # Trigger patch_cve session
    task = await pw.trigger_patch_cve_session("curl", "CVE-2026-9999")
    assert "CVE-2026-9999" in task.prompt
    assert "Fixed in 8.24.0" in task.prompt
    linked = await container.storage.get_package_cve("curl", "CVE-2026-9999")
    assert linked is not None
    assert linked.status == CveStatus.SESSION_LAUNCHED
    assert linked.session_id == task.id

    # Toggle ignore
    ignored = await pw.toggle_cve_ignore("curl", "CVE-2026-9999")
    assert ignored.status == CveStatus.IGNORED
    unignored = await pw.toggle_cve_ignore("curl", "CVE-2026-9999")
    assert unignored.status == CveStatus.SESSION_LAUNCHED

    # Next scan with empty findings resolves the CVE
    curl_findings.clear()
    run2 = await pw.run_cve_scan(trigger="periodic")
    assert run2.cve_count == 0
    resolved = await container.storage.get_package_cve("curl", "CVE-2026-9999")
    assert resolved is not None
    assert resolved.status == CveStatus.RESOLVED
    assert resolved.session_id is None
    container.shutdown()




