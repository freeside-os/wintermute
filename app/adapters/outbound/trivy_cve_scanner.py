"""Trivy SBOM CVE scanner adapter powered by `fstools pkg sbom` and `trivy sbom`."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.bootstrap.config import WintermuteConfig
from app.domain.package_watch import CveStatus, PackageCveRecord

SbomGenerator = Callable[[Path, Path], Awaitable[dict[str, Any]]]
TrivyRunner = Callable[[list[str]], Awaitable[tuple[int, str, str]]]

_SEVERITY_LEVELS = {
    "critical": "CRITICAL",
    "high": "CRITICAL,HIGH",
    "medium": "CRITICAL,HIGH,MEDIUM",
    "low": "CRITICAL,HIGH,MEDIUM,LOW",
}


async def _run_subprocess(cmd: list[str], *, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out_b, err_b = await proc.communicate()
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


async def _default_sbom_generator(workspace_root: Path, sbom_path: Path) -> dict[str, Any]:
    """Generate CycloneDX SBOM via `fstools pkg sbom`."""
    env = dict(os.environ)
    pkgs_root = env.get("STRAYLIGHT_PACKAGES_ROOT", "").strip()
    if not pkgs_root:
        env["STRAYLIGHT_PACKAGES_ROOT"] = str(workspace_root / "packages")

    fstools_dir = workspace_root / "fstools"
    if shutil.which("uv") and fstools_dir.is_dir():
        cmd = [
            "uv",
            "run",
            "--directory",
            str(fstools_dir),
            "fstools",
            "pkg",
            "sbom",
            "--output",
            str(sbom_path),
        ]
    else:
        cmd = ["fstools", "pkg", "sbom", "--output", str(sbom_path)]

    rc, _out, err = await _run_subprocess(cmd, env=env)
    if rc != 0:
        raise RuntimeError(f"fstools pkg sbom failed (exit {rc}): {err.strip()}")
    return json.loads(sbom_path.read_text(encoding="utf-8"))


async def _default_trivy_runner(cmd: list[str]) -> tuple[int, str, str]:
    return await _run_subprocess(cmd)


@dataclass(slots=True)
class TrivyCveScannerAdapter:
    """Generates an SBOM with `fstools pkg sbom` and scans it with `trivy sbom`."""

    config: WintermuteConfig
    sbom_generator: SbomGenerator | None = None
    trivy_runner: TrivyRunner | None = None

    def _severity_arg(self) -> str:
        min_sev = (self.config.package_watch.cve_min_severity or "high").strip().lower()
        return _SEVERITY_LEVELS.get(min_sev, "CRITICAL,HIGH")

    @staticmethod
    def _extract_ignore_map(sbom: dict[str, Any]) -> dict[str, set[str]]:
        ignore_map: dict[str, set[str]] = {}
        for comp in sbom.get("components", []) or []:
            if not isinstance(comp, dict):
                continue
            name = str(comp.get("name") or comp.get("bom-ref") or "").strip()
            if not name:
                continue
            for prop in comp.get("properties", []) or []:
                if (
                    isinstance(prop, dict)
                    and prop.get("name") == "freeside:ignore_cves"
                    and prop.get("value")
                ):
                    ignore_map[name] = {
                        c.strip() for c in str(prop["value"]).split(",") if c.strip()
                    }
        return ignore_map

    @staticmethod
    def _parse_trivy_output(
        payload: dict[str, Any],
        *,
        ignore_map: dict[str, set[str]],
        ignored_packages: tuple[str, ...],
    ) -> list[PackageCveRecord]:
        findings: list[PackageCveRecord] = []
        seen: set[tuple[str, str]] = set()
        ignored_pkg_set = set(ignored_packages)

        for result in payload.get("Results", []) or []:
            if not isinstance(result, dict):
                continue
            for vuln in result.get("Vulnerabilities", []) or []:
                if not isinstance(vuln, dict):
                    continue
                cve_id = str(vuln.get("VulnerabilityID") or "").strip()
                pkg_name = str(vuln.get("PkgName") or "").strip()
                if not cve_id or not pkg_name:
                    continue
                if pkg_name in ignored_pkg_set:
                    continue
                if cve_id in ignore_map.get(pkg_name, ()):
                    continue
                pair = (pkg_name, cve_id)
                if pair in seen:
                    continue
                seen.add(pair)

                findings.append(
                    PackageCveRecord(
                        package_name=pkg_name,
                        cve_id=cve_id,
                        severity=str(vuln.get("Severity") or "UNKNOWN").upper(),
                        installed_version=str(vuln.get("InstalledVersion") or "").strip(),
                        fixed_version=str(vuln.get("FixedVersion") or "").strip(),
                        title=str(vuln.get("Title") or vuln.get("Description") or "").strip()[:240],
                        url=str(vuln.get("PrimaryURL") or "").strip(),
                        status=CveStatus.OPEN,
                    )
                )
        return findings

    async def scan(self) -> tuple[int, list[PackageCveRecord]]:
        """Generate SBOM and run `trivy sbom`, returning `(total_components, findings)`."""
        ws_root = self.config.workspace.workspace_root
        trivy_bin = self.config.package_watch.trivy_bin or "trivy"

        with tempfile.TemporaryDirectory(prefix="wintermute-sbom-") as tmp_dir:
            sbom_path = Path(tmp_dir) / "freeside.cdx.json"
            if self.sbom_generator is not None:
                sbom = await self.sbom_generator(ws_root, sbom_path)
                if not sbom_path.is_file():
                    sbom_path.write_text(json.dumps(sbom), encoding="utf-8")
            else:
                sbom = await _default_sbom_generator(ws_root, sbom_path)

            total_components = len(sbom.get("components", []) or [])
            cmd = [
                trivy_bin,
                "sbom",
                "--format",
                "json",
                "--quiet",
                "--severity",
                self._severity_arg(),
                str(sbom_path),
            ]
            if self.trivy_runner is not None:
                rc, stdout, stderr = await self.trivy_runner(cmd)
            else:
                rc, stdout, stderr = await _default_trivy_runner(cmd)

            if rc != 0:
                raise RuntimeError(f"trivy sbom failed (exit {rc}): {stderr.strip()}")

            payload = json.loads(stdout) if stdout.strip() else {}
            ignore_map = self._extract_ignore_map(sbom)
            findings = self._parse_trivy_output(
                payload,
                ignore_map=ignore_map,
                ignored_packages=self.config.package_watch.ignored_packages,
            )
            return total_components, findings
