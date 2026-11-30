"""Unit tests for deterministic package upstream watch, version comparator, and service."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.package_watch import (
    CveStatus,
    PackageCheckStatus,
    PackageManifestInfo,
    is_newer_version,
    is_prerelease,
    is_valid_version,
    normalize_version,
)


def test_version_normalization_and_comparison() -> None:
    assert normalize_version("v8.24.0") == "8.24.0"
    assert normalize_version("curl-8_24_0", package_name="curl") == "8.24.0"
    assert normalize_version("R_2_11_0", package_name="libexpat") == "2.11.0"
    assert normalize_version("release-2.57.0") == "2.57.0"
    assert is_prerelease("1.0.0-rc1") is True
    assert is_prerelease("1.0.0") is False

    assert is_valid_version("8.24.0") is True
    assert is_valid_version("R_2_11_0") is True
    assert is_valid_version("master") is False
    assert is_valid_version("latest") is False
    assert is_valid_version("libbitset_2003_06_08") is False
    assert is_valid_version("") is False

    assert is_newer_version("8.9.0", "8.23.0") is True
    assert is_newer_version("2.11.0", "R_2_11_0") is False
    assert is_newer_version("2.8.9", "master") is False
    assert is_newer_version("2.8.9", "latest") is False
    assert is_newer_version("3.8.2", "libbitset_2003_06_08") is False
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
async def test_trivy_cve_scan_ignore_patch_and_resolve(tmp_path: Path) -> None:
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

    async def fake_sbom(_ws: Path, _out: Path) -> dict[str, Any]:
        return {
            "bomFormat": "CycloneDX",
            "specVersion": "1.5",
            "components": [
                {
                    "name": "curl",
                    "version": "8.23.0",
                    "properties": [{"name": "freeside:ignore_cves", "value": "CVE-2024-IGNORED"}],
                },
                {"name": "openssl", "version": "3.4.0"},
            ],
        }

    trivy_findings: list[dict[str, Any]] = [
        {
            "VulnerabilityID": "CVE-2026-9999",
            "PkgName": "curl",
            "Severity": "CRITICAL",
            "InstalledVersion": "8.23.0",
            "FixedVersion": "8.24.0",
            "Title": "Heap overflow in curl",
            "PrimaryURL": "https://avd.aquasec.com/nvd/cve-2026-9999",
        },
        {
            "VulnerabilityID": "CVE-2024-IGNORED",
            "PkgName": "curl",
            "Severity": "HIGH",
            "InstalledVersion": "8.23.0",
            "FixedVersion": "8.23.1",
            "Title": "Ignored via manifest",
        },
    ]

    async def fake_trivy(_cmd: list[str]) -> tuple[int, str, str]:
        return 0, json.dumps({"Results": [{"Target": "sbom", "Vulnerabilities": trivy_findings}]}), ""

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        sbom_generator=fake_sbom,
        trivy_runner=fake_trivy,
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
    trivy_findings.clear()
    run2 = await pw.run_cve_scan(trigger="periodic")
    assert run2.cve_count == 0
    resolved = await container.storage.get_package_cve("curl", "CVE-2026-9999")
    assert resolved is not None
    assert resolved.status == CveStatus.RESOLVED
    assert resolved.session_id is None
    container.shutdown()


@pytest.mark.asyncio
async def test_anitya_patch_disambiguation_by_source_url(tmp_path: Path) -> None:
    """GNU patch must not match the unrelated OCaml patch library on Anitya."""
    (tmp_path / "wintermute.toml").write_text("[workspace]\nsub_repos = ['packages']\n", encoding="utf-8")

    anitya_items = [
        {
            "id": 379286,
            "name": "patch",
            "backend": "GitHub",
            "ecosystem": "https://hannesm.github.io/patch/",
            "homepage": "https://hannesm.github.io/patch/",
            "version": "3.1.2",
            "version_url": "hannesm/patch",
            "stable_versions": ["3.1.2", "3.1.1"],
        },
        {
            "id": 2597,
            "name": "patch",
            "backend": "GNU project",
            "ecosystem": "https://www.gnu.org/software/patch/",
            "homepage": "https://www.gnu.org/software/patch/",
            "version": "2.8.1",
            "version_url": "https://ftp.gnu.org/gnu/patch/",
            "stable_versions": ["2.8.1", "2.8"],
        },
    ]

    async def fake_http(url: str, _headers: dict[str, str]) -> tuple[int, Any]:
        if "release-monitoring.org/api/v2/projects/?name=patch" in url:
            return 200, {"items": anitya_items}
        return 404, None

    container = build_container(
        workspace_root=tmp_path,
        config_path=tmp_path / "wintermute.toml",
        upstream_http_getter=fake_http,
    )
    checker = container.upstream_checker
    assert checker is not None

    res = await checker.check_package(
        PackageManifestInfo(
            name="patch",
            version="2.8.1",
            source_urls=("https://ftp.gnu.org/gnu/patch/patch-2.8.1.tar.xz",),
        )
    )
    assert res.provider == "anitya"
    assert res.latest_version == "2.8.1"
    assert res.source_url == "https://www.gnu.org/software/patch/"
    assert "hannesm.github.io" not in res.source_url


@pytest.mark.asyncio
async def test_wintermute_toml_pins_patch_to_gnu_patch(tmp_path: Path) -> None:
    """Default wintermute.toml pins `patch` to Anitya project ID 2597 (GNU patch)."""
    repo_root = Path(__file__).resolve().parents[3]
    seen_urls: list[str] = []

    async def fake_http(url: str, _headers: dict[str, str]) -> tuple[int, Any]:
        seen_urls.append(url)
        if "release-monitoring.org/api/v2/projects/?id=2597" in url:
            return 200, {
                "items": [
                    {
                        "id": 2597,
                        "name": "patch",
                        "backend": "GNU project",
                        "ecosystem": "https://www.gnu.org/software/patch/",
                        "homepage": "https://www.gnu.org/software/patch/",
                        "version": "2.8.1",
                        "version_url": "https://ftp.gnu.org/gnu/patch/",
                        "stable_versions": ["2.8.1", "2.8"],
                    }
                ]
            }
        return 404, None

    container = build_container(
        workspace_root=tmp_path,
        config_path=repo_root / "wintermute" / "wintermute.toml",
        upstream_http_getter=fake_http,
    )
    assert container.config.package_watch.overrides.get("patch") == {"anitya_id": 2597}
    checker = container.upstream_checker
    assert checker is not None

    res = await checker.check_package(
        PackageManifestInfo(
            name="patch",
            version="2.8.1",
            source_urls=("https://ftp.gnu.org/gnu/patch/patch-2.8.1.tar.xz",),
        )
    )
    assert any("?id=2597" in u for u in seen_urls)
    assert res.provider == "anitya"
    assert res.latest_version == "2.8.1"
    assert res.source_url == "https://www.gnu.org/software/patch/"
    assert "hannesm.github.io" not in res.source_url

