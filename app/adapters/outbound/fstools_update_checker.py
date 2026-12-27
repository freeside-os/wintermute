"""Upstream package update checker adapter powered by `fstools pkg check-updates --json`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.outbound._fstools import run_fstools_json
from app.adapters.outbound._subprocess import run_subprocess
from app.bootstrap.config import PackageWatchConfig, WintermuteConfig
from app.domain.package_watch import UpstreamCheckResult

UpdateCheckRunner = Callable[
    [Path, Sequence[str] | None, PackageWatchConfig],
    Awaitable[dict[str, Any]],
]

_run_subprocess = run_subprocess


async def _default_update_check_runner(
    workspace_root: Path,
    packages: Sequence[str] | None,
    pw_cfg: PackageWatchConfig,
) -> dict[str, Any]:
    """Invoke `fstools pkg check-updates --json` for the backend Package Watch service."""
    timeout_int = max(1, round(pw_cfg.request_timeout_seconds))
    args: list[str] = [
        "pkg",
        "check-updates",
        "--json",
        "--timeout",
        str(timeout_int),
        "--workers",
        str(max(1, pw_cfg.max_concurrency)),
    ]
    if pw_cfg.include_prereleases:
        args.append("--include-prereleases")
    for ignored in pw_cfg.ignored_packages:
        clean = ignored.strip()
        if clean:
            args.extend(["--ignore", clean])

    selected = [p.strip() for p in (packages or ()) if p.strip()]
    if selected:
        args.extend(selected)
    else:
        args.append("--all")

    proc_timeout = max(60.0, float(timeout_int) * 10.0)
    return await run_fstools_json(
        workspace_root,
        args,
        timeout=proc_timeout,
        runner=_run_subprocess,
    )


@dataclass(slots=True)
class FstoolsUpdateCheckerAdapter:
    """Delegates upstream package version checks to `fstools pkg check-updates --json`."""

    config: WintermuteConfig
    runner: UpdateCheckRunner | None = None

    async def check_packages(
        self,
        packages: Sequence[str] | None = None,
    ) -> dict[str, UpstreamCheckResult]:
        """Run a batch upstream check via `fstools` and return results keyed by package name."""
        exec_runner = self.runner or _default_update_check_runner
        payload = await exec_runner(
            self.config.workspace.workspace_root,
            packages,
            self.config.package_watch,
        )
        items = payload.get("packages", [])
        if not isinstance(items, list):
            return {}

        results: dict[str, UpstreamCheckResult] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            pkg_name = str(item.get("package") or "").strip()
            if not pkg_name:
                continue
            raw_latest = item.get("latest")
            latest = str(raw_latest).strip() if raw_latest is not None and str(raw_latest).strip() else None
            status = str(item.get("status") or "unknown").strip().lower()
            provider = str(item.get("provider") or "").strip()
            source_url = str(item.get("source_url") or "").strip()
            note = str(item.get("note") or "").strip()
            error_message = note if status == "error" else ""
            results[pkg_name] = UpstreamCheckResult(
                latest_version=latest,
                provider=provider,
                source_url=source_url,
                error_message=error_message,
                status=status,
                note=note,
            )
        return results
