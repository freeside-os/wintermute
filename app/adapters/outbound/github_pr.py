"""GitHub Pull Request client and remote/token helpers for Wintermute."""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

_GITHUB_REMOTE_RE = re.compile(
    r"^(?:https?://(?:[^@]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([^/\s]+)/([^/\s]+?)(?:\.git)?/?$"
)


def resolve_github_token() -> str:
    """Resolve a GitHub Personal Access Token from ``GITHUB_TOKEN`` or ``GITHUB_PAT``."""
    token = (
        os.environ.get("GITHUB_TOKEN", "").strip()
        or os.environ.get("GITHUB_PAT", "").strip()
    )
    if not token:
        raise RuntimeError(
            "GitHub PAT not configured. Set GITHUB_TOKEN in `.env` (see `.env-example`) "
            "or export GITHUB_TOKEN / GITHUB_PAT in your shell."
        )
    return token


def parse_github_remote(remote_url: str) -> tuple[str, str] | None:
    """Extract ``(owner, repo)`` from a GitHub SSH or HTTPS remote URL, or ``None``."""
    m = _GITHUB_REMOTE_RE.match((remote_url or "").strip())
    if not m:
        return None
    return m.group(1), m.group(2)


async def create_github_pull_request(
    *,
    owner: str,
    repo: str,
    title: str,
    body: str,
    head: str,
    base: str = "main",
    token: str,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Open a GitHub pull request (or return an existing open PR for ``head`` -> ``base``)."""
    base_url = api_base.rstrip("/")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "wintermute-agent",
    }
    payload = {
        "title": title.strip() or f"Wintermute: {head}",
        "body": body or "",
        "head": head,
        "base": base,
    }

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.post(
            f"{base_url}/repos/{owner}/{repo}/pulls",
            headers=headers,
            json=payload,
        )
        if resp.status_code == 201:
            data = resp.json()
            return {
                "url": str(data.get("html_url") or ""),
                "number": int(data.get("number") or 0),
                "title": str(data.get("title") or payload["title"]),
                "state": str(data.get("state") or "open"),
                "existing": False,
            }

        if resp.status_code in (401, 403):
            raise RuntimeError(
                f"GitHub API authentication/permission error ({resp.status_code}) for "
                f"{owner}/{repo}: ensure GITHUB_TOKEN is valid and has Pull Requests write scope."
            )

        if resp.status_code == 422:
            # Check if an open PR already exists for this head -> base
            existing_resp = await client.get(
                f"{base_url}/repos/{owner}/{repo}/pulls",
                headers=headers,
                params={"head": f"{owner}:{head}", "base": base, "state": "open"},
            )
            if existing_resp.status_code == 200:
                items = existing_resp.json()
                if isinstance(items, list) and items:
                    pr = items[0]
                    return {
                        "url": str(pr.get("html_url") or ""),
                        "number": int(pr.get("number") or 0),
                        "title": str(pr.get("title") or payload["title"]),
                        "state": str(pr.get("state") or "open"),
                        "existing": True,
                    }

        detail = resp.text[:400]
        try:
            err_json = resp.json()
            if isinstance(err_json, dict) and err_json.get("message"):
                detail = str(err_json["message"])
                errs = err_json.get("errors")
                if isinstance(errs, list) and errs:
                    first = errs[0]
                    if isinstance(first, dict) and first.get("message"):
                        detail = f"{detail}: {first['message']}"
        except Exception:
            pass
        raise RuntimeError(
            f"GitHub PR creation failed for {owner}/{repo} ({resp.status_code}): {detail}"
        )


async def list_open_github_pull_requests(
    *,
    owner: str,
    repo: str,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """List open GitHub pull requests for ``owner/repo``."""
    base_url = api_base.rstrip("/")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "wintermute-agent",
    }
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/pulls",
            headers=headers,
            params={"state": "open", "per_page": 50},
        )
    if resp.status_code in (401, 403):
        raise RuntimeError(
            f"GitHub API auth/rate-limit error ({resp.status_code}) for {owner}/{repo}."
        )
    if resp.status_code != 200:
        raise RuntimeError(
            f"GitHub API error ({resp.status_code}) listing PRs for {owner}/{repo}: {resp.text[:200]}"
        )
    items = resp.json()
    if not isinstance(items, list):
        return []
    prs: list[dict[str, Any]] = []
    for pr in items:
        if not isinstance(pr, dict):
            continue
        user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        prs.append(
            {
                "number": int(pr.get("number") or 0),
                "title": str(pr.get("title") or "").strip(),
                "url": str(pr.get("html_url") or "").strip(),
                "head": str(head.get("ref") or "").strip(),
                "base": str(base.get("ref") or "").strip(),
                "author": str(user.get("login") or "").strip(),
                "draft": bool(pr.get("draft", False)),
                "created_at": str(pr.get("created_at") or "").strip(),
                "updated_at": str(pr.get("updated_at") or "").strip(),
            }
        )
    return prs
