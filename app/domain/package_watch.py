"""Domain models and deterministic version comparison for package upstream watch."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.domain.models import utcnow_iso

_PRERELEASE_RE = re.compile(
    r"(?:^|[._+-])(alpha|beta|rc|pre|dev|snapshot|nightly|preview|a\d+|b\d+|rc\d+)(?:[._+\d-]|$)",
    re.IGNORECASE,
)
_SEGMENT_RE = re.compile(r"(\d+|[A-Za-z]+)")
_PREFIX_RE = re.compile(r"^(?:release[-_]?|rel[-_]?|version[-_]?|ver[-_]?|[rv]_?(?=\d))", re.IGNORECASE)
_VALID_VERSION_RE = re.compile(r"^\d+(?:[._+-][0-9A-Za-z]+)*$")
_NON_VERSION_LABELS = frozenset(
    {
        "master",
        "main",
        "latest",
        "head",
        "trunk",
        "edge",
        "nightly",
        "canary",
        "rolling",
        "stable",
        "current",
        "default",
        "tip",
        "dev",
        "snapshot",
        "git",
        "svn",
    }
)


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
    """Result of querying an upstream source for a package's latest version."""

    latest_version: str | None
    provider: str
    source_url: str = ""
    error_message: str = ""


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
    """Audit record for a Trivy SBOM CVE scan."""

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


def normalize_version(raw: str, package_name: str = "") -> str:
    """Strip common tag/archive prefixes and normalize numeric separators."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if package_name:
        pkg_lower = package_name.lower()
        for sep in ("-", "_"):
            prefix = f"{pkg_lower}{sep}"
            if cleaned.lower().startswith(prefix):
                rest = cleaned[len(prefix) :]
                if rest and (rest[0].isdigit() or rest[0].lower() in {"v", "r"}):
                    cleaned = rest
                    break
    cleaned = _PREFIX_RE.sub("", cleaned).strip()
    # Normalize underscore-delimited numeric tags like 1_2_3 or 2_11_0 -> 1.2.3 / 2.11.0
    if "_" in cleaned and re.fullmatch(r"\d+(?:_\d+)+", cleaned):
        cleaned = cleaned.replace("_", ".")
    return cleaned


def is_valid_version(raw: str, package_name: str = "") -> bool:
    """Return True only if `raw` normalizes to a real version starting with a digit."""
    norm = normalize_version(raw, package_name=package_name)
    if not norm:
        return False
    if norm.lower() in _NON_VERSION_LABELS:
        return False
    return bool(_VALID_VERSION_RE.match(norm))


def is_prerelease(version: str) -> bool:
    """Return True if a version string contains pre-release markers."""
    cleaned = normalize_version(version)
    if not cleaned:
        return False
    return bool(_PRERELEASE_RE.search(cleaned))


def _prerelease_rank(token: str) -> tuple[int, str]:
    low = token.lower()
    if low.startswith(("dev", "snapshot", "nightly")):
        return (0, low)
    if low.startswith(("alpha", "a")):
        return (1, low)
    if low.startswith(("beta", "b")):
        return (2, low)
    if low.startswith(("pre", "preview")):
        return (3, low)
    if low.startswith("rc"):
        return (4, low)
    return (5, low)


def parse_version_key(version: str, package_name: str = "") -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]]:
    """Convert a version string into a comparable sort key.

    Format: `(numeric_parts, is_final_flag, prerelease_parts)` where `is_final_flag`
    is `1` for stable releases and `0` for pre-releases so `1.0.0 > 1.0.0-rc1`.
    Non-version strings (e.g. `master`, `latest`, `libbitset_2003_06_08`) return `((), 0, ())`.
    """
    norm = normalize_version(version, package_name=package_name)
    if not is_valid_version(norm):
        return ((), 0, ())

    # Split numeric prefix from optional pre-release suffix
    pre_match = _PRERELEASE_RE.search(norm)
    if pre_match:
        core = norm[: pre_match.start()]
        suffix = norm[pre_match.start() :]
        is_final = 0
    else:
        core = norm
        suffix = ""
        is_final = 1

    nums: list[int] = []
    for tok in _SEGMENT_RE.findall(core):
        if tok.isdigit():
            nums.append(int(tok))
        elif len(tok) == 1 and nums:
            # Trailing single patch letter like 3.0.1a
            nums.append(ord(tok.lower()) - ord("a") + 1)

    pre_parts: list[tuple[int, int | str]] = []
    if suffix:
        for tok in _SEGMENT_RE.findall(suffix):
            if tok.isdigit():
                pre_parts.append((1, int(tok)))
            else:
                rank, label = _prerelease_rank(tok)
                pre_parts.append((0, rank))
                pre_parts.append((0, label))

    return (tuple(nums), is_final, tuple(pre_parts))


def is_newer_version(
    current: str,
    candidate: str,
    *,
    package_name: str = "",
    include_prereleases: bool = False,
) -> bool:
    """Return True if `candidate` is strictly newer than `current`."""
    curr_norm = normalize_version(current, package_name=package_name)
    cand_norm = normalize_version(candidate, package_name=package_name)
    if not is_valid_version(curr_norm) or not is_valid_version(cand_norm):
        return False
    if not include_prereleases and is_prerelease(cand_norm) and not is_prerelease(curr_norm):
        return False
    curr_nums, curr_final, curr_pre = parse_version_key(curr_norm)
    cand_nums, cand_final, cand_pre = parse_version_key(cand_norm)
    if not curr_nums or not cand_nums:
        return False
    max_len = max(len(curr_nums), len(cand_nums))
    curr_padded = curr_nums + (0,) * (max_len - len(curr_nums))
    cand_padded = cand_nums + (0,) * (max_len - len(cand_nums))
    return (cand_padded, cand_final, cand_pre) > (curr_padded, curr_final, curr_pre)
