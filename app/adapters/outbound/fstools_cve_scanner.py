"""CVE scanner adapter powered by `fstools pkg audit --json`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.outbound._fstools import run_fstools_json
from app.adapters.outbound._subprocess import run_subprocess
from app.bootstrap.config import PackageWatchConfig, WintermuteConfig
from app.domain.package_watch import CveStatus, PackageCveRecord

CveAuditRunner = Callable[[Path, PackageWatchConfig], Awaitable[dict[str, Any]]]

_run_subprocess = run_subprocess


async def _default_cve_audit_runner(
    workspace_root: Path,
    pw_cfg: PackageWatchConfig,
) -> dict[str, Any]:
    """Invoke `fstools pkg audit --json` for Package Watch CVE scans."""
    min_sev = (pw_cfg.cve_min_severity or "high").strip().lower()
    args: list[str] = [
        "pkg",
        "audit",
        "--all",
        "--json",
        "--min-severity",
        min_sev,
    ]
    for ignored in pw_cfg.ignored_packages:
        clean = ignored.strip()
        if clean:
            args.extend(["--ignore", clean])

    return await run_fstools_json(
        workspace_root,
        args,
        timeout=180.0,
        runner=_run_subprocess,
    )


@dataclass(slots=True)
class FstoolsCveScannerAdapter:
    """Delegates CVE scanning to `fstools pkg audit --json`."""

    config: WintermuteConfig
    runner: CveAuditRunner | None = None

    async def scan(self) -> tuple[int, list[PackageCveRecord]]:
        """Run `fstools pkg audit --json` and return `(total_components, findings)`."""
        exec_runner = self.runner or _default_cve_audit_runner
        payload = await exec_runner(
            self.config.workspace.workspace_root,
            self.config.package_watch,
        )
        raw_packages = payload.get("packages", [])
        if not isinstance(raw_packages, list):
            raw_packages = []

        raw_scanned = payload.get("scanned_count")
        raw_total = payload.get("total_components")
        if isinstance(raw_scanned, int):
            total_components = raw_scanned
        elif isinstance(raw_total, int):
            total_components = raw_total
        else:
            total_components = len(raw_packages)

        findings: list[PackageCveRecord] = []
        seen: set[tuple[str, str]] = set()
        for pkg_entry in raw_packages:
            if not isinstance(pkg_entry, dict):
                continue
            pkg_name = str(pkg_entry.get("package") or "").strip()
            if not pkg_name:
                continue
            for f in pkg_entry.get("findings", []) or []:
                if not isinstance(f, dict):
                    continue
                cve_id = str(f.get("cve_id") or "").strip()
                if not cve_id:
                    continue
                pair = (pkg_name, cve_id)
                if pair in seen:
                    continue
                seen.add(pair)
                findings.append(
                    PackageCveRecord(
                        package_name=pkg_name,
                        cve_id=cve_id,
                        severity=str(f.get("severity") or "UNKNOWN").upper(),
                        installed_version=str(f.get("installed_version") or "").strip(),
                        fixed_version=str(f.get("fixed_version") or "").strip(),
                        title=str(f.get("title") or "").strip(),
                        url=str(f.get("url") or "").strip(),
                        status=CveStatus.OPEN,
                    )
                )
        return total_components, findings
