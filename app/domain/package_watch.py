"""Domain models for package upstream watch."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.domain.models import utcnow_iso


class PackageCheckStatus(StrEnum):
    """Lifecycle status of an upstream package version check."""

    UP_TO_DATE = "up_to_date"
    UPDATE_AVAILABLE = "update_available"
    SESSION_LAUNCHED = "session_launched"
    IGNORED = "ignored"
    ERROR = "error"
    UNKNOWN = "unknown"


class CveStatus(StrEnum):
    """Lifecycle status of a detected package CVE."""

    OPEN = "open"
    SESSION_LAUNCHED = "session_launched"
    IGNORED = "ignored"
    RESOLVED = "resolved"


@dataclass(frozen=True, slots=True)
class PackageManifestInfo:
    """Parsed metadata from a Freeside `package.manifest`."""

    name: str
    version: str
    group: str = ""
    description: str = ""
    source_urls: tuple[str, ...] = ()
    upstream_config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class UpstreamCheckResult:
    """Result returned by `fstools pkg check-updates --json` for a single package."""

    latest_version: str | None
    provider: str
    source_url: str = ""
    error_message: str = ""
    status: str = ""
    note: str = ""


@dataclass(slots=True)
class PackageUpdateRecord:
    """Persisted upstream check state for a single Freeside package."""

    package_name: str
    group_name: str
    current_version: str
    latest_version: str | None = None
    status: PackageCheckStatus = PackageCheckStatus.UNKNOWN
    provider: str = ""
    source_url: str = ""
    error_message: str = ""
    ignored_version: str | None = None
    session_id: str | None = None
    checked_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_name": self.package_name,
            "group_name": self.group_name,
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "status": str(self.status),
            "provider": self.provider,
            "source_url": self.source_url,
            "error_message": self.error_message,
            "ignored_version": self.ignored_version,
            "session_id": self.session_id,
            "checked_at": self.checked_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class PackageWatchRun:
    """Audit record for a package upstream watch sweep."""

    id: str
    trigger: str = "manual"  # "periodic" | "manual" | "cli"
    status: str = "running"  # "running" | "completed" | "failed"
    started_at: str = field(default_factory=utcnow_iso)
    finished_at: str | None = None
    total_packages: int = 0
    checked_count: int = 0
    updates_available: int = 0
    error_count: int = 0
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "trigger": self.trigger,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total_packages": self.total_packages,
            "checked_count": self.checked_count,
            "updates_available": self.updates_available,
            "error_count": self.error_count,
            "summary": self.summary,
        }


@dataclass(slots=True)
class PackageCveRecord:
    """Persisted CVE finding for a Freeside package."""

    package_name: str
    cve_id: str
    severity: str = "UNKNOWN"
    installed_version: str = ""
    fixed_version: str = ""
    title: str = ""
    url: str = ""
    status: CveStatus = CveStatus.OPEN
    session_id: str | None = None
    first_seen_at: str = field(default_factory=utcnow_iso)
    last_seen_at: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_name": self.package_name,
            "cve_id": self.cve_id,
            "severity": self.severity,
            "installed_version": self.installed_version,
            "fixed_version": self.fixed_version,
            "title": self.title,
            "url": self.url,
            "status": str(self.status),
            "session_id": self.session_id,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
        }


@dataclass(slots=True)
class CveScanRun:
    """Audit record for a package CVE scan."""

    id: str
    trigger: str = "manual"
    status: str = "running"
    started_at: str = field(default_factory=utcnow_iso)
    finished_at: str | None = None
    total_packages: int = 0
    cve_count: int = 0
    critical_count: int = 0
    high_count: int = 0
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "trigger": self.trigger,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total_packages": self.total_packages,
            "cve_count": self.cve_count,
            "critical_count": self.critical_count,
            "high_count": self.high_count,
            "summary": self.summary,
        }
