"""Unit tests for deterministic package upstream watch, version comparator, and service."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.package_watch import (
    PackageCheckStatus,
    PackageManifestInfo,
    is_newer_version,
    is_prerelease,
    normalize_version,
)


def test_version_normalization_and_comparison() -> None:
    assert normalize_version("v8.24.0") == "8.24.0"
    assert normalize_version("curl-8_24_0", package_name="curl") == "8.24.0"
    assert normalize_version("release-2.57.0") == "2.57.0"
    assert is_prerelease("1.0.0-rc1") is True
    assert is_prerelease("1.0.0") is False

    assert is_newer_version("8.9.0", "8.23.0") is True
    assert is_newer_version("8.23.0", "8.23.0") is False
    assert is_newer_version("8.23.0", "8.9.0") is False
    assert is_newer_version("1.0.0", "1.0.0-rc1") is False
    assert is_newer_version("1.0.0", "1.1.0-rc1") is False
    assert is_newer_version("1.0.0", "1.1.0-rc1", include_prereleases=True) is True
    assert is_newer_version("1.0.0-rc1", "1.0.0") is True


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
max_concurrency = 4
include_prereleases = true
auto_trigger_upgrades = true
ignored_packages = ["base-files", "custom-pkg"]
""",
        encoding="utf-8",
    )
    cfg = load_config(workspace_root=tmp_path, default_toml_path=toml_path)
    assert cfg.package_watch.enabled is False
    assert cfg.package_watch.interval_hours == 12.0
    assert cfg.package_watch.max_concurrency == 4
    assert cfg.package_watch.include_prereleases is True
    assert cfg.package_watch.auto_trigger_upgrades is True
    assert cfg.package_watch.ignored_packages == ("base-files", "custom-pkg")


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
async def test_upstream_checker_strategies_and_error_handling(tmp_path: Path) -> None:
    (tmp_path / "wintermute.toml").write_text("[workspace]\nsub_repos = ['packages']\n", encoding="utf-8")

    async def fake_http(url: str, _headers: dict[str, str]) -> tuple[int, Any]:
        if "api.github.com/repos/owner/ghpkg/releases/latest" in url:
            return 200, {"tag_name": "v2.1.0", "html_url": "https://github.com/owner/ghpkg/releases/tag/v2.1.0"}
        if "api.github.com/repos/owner/tagonly/releases" in url:
            return 404, None
        if "api.github.com/repos/owner/tagonly/tags" in url:
            return 200, [{"name": "tagonly-1.4.0"}, {"name": "tagonly-1.5.0-rc1"}]
        if "pypi.org/pypi/mywheel/json" in url:
            return 200, {"info": {"version": "3.2.1"}, "releases": {"3.2.1": []}}
        if "gitlab.archlinux.org/api/v4/projects/" in url and "/releases" in url:
            return 200, [{"tag_name": "v4.0.0"}]
        if "release-monitoring.org/api/v2/projects/?name=gnupkg" in url:
            return 200, {"items": [{"id": 99, "name": "gnupkg", "version": "5.2", "stable_versions": ["5.2", "5.1"]}]}
        if "release-monitoring.org/api/v2/projects/?name=brokenpkg" in url:
            raise TimeoutError("network timeout")
        return 404, None

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        upstream_http_getter=fake_http,
    )
    checker = container.upstream_checker
    assert checker is not None

    gh_res = await checker.check_package(
        PackageManifestInfo(name="ghpkg", version="2.0.0", source_urls=("https://github.com/owner/ghpkg/archive/v2.0.0.tar.gz",))
    )
    assert gh_res.latest_version == "2.1.0"
    assert gh_res.provider == "github"

    tag_res = await checker.check_package(
        PackageManifestInfo(name="tagonly", version="1.3.0", upstream_config={"github": "owner/tagonly"})
    )
    assert tag_res.latest_version == "1.4.0"
    assert tag_res.provider == "github"

    pypi_res = await checker.check_package(
        PackageManifestInfo(
            name="mywheel",
            version="3.0.0",
            source_urls=("https://files.pythonhosted.org/packages/source/m/mywheel/mywheel-3.0.0.tar.gz",),
        )
    )
    assert pypi_res.latest_version == "3.2.1"
    assert pypi_res.provider == "pypi"

    gl_res = await checker.check_package(
        PackageManifestInfo(
            name="glpkg",
            version="3.9.0",
            source_urls=("https://gitlab.archlinux.org/archlinux/mkinitcpio/-/archive/v3.9.0/mkinitcpio-v3.9.0.tar.gz",),
        )
    )
    assert gl_res.latest_version == "4.0.0"
    assert gl_res.provider == "gitlab"

    anitya_res = await checker.check_package(
        PackageManifestInfo(name="gnupkg", version="5.1", source_urls=("https://ftp.gnu.org/gnu/gnupkg/gnupkg-5.1.tar.xz",))
    )
    assert anitya_res.latest_version == "5.2"
    assert anitya_res.provider == "anitya"

    err_res = await checker.check_package(
        PackageManifestInfo(name="brokenpkg", version="1.0.0")
    )
    assert err_res.latest_version is None
    assert "network timeout" in err_res.error_message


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

    upstream_curl_ver = "v8.24.0"

    async def fake_http(url: str, _headers: dict[str, str]) -> tuple[int, Any]:
        if "curl/curl/releases/latest" in url:
            return 200, {"tag_name": upstream_curl_ver, "html_url": "https://github.com/curl/curl/releases/latest"}
        if "madler/zlib/releases/latest" in url:
            return 200, {"tag_name": "v1.3.1", "html_url": "https://github.com/madler/zlib/releases/latest"}
        return 404, None

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        upstream_http_getter=fake_http,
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
    upstream_curl_ver = "v8.25.0"
    run3 = await pw.run_check(trigger="periodic")
    assert run3.updates_available == 1
    resurfaced = await container.storage.get_package_update("curl")
    assert resurfaced is not None
    assert resurfaced.status == PackageCheckStatus.UPDATE_AVAILABLE
    assert resurfaced.ignored_version is None

    # Trigger upgrade session
    task = await pw.trigger_upgrade_session("curl")
    assert "Upgrade package curl from 8.23.0 to 8.25.0" in task.prompt
    linked = await container.storage.get_package_update("curl")
    assert linked is not None
    assert linked.status == PackageCheckStatus.SESSION_LAUNCHED
    assert linked.session_id == task.id

    # Once manifest catches up to 8.25.0, next check clears session_id and marks UP_TO_DATE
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
