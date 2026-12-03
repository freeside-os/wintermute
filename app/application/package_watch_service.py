"""Application service for zero-LLM package upstream update checks, periodic watch, and session triggering."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tomllib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.adapters.outbound._subprocess import run_subprocess
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.adapters.outbound.trivy_cve_scanner import TrivyCveScannerAdapter
from app.adapters.outbound.upstream_checker import UpstreamCheckerAdapter
from app.application.event_bus import EventBus
from app.application.scheduler import SessionScheduler
from app.application.workspace_service import (
    _pkg_modified_iso,
    _resolve_packages_output_dir,
    _resolve_packages_src_dir,
    _scan_built_tarballs_sync,
)
from app.bootstrap.config import WintermuteConfig
from app.domain.models import Task, TaskStatus, new_id, utcnow_iso
from app.domain.package_watch import (
    CveScanRun,
    CveStatus,
    PackageCheckStatus,
    PackageCveRecord,
    PackageManifestInfo,
    PackageUpdateRecord,
    PackageWatchRun,
    is_newer_version,
    is_valid_version,
    normalize_version,
)

logger = logging.getLogger(__name__)

BuildStatusProvider = Callable[[Path], Awaitable[dict[str, Any] | None]]

_SYSTEM_EVENT_CHANNEL = "system"
_STARTUP_GRACE_SECONDS = 5.0
_MIN_LOOP_SLEEP_SECONDS = 60.0
_ERROR_RETRY_SLEEP_SECONDS = 300.0
_MAX_LOOP_SLEEP_SECONDS = 3600.0

_ACTIVE_TASK_STATUSES = frozenset(
    {
        TaskStatus.QUEUED,
        TaskStatus.RUNNING,
        TaskStatus.WAITING_FOR_INPUT,
        TaskStatus.PAUSED,
        TaskStatus.PAUSED_BUDGET,
        TaskStatus.READY_FOR_REVIEW,
    }
)


def _scan_manifests_sync(workspace_root: Path) -> list[PackageManifestInfo]:
    src_dir = _resolve_packages_src_dir(workspace_root)
    if not src_dir.is_dir():
        return []
    manifests: list[PackageManifestInfo] = []
    for pkg_dir in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if not pkg_dir.is_dir():
            continue
        manifest_path = pkg_dir / "package.manifest"
        if not manifest_path.is_file():
            continue
        try:
            raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        pkg_meta = raw.get("package", {})
        if not isinstance(pkg_meta, dict):
            continue
        name = str(pkg_meta.get("name") or pkg_dir.name).strip()
        version = str(pkg_meta.get("version") or "").strip()
        group = str(pkg_meta.get("group") or "").strip()
        description = str(pkg_meta.get("description") or "").strip()

        urls: list[str] = []
        raw_sources = raw.get("sources")
        if isinstance(raw_sources, list):
            for item in raw_sources:
                if isinstance(item, dict) and item.get("url"):
                    urls.append(str(item["url"]).strip())
        build_table = raw.get("build", {})
        if isinstance(build_table, dict) and isinstance(build_table.get("sources"), list):
            for item in build_table["sources"]:
                if isinstance(item, dict) and item.get("url"):
                    urls.append(str(item["url"]).strip())

        upstream_cfg = raw.get("upstream", {})
        if not isinstance(upstream_cfg, dict):
            upstream_cfg = {}

        manifests.append(
            PackageManifestInfo(
                name=name,
                version=version,
                group=group,
                description=description,
                source_urls=tuple(urls),
                upstream_config=dict(upstream_cfg),
            )
        )
    return manifests


async def _default_build_status_provider(workspace_root: Path) -> dict[str, Any] | None:
    """Query `fstools status --json` for deterministic package, sandbox, and live ISO freshness."""
    packages_dir = _resolve_packages_src_dir(workspace_root)
    output_dir = _resolve_packages_output_dir(workspace_root)
    build_dir = output_dir.parent

    fstools_bin = workspace_root / "build" / "fstools"
    fstools_dir = workspace_root / "fstools"
    if fstools_bin.is_file() and os.access(fstools_bin, os.X_OK):
        cmd = [str(fstools_bin), "status", "--json"]
    elif shutil.which("uv") and fstools_dir.is_dir():
        cmd = ["uv", "run", "--directory", str(fstools_dir), "fstools", "status", "--json"]
    elif shutil.which("fstools"):
        cmd = ["fstools", "status", "--json"]
    else:
        return None

    env = dict(os.environ)
    env["FSTOOLS_PACKAGES_DIR"] = str(packages_dir)
    env["FSTOOLS_BUILD_DIR"] = str(build_dir)
    env["FSTOOLS_OUTPUT_DIR"] = str(output_dir)

    rc, out, err = await run_subprocess(cmd, cwd=workspace_root, env=env, timeout=15.0)
    if rc != 0:
        logger.debug("fstools status --json exited %s: %s", rc, err.strip())
        return None
    try:
        parsed = json.loads(out)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError as exc:
        logger.debug("Failed to parse fstools status --json output: %s", exc)
        return None


@dataclass(slots=True)
class PackageWatchService:
    """Coordinates deterministic upstream package checks, persistence, and upgrade sessions."""

    config: WintermuteConfig
    storage: SQLiteStorageAdapter
    upstream_checker: UpstreamCheckerAdapter
    scheduler: SessionScheduler
    event_bus: EventBus
    cve_scanner: TrivyCveScannerAdapter | None = None
    build_status_provider: BuildStatusProvider | None = None
    _run_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _cve_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _active_run_id: str | None = field(default=None, init=False, repr=False)
    _active_cve_run_id: str | None = field(default=None, init=False, repr=False)
    _periodic_task: asyncio.Task[Any] | None = field(default=None, init=False, repr=False)
    _bg_check_task: asyncio.Task[Any] | None = field(default=None, init=False, repr=False)
    _bg_cve_task: asyncio.Task[Any] | None = field(default=None, init=False, repr=False)

    @property
    def is_running(self) -> bool:
        return self._run_lock.locked() or (
            self._bg_check_task is not None and not self._bg_check_task.done()
        )

    @property
    def is_cve_running(self) -> bool:
        return self._cve_lock.locked() or (
            self._bg_cve_task is not None and not self._bg_cve_task.done()
        )

    @property
    def active_run_id(self) -> str | None:
        return self._active_run_id

    @property
    def active_cve_run_id(self) -> str | None:
        return self._active_cve_run_id

    def scan_manifests(self) -> list[PackageManifestInfo]:
        return _scan_manifests_sync(self.config.workspace.workspace_root)

    def _is_package_ignored_by_config(self, pkg: PackageManifestInfo) -> bool:
        if pkg.name in self.config.package_watch.ignored_packages:
            return True
        return bool((pkg.upstream_config or {}).get("ignore", False))

    async def _is_session_active(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        task = await self.storage.get_task(session_id)
        if task is None:
            return False
        return task.status in _ACTIVE_TASK_STATUSES

    async def run_check(
        self,
        *,
        trigger: str = "manual",
        packages: Sequence[str] | None = None,
    ) -> PackageWatchRun:
        """Execute a deterministic upstream check sweep across all (or selected) packages."""
        async with self._run_lock:
            all_manifests = self.scan_manifests()
            if packages:
                wanted = {p.strip() for p in packages if p.strip()}
                targets = [m for m in all_manifests if m.name in wanted]
            else:
                targets = all_manifests

            run = PackageWatchRun(
                id=new_id("pkgwatch"),
                trigger=trigger,
                status="running",
                started_at=utcnow_iso(),
                total_packages=len(targets),
            )
            self._active_run_id = run.id
            await self.storage.upsert_package_watch_run(run)
            self.event_bus.publish(
                _SYSTEM_EVENT_CHANNEL,
                "PACKAGE_WATCH_STARTED",
                {"run_id": run.id, "trigger": trigger, "total_packages": run.total_packages},
            )

            sem = asyncio.Semaphore(max(1, self.config.package_watch.max_concurrency))
            include_pre = self.config.package_watch.include_prereleases
            to_auto_trigger: list[PackageUpdateRecord] = []

            async def _check_one(pkg: PackageManifestInfo) -> PackageUpdateRecord:
                now = utcnow_iso()
                existing = await self.storage.get_package_update(pkg.name)

                if self._is_package_ignored_by_config(pkg):
                    rec = PackageUpdateRecord(
                        package_name=pkg.name,
                        group_name=pkg.group,
                        current_version=pkg.version,
                        latest_version=existing.latest_version if existing else None,
                        status=PackageCheckStatus.IGNORED,
                        provider="config",
                        source_url=existing.source_url if existing else "",
                        ignored_version=existing.ignored_version if existing else None,
                        session_id=None,
                        checked_at=now,
                        updated_at=now,
                    )
                    await self.storage.upsert_package_update(rec)
                    return rec

                async with sem:
                    res = await self.upstream_checker.check_package(pkg)

                session_id = existing.session_id if existing else None
                ignored_version = existing.ignored_version if existing else None
                latest = res.latest_version

                if res.error_message and not latest:
                    rec = PackageUpdateRecord(
                        package_name=pkg.name,
                        group_name=pkg.group,
                        current_version=pkg.version,
                        latest_version=existing.latest_version if existing else None,
                        status=PackageCheckStatus.ERROR,
                        provider=res.provider,
                        source_url=res.source_url,
                        error_message=res.error_message,
                        ignored_version=ignored_version,
                        session_id=session_id,
                        checked_at=now,
                        updated_at=now,
                    )
                    await self.storage.upsert_package_update(rec)
                    return rec

                newer = bool(
                    latest
                    and is_newer_version(
                        pkg.version,
                        latest,
                        package_name=pkg.name,
                        include_prereleases=include_pre,
                    )
                )

                if not newer:
                    # Manifest caught up or already latest
                    status = PackageCheckStatus.UP_TO_DATE
                    session_id = None
                    ignored_version = None
                elif ignored_version and ignored_version == latest:
                    status = PackageCheckStatus.IGNORED
                else:
                    # Newer version appeared beyond ignored_version, or not ignored
                    if ignored_version and ignored_version != latest:
                        ignored_version = None
                    if await self._is_session_active(session_id):
                        status = PackageCheckStatus.SESSION_LAUNCHED
                    else:
                        session_id = None
                        status = PackageCheckStatus.UPDATE_AVAILABLE

                rec = PackageUpdateRecord(
                    package_name=pkg.name,
                    group_name=pkg.group,
                    current_version=pkg.version,
                    latest_version=latest,
                    status=status,
                    provider=res.provider,
                    source_url=res.source_url,
                    error_message="",
                    ignored_version=ignored_version,
                    session_id=session_id,
                    checked_at=now,
                    updated_at=now,
                )
                await self.storage.upsert_package_update(rec)
                if (
                    status == PackageCheckStatus.UPDATE_AVAILABLE
                    and self.config.package_watch.auto_trigger_upgrades
                ):
                    to_auto_trigger.append(rec)
                return rec

            try:
                results = await asyncio.gather(*(_check_one(pkg) for pkg in targets))
                checked_count = len(results)
                updates_available = sum(
                    1 for r in results if r.status == PackageCheckStatus.UPDATE_AVAILABLE
                )
                error_count = sum(1 for r in results if r.status == PackageCheckStatus.ERROR)

                for rec in to_auto_trigger:
                    try:
                        await self.trigger_upgrade_session(
                            rec.package_name,
                            target_version=rec.latest_version,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Auto-trigger upgrade failed for %s: %s", rec.package_name, exc
                        )

                run.status = "completed"
                run.finished_at = utcnow_iso()
                run.checked_count = checked_count
                run.updates_available = updates_available
                run.error_count = error_count
                run.summary = (
                    f"Checked {checked_count} package(s): "
                    f"{updates_available} update(s) available, {error_count} error(s)."
                )
                await self.storage.upsert_package_watch_run(run)
                self.event_bus.publish(
                    _SYSTEM_EVENT_CHANNEL,
                    "PACKAGE_WATCH_COMPLETED",
                    run.to_dict(),
                )
                return run
            except Exception as exc:
                run.status = "failed"
                run.finished_at = utcnow_iso()
                run.summary = f"Package watch failed: {exc}"
                await self.storage.upsert_package_watch_run(run)
                raise
            finally:
                self._active_run_id = None

    def start_check_in_background(
        self,
        *,
        trigger: str = "manual",
        packages: Sequence[str] | None = None,
    ) -> bool:
        """Schedule a non-blocking upstream check if one is not already running."""
        if self.is_running:
            return False

        async def _runner() -> None:
            try:
                await self.run_check(trigger=trigger, packages=packages)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background package check failed: %s", exc)

        self._bg_check_task = asyncio.create_task(
            _runner(),
            name="wintermute-package-watch-manual",
        )
        return True

    async def _enqueue_from_template(
        self,
        *,
        template_key: str,
        values: dict[str, str],
        fallback_prompt: str,
        fallback_title: str,
        target: str,
        mode: str,
    ) -> Task:
        tpl = self.config.session_templates.get(template_key)
        if tpl is not None:
            prompt = tpl.render_prompt(values)
            title = tpl.render_optional(tpl.title, values) or fallback_title
            domain = tpl.domain or "packages"
            resolved_mode = mode or tpl.mode
            use_worktree = tpl.use_worktree
            skills = tpl.skills
        else:
            prompt = fallback_prompt
            title = fallback_title
            domain = "packages"
            resolved_mode = mode
            use_worktree = True
            skills = ()

        return await self.scheduler.create_and_enqueue_session(
            prompt,
            title=title,
            domain=domain,
            target=target,
            mode=resolved_mode,
            use_worktree=use_worktree,
            skills=skills,
        )

    async def trigger_upgrade_session(
        self,
        package_name: str,
        *,
        target_version: str | None = None,
        mode: str = "multi",
    ) -> Task:
        """Create and enqueue a Wintermute session to upgrade `package_name`."""
        manifests = {m.name: m for m in self.scan_manifests()}
        manifest = manifests.get(package_name)
        stored = await self.storage.get_package_update(package_name)

        if manifest is None and stored is None:
            raise ValueError(f"Unknown package: {package_name}")

        current_ver = (
            manifest.version
            if manifest is not None
            else (stored.current_version if stored is not None else "unknown")
        )
        raw_target = (
            (target_version or "").strip()
            or (stored.latest_version if stored is not None else "")
            or ""
        )
        resolved_target = normalize_version(raw_target, package_name=package_name)
        if not is_valid_version(resolved_target):
            raise ValueError(
                f"Cannot trigger upgrade for {package_name}: no valid target version (got {raw_target!r})."
            )
        source_url = (
            stored.source_url
            if stored is not None and stored.source_url
            else (
                manifest.source_urls[0]
                if manifest is not None and manifest.source_urls
                else "upstream"
            )
        )

        values = {
            "package_name": package_name,
            "current_version": current_ver,
            "target_version": resolved_target,
            "source_url": source_url,
        }
        task = await self._enqueue_from_template(
            template_key="upgrade_package",
            values=values,
            fallback_prompt=(
                f"Upgrade package {package_name} from {current_ver} to {resolved_target} "
                f"(upstream reference: {source_url})"
            ),
            fallback_title=f"Upgrade {package_name} to {resolved_target}",
            target=package_name,
            mode=mode,
        )

        if stored is None:
            now = utcnow_iso()
            stored = PackageUpdateRecord(
                package_name=package_name,
                group_name=manifest.group if manifest else "",
                current_version=current_ver,
                latest_version=resolved_target,
                status=PackageCheckStatus.SESSION_LAUNCHED,
                source_url=source_url if source_url != "upstream" else "",
                session_id=task.id,
                checked_at=now,
                updated_at=now,
            )
            await self.storage.upsert_package_update(stored)
        else:
            await self.storage.link_package_update_session(package_name, task.id)

        self.event_bus.publish(
            _SYSTEM_EVENT_CHANNEL,
            "PACKAGE_UPGRADE_TRIGGERED",
            {
                "package_name": package_name,
                "current_version": current_ver,
                "target_version": resolved_target,
                "session_id": task.id,
            },
        )
        return task

    async def trigger_group_upgrade_session(
        self,
        group_name: str,
        *,
        mode: str = "multi",
    ) -> Task:
        """Create and enqueue a Wintermute session to upgrade an entire package group."""
        clean_group = group_name.strip()
        if not clean_group:
            raise ValueError("Group name cannot be empty.")
        return await self._enqueue_from_template(
            template_key="upgrade_package_group",
            values={"package_group": clean_group},
            fallback_prompt=f"Upgrade all packages on group {clean_group}",
            fallback_title=f"Upgrade package group ({clean_group})",
            target=clean_group,
            mode=mode,
        )

    async def toggle_ignore(self, package_name: str) -> PackageUpdateRecord:
        """Toggle ignore state for a package's currently detected upstream version."""
        manifests = {m.name: m for m in self.scan_manifests()}
        manifest = manifests.get(package_name)
        stored = await self.storage.get_package_update(package_name)
        if manifest is None and stored is None:
            raise ValueError(f"Unknown package: {package_name}")

        if stored is None:
            if manifest is None:
                raise RuntimeError(f"Package '{package_name}' manifest disappeared.")
            now = utcnow_iso()
            stored = PackageUpdateRecord(
                package_name=package_name,
                group_name=manifest.group,
                current_version=manifest.version,
                status=PackageCheckStatus.IGNORED,
                ignored_version=manifest.version,
                checked_at=now,
                updated_at=now,
            )
            await self.storage.upsert_package_update(stored)
            return stored

        currently_ignored = stored.status == PackageCheckStatus.IGNORED
        updated = await self.storage.set_package_update_ignored(
            package_name,
            ignored=not currently_ignored,
            version=stored.latest_version or stored.current_version,
        )
        if updated is None:
            raise RuntimeError(f"Failed to toggle ignore state for package '{package_name}'.")
        return updated

    async def get_dashboard_data(
        self,
        *,
        status: str | None = None,
        build_status: str | None = None,
        group: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Merge live package manifests, local build state, and stored upstream check state."""
        ws_root = self.config.workspace.workspace_root
        src_dir = _resolve_packages_src_dir(ws_root)
        out_dir = _resolve_packages_output_dir(ws_root)

        def _scan_local() -> tuple[list[PackageManifestInfo], dict[str, dict[str, Any]], dict[str, str]]:
            manifests_local = self.scan_manifests()
            built_local = _scan_built_tarballs_sync(out_dir)
            modified_local: dict[str, str] = {}
            for m in manifests_local:
                pkg_dir = src_dir / m.name
                modified_local[m.name] = _pkg_modified_iso(pkg_dir, pkg_dir / "package.manifest")
            return manifests_local, built_local, modified_local

        manifests, built_map, modified_map = await asyncio.to_thread(_scan_local)
        provider = self.build_status_provider or _default_build_status_provider
        try:
            fstools_status = await provider(ws_root)
        except Exception as exc:
            logger.debug("build_status_provider failed: %s", exc)
            fstools_status = None

        stale_map: dict[str, str] = {}
        if isinstance(fstools_status, dict):
            pkgs_sec = fstools_status.get("packages")
            if isinstance(pkgs_sec, dict):
                for item in pkgs_sec.get("stale", []) or []:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        stale_map[str(item[0])] = str(item[1])

        stored_list = await self.storage.list_package_updates()
        stored_map = {r.package_name: r for r in stored_list}
        recent_runs = await self.storage.list_package_watch_runs(limit=10)
        latest_run = recent_runs[0] if recent_runs else None
        all_cves = await self.storage.list_package_cves()
        for c in all_cves:
            if c.status == CveStatus.SESSION_LAUNCHED and not await self._is_session_active(
                c.session_id
            ):
                c.status = CveStatus.OPEN
                c.session_id = None
                c.last_seen_at = utcnow_iso()
                await self.storage.upsert_package_cve(c)
        open_cves = [c for c in all_cves if c.status in {CveStatus.OPEN, CveStatus.SESSION_LAUNCHED}]
        cves_by_pkg: dict[str, int] = {}
        for c in open_cves:
            cves_by_pkg[c.package_name] = cves_by_pkg.get(c.package_name, 0) + 1
        recent_cve_runs = await self.storage.list_cve_scan_runs(limit=5)
        latest_cve_run = recent_cve_runs[0] if recent_cve_runs else None

        groups_set: set[str] = set()
        merged: list[dict[str, Any]] = []
        counts = {
            "total": 0,
            "update_available": 0,
            "up_to_date": 0,
            "session_launched": 0,
            "ignored": 0,
            "error": 0,
            "unknown": 0,
            "built": 0,
            "build_stale": 0,
            "build_outdated": 0,
            "not_built": 0,
        }

        for m in manifests:
            if m.group:
                groups_set.add(m.group)
            built_info = built_map.get(m.name)
            is_built = built_info is not None
            built_version = built_info["version"] if built_info else None
            up_to_date = bool(is_built and m.version and built_version == m.version)
            stale_reason = ""
            if not is_built:
                pkg_build_status = "not_built"
                counts["not_built"] += 1
            elif not up_to_date:
                pkg_build_status = "outdated"
                counts["build_outdated"] += 1
                if built_version and m.version:
                    stale_reason = f"built {built_version} != manifest {m.version}"
            elif m.name in stale_map:
                pkg_build_status = "stale"
                counts["build_stale"] += 1
                up_to_date = False
                stale_reason = stale_map[m.name]
            else:
                pkg_build_status = "built"
                counts["built"] += 1

            build_fields = {
                "modified_at": modified_map.get(m.name, ""),
                "built": is_built,
                "built_version": built_version,
                "built_release": built_info["release"] if built_info else None,
                "built_filename": built_info["filename"] if built_info else None,
                "built_size_bytes": built_info["size_bytes"] if built_info else 0,
                "built_at": built_info["built_at"] if built_info else "",
                "up_to_date": up_to_date,
                "build_status": pkg_build_status,
                "stale_reason": stale_reason,
            }

            rec = stored_map.get(m.name)
            if rec is not None:
                include_pre = self.config.package_watch.include_prereleases
                reconciled = False
                if rec.status == PackageCheckStatus.SESSION_LAUNCHED and not await self._is_session_active(
                    rec.session_id
                ):
                    rec.session_id = None
                    if rec.latest_version and is_newer_version(
                        m.version,
                        rec.latest_version,
                        package_name=m.name,
                        include_prereleases=include_pre,
                    ):
                        rec.status = PackageCheckStatus.UPDATE_AVAILABLE
                    elif rec.latest_version and is_valid_version(
                        rec.latest_version, package_name=m.name
                    ):
                        rec.status = PackageCheckStatus.UP_TO_DATE
                    else:
                        rec.latest_version = None
                        rec.status = PackageCheckStatus.UNKNOWN
                    reconciled = True
                elif rec.status == PackageCheckStatus.UPDATE_AVAILABLE and not (
                    rec.latest_version
                    and is_newer_version(
                        m.version,
                        rec.latest_version,
                        package_name=m.name,
                        include_prereleases=include_pre,
                    )
                ):
                    if rec.latest_version and is_valid_version(
                        rec.latest_version, package_name=m.name
                    ):
                        rec.status = PackageCheckStatus.UP_TO_DATE
                    else:
                        rec.latest_version = None
                        rec.status = PackageCheckStatus.UNKNOWN
                    reconciled = True
                if reconciled:
                    rec.updated_at = utcnow_iso()
                    await self.storage.upsert_package_update(rec)

                row_status = str(rec.status)
                row = {
                    "package_name": m.name,
                    "group_name": m.group or rec.group_name,
                    "description": m.description,
                    "current_version": m.version,
                    "latest_version": rec.latest_version,
                    "status": row_status,
                    "provider": rec.provider,
                    "source_url": rec.source_url,
                    "error_message": rec.error_message,
                    "ignored_version": rec.ignored_version,
                    "session_id": rec.session_id,
                    "checked_at": rec.checked_at,
                    "updated_at": rec.updated_at,
                    "cve_count": cves_by_pkg.get(m.name, 0),
                    **build_fields,
                }
            else:
                row_status = (
                    PackageCheckStatus.IGNORED.value
                    if self._is_package_ignored_by_config(m)
                    else PackageCheckStatus.UNKNOWN.value
                )
                row = {
                    "package_name": m.name,
                    "group_name": m.group,
                    "description": m.description,
                    "current_version": m.version,
                    "latest_version": None,
                    "status": row_status,
                    "provider": "config" if row_status == PackageCheckStatus.IGNORED.value else "",
                    "source_url": m.source_urls[0] if m.source_urls else "",
                    "error_message": "",
                    "ignored_version": None,
                    "session_id": None,
                    "checked_at": "",
                    "updated_at": "",
                    "cve_count": cves_by_pkg.get(m.name, 0),
                    **build_fields,
                }

            counts["total"] += 1
            if row_status in counts:
                counts[row_status] += 1
            merged.append(row)

        # Apply filters after computing global summary counts
        filtered = merged
        if status:
            want_status = status.strip().lower()
            filtered = [r for r in filtered if r["status"] == want_status]
        if build_status:
            want_build = build_status.strip().lower()
            filtered = [r for r in filtered if r["build_status"] == want_build]
        if group:
            want_group = group.strip()
            filtered = [r for r in filtered if r["group_name"] == want_group]
        if query:
            q_low = query.strip().lower()
            filtered = [
                r
                for r in filtered
                if q_low in r["package_name"].lower()
                or q_low in r["description"].lower()
                or q_low in (r["latest_version"] or "").lower()
                or q_low in (r.get("stale_reason") or "").lower()
            ]

        # Sort actionable updates to the top, then alphabetically
        priority = {
            PackageCheckStatus.UPDATE_AVAILABLE: 0,
            PackageCheckStatus.SESSION_LAUNCHED: 1,
            PackageCheckStatus.ERROR: 2,
            PackageCheckStatus.UNKNOWN: 3,
            PackageCheckStatus.UP_TO_DATE: 4,
            PackageCheckStatus.IGNORED: 5,
        }
        filtered.sort(key=lambda r: (priority.get(r["status"], 9), r["package_name"]))

        build_artifacts: dict[str, Any] | None = None
        if isinstance(fstools_status, dict):
            build_artifacts = {
                "sandbox": fstools_status.get("sandbox"),
                "live": fstools_status.get("live"),
            }

        return {
            "packages": filtered,
            "groups": sorted(groups_set),
            "summary": counts,
            "build_artifacts": build_artifacts,
            "latest_run": latest_run.to_dict() if latest_run else None,
            "recent_runs": [r.to_dict() for r in recent_runs],
            "is_running": self.is_running,
            "active_run_id": self.active_run_id,
            "cves": [c.to_dict() for c in all_cves if c.status != CveStatus.RESOLVED],
            "cve_summary": {
                "open": sum(1 for c in open_cves if c.status == CveStatus.OPEN),
                "session_launched": sum(1 for c in open_cves if c.status == CveStatus.SESSION_LAUNCHED),
                "critical": sum(1 for c in open_cves if c.severity.upper() == "CRITICAL"),
                "high": sum(1 for c in open_cves if c.severity.upper() == "HIGH"),
                "total_active": len(open_cves),
            },
            "latest_cve_run": latest_cve_run.to_dict() if latest_cve_run else None,
            "is_cve_running": self.is_cve_running,
            "config": {
                "enabled": self.config.package_watch.enabled,
                "interval_hours": self.config.package_watch.interval_hours,
                "auto_trigger_upgrades": self.config.package_watch.auto_trigger_upgrades,
                "cve_enabled": self.config.package_watch.cve_enabled,
                "cve_interval_hours": self.config.package_watch.cve_interval_hours,
                "cve_min_severity": self.config.package_watch.cve_min_severity,
            },
        }

    async def run_cve_scan(self, *, trigger: str = "manual") -> CveScanRun:
        """Run `fstools pkg sbom` + `trivy sbom` and persist CVE findings."""
        if self.cve_scanner is None:
            raise RuntimeError("TrivyCveScannerAdapter is not configured.")
        async with self._cve_lock:
            now = utcnow_iso()
            run = CveScanRun(
                id=new_id("cvescan"),
                trigger=trigger,
                status="running",
                started_at=now,
            )
            self._active_cve_run_id = run.id
            await self.storage.upsert_cve_scan_run(run)
            self.event_bus.publish(_SYSTEM_EVENT_CHANNEL, "PACKAGE_CVE_SCAN_STARTED", run.to_dict())

            try:
                total_components, findings = await self.cve_scanner.scan()
                active_pairs: set[tuple[str, str]] = set()
                to_auto_patch: list[PackageCveRecord] = []

                for f in findings:
                    active_pairs.add((f.package_name, f.cve_id))
                    existing = await self.storage.get_package_cve(f.package_name, f.cve_id)
                    if existing is not None:
                        f.first_seen_at = existing.first_seen_at
                        if existing.status == CveStatus.IGNORED:
                            f.status = CveStatus.IGNORED
                            f.session_id = None
                        elif await self._is_session_active(existing.session_id):
                            f.status = CveStatus.SESSION_LAUNCHED
                            f.session_id = existing.session_id
                        else:
                            f.status = CveStatus.OPEN
                            f.session_id = None
                    f.last_seen_at = utcnow_iso()
                    await self.storage.upsert_package_cve(f)
                    if (
                        f.status == CveStatus.OPEN
                        and f.severity.upper() == "CRITICAL"
                        and f.fixed_version
                        and self.config.package_watch.auto_trigger_critical_cves
                    ):
                        to_auto_patch.append(f)

                resolved_count = await self.storage.resolve_missing_package_cves(
                    active_pairs, now=utcnow_iso()
                )

                for f in to_auto_patch:
                    try:
                        await self.trigger_patch_cve_session(f.package_name, f.cve_id)
                    except Exception as exc:
                        logger.warning(
                            "Auto-patch failed for %s (%s): %s", f.package_name, f.cve_id, exc
                        )

                run.status = "completed"
                run.finished_at = utcnow_iso()
                run.total_packages = total_components
                run.cve_count = len(findings)
                run.critical_count = sum(1 for f in findings if f.severity.upper() == "CRITICAL")
                run.high_count = sum(1 for f in findings if f.severity.upper() == "HIGH")
                run.summary = (
                    f"Scanned {total_components} component(s): {run.cve_count} CVE(s) "
                    f"({run.critical_count} critical, {run.high_count} high), {resolved_count} resolved."
                )
                await self.storage.upsert_cve_scan_run(run)
                self.event_bus.publish(_SYSTEM_EVENT_CHANNEL, "PACKAGE_CVE_SCAN_COMPLETED", run.to_dict())
                return run
            except Exception as exc:
                run.status = "failed"
                run.finished_at = utcnow_iso()
                run.summary = f"CVE scan failed: {exc}"
                await self.storage.upsert_cve_scan_run(run)
                raise
            finally:
                self._active_cve_run_id = None

    def start_cve_scan_in_background(self, *, trigger: str = "manual") -> bool:
        """Schedule a non-blocking Trivy CVE scan if one is not already running."""
        if self.is_cve_running or self.cve_scanner is None:
            return False

        async def _runner() -> None:
            try:
                await self.run_cve_scan(trigger=trigger)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background CVE scan failed: %s", exc)

        self._bg_cve_task = asyncio.create_task(
            _runner(),
            name="wintermute-package-cve-scan",
        )
        return True

    async def trigger_patch_cve_session(
        self,
        package_name: str,
        cve_id: str,
        *,
        mode: str = "multi",
    ) -> Task:
        """Create and enqueue a `patch_cve` session for a package CVE."""
        cve = await self.storage.get_package_cve(package_name, cve_id)
        notes = "none"
        if cve is not None:
            parts = []
            if cve.fixed_version:
                parts.append(f"Fixed in {cve.fixed_version}")
            if cve.url:
                parts.append(cve.url)
            if cve.title:
                parts.append(cve.title)
            if parts:
                notes = " | ".join(parts)

        task = await self._enqueue_from_template(
            template_key="patch_cve",
            values={
                "cve_id": cve_id,
                "package_name": package_name,
                "notes": notes,
            },
            fallback_prompt=f"Investigate and patch {cve_id} in package {package_name} (notes: {notes})",
            fallback_title=f"Patch {cve_id} in {package_name}",
            target=package_name,
            mode=mode,
        )
        if cve is not None:
            await self.storage.link_package_cve_session(package_name, cve_id, task.id)
        self.event_bus.publish(
            _SYSTEM_EVENT_CHANNEL,
            "PACKAGE_CVE_PATCH_TRIGGERED",
            {"package_name": package_name, "cve_id": cve_id, "session_id": task.id},
        )
        return task

    async def toggle_cve_ignore(self, package_name: str, cve_id: str) -> PackageCveRecord:
        """Toggle ignore state for a persisted CVE finding."""
        cve = await self.storage.get_package_cve(package_name, cve_id)
        if cve is None:
            raise ValueError(f"Unknown CVE finding: {cve_id} on {package_name}")
        updated = await self.storage.set_package_cve_ignored(
            package_name,
            cve_id,
            ignored=cve.status != CveStatus.IGNORED,
        )
        if updated is None:
            raise RuntimeError(f"Failed to toggle ignore state for CVE '{cve_id}' on '{package_name}'.")
        return updated

    @staticmethod
    def _seconds_until_next_run(started_at: str | None, interval_hours: float) -> float:
        interval_secs = max(_MIN_LOOP_SLEEP_SECONDS, interval_hours * 3600.0)
        if not started_at:
            return 0.0
        try:
            dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
        except ValueError:
            return 0.0
        elapsed = (datetime.now(UTC) - dt).total_seconds()
        return max(0.0, interval_secs - elapsed)

    async def start_periodic_loop(self) -> None:
        """Start the background periodic upstream watch loop."""
        if not self.config.package_watch.enabled:
            return
        if self._periodic_task is not None and not self._periodic_task.done():
            return

        async def _loop() -> None:
            # Short startup grace period so server finishes binding first
            await asyncio.sleep(_STARTUP_GRACE_SECONDS)
            while True:
                try:
                    wait_upstream = _MAX_LOOP_SLEEP_SECONDS
                    if self.config.package_watch.upgrade.enabled:
                        latest = await self.storage.get_latest_package_watch_run()
                        wait_upstream = self._seconds_until_next_run(
                            latest.started_at if latest else None,
                            self.config.package_watch.interval_hours,
                        )
                        if wait_upstream <= 0:
                            await self.run_check(trigger="periodic")

                    wait_cve = _MAX_LOOP_SLEEP_SECONDS
                    if self.config.package_watch.cve_enabled and self.cve_scanner is not None:
                        latest_cve = await self.storage.get_latest_cve_scan_run()
                        wait_cve = self._seconds_until_next_run(
                            latest_cve.started_at if latest_cve else None,
                            self.config.package_watch.cve_interval_hours,
                        )
                        if wait_cve <= 0:
                            await self.run_cve_scan(trigger="periodic")

                    sleep_for = min(
                        max(_MIN_LOOP_SLEEP_SECONDS, wait_upstream if wait_upstream > 0 else _MIN_LOOP_SLEEP_SECONDS),
                        max(_MIN_LOOP_SLEEP_SECONDS, wait_cve if wait_cve > 0 else _MIN_LOOP_SLEEP_SECONDS),
                        _MAX_LOOP_SLEEP_SECONDS,
                    )
                    await asyncio.sleep(sleep_for)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Periodic package watch iteration failed: %s", exc)
                    await asyncio.sleep(_ERROR_RETRY_SLEEP_SECONDS)

        self._periodic_task = asyncio.create_task(
            _loop(),
            name="wintermute-package-watch-periodic",
        )

    async def stop_periodic_loop(self) -> None:
        """Cancel the periodic watch loop and any in-flight background check."""
        for task_attr in ("_periodic_task", "_bg_check_task", "_bg_cve_task"):
            task = getattr(self, task_attr)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            setattr(self, task_attr, None)
