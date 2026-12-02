"""Deterministic upstream package version checker (GitHub, PyPI, GitLab, Anitya)."""

from __future__ import annotations

import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from app.bootstrap.config import WintermuteConfig
from app.domain.package_watch import (
    PackageManifestInfo,
    UpstreamCheckResult,
    is_prerelease,
    is_valid_version,
    normalize_version,
    parse_version_key,
)

HttpGetter = Callable[[str, dict[str, str]], Awaitable[tuple[int, Any]]]

_GITHUB_URL_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+?)(?:\.git|/.*)?$", re.IGNORECASE)
_PYPI_URL_RE = re.compile(r"^https?://files\.pythonhosted\.org/packages/.+/([^/]+?)-[^/-]+\.(?:tar\.gz|zip|whl)$", re.IGNORECASE)
_GITLAB_URL_RE = re.compile(r"^https?://([^/]*gitlab[^/]*)/(.+?)/-/.*$", re.IGNORECASE)


_USER_AGENT = "wintermute-package-watch/1.0"
_ANITYA_SCORE_EXACT_URL = 100
_ANITYA_SCORE_GITHUB_MATCH = 80
_ANITYA_SCORE_SAME_HOST = 40
_ANITYA_SCORE_REF_HOST = 30
_ANITYA_SCORE_GNU_BACKEND = 25
_ANITYA_SCORE_REF_BASE = 20


def _base_domain(host: str) -> str:
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


async def _default_http_getter(
    url: str,
    headers: dict[str, str],
    *,
    timeout_seconds: float,
) -> tuple[int, Any]:
    merged_headers = {"User-Agent": _USER_AGENT, **headers}
    async with httpx.AsyncClient(
        timeout=timeout_seconds,
        follow_redirects=True,
    ) as client:
        resp = await client.get(url, headers=merged_headers)
        if resp.status_code >= 400:
            return resp.status_code, None
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, None


@dataclass(slots=True)
class UpstreamCheckerAdapter:
    """Queries upstream release APIs without LLM usage."""

    config: WintermuteConfig
    http_getter: HttpGetter | None = None

    async def _get_json(self, url: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        hdrs = dict(headers or {})
        if self.http_getter is not None:
            return await self.http_getter(url, hdrs)
        return await _default_http_getter(
            url,
            hdrs,
            timeout_seconds=self.config.package_watch.request_timeout_seconds,
        )

    def _github_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json"}
        token_env = self.config.package_watch.github_token_env
        token = os.environ.get(token_env, "").strip() if token_env else ""
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _pick_best_version(
        self,
        candidates: list[str],
        *,
        package_name: str,
        include_prereleases: bool,
    ) -> str | None:
        valid: list[tuple[tuple[Any, ...], str]] = []
        for raw in candidates:
            norm = normalize_version(raw, package_name=package_name)
            if not norm:
                continue
            if not include_prereleases and is_prerelease(norm):
                continue
            key = parse_version_key(norm, package_name=package_name)
            if not key[0]:
                continue
            max_len_key = (key[0], key[1], key[2])
            valid.append((max_len_key, norm))
        if not valid:
            return None
        # Pad numeric tuples to uniform length before comparing
        max_len = max(len(item[0][0]) for item in valid)
        best = max(
            valid,
            key=lambda item: (
                item[0][0] + (0,) * (max_len - len(item[0][0])),
                item[0][1],
                item[0][2],
            ),
        )
        return best[1]

    async def _check_github(
        self,
        repo_slug: str,
        *,
        package_name: str,
        include_prereleases: bool,
    ) -> UpstreamCheckResult:
        headers = self._github_headers()
        base = f"https://api.github.com/repos/{repo_slug}"
        html_base = f"https://github.com/{repo_slug}"

        # 1. Try /releases/latest
        status, payload = await self._get_json(f"{base}/releases/latest", headers)
        if status == 200 and isinstance(payload, dict):
            tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
            norm = normalize_version(tag, package_name=package_name)
            if (
                is_valid_version(norm)
                and (include_prereleases or (not payload.get("prerelease") and not is_prerelease(norm)))
            ):
                return UpstreamCheckResult(
                    latest_version=norm,
                    provider="github",
                    source_url=str(payload.get("html_url") or f"{html_base}/releases"),
                )

        # 2. Fallback to /releases?per_page=10
        status, rel_payload = await self._get_json(f"{base}/releases?per_page=10", headers)
        if status == 200 and isinstance(rel_payload, list):
            rel_candidates: list[str] = []
            for item in rel_payload:
                if not isinstance(item, dict):
                    continue
                if item.get("draft"):
                    continue
                if not include_prereleases and item.get("prerelease"):
                    continue
                tag = str(item.get("tag_name") or item.get("name") or "").strip()
                if tag:
                    rel_candidates.append(tag)
            best = self._pick_best_version(
                rel_candidates,
                package_name=package_name,
                include_prereleases=include_prereleases,
            )
            if best:
                return UpstreamCheckResult(
                    latest_version=best,
                    provider="github",
                    source_url=f"{html_base}/releases",
                )

        # 3. Fallback to /tags?per_page=20
        status, tags_payload = await self._get_json(f"{base}/tags?per_page=20", headers)
        if status == 200 and isinstance(tags_payload, list):
            tag_candidates = [
                str(item.get("name") or "").strip()
                for item in tags_payload
                if isinstance(item, dict) and item.get("name")
            ]
            best = self._pick_best_version(
                tag_candidates,
                package_name=package_name,
                include_prereleases=include_prereleases,
            )
            if best:
                return UpstreamCheckResult(
                    latest_version=best,
                    provider="github",
                    source_url=f"{html_base}/tags",
                )

        return UpstreamCheckResult(
            latest_version=None,
            provider="github",
            source_url=html_base,
            error_message=f"GitHub returned no usable releases/tags for {repo_slug} (HTTP {status}).",
        )

    async def _check_pypi(
        self,
        dist_name: str,
        *,
        package_name: str,
        include_prereleases: bool,
    ) -> UpstreamCheckResult:
        url = f"https://pypi.org/pypi/{quote(dist_name, safe='')}/json"
        status, payload = await self._get_json(url)
        if status != 200 or not isinstance(payload, dict):
            return UpstreamCheckResult(
                latest_version=None,
                provider="pypi",
                source_url=f"https://pypi.org/project/{dist_name}/",
                error_message=f"PyPI lookup failed for {dist_name} (HTTP {status}).",
            )
        info = payload.get("info", {})
        info_ver = str(info.get("version") or "").strip() if isinstance(info, dict) else ""
        releases = payload.get("releases", {})
        candidates: list[str] = []
        if info_ver:
            candidates.append(info_ver)
        if isinstance(releases, dict):
            candidates.extend(str(k) for k in releases)
        best = self._pick_best_version(
            candidates,
            package_name=package_name,
            include_prereleases=include_prereleases,
        )
        if best:
            return UpstreamCheckResult(
                latest_version=best,
                provider="pypi",
                source_url=f"https://pypi.org/project/{dist_name}/",
            )
        return UpstreamCheckResult(
            latest_version=None,
            provider="pypi",
            source_url=f"https://pypi.org/project/{dist_name}/",
            error_message=f"No stable PyPI version found for {dist_name}.",
        )

    async def _check_gitlab(
        self,
        host: str,
        project_path: str,
        *,
        package_name: str,
        include_prereleases: bool,
    ) -> UpstreamCheckResult:
        encoded = quote(project_path.strip("/"), safe="")
        base = f"https://{host}/api/v4/projects/{encoded}"
        web_url = f"https://{host}/{project_path.strip('/')}"

        status, payload = await self._get_json(f"{base}/releases?per_page=10")
        if status == 200 and isinstance(payload, list):
            candidates = [
                str(item.get("tag_name") or item.get("name") or "").strip()
                for item in payload
                if isinstance(item, dict)
            ]
            best = self._pick_best_version(
                candidates,
                package_name=package_name,
                include_prereleases=include_prereleases,
            )
            if best:
                return UpstreamCheckResult(
                    latest_version=best,
                    provider="gitlab",
                    source_url=f"{web_url}/-/releases",
                )

        status, tags_payload = await self._get_json(f"{base}/repository/tags?per_page=20")
        if status == 200 and isinstance(tags_payload, list):
            candidates = [
                str(item.get("name") or "").strip()
                for item in tags_payload
                if isinstance(item, dict)
            ]
            best = self._pick_best_version(
                candidates,
                package_name=package_name,
                include_prereleases=include_prereleases,
            )
            if best:
                return UpstreamCheckResult(
                    latest_version=best,
                    provider="gitlab",
                    source_url=f"{web_url}/-/tags",
                )

        return UpstreamCheckResult(
            latest_version=None,
            provider="gitlab",
            source_url=web_url,
            error_message=f"GitLab returned no usable releases/tags for {project_path} (HTTP {status}).",
        )

    @staticmethod
    def _select_anitya_project(
        items: list[Any],
        *,
        target_name: str,
        source_urls: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        dict_items = [item for item in items if isinstance(item, dict)]
        if not dict_items:
            return None
        exact = [
            item
            for item in dict_items
            if str(item.get("name") or "").strip().lower() == target_name
        ]
        pool = exact or dict_items
        if len(pool) == 1 or not source_urls:
            return pool[0]

        parsed_sources: list[tuple[str, str, str]] = []
        for raw_url in source_urls:
            src_lower = raw_url.strip().lower()
            if not src_lower:
                continue
            src_host = (urlparse(src_lower).hostname or "").lower()
            src_base = _base_domain(src_host)
            parsed_sources.append((src_lower, src_host, src_base))

        if not parsed_sources:
            return pool[0]

        def _score(item: dict[str, Any]) -> int:
            score = 0
            version_url = str(item.get("version_url") or "").strip().lower()
            homepage = str(item.get("homepage") or "").strip().lower()
            ecosystem = str(item.get("ecosystem") or "").strip().lower()
            backend = str(item.get("backend") or "").strip().lower()

            for src_lower, src_host, src_base in parsed_sources:
                if version_url.startswith(("http://", "https://", "ftp://")):
                    v_prefix = version_url.rstrip("/") + "/"
                    if src_lower.startswith(v_prefix) or src_lower == version_url:
                        score += _ANITYA_SCORE_EXACT_URL
                    elif src_host and (urlparse(version_url).hostname or "").lower() == src_host:
                        score += _ANITYA_SCORE_SAME_HOST
                elif version_url and backend == "github" and src_host == "github.com":
                    if f"github.com/{version_url}" in src_lower:
                        score += _ANITYA_SCORE_GITHUB_MATCH

                for ref_url in (homepage, ecosystem):
                    if not ref_url.startswith(("http://", "https://", "ftp://")):
                        continue
                    ref_host = (urlparse(ref_url).hostname or "").lower()
                    if not ref_host:
                        continue
                    if src_host and ref_host == src_host:
                        score += _ANITYA_SCORE_REF_HOST
                    elif src_base and _base_domain(ref_host) == src_base:
                        score += _ANITYA_SCORE_REF_BASE

                if src_host.endswith("gnu.org") and backend == "gnu project":
                    score += _ANITYA_SCORE_GNU_BACKEND

            return score

        return max(pool, key=_score)

    async def _check_anitya(
        self,
        *,
        package_name: str,
        anitya_id: int | None = None,
        anitya_project: str | None = None,
        source_urls: tuple[str, ...] = (),
        include_prereleases: bool,
    ) -> UpstreamCheckResult:
        base = self.config.package_watch.anitya_base_url.rstrip("/")
        if anitya_id is not None:
            url = f"{base}/api/v2/projects/?id={anitya_id}"
        else:
            query_name = (anitya_project or package_name).strip()
            url = f"{base}/api/v2/projects/?name={quote(query_name, safe='')}"

        status, payload = await self._get_json(url)
        if status != 200 or not isinstance(payload, dict):
            return UpstreamCheckResult(
                latest_version=None,
                provider="anitya",
                source_url=url,
                error_message=f"Anitya lookup failed (HTTP {status}).",
            )

        items = payload.get("items") or []
        if not isinstance(items, list) or not items:
            return UpstreamCheckResult(
                latest_version=None,
                provider="anitya",
                source_url=url,
                error_message=f"No Anitya project found for {anitya_project or package_name}.",
            )

        target_name = (anitya_project or package_name).strip().lower()
        chosen = self._select_anitya_project(
            items,
            target_name=target_name,
            source_urls=source_urls,
        )
        if chosen is None:
            return UpstreamCheckResult(
                latest_version=None,
                provider="anitya",
                source_url=url,
                error_message="Malformed Anitya project item.",
            )

        candidates: list[str] = []
        stable_versions = chosen.get("stable_versions")
        if isinstance(stable_versions, list):
            candidates.extend(str(v) for v in stable_versions if v)
        if include_prereleases:
            all_versions = chosen.get("versions")
            if isinstance(all_versions, list):
                candidates.extend(str(v) for v in all_versions if v)
        latest_raw = str(chosen.get("version") or "").strip()
        if latest_raw:
            candidates.append(latest_raw)

        best = self._pick_best_version(
            candidates,
            package_name=package_name,
            include_prereleases=include_prereleases,
        )
        proj_id = chosen.get("id")
        homepage = str(chosen.get("homepage") or (f"{base}/project/{proj_id}/" if proj_id else base))
        if best:
            return UpstreamCheckResult(
                latest_version=best,
                provider="anitya",
                source_url=homepage,
            )
        return UpstreamCheckResult(
            latest_version=None,
            provider="anitya",
            source_url=homepage,
            error_message=f"Anitya had no parseable version for {package_name}.",
        )

    @staticmethod
    def _infer_strategy_from_urls(source_urls: tuple[str, ...]) -> tuple[str, tuple[str, ...]] | None:
        for url in source_urls:
            gh = _GITHUB_URL_RE.match(url.strip())
            if gh:
                return ("github", (f"{gh.group(1)}/{gh.group(2)}",))
            pypi = _PYPI_URL_RE.match(url.strip())
            if pypi:
                return ("pypi", (pypi.group(1),))
            gl = _GITLAB_URL_RE.match(url.strip())
            if gl:
                return ("gitlab", (gl.group(1), gl.group(2)))
        return None

    async def check_package(self, pkg: PackageManifestInfo) -> UpstreamCheckResult:
        """Query upstream for the latest version of `pkg`. Never raises on network errors."""
        include_pre = self.config.package_watch.include_prereleases
        config_override = self.config.package_watch.overrides.get(pkg.name, {})
        upstream_cfg = {**config_override, **(pkg.upstream_config or {})}
        try:
            # 1. Explicit [upstream] overrides
            if upstream_cfg.get("github"):
                return await self._check_github(
                    str(upstream_cfg["github"]).strip(),
                    package_name=pkg.name,
                    include_prereleases=include_pre,
                )
            if upstream_cfg.get("pypi"):
                return await self._check_pypi(
                    str(upstream_cfg["pypi"]).strip(),
                    package_name=pkg.name,
                    include_prereleases=include_pre,
                )
            if upstream_cfg.get("gitlab"):
                raw_gl = (
                    str(upstream_cfg["gitlab"])
                    .strip()
                    .removeprefix("https://")
                    .removeprefix("http://")
                )
                parsed = urlparse(f"https://{raw_gl}")
                host = parsed.netloc
                proj_path = parsed.path.lstrip("/")
                return await self._check_gitlab(
                    host,
                    proj_path,
                    package_name=pkg.name,
                    include_prereleases=include_pre,
                )
            if upstream_cfg.get("anitya_id") is not None:
                return await self._check_anitya(
                    package_name=pkg.name,
                    anitya_id=int(upstream_cfg["anitya_id"]),
                    source_urls=pkg.source_urls,
                    include_prereleases=include_pre,
                )
            if upstream_cfg.get("anitya_project"):
                return await self._check_anitya(
                    package_name=pkg.name,
                    anitya_project=str(upstream_cfg["anitya_project"]),
                    source_urls=pkg.source_urls,
                    include_prereleases=include_pre,
                )

            # 2. Inferred from [[sources]].url
            inferred = self._infer_strategy_from_urls(pkg.source_urls)
            if inferred is not None:
                kind, args = inferred
                if kind == "github":
                    res = await self._check_github(
                        args[0],
                        package_name=pkg.name,
                        include_prereleases=include_pre,
                    )
                    if res.latest_version is not None:
                        return res
                elif kind == "pypi":
                    res = await self._check_pypi(
                        args[0],
                        package_name=pkg.name,
                        include_prereleases=include_pre,
                    )
                    if res.latest_version is not None:
                        return res
                elif kind == "gitlab":
                    res = await self._check_gitlab(
                        args[0],
                        args[1],
                        package_name=pkg.name,
                        include_prereleases=include_pre,
                    )
                    if res.latest_version is not None:
                        return res

            # 3. Anitya fallback
            return await self._check_anitya(
                package_name=pkg.name,
                source_urls=pkg.source_urls,
                include_prereleases=include_pre,
            )
        except Exception as exc:
            return UpstreamCheckResult(
                latest_version=None,
                provider="error",
                error_message=str(exc) or exc.__class__.__name__,
            )
