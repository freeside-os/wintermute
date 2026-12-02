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
_GITHUB_PR_URL_RE = re.compile(
    r"^https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)(?:[/?#].*)?$"
)


def _build_github_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "wintermute-agent",
    }
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _check_github_response(
    resp: httpx.Response, *, owner: str, repo: str, context: str
) -> None:
    if resp.status_code in (401, 403):
        raise RuntimeError(
            f"GitHub API auth/rate-limit error ({resp.status_code}) {context} for {owner}/{repo}."
        )
    if resp.status_code != 200:
        raise RuntimeError(
            f"GitHub API error ({resp.status_code}) {context} for {owner}/{repo}: {resp.text[:200]}"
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


def parse_github_pr_url(url: str) -> tuple[str, str, int] | None:
    """Extract ``(owner, repo, number)`` from a GitHub PR web URL, or ``None``."""
    m = _GITHUB_PR_URL_RE.match((url or "").strip())
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3))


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
    headers = _build_github_headers(token)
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
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/pulls",
            headers=headers,
            params={"state": "open", "per_page": 50},
        )
    _check_github_response(resp, owner=owner, repo=repo, context="listing PRs")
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


async def get_github_pull_request(
    owner: str,
    repo: str,
    number: int,
    *,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Fetch metadata for a single GitHub pull request."""
    base_url = api_base.rstrip("/")
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/pulls/{int(number)}",
            headers=headers,
        )
    if resp.status_code == 404:
        return {
            "number": int(number),
            "title": "",
            "url": "",
            "state": "closed",
            "merged": False,
            "merged_at": None,
            "head_sha": "",
            "base": "",
            "draft": False,
            "author": "",
            "deleted": True,
        }
    _check_github_response(
        resp, owner=owner, repo=repo, context=f"fetching PR #{number}"
    )
    data = resp.json()
    if not isinstance(data, dict):
        data = {}
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    head = data.get("head") if isinstance(data.get("head"), dict) else {}
    base = data.get("base") if isinstance(data.get("base"), dict) else {}
    merged_at = data.get("merged_at")
    merged = bool(data.get("merged", False)) or bool(merged_at)
    return {
        "number": int(data.get("number") or number),
        "title": str(data.get("title") or "").strip(),
        "url": str(data.get("html_url") or "").strip(),
        "state": str(data.get("state") or "open").strip().lower(),
        "merged": merged,
        "merged_at": merged_at,
        "head_sha": str(head.get("sha") or "").strip(),
        "base": str(base.get("ref") or "").strip(),
        "draft": bool(data.get("draft", False)),
        "author": str(user.get("login") or "").strip(),
    }


async def list_github_pr_check_runs(
    owner: str,
    repo: str,
    ref: str,
    *,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """List GitHub Actions / Check Runs for commit ``ref``."""
    clean_ref = (ref or "").strip()
    if not clean_ref:
        return []
    base_url = api_base.rstrip("/")
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/commits/{clean_ref}/check-runs",
            headers=headers,
            params={"per_page": 100},
        )
    _check_github_response(
        resp, owner=owner, repo=repo, context=f"listing check-runs for {clean_ref}"
    )
    data = resp.json()
    items = data.get("check_runs") if isinstance(data, dict) else []
    if not isinstance(items, list):
        return []
    runs: list[dict[str, Any]] = []
    for cr in items:
        if not isinstance(cr, dict):
            continue
        output = cr.get("output") if isinstance(cr.get("output"), dict) else {}
        conclusion = cr.get("conclusion")
        runs.append(
            {
                "id": int(cr.get("id") or 0),
                "name": str(cr.get("name") or "").strip(),
                "status": str(cr.get("status") or "").strip(),
                "conclusion": str(conclusion).strip() if conclusion is not None else None,
                "html_url": str(cr.get("html_url") or "").strip(),
                "title": str(output.get("title") or "").strip(),
                "summary": str(output.get("summary") or "").strip(),
            }
        )
    return runs


async def get_github_commit_status(
    owner: str,
    repo: str,
    ref: str,
    *,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Fetch combined GitHub commit status for ``ref``."""
    clean_ref = (ref or "").strip()
    if not clean_ref:
        return {"state": "", "statuses": []}
    base_url = api_base.rstrip("/")
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/commits/{clean_ref}/status",
            headers=headers,
        )
    _check_github_response(
        resp, owner=owner, repo=repo, context=f"getting commit status for {clean_ref}"
    )
    data = resp.json()
    if not isinstance(data, dict):
        return {"state": "", "statuses": []}
    raw_statuses = data.get("statuses")
    statuses: list[dict[str, Any]] = []
    if isinstance(raw_statuses, list):
        for st in raw_statuses:
            if not isinstance(st, dict):
                continue
            statuses.append(
                {
                    "id": int(st.get("id") or 0),
                    "context": str(st.get("context") or "").strip(),
                    "state": str(st.get("state") or "").strip(),
                    "description": str(st.get("description") or "").strip(),
                    "target_url": str(st.get("target_url") or "").strip(),
                }
            )
    return {
        "state": str(data.get("state") or "").strip(),
        "statuses": statuses,
    }


async def list_github_pr_issue_comments(
    owner: str,
    repo: str,
    number: int,
    *,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """List top-level issue/PR conversation comments on PR ``number``."""
    base_url = api_base.rstrip("/")
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/issues/{int(number)}/comments",
            headers=headers,
            params={"per_page": 100},
        )
    _check_github_response(
        resp, owner=owner, repo=repo, context=f"listing issue comments for PR #{number}"
    )
    items = resp.json()
    if not isinstance(items, list):
        return []
    comments: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        comments.append(
            {
                "id": int(item.get("id") or 0),
                "author": str(user.get("login") or "").strip(),
                "author_type": str(user.get("type") or "").strip(),
                "body": str(item.get("body") or ""),
                "html_url": str(item.get("html_url") or "").strip(),
                "created_at": str(item.get("created_at") or "").strip(),
                "updated_at": str(item.get("updated_at") or "").strip(),
            }
        )
    return comments


async def list_github_pr_review_comments(
    owner: str,
    repo: str,
    number: int,
    *,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """List inline diff review comments on PR ``number``."""
    base_url = api_base.rstrip("/")
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/pulls/{int(number)}/comments",
            headers=headers,
            params={"per_page": 100},
        )
    _check_github_response(
        resp, owner=owner, repo=repo, context=f"listing review comments for PR #{number}"
    )
    items = resp.json()
    if not isinstance(items, list):
        return []
    comments: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        raw_line = item.get("line")
        if raw_line is None:
            raw_line = item.get("original_line")
        comments.append(
            {
                "id": int(item.get("id") or 0),
                "author": str(user.get("login") or "").strip(),
                "author_type": str(user.get("type") or "").strip(),
                "path": str(item.get("path") or "").strip(),
                "line": int(raw_line) if raw_line is not None else None,
                "diff_hunk": str(item.get("diff_hunk") or ""),
                "body": str(item.get("body") or ""),
                "html_url": str(item.get("html_url") or "").strip(),
                "created_at": str(item.get("created_at") or "").strip(),
            }
        )
    return comments


async def list_github_pr_reviews(
    owner: str,
    repo: str,
    number: int,
    *,
    token: str | None = None,
    api_base: str = "https://api.github.com",
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """List submitted PR reviews on PR ``number``."""
    base_url = api_base.rstrip("/")
    headers = _build_github_headers(token)

    async with httpx.AsyncClient(
        timeout=timeout_seconds, transport=transport
    ) as client:
        resp = await client.get(
            f"{base_url}/repos/{owner}/{repo}/pulls/{int(number)}/reviews",
            headers=headers,
            params={"per_page": 100},
        )
    _check_github_response(
        resp, owner=owner, repo=repo, context=f"listing reviews for PR #{number}"
    )
    items = resp.json()
    if not isinstance(items, list):
        return []
    reviews: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        reviews.append(
            {
                "id": int(item.get("id") or 0),
                "author": str(user.get("login") or "").strip(),
                "author_type": str(user.get("type") or "").strip(),
                "state": str(item.get("state") or "").strip(),
                "body": str(item.get("body") or ""),
                "html_url": str(item.get("html_url") or "").strip(),
                "submitted_at": str(item.get("submitted_at") or "").strip(),
            }
        )
    return reviews
